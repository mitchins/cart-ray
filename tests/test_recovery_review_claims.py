import asyncio
import json

import pytest
from test_creation_attempts import backend as backend
from test_creation_attempts import seed
from test_reconciliation import FixtureProjectionVerifier

from cartray.attempts import AttemptLedger
from cartray.canonical import CanonicalItem
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutInProgress, CheckoutRecoveryRequired
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRequest
from cartray.reconciliation import StripeReconciliationService
from cartray.stripe import StripeCheckoutSession, StripeLineItem


def known_session(backend, catalogue):
    order, prepared = seed(backend, catalogue)
    ledger = AttemptLedger(backend[0])
    run = asyncio.run
    row = run(ledger.claim(run(ledger.load(order.order_id)), now=100))
    row = run(ledger.transition(row, "submission_unknown", now=101))
    row = run(ledger.checkpoint(row, session_id="cs_test_claim_review", now=102))
    session = StripeCheckoutSession(row["session_id"], False, "payment", "complete", "paid",
        order.subtotal_minor, order.currency, json.loads(prepared.spec_json)["spec"]["metadata"],
        tuple(StripeLineItem(f"li_{i}", item.stripe_price_id, item.quantity, item.unit_amount_minor, order.currency)
              for i, item in enumerate(order.items)))
    return ledger, order, row, session


@pytest.mark.parametrize("active_lease", [False, True])
def test_targeted_retry_bypasses_backoff_but_not_active_lease(backend, fixture_catalogue, active_lease):
    _, order, _, session = known_session(backend, fixture_catalogue)

    class TransientRetriever:
        calls = 0

        async def retrieve(self, session_id):
            self.calls += 1
            assert session_id == session.session_id
            if self.calls == 1:
                raise TimeoutError("synthetic transient provider failure")
            return session

    retriever = TransientRetriever()
    service = StripeReconciliationService(backend[0], retriever, FixtureProjectionVerifier())
    with pytest.raises(TimeoutError):
        asyncio.run(service.reconcile_known(order.order_id, session.session_id, now=10000))
    row = backend[1].execute("SELECT * FROM checkout_reconciliations").fetchone()
    assert row["attempt_count"] == 1 and row["next_attempt_at"] == 13600
    assert asyncio.run(service.reconcile(now=10001)).claimed == 0
    assert retriever.calls == 1
    now = 10001
    if active_lease:
        claimed = asyncio.run(backend[0].claim_reconciliation_candidates(
            now=now, stale_before=now, limit=1, lease_seconds=300, target_order_id=order.order_id))
        assert len(claimed) == 1 and claimed[0].attempt_count == 2
        row = backend[1].execute("SELECT * FROM checkout_reconciliations").fetchone()
        assert row["next_attempt_at"] == 13600
        asyncio.run(service.reconcile_known(order.order_id, session.session_id, now=10002))
        assert retriever.calls == 1
        assert backend[1].execute("SELECT attempt_count FROM checkout_reconciliations").fetchone()[0] == 2
        now += 300
    asyncio.run(service.reconcile_known(order.order_id, session.session_id, now=now))
    assert retriever.calls == 2
    assert asyncio.run(backend[0].checkout_status(session.session_id)) == "confirmed"
    row = backend[1].execute("SELECT * FROM checkout_reconciliations").fetchone()
    assert row["attempt_count"] == (3 if active_lease else 2)
    assert row["last_outcome"] == "confirmed" and row["lease_token"] is None


@pytest.mark.parametrize("claim_site", ["initial", "post_submit"])
def test_lost_checkout_claim_reports_reloaded_known_phase_without_second_create(
    backend, fixture_catalogue, monkeypatch, claim_site,
):
    import cartray.checkout as checkout_module

    monkeypatch.setattr(checkout_module.time, "time", lambda: 1000)
    if claim_site == "initial":
        known_session(backend, fixture_catalogue)
    gateway = FakePaymentGateway()
    service = CheckoutService(fixture_catalogue, backend[0], gateway)
    request = CheckoutRequest("attempt-test", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))
    claim = AttemptLedger.claim
    successors = []

    async def steal(self, row, **kwargs):
        if row["phase"] == "session_known" and not successors:
            other = AttemptLedger(backend[0])
            successor = await claim(other, row, **kwargs)
            successor = await other.transition(successor, "sealed", now=kwargs["now"])
            successors.append(successor)
            raise CheckoutInProgress("synthetic competing known-session claimant")
        return await claim(self, row, **kwargs)

    monkeypatch.setattr(AttemptLedger, "claim", steal)
    with pytest.raises(CheckoutRecoveryRequired) as error:
        asyncio.run(service.checkout(request))
    assert error.value.attempt_state == "sealed"
    assert error.value.code in {"checkout_busy", "checkout_resume_pending"} and error.value.retryable
    with pytest.raises(CheckoutRecoveryRequired) as retry:
        asyncio.run(service.checkout(request))
    assert retry.value.attempt_state == "sealed"
    assert retry.value.code == "checkout_resume_pending"
    actual = backend[1].execute("SELECT * FROM checkout_creation_attempts").fetchone()
    assert actual["owner_token"] == successors[0]["owner_token"]
    assert actual["owner_generation"] == successors[0]["owner_generation"]
    assert len(gateway.requests) == (1 if claim_site == "post_submit" else 0)


@pytest.mark.parametrize("due_retry", ["scheduled", "targeted"])
def test_manual_failures_preserve_future_deadline_but_due_failures_reschedule(
    backend, fixture_catalogue, due_retry,
):
    _, order, _, session = known_session(backend, fixture_catalogue)

    class Retriever:
        calls = 0
        failing = True

        async def retrieve(self, session_id):
            self.calls += 1
            assert session_id == session.session_id
            if self.failing:
                raise TimeoutError("synthetic repeated transient failure")
            return session

    retriever = Retriever()
    service = StripeReconciliationService(backend[0], retriever, FixtureProjectionVerifier())

    def audit(count, deadline):
        row = backend[1].execute("SELECT * FROM checkout_reconciliations").fetchone()
        assert row["attempt_count"] == count and retriever.calls == count
        assert row["next_attempt_at"] == deadline and row["lease_token"] is None

    for count, now in enumerate((10000, 10001, 10002), start=1):
        with pytest.raises(TimeoutError):
            asyncio.run(service.reconcile_known(order.order_id, session.session_id, now=now))
        audit(count, 13600)
    assert asyncio.run(service.reconcile(now=10003)).claimed == 0
    audit(3, 13600)

    if due_retry == "scheduled":
        result = asyncio.run(service.reconcile(now=13600))
        assert result.claimed == 1 and result.failures == 1
    else:
        with pytest.raises(TimeoutError):
            asyncio.run(service.reconcile_known(order.order_id, session.session_id, now=13600))
    audit(4, 13600 + 28800)
    retriever.failing = False
    asyncio.run(service.reconcile_known(order.order_id, session.session_id, now=13601))
    row = backend[1].execute("SELECT attempt_count,last_outcome FROM checkout_reconciliations").fetchone()
    assert tuple(row) == (5, "confirmed") and retriever.calls == 5
    assert asyncio.run(backend[0].checkout_status(session.session_id)) == "confirmed"
