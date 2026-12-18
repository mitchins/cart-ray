import asyncio
import base64
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from kinglet import MockD1Database, TestClient

from cartray.canonical import CanonicalItem, request_fingerprint
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutValidationError, IdempotencyConflict
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRequest
from cartray.order_access import (
    browser_fingerprint,
    browser_proof,
    exchange_browser_proof,
    issue_order_access,
    purchased_resources,
)
from cartray.store import D1OrderStore, SqliteOrderStore
from cartray.worker import create_app

KEY = "local-test-key-" * 3
VERIFIER = base64.urlsafe_b64encode(bytes(range(32))).rstrip(b"=").decode()
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(bytes(range(32))).digest()).rstrip(b"=").decode()


def run(value):
    return asyncio.run(value)


@pytest.fixture
def purchase(fixture_catalogue, monkeypatch):
    monkeypatch.setattr("cartray.store.time.time", lambda: 100)
    db = MockD1Database()
    for migration in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
        db.conn.executescript(migration.read_text())
    db.conn.execute("INSERT INTO post_purchase_installation VALUES (1,'merchant','test')")
    db.conn.commit()
    class StripeShapedGateway(FakePaymentGateway):
        async def create_checkout(self, spec):
            result = await super().create_checkout(spec)
            return replace(result, session_id="cs_test_browser")

    store, gateway = D1OrderStore(db), StripeShapedGateway()
    service = CheckoutService(fixture_catalogue, store, gateway, browser_access_key=KEY, merchant_id="merchant")
    request = CheckoutRequest("browser-test", fixture_catalogue.version,
                              (CanonicalItem("TEST-TEMPLATE", 1),), browser_challenge=CHALLENGE)
    redirect = run(service.checkout(request))
    order = gateway.requests[0].order_id
    payload = {"proof": redirect.browser_proof, "verifier": VERIFIER, "session_id": redirect.session_id}
    yield SimpleNamespace(db=db, store=store, service=service, gateway=gateway, request=request,
                          redirect=redirect, order=order, payload=payload)
    db.conn.close()


def confirm(p):
    run(p.store.confirm_settlement(order_id=p.order, session_id=p.redirect.session_id, event_id="evt_browser",
                                  payload={"id": "evt_browser"}, payload_sha256="sha256:local",
                                  payment_status="paid", amount_total_minor=2500, now=101))


def exchange(p, payload=None, **kwargs):
    return run(exchange_browser_proof(p.db, KEY, "merchant", "test", payload or p.payload, now=kwargs.get("now", 102)))


def test_persisted_replay_and_original_deadline_are_stable(purchase, monkeypatch):
    p = purchase
    assert run(p.service.checkout(p.request)) == p.redirect
    assert len(p.gateway.requests) == 1
    assert CHALLENGE not in json.dumps(p.gateway.requests[0].metadata)
    assert p.redirect.browser_proof not in json.dumps(p.gateway.requests[0].metadata)
    assert p.redirect.browser_proof not in p.gateway.requests[0].success_url
    with pytest.raises(ValueError):
        exchange(p)
    confirm(p)
    token = exchange(p)
    assert exchange(p, now=86499.999) == token
    for now in (86500, 86501, 99):
        with pytest.raises(ValueError):
            exchange(p, now=now)
    # The exchange deadline is not the lifetime of the existing capability.
    monkeypatch.setattr("cartray.store.time.time", lambda: 90000)
    assert run(purchased_resources(p.db, token, "merchant", "test"))[0]["resources"]
    assert run(p.service.checkout(p.request)) == p.redirect
    assert p.db.conn.execute("SELECT count(*) FROM order_access").fetchone()[0] == 1


def test_pending_exchange_cannot_become_eligible_after_its_deadline(purchase, monkeypatch):
    p = purchase
    clock = [86499]
    issuer_calls = []
    monkeypatch.setattr("cartray.order_access.time.time", lambda: clock[0])

    async def settle_then_issue(*args, **kwargs):
        # Reproduce settlement racing between the context/deadline check and
        # issuance. Pending context must be rejected before reaching this point.
        issuer_calls.append(True)
        clock[0] = 86501
        await p.store.confirm_settlement(
            order_id=p.order, session_id=p.redirect.session_id, event_id="evt_late_browser",
            payload={"id": "evt_late_browser"}, payload_sha256="sha256:local",
            payment_status="paid", amount_total_minor=2500, now=clock[0],
        )
        return await issue_order_access(*args, **kwargs)

    monkeypatch.setattr("cartray.order_access.issue_order_access", settle_then_issue)
    with pytest.raises(ValueError, match="order unavailable"):
        run(exchange_browser_proof(p.db, KEY, "merchant", "test", p.payload))
    assert issuer_calls == []
    assert p.db.conn.execute("SELECT count(*) FROM order_access").fetchone()[0] == 0


@pytest.mark.parametrize("field,value", [
    ("proof", "invalid"), ("proof", "x" * 2049), ("verifier", "A" * 43),
    ("verifier", VERIFIER + "="), ("verifier", VERIFIER[:-1] + "_"),
    ("session_id", "cs_wrong"), ("session_id", "order-1"),
])
def test_wrong_proof_verifier_or_session_denied(purchase, field, value):
    confirm(purchase)
    with pytest.raises(ValueError):
        exchange(purchase, {**purchase.payload, field: value})
    assert purchase.db.conn.execute("SELECT count(*) FROM order_access").fetchone()[0] == 0


@pytest.mark.parametrize("scope", [
    "merchant", "environment", "order", "session", "fingerprint", "deadline", "challenge",
])
def test_even_a_signed_wrong_scope_is_denied(purchase, scope):
    p = purchase
    confirm(p)
    row = dict(run(p.store.browser_handover_context(p.order)))
    merchant, environment, challenge = "merchant", "test", CHALLENGE
    if scope == "merchant":
        merchant = "other"
    elif scope == "environment":
        environment = "other"
    elif scope == "challenge":
        challenge = "A" * 43
    else:
        field = {"order": "order_id", "session": "external_session_id", "fingerprint": "request_fingerprint",
                 "deadline": "created_at"}[scope]
        row[field] = 101 if field == "created_at" else "other"
    proof = browser_proof(KEY, merchant, environment, row, challenge)
    with pytest.raises(ValueError):
        exchange(p, {**p.payload, "proof": proof})


@pytest.mark.parametrize("preexisting", [False, True])
@pytest.mark.parametrize("missing", ["event", "installation", "invalid", "revoked", "settlement", "expired"])
def test_authorization_is_mandatory_even_for_existing_access(purchase, preexisting, missing):
    p = purchase
    confirm(p)
    if preexisting or missing == "revoked":
        exchange(p)
    conn = p.db.conn
    if missing == "event":
        conn.execute("DELETE FROM outbox WHERE event_type='OrderConfirmed'")
    elif missing == "installation":
        for name, in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='post_purchase_installation'"
        ).fetchall():
            conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute("DELETE FROM post_purchase_installation")
    elif missing == "invalid":
        # Simulate a legacy malformed snapshot; normal store writes cannot mutate entitlements.
        for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='order_items'"):
            conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute("UPDATE order_items SET fulfilment_resources_json=?", ('[""]',))
    elif missing == "revoked":
        conn.execute("UPDATE order_access SET revoked_at=102")
    else:
        conn.execute("DROP TRIGGER checkout_session_settlement_is_monotonic")
        conn.execute("UPDATE checkout_sessions SET settlement_state=?",
                     ("expired" if missing == "expired" else "pending",))
    with pytest.raises(ValueError):
        exchange(p)
    with pytest.raises(ValueError):
        run(issue_order_access(p.db, KEY, "merchant", "test", p.order))
    if missing == "revoked":
        assert conn.execute("SELECT revoked_at FROM order_access").fetchone()[0] == 102
    elif not preexisting:
        assert conn.execute("SELECT count(*) FROM order_access").fetchone()[0] == 0


@pytest.mark.parametrize("preexisting", [False, True])
def test_empty_resource_orders_keep_legacy_access_but_cannot_exchange_browser_proof(purchase, preexisting):
    p = purchase
    confirm(p)
    token = run(issue_order_access(p.db, KEY, "merchant", "test", p.order)) if preexisting else None
    # Model a valid legacy snapshot with no downloadable resources. Empty lists
    # were accepted before browser handover; normal snapshots remain immutable.
    for name, in p.db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='order_items'"
    ).fetchall():
        p.db.conn.execute(f'DROP TRIGGER "{name}"')
    p.db.conn.execute("UPDATE order_items SET fulfilment_resources_json='[]'")

    with pytest.raises(ValueError, match="order access unavailable"):
        exchange(p)
    assert p.db.conn.execute("SELECT count(*) FROM order_access").fetchone()[0] == int(preexisting)
    legacy_token = run(issue_order_access(p.db, KEY, "merchant", "test", p.order))
    assert token is None or token == legacy_token
    assert run(purchased_resources(p.db, legacy_token, "merchant", "test")) == [
        {"product_key": "TEST-TEMPLATE", "quantity": 1, "resources": []}
    ]
    assert p.db.conn.execute("SELECT count(*) FROM order_access").fetchone()[0] == 1


@pytest.mark.parametrize("value", ["", "x", "A" * 44, "A" * 42 + "B", 42, [], {}])
def test_model_rejects_noncanonical_challenge(value):
    with pytest.raises(CheckoutValidationError, match="invalid browser challenge"):
        CheckoutRequest.from_payload({"checkout_request_id": "test", "manifest_version": "sha256:" + "a" * 64,
                                      "items": [{"product_key": "TEST-TEMPLATE", "quantity": 1}],
                                      "browser_challenge": value})


def test_model_accepts_canonical_challenge():
    request = CheckoutRequest.from_payload({
        "checkout_request_id": "test", "manifest_version": "sha256:" + "a" * 64,
        "items": [{"product_key": "TEST-TEMPLATE", "quantity": 1}], "browser_challenge": CHALLENGE,
    })
    assert request.browser_challenge == CHALLENGE


@pytest.mark.parametrize("store_type", ["sqlite", "d1"])
def test_legacy_creation_and_retry_do_not_read_browser_handover_context(fixture_catalogue, store_type):
    db = MockD1Database()
    for migration in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
        db.conn.executescript(migration.read_text())
    store = SqliteOrderStore(db.conn) if store_type == "sqlite" else D1OrderStore(db)
    gateway = FakePaymentGateway()
    service = CheckoutService(fixture_catalogue, store, gateway)

    async def unavailable(_):
        raise OSError("optional handover context read unavailable")

    store.browser_handover_context = unavailable
    request = CheckoutRequest("legacy-without-proof", fixture_catalogue.version,
                              (CanonicalItem("TEST-TEMPLATE", 1),))
    redirect = run(service.checkout(request))
    assert run(service.checkout(request)) == redirect
    assert redirect.browser_proof is None
    assert len(gateway.requests) == 1
    assert db.conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 1
    db.conn.close()


@pytest.mark.parametrize("configuration", [
    {"browser_access_key": "too-short"}, {"browser_access_key": 42},
    {"merchant_id": None}, {"merchant_id": "merchant with spaces"}, {"environment": None},
])
def test_invalid_optional_proof_configuration_preserves_redirect_and_retry(
    fixture_catalogue, configuration, capsys
):
    store = SqliteOrderStore.in_memory()
    gateway = FakePaymentGateway()
    service = replace(CheckoutService(fixture_catalogue, store, gateway,
                                     browser_access_key=KEY, merchant_id="merchant"), **configuration)
    request = CheckoutRequest("optional-proof", fixture_catalogue.version,
                              (CanonicalItem("TEST-TEMPLATE", 1),), browser_challenge=CHALLENGE)
    if configuration.get("environment", "test") is None:
        from cartray.errors import CheckoutValidationError
        with pytest.raises(CheckoutValidationError, match="TEST only"):
            run(service.checkout(request))
        assert gateway.requests == []
        return
    redirect = run(service.checkout(request))
    assert redirect.browser_proof is None
    assert run(service.checkout(request)) == redirect
    assert capsys.readouterr().out.splitlines() == [
        "Browser handover unavailable: invalid order-access configuration",
        "Browser handover unavailable: invalid order-access configuration",
    ]
    # Repairing configuration recovers a proof for the persisted attempt rather
    # than creating another session or changing its original fingerprint.
    repaired = replace(service, browser_access_key=KEY, merchant_id="merchant", environment="test")
    recovered = run(repaired.checkout(request))
    assert recovered.session_id == redirect.session_id and recovered.url == redirect.url
    assert recovered.browser_proof
    assert len(gateway.requests) == 1
    assert store.connection.execute("SELECT count(*) FROM orders").fetchone()[0] == 1
    store.connection.close()


@pytest.mark.parametrize("key,merchant,environment", [
    ("too-short", "merchant", "test"), (42, "merchant", "test"),
    (KEY, None, "test"), (KEY, "merchant with spaces", "test"), (KEY, "merchant", None),
])
def test_invalid_optional_configuration_does_not_open_the_exchange(purchase, key, merchant, environment):
    confirm(purchase)
    with pytest.raises(ValueError):
        run(exchange_browser_proof(purchase.db, key, merchant, environment, purchase.payload, now=102))
    assert purchase.db.conn.execute("SELECT count(*) FROM order_access").fetchone()[0] == 0


def test_challenged_retry_keeps_persisted_context_failures_visible(purchase):
    async def unavailable(_):
        raise OSError("handover context read unavailable")

    purchase.store.browser_handover_context = unavailable
    with pytest.raises(OSError, match="handover context read unavailable"):
        run(purchase.service.checkout(purchase.request))
    assert len(purchase.gateway.requests) == 1


@pytest.mark.parametrize("store_type", ["sqlite", "d1"])
def test_challenge_add_remove_change_conflict_and_legacy_unchanged(fixture_catalogue, store_type):
    db = MockD1Database()
    for migration in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
        db.conn.executescript(migration.read_text())
    store = SqliteOrderStore(db.conn) if store_type == "sqlite" else D1OrderStore(db)
    service = CheckoutService(fixture_catalogue, store, FakePaymentGateway(), review_invitations_enabled=True)
    request = CheckoutRequest("legacy", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),), True)
    legacy = run(service.checkout(request))
    row = db.conn.execute("SELECT request_fingerprint FROM orders WHERE checkout_request_id='legacy'").fetchone()
    expected = request_fingerprint(request.manifest_version, request.items)
    expected = "sha256:" + hashlib.sha256((expected + "\nreview-invitation-v3:1:0").encode()).hexdigest()
    assert row[0] == expected
    assert legacy.browser_proof is None
    with pytest.raises(IdempotencyConflict):
        run(service.checkout(replace(request, browser_challenge=CHALLENGE)))
    browser = replace(request, checkout_request_id="browser", browser_challenge=CHALLENGE)
    run(service.checkout(browser))
    actual = db.conn.execute(
        "SELECT request_fingerprint FROM orders WHERE checkout_request_id='browser'"
    ).fetchone()[0]
    assert actual == browser_fingerprint(expected, CHALLENGE)
    for changed in (replace(browser, browser_challenge=None), replace(browser, browser_challenge="A" * 43),
                    replace(browser, review_invitation_opt_in=False),
                    replace(browser, review_invitation_wording_version="review-invitation-v2")):
        with pytest.raises(IdempotencyConflict):
            run(service.checkout(changed))
    db.conn.close()


def test_exchange_route_is_bounded_gated_rate_limited_and_status_is_receipt_only(purchase):
    p = purchase
    confirm(p)

    async def allow(_):
        return {"success": True}

    env = {"DB": p.db, "CARTRAY_ORDER_ACCESS_MODE": "test", "CARTRAY_ENVIRONMENT": "test",
           "CARTRAY_ORDER_ACCESS_KEY": KEY, "CARTRAY_MERCHANT_ID": "merchant",
           "CARTRAY_STOREFRONT_ORIGIN": "https://store.test", "CARTRAY_SIGNING_KEY_ID": "local-test",
           "CHECKOUT_STATUS_RATE_LIMITER": SimpleNamespace(limit=allow)}
    client = TestClient(create_app(), env=env)
    headers = {"content-type": "application/json", "content-length": str(len(json.dumps(p.payload).encode())),
               "cf-connecting-ip": "192.0.2.1", "origin": "https://store.test"}
    status, response_headers, body = client.request("POST", "/checkout-access", json_data=p.payload, headers=headers)
    assert status == 200 and json.loads(body)["path"].startswith("/order-access#token=")
    assert response_headers["Cache-Control"] == "no-store"
    assert response_headers["Access-Control-Allow-Origin"] == "https://store.test"
    for changes, expected in (({"content-length": "3073"}, 404), ({"content-length": "1"}, 404),
                              ({"origin": "https://wrong.test"}, 403), ({"cf-connecting-ip": "bad"}, 404)):
        result = client.request("POST", "/checkout-access", json_data=p.payload, headers={**headers, **changes})
        assert result[0] == expected and result[1]["Cache-Control"] == "no-store"
    status, _, body = client.request("GET", f"/checkout-status?session_id={p.redirect.session_id}", headers=headers)
    assert status == 200
    assert set(json.loads(body)) == {"state", "receipt"}
    assert all(value not in body for value in (p.redirect.browser_proof, VERIFIER, CHALLENGE, "#token="))
    env["CARTRAY_ORDER_ACCESS_MODE"] = "disabled"
    assert TestClient(create_app(), env=env).request(
        "POST", "/checkout-access", json_data=p.payload, headers=headers
    )[0] == 404

    async def deny(_):
        return {"success": False}

    env.update(CARTRAY_ORDER_ACCESS_MODE="test", CHECKOUT_STATUS_RATE_LIMITER=SimpleNamespace(limit=deny))
    assert TestClient(create_app(), env=env).request(
        "POST", "/checkout-access", json_data=p.payload, headers=headers
    )[0] == 429


@pytest.mark.parametrize("backend", ["sqlite", "d1"])
@pytest.mark.parametrize("changed", [False, True])
def test_racing_insert_checks_persisted_winner_before_replay(purchase, backend, changed):
    p = purchase
    winner = run(p.store.load_order(p.order))
    loser = replace(winner, order_id="cr_loser",
                    request_fingerprint="sha256:different" if changed else winner.request_fingerprint)
    if backend == "d1":
        store = D1OrderStore(p.db)
        lookup = store._checkout_start
        first = True

        async def missed_lookup(*args):
            nonlocal first
            if first:
                first = False
                return None
            return await lookup(*args)

        store._checkout_start = missed_lookup
    else:
        store = SqliteOrderStore(p.db.conn)

        class MissedRead:
            first = True

            def __enter__(self):
                return p.db.conn.__enter__()

            def __exit__(self, *args):
                return p.db.conn.__exit__(*args)

            def execute(self, sql, *args):
                if self.first and "WHERE o.checkout_request_id = ?" in sql:
                    self.first = False
                    return SimpleNamespace(fetchone=lambda: None)
                return p.db.conn.execute(sql, *args)

        store.connection = MissedRead()
    if changed:
        with pytest.raises(IdempotencyConflict):
            run(store.start_or_load(loser, nonce="loser-nonce", now=200))
    else:
        started = run(store.start_or_load(loser, nonce="loser-nonce", now=200))
        assert started.order_id == p.order
        assert started.redirect.session_id == p.redirect.session_id
    assert run(p.service.checkout(p.request)) == p.redirect
    assert p.db.conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 1
    assert run(p.store.browser_handover_context(p.order))["created_at"] == 100


def test_checkout_response_adds_only_optional_proof_and_is_not_cacheable(purchase):
    p = purchase

    async def service(_):
        return p.service

    async def allow(_):
        return {"success": True}

    env = {"CARTRAY_STOREFRONT_ORIGIN": "https://store.test", "CARTRAY_SIGNING_KEY_ID": "local-test",
           "CHECKOUT_RATE_LIMITER": SimpleNamespace(limit=allow),
           "CHECKOUT_STORE_RATE_LIMITER": SimpleNamespace(limit=allow)}
    payload = {"checkout_request_id": p.request.checkout_request_id, "manifest_version": p.request.manifest_version,
               "items": [{"product_key": "TEST-TEMPLATE", "quantity": 1}], "browser_challenge": CHALLENGE}
    headers = {"content-type": "application/json", "content-length": str(len(json.dumps(payload).encode())),
               "cf-connecting-ip": "192.0.2.1"}
    status, response_headers, raw = TestClient(create_app(service_factory=service), env=env).request(
        "POST", "/checkout", json_data=payload, headers=headers
    )
    assert status == 201
    assert json.loads(raw) == {"session_id": p.redirect.session_id, "checkout_url": p.redirect.url,
                               "browser_proof": p.redirect.browser_proof}
    assert response_headers["Cache-Control"] == "no-store"
    assert VERIFIER not in raw

