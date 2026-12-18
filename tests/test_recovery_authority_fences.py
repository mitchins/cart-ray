import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_backend_review_frozen import ProviderFixture, SigningFixture
from test_creation_attempts import backend as backend
from test_creation_attempts import seed

from cartray.attempts import AttemptLedger
from cartray.canonical import CanonicalItem
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutRecoveryRequired
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRequest
from cartray.stripe import CheckoutMetadataSealer, CheckoutMetadataVerifier, StripeCheckoutGateway


@pytest.mark.parametrize("contradiction", ["invoice", "currency", "amount", "pi", "observed_pi", "complete", "expired"])
def test_final_provider_read_cannot_contradict_validated_evidence(backend, fixture_catalogue, contradiction):
    class ChangingProvider(ProviderFixture):
        async def get(self, path, query):
            if "payment_intents" in path:
                return {"id": "pi_fixture", "livemode": False, "metadata": deepcopy(self.raw["metadata"])}
            result = await super().get(path, query)
            if path == "/v1/checkout/sessions/cs_test_fixture":
                if self.reads == 4:
                    if contradiction == "invoice":
                        result["invoice_creation"] = {"enabled": True}
                    elif contradiction == "currency":
                        result["currency"] = "usd"
                    elif contradiction == "amount":
                        result["amount_total"] += 1
                    elif contradiction in {"pi", "observed_pi"}:
                        result["payment_intent"] = "pi_different"
                    else:
                        result["status"] = "open"
                elif contradiction in {"complete", "expired"}:
                    result["status"] = contradiction
                elif contradiction == "observed_pi":
                    result["payment_intent"] = "pi_observed"
            return result

        async def post(self, path, form, idempotency_key=None):
            result = await super().post(path, form, idempotency_key)
            if path.endswith("/sessions") and contradiction == "pi":
                self.raw["payment_intent"] = result["payment_intent"] = "pi_fixture"
            return result

    provider = ChangingProvider(fixture_catalogue.product("TEST-TEMPLATE"), "normal")
    gateway = StripeCheckoutGateway(provider, CheckoutMetadataSealer("test", "fixture", SigningFixture()),
        CheckoutMetadataVerifier("test", {"fixture": SigningFixture()}))
    service = CheckoutService(fixture_catalogue, backend[0], gateway)
    request = CheckoutRequest("final-read", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    with pytest.raises(CheckoutRecoveryRequired) as error:
        asyncio.run(service.checkout(request))
    assert error.value.code == "checkout_binding_conflict"
    assert provider.creates == 1 and provider.reads == 4
    row = backend[1].execute("SELECT external_session_id,redirect_url FROM checkout_sessions").fetchone()
    assert tuple(row) == ("cs_test_fixture", None)
    assert backend[1].execute("SELECT phase FROM checkout_creation_attempts").fetchone()[0] == "session_known"


@pytest.mark.parametrize("delay", ["before_mutation", "after_commit", "dispatch_check"])
def test_expiring_lease_never_dispatches_and_preserves_committed_unknown(
    backend, fixture_catalogue, monkeypatch, delay,
):
    import cartray.checkout as checkout_module

    clock = SimpleNamespace(value=100)
    monkeypatch.setattr(checkout_module, "time", SimpleNamespace(time=lambda: clock.value))
    persisted = AttemptLedger._persisted
    unknown_reads = []

    async def delayed_read(self, row):
        result = await persisted(self, row)
        if row["phase"] == "prepared" and result["owner_token"] and delay == "before_mutation":
            # Claim's reload must succeed; delay the transition's evidence read.
            if getattr(self, "seen_owner", False):
                clock.value = 161
            self.seen_owner = True
        if result["phase"] == "submission_unknown":
            unknown_reads.append(True)
            if delay == "after_commit" or (delay == "dispatch_check" and len(unknown_reads) == 2):
                clock.value = 161
        return result

    monkeypatch.setattr(AttemptLedger, "_persisted", delayed_read)
    gateway = FakePaymentGateway()
    request = CheckoutRequest("lease-read", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    service = CheckoutService(fixture_catalogue, backend[0], gateway)
    with pytest.raises(CheckoutRecoveryRequired) as error:
        asyncio.run(service.checkout(request))
    expected = "prepared" if delay == "before_mutation" else "submission_unknown"
    assert error.value.code == ("checkout_retryable_pre_submission" if expected == "prepared"
                                else "checkout_outcome_unresolved")
    row = backend[1].execute("SELECT phase,lease_until,submitted_at FROM checkout_creation_attempts").fetchone()
    assert row["phase"] == expected and row["lease_until"] == 160
    assert (row["submitted_at"] is None) == (expected == "prepared")
    assert gateway.requests == []


def test_catalogue_loader_is_cached_for_creation_and_unused_for_issued(backend, fixture_catalogue):
    calls = []

    async def load():
        calls.append(True)
        return fixture_catalogue

    gateway = FakePaymentGateway()
    service = CheckoutService(None, backend[0], gateway, catalogue_loader=load)
    request = CheckoutRequest("lazy", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    redirect = asyncio.run(service.checkout(request))
    assert calls == [True]

    async def unavailable():
        pytest.fail("issued recovery must not load current catalogue")

    recovery = CheckoutService(None, backend[0], gateway, catalogue_loader=unavailable)
    assert asyncio.run(recovery.checkout(request)) == redirect


def test_prepared_attempt_load_failure_is_retryable_without_transport(backend, fixture_catalogue):
    seed(backend, fixture_catalogue)

    async def unavailable():
        raise OSError("synthetic catalogue outage")

    gateway = FakePaymentGateway()
    service = CheckoutService(None, backend[0], gateway, catalogue_loader=unavailable)
    request = CheckoutRequest("attempt-test", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    with pytest.raises(CheckoutRecoveryRequired) as error:
        asyncio.run(service.checkout(request))
    assert error.value.code == "checkout_retryable_pre_submission"
    assert backend[1].execute("SELECT phase FROM checkout_creation_attempts").fetchone()[0] == "prepared"
    assert gateway.requests == []


def test_known_session_recovers_without_current_catalogue(backend, fixture_catalogue, monkeypatch):
    provider = ProviderFixture(fixture_catalogue.product("TEST-TEMPLATE"), "normal")
    gateway = StripeCheckoutGateway(provider, CheckoutMetadataSealer("test", "fixture", SigningFixture()),
        CheckoutMetadataVerifier("test", {"fixture": SigningFixture()}))
    request = CheckoutRequest("known-lazy", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    transition = AttemptLedger.transition

    async def interrupted(self, row, phase, **kwargs):
        if phase == "sealed":
            raise OSError("synthetic interruption after provider seal")
        return await transition(self, row, phase, **kwargs)

    monkeypatch.setattr(AttemptLedger, "transition", interrupted)
    with pytest.raises(CheckoutRecoveryRequired):
        asyncio.run(CheckoutService(fixture_catalogue, backend[0], gateway).checkout(request))
    assert backend[1].execute("SELECT phase FROM checkout_creation_attempts").fetchone()[0] == "session_known"
    monkeypatch.setattr(AttemptLedger, "transition", transition)

    async def unavailable():
        pytest.fail("known-session recovery must not load current catalogue")

    recovery = CheckoutService(None, backend[0], gateway, catalogue_loader=unavailable)
    assert asyncio.run(recovery.checkout(request)).session_id == "cs_test_fixture"
    assert provider.creates == 1
