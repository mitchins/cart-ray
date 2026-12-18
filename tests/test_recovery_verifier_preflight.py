import asyncio
from dataclasses import replace

import pytest
from test_backend_review_frozen import ProviderFixture, SigningFixture
from test_creation_attempts import backend as backend
from test_creation_attempts import seed

from cartray.attempts import AttemptLedger
from cartray.canonical import CanonicalItem
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutRecoveryRequired
from cartray.models import CheckoutRequest
from cartray.stripe import CheckoutMetadataSealer, CheckoutMetadataVerifier, StripeCheckoutGateway


def configured_gateway(provider):
    return StripeCheckoutGateway(provider, CheckoutMetadataSealer("test", "fixture", SigningFixture()),
        CheckoutMetadataVerifier("test", {"fixture": SigningFixture()}))


def test_prepared_retry_requires_verifier_before_submission(backend, fixture_catalogue):
    seed(backend, fixture_catalogue)
    provider = ProviderFixture(fixture_catalogue.product("TEST-TEMPLATE"), "normal")
    gateway = replace(configured_gateway(provider), projection_verifier=None)
    request = CheckoutRequest("attempt-test", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    with pytest.raises(CheckoutRecoveryRequired, match="checkout_retryable_pre_submission"):
        asyncio.run(CheckoutService(fixture_catalogue, backend[0], gateway).checkout(request))
    assert (provider.creates, provider.writes, provider.reads) == (0, 0, 0)
    assert backend[1].execute("SELECT phase FROM checkout_creation_attempts").fetchone()[0] == "prepared"


@pytest.mark.parametrize("phase", ["session_known", "sealed", "issued"])
def test_known_session_requires_verifier_before_resume_writes_but_issued_replay_does_not(
    backend, fixture_catalogue, monkeypatch, phase,
):
    provider = ProviderFixture(fixture_catalogue.product("TEST-TEMPLATE"), "normal")
    gateway = configured_gateway(provider)
    request = CheckoutRequest("known-verifier", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    service = CheckoutService(fixture_catalogue, backend[0], gateway)
    original_resume = gateway.resume_session
    original_attach = backend[0].attach_redirect

    async def interrupted(*args, **kwargs):
        raise OSError("synthetic interruption at known checkpoint")

    if phase == "session_known":
        monkeypatch.setattr(type(gateway), "resume_session", interrupted)
    elif phase == "sealed":
        monkeypatch.setattr(backend[0], "attach_redirect", interrupted)
    if phase == "issued":
        original_redirect = asyncio.run(service.checkout(request))
    else:
        with pytest.raises(CheckoutRecoveryRequired):
            asyncio.run(service.checkout(request))
    assert asyncio.run(AttemptLedger(backend[0]).load(
        backend[1].execute("SELECT order_id FROM orders").fetchone()[0]))["phase"] == phase
    if phase == "session_known":
        monkeypatch.setattr(type(gateway), "resume_session", original_resume.__func__)
    elif phase == "sealed":
        monkeypatch.setattr(backend[0], "attach_redirect", original_attach)
    before = (provider.creates, provider.writes, provider.reads)
    service.gateway = replace(gateway, projection_verifier=None)
    if phase == "issued":
        assert asyncio.run(service.checkout(request)) == original_redirect
    else:
        with pytest.raises(CheckoutRecoveryRequired, match="checkout_resume_pending"):
            asyncio.run(service.checkout(request))
    assert (provider.creates, provider.writes, provider.reads) == before
