import asyncio
import json
import sqlite3
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from test_creation_attempts import backend as backend
from test_creation_attempts import seed

from cartray.attempts import AttemptLedger
from cartray.errors import CheckoutInProgress, SettlementInconsistency
from cartray.models import CheckoutRedirect
from cartray.store import SCHEMA, SqliteOrderStore


def known(backend, catalogue):
    order, prepared = seed(backend, catalogue)
    ledger = AttemptLedger(backend[0])
    run = asyncio.run
    row = run(ledger.claim(run(ledger.load(order.order_id)), now=100))
    row = run(ledger.transition(row, "submission_unknown", now=101))
    row = run(ledger.checkpoint(row, session_id="cs_test_review", now=102))
    return ledger, order, prepared, row


@pytest.mark.parametrize("boundary", ["claim", "transition"])
def test_delayed_owner_reload_never_returns_successor_credentials(backend, fixture_catalogue, monkeypatch, boundary):
    ledger, order, _, row = known(backend, fixture_catalogue)
    run = asyncio.run
    if boundary == "transition":
        row = run(ledger.claim(row, now=200, lease_seconds=1))
    original = ledger._owned_reload
    observed = []

    async def steal_before_reload(evidence, **kwargs):
        other = AttemptLedger(backend[0])
        current = await other.load(order.order_id)
        successor = await other.claim(current, now=kwargs["now"] + 61)
        observed.append(successor)
        return await original(evidence, **kwargs)

    monkeypatch.setattr(ledger, "_owned_reload", steal_before_reload)
    with pytest.raises(CheckoutInProgress, match="changed during reload"):
        if boundary == "claim":
            run(ledger.claim(row, now=200))
        else:
            run(ledger.transition(row, "sealed", now=200))
    actual = run(AttemptLedger(backend[0]).load(order.order_id))
    assert actual["owner_token"] == observed[0]["owner_token"]
    assert actual["owner_generation"] == observed[0]["owner_generation"]


def test_ledger_attachment_has_no_unfenced_or_terminal_bypass(backend, fixture_catalogue):
    ledger, order, _, row = known(backend, fixture_catalogue)
    run = asyncio.run
    row = run(ledger.claim(row, now=103))
    row = run(ledger.transition(row, "sealed", now=104))
    run(ledger.mirror(row, now=104))
    url = "https://checkout.stripe.com/c/pay/review"
    redirect = CheckoutRedirect(row["session_id"], url)
    for proof in (None, {**row, "spec_digest": "wrong"}, {**row, "owner_token": "wrong"}):
        with pytest.raises(CheckoutInProgress):
            run(backend[0].attach_redirect(order.order_id, redirect, attempt=proof, now=105))
    with pytest.raises(CheckoutInProgress):
        run(ledger.issue(row, url, now=105))
    with pytest.raises(ValueError):
        run(ledger.transition(row, "issued", now=105))
    run(backend[0].attach_redirect(order.order_id, redirect, attempt=row, now=105))
    with pytest.raises(CheckoutInProgress):
        run(ledger.issue(row, "https://checkout.stripe.com/c/pay/wrong", now=105))
    assert run(ledger.repair_issued(row, now=200))
    assert not run(ledger.repair_issued(row, now=201))
    run(ledger.issue(row, url, now=200))
    run(backend[0].attach_redirect(order.order_id, redirect, now=200))
    events = backend[1].execute("SELECT count(*) FROM outbox WHERE event_type='CheckoutRedirectIssued'").fetchone()[0]
    assert events == 1


def test_expired_release_and_forged_mirror_do_not_mutate(backend, fixture_catalogue):
    ledger, order, _, row = known(backend, fixture_catalogue)
    run = asyncio.run
    row = run(ledger.claim(row, now=103))
    before = dict(run(ledger.load(order.order_id)))
    with pytest.raises(CheckoutInProgress, match="release lost ownership"):
        run(ledger.release(row, now=163))
    assert run(ledger.load(order.order_id)) == before
    for forged in ({**row, "spec_digest": "wrong"}, {**row, "attempt_id": "wrong"},
                   {**row, "session_id": "cs_test_forged"}, {**row, "payment_intent_id": "pi_wrong"}):
        with pytest.raises(SettlementInconsistency):
            run(ledger.mirror(forged, now=104))
    with pytest.raises(SettlementInconsistency):
        # A caller's asserted phase cannot promote persisted submission evidence.
        run(ledger.mirror({**row, "phase": "issued", "session_id": None}, now=104))


@pytest.mark.parametrize("field", ["environment", "nonce", "invoice", "form", "amount", "quantity"])
def test_preparation_must_match_order_before_insertion(backend, fixture_catalogue, field):
    order, prepared = seed(backend, fixture_catalogue)
    value = json.loads(prepared.spec_json)
    if field == "environment":
        value["environment"] = "live"
    elif field == "nonce":
        value["spec"]["metadata"]["cr_nonce"] = "wrong"
    elif field == "invoice":
        value["spec"]["invoice_creation_enabled"] = True
    elif field == "form":
        value["form"]["mode"] = "subscription"
    elif field == "amount":
        value["order_facts"]["lines"][0][2] += 1
    else:
        value["spec"]["line_items"][0][1] = True
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    forged = replace(prepared, spec_json=encoded, spec_digest=sha256(encoded.encode()).hexdigest())
    with pytest.raises(ValueError):
        forged.validate_order(order, "projection")


def test_standalone_schema_and_upgrade_have_actual_ledger_parity():
    fresh = sqlite3.connect(":memory:")
    fresh.executescript(SCHEMA)
    old = sqlite3.connect(":memory:")
    for path in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
        if path.name < "0014":
            old.executescript(path.read_text())
    SqliteOrderStore(old)
    migrated = sqlite3.connect(":memory:")
    for path in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
        migrated.executescript(path.read_text())
    def evidence(conn):
        return ([tuple(row) for row in conn.execute("PRAGMA table_info(checkout_creation_attempts)")],
                [tuple(row) for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE name LIKE 'checkout_attempt_%' ORDER BY name")])
    assert evidence(fresh) == evidence(old) == evidence(migrated)
    assert fresh.execute("SELECT count(*) FROM checkout_creation_attempts").fetchone()[0] == 0


def test_checkpoint_crash_mirror_and_pi_duplicate_proof(backend, fixture_catalogue, monkeypatch):
    order, _ = seed(backend, fixture_catalogue)
    ledger = AttemptLedger(backend[0])
    run = asyncio.run
    row = run(ledger.claim(run(ledger.load(order.order_id)), now=100))
    unknown = run(ledger.transition(row, "submission_unknown", now=101))
    mirror = ledger.mirror

    async def crash(*args, **kwargs):
        raise OSError("synthetic crash after checkpoint commit")

    monkeypatch.setattr(ledger, "mirror", crash)
    with pytest.raises(OSError):
        run(ledger.checkpoint(unknown, session_id="cs_test_crash", payment_intent_id="pi_original",
                             response_pi_state="present", now=102))
    assert backend[1].execute("SELECT external_session_id FROM checkout_sessions").fetchone()[0] is None
    monkeypatch.setattr(ledger, "mirror", mirror)
    current = run(ledger.checkpoint(unknown, session_id="cs_test_crash", payment_intent_id="pi_original",
                                  response_pi_state="present", now=103))
    with pytest.raises(SettlementInconsistency):
        run(ledger.checkpoint(unknown, session_id="cs_test_crash", payment_intent_id="pi_other",
                             response_pi_state="present", now=104))
    assert run(ledger.load(order.order_id))["payment_intent_id"] == "pi_original"
    assert current["owner_token"] is None


def test_checkpoint_ack_loss_and_cross_order_session_collision(backend, fixture_catalogue, monkeypatch):
    from uuid import uuid4

    from cartray.attempts import PreparedAttempt

    ledger, order, prepared, first = known(backend, fixture_catalogue)
    second_order = replace(order, order_id="cr_" + uuid4().hex, checkout_request_id="second-order")
    spec = json.loads(prepared.spec_json)
    spec["spec"]["order_id"] = second_order.order_id
    spec["spec"]["metadata"]["cr_order_id"] = second_order.order_id
    other = PreparedAttempt.prepare(spec)
    run = asyncio.run
    run(backend[0].start_or_load(second_order, nonce="projection", now=100, prepared_attempt=other))
    row = run(ledger.claim(run(ledger.load(second_order.order_id)), now=100))
    unknown = run(ledger.transition(row, "submission_unknown", now=101))
    with pytest.raises(SettlementInconsistency, match="another order"):
        run(ledger.checkpoint(unknown, session_id=first["session_id"], now=102))
    write = ledger._write

    async def lose_ack(sql, *args):
        changed = await write(sql, *args)
        if "SET phase='session_known'" in sql:
            raise TimeoutError("synthetic checkpoint acknowledgement loss")
        return changed

    monkeypatch.setattr(ledger, "_write", lose_ack)
    committed = run(ledger.checkpoint(unknown, session_id="cs_test_other", now=103))
    assert committed["session_id"] == "cs_test_other"
    assert run(ledger.load(order.order_id))["session_id"] == first["session_id"]


def test_sealed_mirror_zero_changes_is_not_success(backend, fixture_catalogue, monkeypatch):
    ledger, order, _, row = known(backend, fixture_catalogue)
    run = asyncio.run
    row = run(ledger.claim(row, now=103))
    sealed = run(ledger.transition(row, "sealed", now=104))
    write = ledger._write

    async def skip_sealed(sql, *args):
        if "SET state='sealed'" in sql:
            return 0
        return await write(sql, *args)

    monkeypatch.setattr(ledger, "_write", skip_sealed)
    with pytest.raises(SettlementInconsistency, match="compatible forward state"):
        run(ledger.mirror(sealed, now=105))
    assert backend[1].execute("SELECT state FROM checkout_sessions").fetchone()[0] == "session_created"


def test_terminal_settlement_cannot_be_overwritten_by_attachment(backend, fixture_catalogue):
    ledger, order, _, row = known(backend, fixture_catalogue)
    run = asyncio.run
    row = run(ledger.claim(row, now=103))
    row = run(ledger.transition(row, "sealed", now=104))
    run(ledger.mirror(row, now=104))
    backend[1].execute("UPDATE checkout_sessions SET settlement_state='expired',state='expired'")
    backend[1].commit()
    with pytest.raises(CheckoutInProgress):
        run(backend[0].attach_redirect(order.order_id,
            CheckoutRedirect(row["session_id"], "https://checkout.stripe.com/c/pay/expired"), attempt=row, now=105))
    run(ledger.mirror(row, now=105))
    session = backend[1].execute("SELECT state,settlement_state,redirect_url FROM checkout_sessions").fetchone()
    assert tuple(session) == ("expired", "expired", None)


def test_new_order_rejects_mismatching_preparation_before_any_write(backend, fixture_catalogue):
    from cartray.canonical import CanonicalItem
    from cartray.checkout import CheckoutService
    from cartray.gateway import FakePaymentGateway
    from cartray.models import CheckoutRequest

    class CorruptPreparation(FakePaymentGateway):
        def prepare_create(self, spec):
            result = super().prepare_create(spec)
            result["form"]["mode"] = "subscription"
            return result

    service = CheckoutService(fixture_catalogue, backend[0], CorruptPreparation())
    request = CheckoutRequest("bad-form", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    with pytest.raises(ValueError, match="immutable order"):
        asyncio.run(service.checkout(request))
    assert backend[1].execute("SELECT count(*) FROM orders").fetchone()[0] == 0


def test_d1_committed_new_order_ack_loss_never_returns_owner(fixture_catalogue, monkeypatch):
    from kinglet import MockD1Database

    from cartray.store import D1OrderStore
    database = MockD1Database()
    for path in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
        database.conn.executescript(path.read_text())
    store = D1OrderStore(database)
    batch = database.batch

    async def lose_ack(statements):
        await batch(statements)
        raise TimeoutError("synthetic committed batch acknowledgement loss")

    monkeypatch.setattr(database, "batch", lose_ack)
    start_or_load = store.start_or_load
    results = []

    async def capture_start(*args, **kwargs):
        result = await start_or_load(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(store, "start_or_load", capture_start)
    # seed exercises the same real atomic insertion; its ambiguous return is a
    # non-authorizing winner load, never a legacy creation-lease reacquisition.
    order, _ = seed((store, database.conn), fixture_catalogue)
    assert len(results) == 1 and results[0].owner is False
    attempt = asyncio.run(AttemptLedger(store).load(order.order_id))
    assert attempt["phase"] == "prepared"
    loaded = asyncio.run(store.start_or_load(order, nonce="loser", now=1000))
    assert loaded.owner is False
