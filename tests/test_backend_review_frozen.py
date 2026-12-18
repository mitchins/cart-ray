import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_creation_attempts import backend as backend

from cartray.attempts import AttemptLedger
from cartray.canonical import CanonicalItem
from cartray.catalogue import Catalogue
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutRecoveryRequired
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRequest
from cartray.stripe import CheckoutMetadataSealer, CheckoutMetadataVerifier, StripeCheckoutGateway
from cartray.stripe_recovery import checkout_url


class SigningFixture:
    async def sign(self, payload):
        return bytes(64)

    async def verify(self, payload, signature):
        return signature == bytes(64)


class ProviderFixture:
    secret_key = "rk_test_synthetic"

    def __init__(self, product, case):
        self.product, self.case = product, case
        self.creates = self.writes = self.reads = 0

    async def get(self, path, query):
        if path.startswith("/v1/prices/"):
            return self.price()
        if path.endswith("line_items"):
            return {"data": [{"id": "li_fixture", "quantity": 1, "currency": "aud",
                "price": self.product.price.stripe_price_id if self.case == "bare" else self.price(),
                "taxes": []}], "has_more": self.case == "cursor"}
        if "payment_intents" in path:
            return {"id": "pi_fixture", "livemode": False, "metadata": {"cr_order_id": "conflict"}}
        self.reads += 1
        if self.case == "split" and self.reads == 2:
            self.raw["metadata"]["cr_order_id"] = "conflict"
        if self.case == "transient" and self.reads >= 5:
            raise TimeoutError("synthetic reconciliation outage")
        return deepcopy(self.raw)

    def price(self):
        return {"id": self.product.price.stripe_price_id, "unit_amount": self.product.price.amount_minor,
                "currency": "aud"}

    async def post(self, path, form, idempotency_key=None):
        if path.endswith("/sessions"):
            self.creates += 1
            self.raw = {"id": "cs_test_fixture", "livemode": self.case == "identity", "mode": "payment",
                "status": "complete" if self.case == "transient" else "open", "payment_status": "unpaid",
                "amount_total": self.product.price.amount_minor, "currency": "aud",
                "payment_intent": "pi_fixture" if self.case == "pi" else None,
                "invoice_creation": {"enabled": self.case == "invoice"},
                "url": "https://checkout.stripe.com/c/pay/fixture#opaque",
                "client_reference_id": form["client_reference_id"],
                "metadata": {"cartray_attempt_nonce": form["metadata[cartray_attempt_nonce]"]},
                "success_url": form["success_url"], "cancel_url": form["cancel_url"]}
            return deepcopy(self.raw)
        self.writes += 1
        self.raw["metadata"].update({key[9:-1]: value for key, value in form.items()})
        if self.case in {"expired", "confirmed"}:
            self.raw.update(status="expired" if self.case == "expired" else "complete", url=None,
                            payment_status="unpaid" if self.case == "expired" else "paid")
        return deepcopy(self.raw)


@pytest.mark.parametrize("case", ["pi", "split", "expired", "confirmed", "transient", "bare", "invoice", "identity"])
def test_latest_evidence_and_terminal_classification(backend, fixture_catalogue, case):
    provider = ProviderFixture(fixture_catalogue.product("TEST-TEMPLATE"), case)
    gateway = StripeCheckoutGateway(provider, CheckoutMetadataSealer("test", "fixture", SigningFixture()),
        CheckoutMetadataVerifier("test", {"fixture": SigningFixture()}))
    service = CheckoutService(fixture_catalogue, backend[0], gateway)
    request = CheckoutRequest("review", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    if case in {"pi", "split", "invoice", "identity", "transient"}:
        with pytest.raises(CheckoutRecoveryRequired) as error:
            asyncio.run(service.checkout(request))
        assert error.value.code == ("checkout_resume_pending" if case == "transient" else "checkout_binding_conflict")
        if case != "transient":
            assert provider.writes == 0
    else:
        result = asyncio.run(service.checkout(request))
        if case in {"expired", "confirmed"}:
            assert result.state == case
            assert backend[1].execute("SELECT redirect_url FROM checkout_sessions").fetchone()[0] is None
    assert provider.creates == 1


def test_stale_cleanup_cannot_release_successor(backend, fixture_catalogue, monkeypatch):
    import cartray.checkout as module
    clock = SimpleNamespace(time=lambda: 100)
    monkeypatch.setattr(module, "time", clock)
    successor = []

    class Delayed(FakePaymentGateway):
        async def submit_create(self, attempt, spec, before_transport, checkpoint):
            clock.time = lambda: 161
            successor.append(await AttemptLedger(backend[0]).claim(attempt, now=161))
            await before_transport()

    gateway = Delayed()
    request = CheckoutRequest("stale", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    with pytest.raises(CheckoutRecoveryRequired):
        asyncio.run(CheckoutService(fixture_catalogue, backend[0], gateway).checkout(request))
    actual = dict(backend[1].execute("SELECT * FROM checkout_creation_attempts").fetchone())
    assert actual["owner_token"] == successor[0]["owner_token"]
    assert actual["lease_until"] == successor[0]["lease_until"]
    assert gateway.requests == []


def test_last_authorization_check_is_blocked_not_retryable(backend, fixture_catalogue):
    class Held(FakePaymentGateway):
        async def submit_create(self, attempt, spec, before_transport, checkpoint):
            service.catalogue = Catalogue("sha256:held", {})
            await before_transport()
    service = CheckoutService(fixture_catalogue, backend[0], Held())
    request = CheckoutRequest("held", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    with pytest.raises(CheckoutRecoveryRequired) as error:
        asyncio.run(service.checkout(request))
    assert error.value.code == "checkout_authorization_blocked"
    assert not error.value.retryable


def test_zero_port_is_not_default_https():
    with pytest.raises(Exception):
        checkout_url("https://checkout.stripe.com:0/pay")


def test_genuine_settlement_after_seal_crash_resumes_terminal(backend, fixture_catalogue, monkeypatch):
    provider = ProviderFixture(fixture_catalogue.product("TEST-TEMPLATE"), "normal")
    gateway = StripeCheckoutGateway(provider, CheckoutMetadataSealer("test", "fixture", SigningFixture()),
        CheckoutMetadataVerifier("test", {"fixture": SigningFixture()}))
    service = CheckoutService(fixture_catalogue, backend[0], gateway)
    request = CheckoutRequest("seal-crash", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    transition = AttemptLedger.transition
    failed = []

    async def crash(self, row, phase, **kwargs):
        if phase == "sealed" and not failed:
            failed.append(True)
            raise TimeoutError("synthetic crash after provider seal")
        return await transition(self, row, phase, **kwargs)

    monkeypatch.setattr(AttemptLedger, "transition", crash)
    with pytest.raises(CheckoutRecoveryRequired, match="checkout_resume_pending"):
        asyncio.run(service.checkout(request))
    provider.raw.update(status="complete", payment_status="paid", url=None)
    asyncio.run(gateway.reconcile_known(backend[0], provider.raw["metadata"]["cr_order_id"], provider.raw["id"]))
    for _ in range(2):
        result = asyncio.run(service.checkout(request))
        assert result.state == "confirmed"
        assert result.receipt
    assert provider.creates == 1
    assert backend[1].execute("SELECT redirect_url FROM checkout_sessions").fetchone()[0] is None


def test_positive_checkpoint_precommit_failure_retries_locally_only(backend, fixture_catalogue, monkeypatch):
    provider = ProviderFixture(fixture_catalogue.product("TEST-TEMPLATE"), "normal")
    gateway = StripeCheckoutGateway(provider, CheckoutMetadataSealer("test", "fixture", SigningFixture()),
        CheckoutMetadataVerifier("test", {"fixture": SigningFixture()}))
    service = CheckoutService(fixture_catalogue, backend[0], gateway)
    request = CheckoutRequest("checkpoint-retry", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    write = AttemptLedger._write
    failed = []

    async def precommit_failure(self, sql, *args):
        if "SET phase='session_known'" in sql and not failed:
            failed.append(True)
            raise OSError("synthetic precommit failure")
        return await write(self, sql, *args)

    monkeypatch.setattr(AttemptLedger, "_write", precommit_failure)
    assert asyncio.run(service.checkout(request)).session_id == "cs_test_fixture"
    assert provider.creates == 1 and failed == [True]


def test_race_loser_preflights_winner_recorded_invoice_policy(backend, fixture_catalogue, monkeypatch):
    from unittest.mock import AsyncMock

    from test_invoice_snapshot import policy

    class BeforeTransportFailure(FakePaymentGateway):
        interrupted = False

        async def submit_create(self, *args):
            if not self.interrupted:
                self.interrupted = True
                raise OSError("local preparation interruption")
            await super().submit_create(*args)

    gateway = BeforeTransportFailure()
    request = CheckoutRequest("invoice-winner", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    first = CheckoutService(fixture_catalogue, backend[0], gateway, invoice_policy=policy(),
                            invoice_preflight=AsyncMock())
    with pytest.raises(CheckoutRecoveryRequired):
        asyncio.run(first.checkout(request))
    lookup = backend[0].find_order_by_request
    missed = []

    async def stale_once(*args):
        if not missed:
            missed.append(True)
            return None
        return await lookup(*args)

    monkeypatch.setattr(backend[0], "find_order_by_request", stale_once)
    preflight = AsyncMock()
    loser = CheckoutService(fixture_catalogue, backend[0], gateway, invoice_preflight=preflight)
    assert asyncio.run(loser.checkout(request)).session_id
    preflight.assert_awaited_once()
    assert preflight.await_args.args[0] == policy()
    assert gateway.requests[0].invoice_policy_json == policy().to_json()


def test_positive_checkpoint_integrity_failure_is_binding_conflict(backend, fixture_catalogue, monkeypatch):
    from cartray.errors import SettlementInconsistency

    async def conflict(*args, **kwargs):
        raise SettlementInconsistency("synthetic conflicting evidence")

    monkeypatch.setattr(AttemptLedger, "checkpoint", conflict)
    service = CheckoutService(fixture_catalogue, backend[0], FakePaymentGateway())
    request = CheckoutRequest("positive-conflict", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    with pytest.raises(CheckoutRecoveryRequired) as error:
        asyncio.run(service.checkout(request))
    assert error.value.code == "checkout_binding_conflict"
