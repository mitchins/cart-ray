"""Invoice policy belongs to the immutable order, never the retrying service."""

import asyncio
import sqlite3
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from kinglet import MockD1Database

from cartray.canonical import CanonicalItem
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutRecoveryRequired, CheckoutValidationError
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRequest
from cartray.store import D1OrderStore, SqliteOrderStore
from cartray.stripe import _checkout_session_form

MIGRATIONS = Path(__file__).parents[1] / "migrations"
KEY = "local-test-key-" * 3
CHALLENGE = "A" * 43


def run(awaitable):
    return asyncio.run(awaitable)


class RecordingGateway(FakePaymentGateway):
    def __init__(self, *, fail_once=False):
        super().__init__()
        self.fail_once = fail_once
        self.forms = []

    async def create_checkout(self, spec):
        self.forms.append(urlencode(_checkout_session_form(spec)).encode("ascii"))
        redirect = await super().create_checkout(spec)
        if self.fail_once:
            self.fail_once = False
            raise OSError("gateway accepted checkout but response was lost")
        return redirect


@pytest.fixture(params=["sqlite", "d1"])
def backend(request, monkeypatch):
    clock = [100]
    monkeypatch.setattr("cartray.store.time.time", lambda: clock[0])
    if request.param == "sqlite":
        store = SqliteOrderStore.in_memory()
        conn, db = store.connection, None
    else:
        db = MockD1Database()
        for migration in sorted(MIGRATIONS.glob("*.sql")):
            db.conn.executescript(migration.read_text())
        store, conn = D1OrderStore(db), db.conn
    yield SimpleNamespace(store=store, conn=conn, db=db, clock=clock, kind=request.param)
    conn.close()


def request_for(catalogue, *, challenge=None):
    return CheckoutRequest("invoice-policy", catalogue.version,
                           (CanonicalItem("TEST-TEMPLATE", 1),), browser_challenge=challenge)


def service_for(catalogue, backend, gateway, enabled):
    return CheckoutService(catalogue, backend.store, gateway, invoice_creation_enabled=enabled,
                           browser_access_key=KEY, merchant_id="merchant")


def assert_policy(spec, enabled):
    assert spec.invoice_creation_enabled is enabled
    form = _checkout_session_form(spec)
    if enabled:
        assert form["invoice_creation[enabled]"] == "true"
    else:
        assert not any(key.startswith("invoice_creation") for key in form)


@pytest.mark.parametrize("original", [False, True], ids=["off-to-on", "on-to-off"])
def test_lost_response_retry_binds_policy_key_nonce_and_form(backend, fixture_catalogue, original):
    gateway = RecordingGateway(fail_once=True)
    service = service_for(fixture_catalogue, backend, gateway, original)
    request = request_for(fixture_catalogue)
    with pytest.raises(CheckoutRecoveryRequired, match="checkout_outcome_unresolved"):
        run(service.checkout(request))
    first = gateway.requests[0]
    loaded = run(backend.store.load_order(first.order_id))
    assert loaded.invoice_creation_enabled is original
    changed = replace(service, invoice_creation_enabled=not original)
    for now in (159, 160, 1000):
        backend.clock[0] = now
        with pytest.raises(CheckoutRecoveryRequired, match="checkout_outcome_unresolved"):
            run(changed.checkout(request))
    assert gateway.requests == [first]
    assert first.idempotency_key.startswith("cartray-checkout-v2:")
    assert_policy(first, original)
    assert run(backend.store.load_order(first.order_id)) == loaded
    assert backend.conn.execute("SELECT creation_attempt FROM checkout_sessions").fetchone()[0] == 1


@pytest.mark.parametrize("original", [False, True])
@pytest.mark.parametrize("challenge", [None, CHALLENGE], ids=["legacy", "browser-challenge"])
def test_completed_redirect_replay_ignores_current_policy(backend, fixture_catalogue, original, challenge):
    gateway = RecordingGateway()
    service = service_for(fixture_catalogue, backend, gateway, original)
    request = request_for(fixture_catalogue, challenge=challenge)
    redirect = run(service.checkout(request))
    assert bool(redirect.browser_proof) is (challenge is not None)
    spec = gateway.requests[0]
    backend.clock[0] = 200
    assert run(replace(service, invoice_creation_enabled=not original).checkout(request)) == redirect
    assert gateway.requests == [spec]
    assert_policy(spec, original)
    assert backend.conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 1
    assert run(backend.store.load_order(spec.order_id)).invoice_creation_enabled is original


@pytest.mark.parametrize("winner_policy", [False, True])
def test_different_id_insert_race_reloads_winner_policy(backend, fixture_catalogue, monkeypatch, winner_policy):
    gateway = RecordingGateway()
    winner_service = service_for(fixture_catalogue, backend, gateway, winner_policy)
    request = request_for(fixture_catalogue)
    winner = winner_service._reconstruct_order(request)
    run(backend.store.start_or_load(winner, nonce="winner-nonce", now=0))
    loser_service = replace(winner_service, invoice_creation_enabled=not winner_policy)
    candidates, loads = [], []
    reconstruct = loser_service._reconstruct_order
    load = backend.store.load_order

    def capture_candidate(*args):
        candidate = reconstruct(*args)
        candidates.append(candidate)
        return candidate

    async def capture_load(order_id):
        loads.append(order_id)
        return await load(order_id)

    async def missed_find(*args):
        return None

    monkeypatch.setattr(loser_service, "_reconstruct_order", capture_candidate)
    monkeypatch.setattr(backend.store, "find_order_by_request", missed_find)
    monkeypatch.setattr(backend.store, "load_order", capture_load)
    if backend.kind == "d1":
        lookup = backend.store._checkout_start
        first = True

        async def missed_lookup(*args):
            nonlocal first
            if first:
                first = False
                return None
            return await lookup(*args)

        monkeypatch.setattr(backend.store, "_checkout_start", missed_lookup)
    else:
        # Match the stale-read/unique-insert collision seam in browser handover tests.
        class MissedRead:
            first = True

            def __enter__(self):
                return backend.conn.__enter__()

            def __exit__(self, *args):
                return backend.conn.__exit__(*args)

            def execute(self, sql, *args):
                if self.first and "WHERE o.checkout_request_id = ?" in sql:
                    self.first = False
                    return SimpleNamespace(fetchone=lambda: None)
                return backend.conn.execute(sql, *args)

        monkeypatch.setattr(backend.store, "connection", MissedRead())
        # The collision recovery itself must see the committed winner.
        find = SqliteOrderStore.find_order_by_request.__get__(backend.store)
        finds = 0

        async def miss_once(*args):
            nonlocal finds
            finds += 1
            return None if finds == 1 else await find(*args)

        monkeypatch.setattr(backend.store, "find_order_by_request", miss_once)
    with pytest.raises(CheckoutRecoveryRequired, match="checkout_outcome_unresolved"):
        run(loser_service.checkout(request))
    assert len(candidates) == 1
    assert candidates[0].order_id != winner.order_id
    assert candidates[0].invoice_creation_enabled is not winner_policy
    assert winner.order_id in loads
    assert gateway.requests == []
    assert backend.conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 1
    assert backend.conn.execute("SELECT invoice_creation_enabled FROM orders").fetchone()[0] == int(winner_policy)


@pytest.mark.parametrize("invalid", [0, 1, "true", "false", None])
@pytest.mark.parametrize("stage", ["init", "checkout"])
def test_invalid_policy_rejected_before_writes_or_gateway(backend, fixture_catalogue, invalid, stage):
    gateway = RecordingGateway()
    before = backend.conn.total_changes
    if stage == "init":
        with pytest.raises(CheckoutValidationError, match="invoice_creation_enabled"):
            service_for(fixture_catalogue, backend, gateway, invalid)
    else:
        service = service_for(fixture_catalogue, backend, gateway, False)
        service.invoice_creation_enabled = invalid
        with pytest.raises(CheckoutValidationError, match="invoice_creation_enabled"):
            run(service.checkout(request_for(fixture_catalogue)))
    assert backend.conn.total_changes == before
    assert gateway.requests == []
    assert gateway.forms == []


@pytest.mark.parametrize("invalid", [0, 1, "true", "false", None])
def test_order_rejects_non_bool_policy_before_persistence(backend, fixture_catalogue, invalid):
    service = CheckoutService(fixture_catalogue, backend.store, RecordingGateway())
    order = service._reconstruct_order(request_for(fixture_catalogue))
    before = backend.conn.total_changes
    with pytest.raises(CheckoutValidationError, match="invoice_creation_enabled"):
        replace(order, invoice_creation_enabled=invalid)
    assert backend.conn.total_changes == before
    assert service.gateway.requests == []


def test_default_off_is_frozen_and_database_flag_cannot_change(backend, fixture_catalogue):
    gateway = RecordingGateway()
    service = CheckoutService(fixture_catalogue, backend.store, gateway)
    assert service.invoice_creation_enabled is False
    order = service._reconstruct_order(request_for(fixture_catalogue))
    assert order.invoice_creation_enabled is False
    with pytest.raises(FrozenInstanceError):
        order.invoice_creation_enabled = True
    run(service.checkout(request_for(fixture_catalogue)))
    assert_policy(gateway.requests[0], False)
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        backend.conn.execute("UPDATE orders SET invoice_creation_enabled=1")
    assert backend.conn.execute("SELECT invoice_creation_enabled FROM orders").fetchone()[0] == 0


@pytest.mark.parametrize("invalid", [-1, 2, "true", "false", None])
def test_database_rejects_non_boolean_flag(backend, invalid):
    with pytest.raises(sqlite3.IntegrityError):
        backend.conn.execute(
            "INSERT INTO orders (order_id, checkout_request_id, request_fingerprint, manifest_version, "
            "items_digest, currency, subtotal_minor, created_at, invoice_creation_enabled) "
            "VALUES ('invalid','invalid','fp','v1','digest','aud',100,1,?)", (invalid,),
        )
    assert backend.conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0


@pytest.mark.parametrize("kind", ["sqlite", "d1", "sqlite-auto-upgrade"])
@pytest.mark.parametrize("completed", [False, True], ids=["pending", "completed"])
def test_0011_orders_migrate_off_under_enabled_service(fixture_catalogue, kind, completed):
    db = MockD1Database()
    conn = db.conn
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.name[:4] <= "0011":
            conn.executescript(migration.read_text())
    request = request_for(fixture_catalogue)
    # Reconstruct only values; write the actual historical eight-column schema.
    service = CheckoutService(fixture_catalogue, None, RecordingGateway())
    order = service._reconstruct_order(request)
    conn.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?)", (
        order.order_id, order.checkout_request_id, order.request_fingerprint, order.manifest_version,
        order.items_digest, order.currency, order.subtotal_minor, 1,
    ))
    for item in order.items:
        conn.execute("INSERT INTO order_items VALUES (?,?,?,?,?,?)", (
            order.order_id, item.product_key, item.quantity, item.stripe_price_id, item.unit_amount_minor, "[]",
        ))
    conn.execute(
        "INSERT INTO checkout_sessions (order_id,state,external_session_id,redirect_url,projection_nonce,"
        "lease_expires_at,updated_at) VALUES (?,?,?,?,?,?,1)",
        (order.order_id, "redirect_issued" if completed else "creating", "cs_legacy" if completed else None,
         "https://checkout.invalid/legacy" if completed else None, "legacy-nonce", None),
    )
    conn.commit()
    if kind != "sqlite-auto-upgrade":
        conn.executescript((MIGRATIONS / "0012_checkout_invoice_policy.sql").read_text())
        conn.executescript((MIGRATIONS / "0013_checkout_invoice_snapshot.sql").read_text())
        conn.executescript((MIGRATIONS / "0014_checkout_creation_attempts.sql").read_text())
        conn.executescript((MIGRATIONS / "0015_checkout_email_admission.sql").read_text())
        conn.executescript((MIGRATIONS / "0016_checkout_name_collection.sql").read_text())
    store = D1OrderStore(db) if kind == "d1" else SqliteOrderStore(conn)
    gateway = RecordingGateway()
    service = CheckoutService(fixture_catalogue, store, gateway, invoice_creation_enabled=True)
    assert run(store.load_order(order.order_id)).invoice_creation_enabled is False
    assert run(store.load_order(order.order_id)).invoice_policy_json is None
    if completed:
        redirect = run(service.checkout(request))
        assert run(service.checkout(request)) == redirect
        assert redirect.session_id == "cs_legacy"
        assert redirect.url == "https://checkout.invalid/legacy"
        assert gateway.requests == []
    else:
        with pytest.raises(CheckoutRecoveryRequired, match="checkout_outcome_unresolved"):
            run(service.checkout(request))
        assert gateway.requests == []
    assert conn.execute("SELECT invoice_creation_enabled FROM orders").fetchone()[0] == 0
    assert conn.execute("SELECT invoice_policy_json FROM orders").fetchone()[0] is None
    conn.close()


@pytest.mark.parametrize("original", [False, True])
def test_sqlite_reopen_preserves_policy_and_is_idempotent(tmp_path, fixture_catalogue, original):
    path = tmp_path / "orders.sqlite"
    gateway = RecordingGateway(fail_once=True)
    store = SqliteOrderStore(sqlite3.connect(path))
    request = request_for(fixture_catalogue)
    with pytest.raises(CheckoutRecoveryRequired, match="checkout_outcome_unresolved"):
        run(CheckoutService(fixture_catalogue, store, gateway, invoice_creation_enabled=original).checkout(request))
    first = gateway.requests[0]
    store.connection.close()
    for _ in range(2):
        store = SqliteOrderStore(sqlite3.connect(path))
        assert run(store.load_order(first.order_id)).invoice_creation_enabled is original
        with pytest.raises(CheckoutRecoveryRequired, match="checkout_outcome_unresolved"):
            run(CheckoutService(fixture_catalogue, store, gateway,
                               invoice_creation_enabled=not original).checkout(request))
        assert store.connection.execute("SELECT count(*) FROM orders").fetchone()[0] == 1
        store.connection.close()
    assert gateway.requests == [first]
