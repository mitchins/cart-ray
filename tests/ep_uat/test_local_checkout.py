from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "examples/ep-uat"
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("ep_uat_local_server", ROOT / "test_server.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
sys.path.pop(0)


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("state", [None, "pending", "confirmed", "expired"])
def test_checkout_http_entrypoints_preserve_typed_outcomes(native, state):
    import io
    import json
    import threading
    from types import SimpleNamespace

    from cartray.models import CheckoutRecoveryStatus, CheckoutRedirect

    receipt = {"currency": "aud", "items": [{"product_key": "EP-UAT-171", "quantity": 1, "unit_amount_minor": 100}]}
    result = (CheckoutRecoveryStatus(state, "cs_test_1", receipt=receipt if state == "confirmed" else None)
              if state else CheckoutRedirect("cs_test_1", "https://checkout.stripe.com/test"))

    class Checkout:
        async def checkout(self, request):
            return result

    lane = object.__new__(module.TestLane)
    lane.connection = sqlite3.connect(":memory:")
    lane.connection.row_factory = sqlite3.Row
    lane.connection.executescript("""
        CREATE TABLE uat_checkout_owner(request_id TEXT PRIMARY KEY, token_hash TEXT);
        CREATE TABLE uat_order_owner(order_id TEXT PRIMARY KEY, token_hash TEXT);
        CREATE TABLE checkout_sessions(order_id TEXT, external_session_id TEXT);
        INSERT INTO checkout_sessions VALUES ('order', 'cs_test_1');
    """)
    lane.mapping = {"171": {"cartray_product_key": "EP-UAT-171"}}
    lane.reverse = {"EP-UAT-171": {"source_id": 171}}
    lane.catalogue = SimpleNamespace(version="verified-v1")
    lane.checkout = lane.native_checkout = Checkout()
    lane.port = 8000
    lane.lock = threading.Lock()
    lane.browser = lambda token: "owner"
    payload = ({"checkout_request_id": "request-1234567890", "manifest_version": "verified-v1",
                "items": [{"product_key": "EP-UAT-171", "quantity": 1}]} if native else
               {"request_id": "request-1234567890", "items": [{"source_id": 171, "quantity": 1}]})
    handler = object.__new__(module.Handler)
    handler.lane = lane
    handler.path = "/checkout" if native else "/__uat/checkout"
    raw = json.dumps(payload).encode()
    handler.headers = {"Origin": "http://localhost:8000", "Content-Length": str(len(raw))}
    handler.rfile = io.BytesIO(raw)
    replies = []
    handler.json_response = lambda status, body: replies.append((status, body))
    handler.do_POST()
    expected = {"session_id": "cs_test_1"}
    if state:
        expected["state"] = state
        if state == "confirmed":
            expected["receipt"] = receipt
    else:
        expected["checkout_url" if native else "url"] = "https://checkout.stripe.com/test"
    assert replies == [(201 if native and state is None else 200, expected)]
    owner = lane.connection.execute("SELECT token_hash FROM uat_order_owner WHERE order_id='order'").fetchone()
    assert owner[0] == "owner"


def test_local_gateway_has_recovery_verifier_and_rejects_missing_configuration_before_writes(fixture_catalogue):
    import asyncio
    from types import SimpleNamespace

    from cartray.canonical import CanonicalItem
    from cartray.checkout import CheckoutService
    from cartray.models import CheckoutRequest
    from cartray.store import SqliteOrderStore
    from cartray.stripe import StripeCheckoutGateway

    lane = object.__new__(module.TestLane)
    lane.crypto = object()
    lane.client = SimpleNamespace(secret_key="rk_test_synthetic")
    gateway = lane._checkout_gateway()
    assert gateway.projection_verifier is not None
    assert gateway.projection_verifier.verifiers["ep-uat-local"] is lane.crypto
    store = SqliteOrderStore.in_memory()
    unconfigured = StripeCheckoutGateway(lane.client, gateway.sealer)
    request = CheckoutRequest("missing-verifier", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    with pytest.raises(RuntimeError, match="verification is not configured"):
        asyncio.run(CheckoutService(fixture_catalogue, store, unconfigured).checkout(request))
    assert store.connection.execute("SELECT count(*) FROM orders").fetchone()[0] == 0
    assert store.connection.execute("SELECT count(*) FROM checkout_creation_attempts").fetchone()[0] == 0


def test_confirmation_scoped_to_current_owned_request():
    lane = object.__new__(module.TestLane)
    lane.connection = sqlite3.connect(":memory:")
    lane.connection.row_factory = sqlite3.Row
    lane.connection.executescript("""
        CREATE TABLE orders(order_id TEXT, checkout_request_id TEXT);
        CREATE TABLE checkout_sessions(order_id TEXT, external_session_id TEXT, settlement_state TEXT);
        CREATE TABLE uat_order_owner(order_id TEXT, token_hash TEXT);
        CREATE TABLE uat_checkout_owner(request_id TEXT, token_hash TEXT);
        CREATE TABLE uat_grants(order_id TEXT, product_key TEXT, quantity INTEGER);
        CREATE TABLE checkout_reconciliations(order_id TEXT, next_attempt_at INTEGER, lease_expires_at INTEGER);
        CREATE TABLE order_items(order_id TEXT, product_key TEXT, quantity INTEGER, fulfilment_resources_json TEXT);
        CREATE TABLE outbox(order_id TEXT, event_type TEXT);
        INSERT INTO orders VALUES ('old', 'old-request-12345678'), ('new', 'new-request-12345678');
        INSERT INTO checkout_sessions VALUES ('old', 'sess-old', 'confirmed'), ('new', NULL, 'pending');
        INSERT INTO uat_order_owner VALUES ('old', 'owner'), ('new', 'owner');
        INSERT INTO uat_checkout_owner VALUES ('old-request-12345678', 'owner'), ('new-request-12345678', 'owner');
        INSERT INTO uat_grants VALUES ('old', 'product', 1);
    """)
    lane.reverse = {"product": {"source_id": 171, "source_key": "ep:171"}}
    lane.followups = {"items": []}
    assert lane.grants("owner", "old-request-12345678")[0]["source_id"] == 171
    result = lane.reconcile("owner", "new-request-12345678")
    assert result == {"state": "pending", "grants": []}
    with pytest.raises(ValueError, match="not bound"):
        lane.reconcile("different-owner", "new-request-12345678")


def test_lost_checkout_response_cannot_be_claimed_by_another_browser():
    from types import SimpleNamespace

    class UncertainCheckout:
        async def checkout(self, request):
            raise TimeoutError("provider outcome unknown")

    lane = object.__new__(module.TestLane)
    lane.connection = sqlite3.connect(":memory:")
    lane.connection.row_factory = sqlite3.Row
    lane.connection.execute("CREATE TABLE uat_checkout_owner(request_id TEXT PRIMARY KEY, token_hash TEXT NOT NULL)")
    lane.mapping = {"171": {"cartray_product_key": "EP-UAT-171"}}
    lane.catalogue = SimpleNamespace(version="fixture-v1")
    lane.checkout = UncertainCheckout()
    payload = {"request_id": "request-1234567890-abcd", "items": [{"source_id": 171, "quantity": 1}]}
    with pytest.raises(TimeoutError):
        lane.start("owner-one", payload)
    with pytest.raises(ValueError, match="already bound"):
        lane.start("owner-two", payload)
    with pytest.raises(TimeoutError):
        lane.start("owner-one", payload)


def test_keychain_secret_is_loaded_without_exposing_subprocess_output(monkeypatch, tmp_path):
    from types import SimpleNamespace

    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(stdout="secret-value\n")

    monkeypatch.setattr(module.subprocess, "run", run)
    assert module.read_secret(None, "cartray-test", tmp_path) == "secret-value"
    assert calls[0][0] == ["security", "find-generic-password", "-s", "cartray-test", "-w"]
    assert calls[0][1]["capture_output"] is True


def test_file_secret_requires_private_mode_and_outside_site(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    key = tmp_path / "key"
    key.write_text("not-a-real-key")
    key.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        module.read_secret(key, None, site)
    key.chmod(0o600)
    assert module.read_secret(key, None, site) == "not-a-real-key"
    inside = site / "key"
    inside.write_text("not-a-real-key")
    inside.chmod(0o600)
    with pytest.raises(ValueError, match="private"):
        module.read_secret(inside, None, site)






def test_native_checkout_adapter_accepts_only_authorised_offer_and_version():
    from types import SimpleNamespace

    lane = object.__new__(module.TestLane)
    lane.catalogue = SimpleNamespace(version="verified-v1")
    lane.reverse = {"EP-UAT-171": {"source_id": 171}}
    calls = []

    def start(owner, payload, *, native=False):
        assert native is True
        calls.append((owner, payload))
        return {"url": "https://checkout.stripe.com/test", "session_id": "cs_test_1"}

    lane.start = start
    payload = {
        "checkout_request_id": "request-1234567890",
        "manifest_version": "verified-v1",
        "items": [{"product_key": "EP-UAT-171", "quantity": 1}],
    }
    assert lane.start_native("owner", payload) == {
        "checkout_url": "https://checkout.stripe.com/test",
        "session_id": "cs_test_1",
    }
    assert calls[0][1]["items"] == [{"source_id": 171, "quantity": 1}]
    with pytest.raises(ValueError, match="version mismatch"):
        lane.start_native("owner", {**payload, "manifest_version": "unverified"})
    with pytest.raises(ValueError, match="not enabled"):
        lane.start_native("owner", {**payload, "items": [{"product_key": "unmapped", "quantity": 1}]})
    with pytest.raises(ValueError, match="invalid checkout request"):
        lane.start_native("owner", {**payload, "amount_minor": 1})
    assert len(calls) == 1


def test_current_grants_are_bound_to_the_confirmed_order_and_owner():
    lane = object.__new__(module.TestLane)
    lane.connection = sqlite3.connect(":memory:")
    lane.connection.row_factory = sqlite3.Row
    lane.connection.executescript("""
      CREATE TABLE orders(order_id TEXT,checkout_request_id TEXT);
      CREATE TABLE checkout_sessions(order_id TEXT,external_session_id TEXT,settlement_state TEXT);
      CREATE TABLE uat_order_owner(order_id TEXT,token_hash TEXT);
      CREATE TABLE uat_grants(order_id TEXT,product_key TEXT,quantity INTEGER);
      INSERT INTO orders VALUES ('one','request-one'),('two','request-two');
      INSERT INTO checkout_sessions VALUES ('one','cs_test_one','confirmed'),('two','cs_test_two','confirmed');
      INSERT INTO uat_order_owner VALUES ('one','owner'),('two','owner');
      INSERT INTO uat_grants VALUES ('one','p1',1),('two','p2',1);
    """)
    lane.reverse = {"p1": {"source_id": 1, "source_key": "one"}, "p2": {"source_id": 2, "source_key": "two"}}
    lane.followups = {"items": []}
    assert [grant["source_id"] for grant in lane.current_grants("owner", "cs_test_one")] == [1]
    with pytest.raises(ValueError, match="not bound"):
        lane.current_grants("other-owner", "cs_test_one")
    with pytest.raises(ValueError, match="not bound"):
        lane.current_grants("owner", "cs_test_unknown")
