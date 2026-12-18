"""Exercise the installed factory boundary, not only direct service recovery."""

import asyncio
from types import SimpleNamespace

import pytest

import cartray.worker as worker
from cartray.canonical import CanonicalItem
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutProviderPolicyRejected, CheckoutRecoveryRequired, CheckoutValidationError
from cartray.gateway import FakePaymentGateway
from cartray.invoice_policy import InvoicePolicy
from cartray.models import CheckoutRequest
from cartray.store import SqliteOrderStore


def factory_environment(monkeypatch, store, gateway, client=None):
    monkeypatch.setattr(worker, "_require_locked_catalogue", lambda: None)
    monkeypatch.setattr(worker, "_stripe_client", lambda _env: client)
    monkeypatch.setattr(worker, "WorkersEd25519Signer", lambda _key: None)
    monkeypatch.setattr(worker, "_projection_verifiers", lambda _env: {})
    monkeypatch.setattr(worker, "StripeCheckoutGateway", lambda *_args: gateway)
    monkeypatch.setattr(worker, "D1OrderStore", lambda _db: store)
    return SimpleNamespace(
        CARTRAY_ENVIRONMENT="test", CARTRAY_SUCCESS_URL="https://store.invalid/return/",
        CARTRAY_CANCEL_URL="https://store.invalid/cart/", CARTRAY_SIGNING_PRIVATE_KEY_PKCS8_B64="synthetic",
        CARTRAY_SIGNING_KEY_ID="synthetic", DB=None,
    )


@pytest.mark.parametrize("issued", [False, True])
def test_factory_recovers_known_session_without_current_price_resolution(monkeypatch, fixture_catalogue, issued):
    class Gateway(FakePaymentGateway):
        interrupt = not issued

        async def resume_session(self, attempt, spec):
            if self.interrupt:
                self.interrupt = False
                raise TimeoutError("synthetic sealing interruption")
            return await super().resume_session(attempt, spec)

    store, gateway = SqliteOrderStore.in_memory(), Gateway()
    request = CheckoutRequest("factory-known", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    original = CheckoutService(fixture_catalogue, store, gateway)
    if issued:
        asyncio.run(original.checkout(request))
    else:
        with pytest.raises(CheckoutRecoveryRequired):
            asyncio.run(original.checkout(request))
    lookups = []

    async def unavailable(*args):
        lookups.append(args)
        raise RuntimeError("retired Price no longer resolves")

    monkeypatch.setattr(worker, "build_runtime_catalogue", unavailable)
    env = factory_environment(monkeypatch, store, gateway)
    service = asyncio.run(worker.checkout_service_from_environment(env))
    result = asyncio.run(service.checkout(request))
    assert result.session_id
    assert len(gateway.requests) == 1
    assert lookups == []


def test_factory_fresh_creation_still_requires_current_catalogue(monkeypatch, fixture_catalogue):
    store, gateway = SqliteOrderStore.in_memory(), FakePaymentGateway()
    lookups = []

    async def unavailable(*args):
        lookups.append(args)
        raise RuntimeError("current Price unavailable")

    monkeypatch.setattr(worker, "build_runtime_catalogue", unavailable)
    env = factory_environment(monkeypatch, store, gateway)
    service = asyncio.run(worker.checkout_service_from_environment(env))
    request = CheckoutRequest("factory-fresh", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    with pytest.raises(RuntimeError, match="current Price unavailable"):
        asyncio.run(service.checkout(request))
    assert len(lookups) == 1
    assert gateway.requests == []
    assert store.connection.execute("SELECT count(*) FROM orders").fetchone()[0] == 0


@pytest.mark.parametrize("outage", [False, True])
def test_factory_prepared_invoice_rejection_is_not_a_transient_outage(monkeypatch, fixture_catalogue, outage):
    class Gateway(FakePaymentGateway):
        async def submit_create(self, *args):
            raise RuntimeError("local preparation interrupted before transport")

    class Client:
        async def get(self, *args):
            if outage:
                raise TimeoutError("synthetic provider outage")
            return {"id": "txr_test", "livemode": False, "active": False, "inclusive": True,
                    "country": "AU", "percentage": 10}

    policy = InvoicePolicy("Synthetic Supplier", "ABN", "123", "txr_test", "AU", "10", "aud", "Synthetic")
    store, gateway = SqliteOrderStore.in_memory(), Gateway()
    request = CheckoutRequest("factory-invoice", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    original = CheckoutService(fixture_catalogue, store, gateway, invoice_policy=policy)
    with pytest.raises(CheckoutRecoveryRequired):
        asyncio.run(original.checkout(request))

    async def current(*_args):
        return fixture_catalogue

    monkeypatch.setattr(worker, "build_runtime_catalogue", current)
    env = factory_environment(monkeypatch, store, gateway, Client())
    service = asyncio.run(worker.checkout_service_from_environment(env))
    with pytest.raises(CheckoutRecoveryRequired) as error:
        asyncio.run(service.checkout(request))
    assert error.value.code == ("checkout_retryable_pre_submission" if outage else "checkout_authorization_blocked")
    assert error.value.retryable is outage
    assert gateway.requests == []
    assert store.connection.execute("SELECT phase FROM checkout_creation_attempts").fetchone()[0] == "prepared"


def test_factory_invoice_callback_preserves_validation_type(monkeypatch):
    class InvalidPolicy:
        async def verify_provider(self, *_args):
            raise CheckoutValidationError("recorded tax rate inactive")

    env = factory_environment(monkeypatch, SqliteOrderStore.in_memory(), FakePaymentGateway())
    service = asyncio.run(worker.checkout_service_from_environment(env))
    with pytest.raises(CheckoutProviderPolicyRejected, match="invoice provider policy unavailable") as error:
        asyncio.run(service.invoice_preflight(InvalidPolicy(), ()))
    assert isinstance(error.value.__cause__, CheckoutValidationError)
