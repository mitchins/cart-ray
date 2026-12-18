import asyncio

import pytest
from test_creation_attempts import backend as backend
from test_creation_attempts import seed

from cartray.attempts import AttemptLedger
from cartray.canonical import CanonicalItem
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutInProgress, CheckoutRecoveryRequired
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRedirect, CheckoutRequest


def test_expired_sealing_owner_cannot_issue_redirect(backend, fixture_catalogue):
    store, conn = backend
    order, _ = seed(backend, fixture_catalogue)
    ledger = AttemptLedger(store)
    run = asyncio.run
    row = run(ledger.claim(run(ledger.load(order.order_id)), now=100))
    row = run(ledger.transition(row, "submission_unknown", now=101))
    row = run(ledger.checkpoint(row, session_id="cs_test_fenced", now=102))
    row = run(ledger.claim(row, now=103))
    stale = run(ledger.transition(row, "sealed", now=104))
    run(ledger.mirror(stale, now=104))
    winner = run(ledger.claim(stale, now=163))
    redirect = CheckoutRedirect("cs_test_fenced", "https://checkout.stripe.com/c/pay/fenced")
    with pytest.raises(CheckoutInProgress):
        run(store.attach_redirect(order.order_id, redirect, now=164, attempt=stale))
    assert conn.execute("SELECT redirect_url FROM checkout_sessions").fetchone()[0] is None
    run(store.attach_redirect(order.order_id, redirect, now=164, attempt=winner))
    run(ledger.issue(winner, redirect.url, now=164))
    assert conn.execute("SELECT count(*) FROM outbox WHERE event_type='CheckoutRedirectIssued'").fetchone()[0] == 1


def test_concurrent_same_request_cannot_take_over_prepared_owner(backend, fixture_catalogue):
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        class PausedGateway(FakePaymentGateway):
            async def submit_create(self, attempt, spec, before_transport, checkpoint):
                entered.set()
                await release.wait()
                await super().submit_create(attempt, spec, before_transport, checkpoint)

        gateway = PausedGateway()
        service = CheckoutService(fixture_catalogue, backend[0], gateway)
        request = CheckoutRequest("concurrent", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
        first = asyncio.create_task(service.checkout(request))
        await entered.wait()
        try:
            with pytest.raises(CheckoutRecoveryRequired, match="checkout_busy"):
                await service.checkout(request)
        finally:
            release.set()
        result = await first
        assert await service.checkout(request) == result
        assert len(gateway.requests) == 1
    asyncio.run(exercise())


def test_ambiguous_submission_cas_ack_never_invokes_transport(backend, fixture_catalogue, monkeypatch):
    write = AttemptLedger._write

    async def lose_ack(self, sql, *args):
        result = await write(self, sql, *args)
        if "submitted_at=CASE" in sql and args[0] == "submission_unknown":
            raise TimeoutError("synthetic committed CAS acknowledgement loss")
        return result

    monkeypatch.setattr(AttemptLedger, "_write", lose_ack)
    gateway = FakePaymentGateway()
    service = CheckoutService(fixture_catalogue, backend[0], gateway)
    request = CheckoutRequest("lost-ack", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    for _ in range(2):
        with pytest.raises(CheckoutRecoveryRequired, match="checkout_outcome_unresolved"):
            asyncio.run(service.checkout(request))
    assert gateway.requests == []
