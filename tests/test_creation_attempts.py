import asyncio
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from kinglet import MockD1Database

from cartray.attempts import AttemptLedger, PreparedAttempt
from cartray.canonical import CanonicalItem, projection_metadata
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutInProgress, CheckoutRecoveryRequired, SettlementInconsistency
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRequest, CheckoutSpec
from cartray.store import D1OrderStore, SqliteOrderStore


@pytest.fixture(params=["sqlite", "d1"])
def backend(request):
    if request.param == "sqlite":
        store = SqliteOrderStore.in_memory()
        return store, store.connection
    db = MockD1Database()
    for path in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
        db.conn.executescript(path.read_text())
    return D1OrderStore(db), db.conn


def seed(backend, catalogue, prepared=True):
    store, _ = backend
    service = CheckoutService(catalogue, store, FakePaymentGateway())
    request = CheckoutRequest("attempt-test", catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    order = service._reconstruct_order(request)
    spec = CheckoutSpec(order.order_id, "unallocated",
        tuple((item.stripe_price_id, item.quantity) for item in order.items),
        "https://store.invalid/success", "https://store.invalid/cancel", projection_metadata(
            order_id=order.order_id, catalogue_version=order.manifest_version, items=request.items, nonce="projection"))
    preparation = service.gateway.prepare_create(spec)
    preparation["environment"] = "test"
    preparation["order_facts"] = {"currency": order.currency, "lines": [
        (item.stripe_price_id, item.quantity, item.unit_amount_minor, order.currency) for item in order.items]}
    attempt = PreparedAttempt.prepare(preparation) if prepared else None
    asyncio.run(store.start_or_load(order, nonce="projection", now=100, prepared_attempt=attempt))
    return order, attempt


def test_unknown_never_reclaims_and_late_checkpoint_is_monotonic(backend, fixture_catalogue):
    store, conn = backend
    order, _ = seed(backend, fixture_catalogue)
    ledger = AttemptLedger(store)
    run = asyncio.run
    initial = run(ledger.load(order.order_id))
    owner = run(ledger.claim(initial, now=100))
    with pytest.raises(CheckoutInProgress):
        run(ledger.claim(initial, now=101))
    unknown = run(ledger.transition(owner, "submission_unknown", now=101))
    with pytest.raises(CheckoutInProgress):
        run(ledger.claim(unknown, now=1000))
    with pytest.raises(ValueError):
        run(ledger.transition(unknown, "not_submitted", now=102, negative_reason="local_preparation"))
    known = run(ledger.checkpoint(unknown, session_id="cs_test_known", now=1000))
    assert known["phase"] == "session_known"
    assert run(ledger.checkpoint(unknown, session_id="cs_test_known", now=1001))["session_id"] == "cs_test_known"
    with pytest.raises(SettlementInconsistency):
        run(ledger.checkpoint(unknown, session_id="cs_test_other", now=1002))
    owner = run(ledger.claim(known, now=1003))
    sealed = run(ledger.transition(owner, "sealed", now=1004))
    run(ledger.mirror(sealed, now=1004))
    assert tuple(conn.execute("SELECT external_session_id,state FROM checkout_sessions").fetchone()) == (
        "cs_test_known", "sealed")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        conn.execute("UPDATE checkout_creation_attempts SET spec_json='{}'")
    with pytest.raises(sqlite3.IntegrityError, match="invalid attempt transition"):
        conn.execute("UPDATE checkout_creation_attempts SET phase='prepared'")


def test_pretransport_crash_reclaims_but_stale_owner_cannot_submit(backend, fixture_catalogue):
    store, _ = backend
    order, _ = seed(backend, fixture_catalogue)
    ledger = AttemptLedger(store)
    run = asyncio.run
    first = run(ledger.claim(run(ledger.load(order.order_id)), now=100))
    second = run(ledger.claim(first, now=160))
    with pytest.raises(CheckoutInProgress):
        run(ledger.transition(first, "submission_unknown", now=161))
    negative = run(ledger.transition(second, "not_submitted", now=161, negative_reason="local_preparation"))
    assert negative["submitted_at"] is None
    with pytest.raises(CheckoutInProgress):
        run(ledger.claim(negative, now=1000))


def test_legacy_rows_not_backfilled(backend, fixture_catalogue):
    order, _ = seed(backend, fixture_catalogue, prepared=False)
    assert asyncio.run(AttemptLedger(backend[0]).load(order.order_id)) is None


def test_failed_attempt_insert_rolls_back_order_atomically(backend, fixture_catalogue):
    store, conn = backend
    service = CheckoutService(fixture_catalogue, store, FakePaymentGateway())
    request = CheckoutRequest("bad-attempt", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    order = service._reconstruct_order(request)

    class InvalidAttempt:
        def validate_order(self, order, nonce):
            pass

        def insertion(self, order_id, now):
            return "INSERT INTO checkout_creation_attempts(attempt_id) VALUES (?)", ("invalid",)

    with pytest.raises(Exception):
        asyncio.run(store.start_or_load(order, nonce="projection", now=100, prepared_attempt=InvalidAttempt()))
    assert conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0


def test_migration_and_local_schema_are_identical():
    from cartray.attempt_schema import ATTEMPT_SCHEMA
    migration = (Path(__file__).parents[1] / "migrations/0014_checkout_creation_attempts.sql").read_text()
    assert ATTEMPT_SCHEMA.replace(" IF NOT EXISTS", "").strip() == migration.strip()


@pytest.mark.parametrize("change", ["same", "held", "removed", "price"])
@pytest.mark.parametrize("failure", ["pretransport", "unknown", "known"])
def test_service_authority_and_retry_availability(backend, fixture_catalogue, change, failure):
    from cartray.catalogue import Catalogue

    class InterruptedGateway(FakePaymentGateway):
        interrupted = False

        async def submit_create(self, attempt, spec, before_transport, checkpoint):
            if failure == "pretransport" and not self.interrupted:
                self.interrupted = True
                raise RuntimeError("local preparation failed before transport")
            if failure == "unknown" and not self.interrupted:
                self.interrupted = True
                await before_transport()
                raise TimeoutError("ambiguous transport")
            return await super().submit_create(attempt, spec, before_transport, checkpoint)

        async def resume_session(self, attempt, spec):
            if failure == "known" and not self.interrupted:
                self.interrupted = True
                raise TimeoutError("seal response lost")
            return await super().resume_session(attempt, spec)

    store, conn = backend
    gateway = InterruptedGateway()
    service = CheckoutService(fixture_catalogue, store, gateway)
    request = CheckoutRequest("recovery-matrix", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    run = asyncio.run
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    ledger = AttemptLedger(store)
    order_id = conn.execute("SELECT order_id FROM orders").fetchone()[0]
    original = run(store.load_order(order_id))
    products = dict(fixture_catalogue.products)
    product = products["TEST-TEMPLATE"]
    if change == "held":
        products["TEST-TEMPLATE"] = replace(product, source=replace(product.source, active=False))
    elif change == "removed":
        del products["TEST-TEMPLATE"]
    elif change == "price":
        products["TEST-TEMPLATE"] = replace(product, price=replace(product.price, stripe_price_id="price_changed"))
    service.catalogue = Catalogue("sha256:new-publication", products)
    for _ in range(2):
        if failure == "unknown" or (failure == "pretransport" and change != "same"):
            with pytest.raises(CheckoutRecoveryRequired) as error:
                run(service.checkout(request))
            assert error.value.code == ("checkout_outcome_unresolved" if failure == "unknown"
                                        else "checkout_authorization_blocked")
        else:
            result = run(service.checkout(request))
            assert result.session_id
    assert len(gateway.requests) == (0 if failure == "unknown" or
                                    (failure == "pretransport" and change != "same") else 1)
    assert run(store.load_order(order_id)) == original
    if failure == "unknown":
        assert run(ledger.load(order_id))["phase"] == "submission_unknown"


def test_url_validation_and_invoice_uncomputed_tax_boundary():
    from cartray.invoice_policy import InvoicePolicy
    from cartray.models import CheckoutSpec
    from cartray.stripe_recovery import checkout_url, validate_invoice

    assert checkout_url("https://checkout.stripe.com/c/pay/test?opaque=1#provider")
    for url in ("http://checkout.stripe.com/pay", "https://checkout.stripe.com.evil/pay",
                "https://user@checkout.stripe.com/pay", "//checkout.stripe.com/pay",
                "https://checkout.stripe.com:444/pay", "https://checkout.stripe.com/\\evil"):
        with pytest.raises(SettlementInconsistency):
            checkout_url(url)
    policy = InvoicePolicy("Supplier Name", "ABN", "123", "txr_test", "AU", "10", "aud", "Footer")
    spec = CheckoutSpec("cr_test", "key", (("price_test", 1),), "success", "cancel", {}, True, policy.to_json())
    raw = {"invoice_creation": {"enabled": True, "invoice_data": {
        "custom_fields": [{"name": "Supplier", "value": "Supplier Name"}, {"name": "ABN", "value": "123"}],
        "footer": "Footer", "rendering_options": {"amount_tax_display": "include_inclusive_tax"}}},
        "billing_address_collection": "required", "customer_creation": "always"}
    line = {"price": {"currency": "aud", "unit_amount": 2500, "tax_behavior": "inclusive"}}
    validate_invoice(raw, spec, [line])
    line["taxes"] = []
    validate_invoice(raw, spec, [line])
    line["taxes"] = [{"rate": {"id": "txr_wrong", "percentage": 10}}]
    with pytest.raises(SettlementInconsistency):
        validate_invoice(raw, spec, [line])


@pytest.mark.parametrize("status,payment,expected", [
    ("open", "unpaid", None), ("complete", "paid", "confirmed"),
    ("complete", "unpaid", "pending"), ("expired", "unpaid", "expired"),
])
def test_real_gateway_checkpoint_seal_resume_and_terminal(backend, fixture_catalogue, status, payment, expected):
    from urllib.parse import parse_qs

    from cartray.catalogue import Catalogue
    from cartray.models import CheckoutRecoveryStatus
    from cartray.stripe import CheckoutMetadataSealer, CheckoutMetadataVerifier, StripeApiClient, StripeCheckoutGateway

    class Signer:
        async def sign(self, payload):
            return bytes(64)

    class Verifier:
        async def verify(self, payload, signature):
            return signature == bytes(64)

    product = fixture_catalogue.product("TEST-TEMPLATE")

    class Transport:
        creates = 0
        interrupted = False
        raw = None

        async def request(self, method, path, *, headers, body=None):
            assert headers["Stripe-Version"] == "2025-09-30.clover"
            form = parse_qs(body or "")
            if method == "POST" and path == "/v1/checkout/sessions":
                self.creates += 1
                self.raw = {"id": "cs_test_resume", "url": "https://checkout.stripe.com/c/pay/resume#opaque",
                    "livemode": False, "mode": "payment", "status": status, "payment_status": payment,
                    "payment_intent": None, "currency": "aud", "amount_total": product.price.amount_minor,
                    "invoice_creation": {"enabled": False}, "client_reference_id": form["client_reference_id"][0],
                    "metadata": {"cartray_attempt_nonce": form["metadata[cartray_attempt_nonce]"][0]},
                    "success_url": form["success_url"][0], "cancel_url": form["cancel_url"][0]}
                return 200, dict(self.raw)
            if path.startswith("/v1/checkout/sessions/cs_test_resume/line_items"):
                return 200, {"data": [{"id": "li_resume", "quantity": 1, "currency": "aud",
                    "price": {"id": product.price.stripe_price_id, "unit_amount": product.price.amount_minor,
                              "currency": "aud"}, "taxes": []}], "has_more": False}
            if method == "POST" and path == "/v1/checkout/sessions/cs_test_resume":
                if not self.interrupted:
                    self.interrupted = True
                    raise TimeoutError("synthetic seal interruption")
                self.raw["metadata"].update({key[9:-1]: value[0] for key, value in form.items()})
                return 200, dict(self.raw)
            if method == "GET" and path == "/v1/checkout/sessions/cs_test_resume":
                return 200, dict(self.raw)
            raise AssertionError((method, path))

    store, conn = backend
    transport = Transport()
    gateway = StripeCheckoutGateway(StripeApiClient("rk_test_synthetic", transport),
        CheckoutMetadataSealer("test", "synthetic", Signer()),
        CheckoutMetadataVerifier("test", {"synthetic": Verifier()}))
    service = CheckoutService(fixture_catalogue, store, gateway,
        browser_access_key="synthetic-private-test-key-" * 3, merchant_id="merchant")
    request = CheckoutRequest("real-recovery", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),),
                              browser_challenge="A" * 43)
    with pytest.raises(CheckoutRecoveryRequired) as error:
        asyncio.run(service.checkout(request))
    assert error.value.code == "checkout_resume_pending"
    assert conn.execute("SELECT external_session_id FROM checkout_sessions").fetchone()[0] == "cs_test_resume"
    service.catalogue = Catalogue("sha256:removed", {})
    result = asyncio.run(service.checkout(request))
    assert transport.creates == 1
    assert result.browser_proof
    if expected:
        assert isinstance(result, CheckoutRecoveryStatus)
        assert result.state == expected
        assert conn.execute("SELECT redirect_url FROM checkout_sessions").fetchone()[0] is None
    else:
        assert result.url == transport.raw["url"]
        assert asyncio.run(service.checkout(request)) == result
