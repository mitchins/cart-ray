"""Session binding parity at initial and later recovery snapshots, without transport."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from cartray.errors import SettlementInconsistency
from cartray.stripe_recovery import StripeRecoveryMixin


class BindingAccepted(Exception):
    """Stop a valid initial snapshot at the next recovery boundary."""


class RecoveryProbe(StripeRecoveryMixin):
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.events = []
        self.projection_verifier = object()
        self.client = SimpleNamespace(get=self.get, post=self.post)

    async def get(self, path, query):
        self.events.append(('get', path, query))
        assert len(self.events) == 1, 'binding must precede further provider reads'
        return self.snapshot

    async def post(self, *args, **kwargs):
        self.events.append(('post', args, kwargs))
        pytest.fail('binding must precede provider writes')

    async def _existing_projection(self, session_id, metadata, spec):
        self.events.append(('projection', session_id, metadata))
        raise BindingAccepted


def fixture(customer_id='cus_bound'):
    attempt = {
        'session_id': 'cs_test_binding', 'attempt_id': 'attempt_binding',
        'binding_nonce': 'nonce_binding', 'response_pi_state': 'absent',
    }
    spec = SimpleNamespace(customer_id=customer_id, checkout_name_required=False,
                           success_url='https://shop.example/success',
                           cancel_url='https://shop.example/cancel')
    raw = {
        'id': attempt['session_id'], 'customer': customer_id, 'livemode': False,
        'mode': 'payment', 'client_reference_id': attempt['attempt_id'],
        'metadata': {'cartray_attempt_nonce': attempt['binding_nonce']},
        'success_url': spec.success_url, 'cancel_url': spec.cancel_url,
    }
    return attempt, spec, raw


MALFORMED = [
    ('snapshot-null', None), ('snapshot-list', []),
    ('id', 'cs_test_other'), ('id', None),
    ('customer', 'cus_other'), ('customer', None),
    ('customer', {'id': 'cus_bound'}),
    ('livemode', True), ('livemode', None), ('livemode', 0),
    ('mode', 'subscription'), ('mode', None),
    ('client_reference_id', 'attempt_other'), ('client_reference_id', None),
    ('metadata', None), ('metadata', []), ('metadata', {}),
    ('metadata', {'cartray_attempt_nonce': 'nonce_other'}),
    ('metadata', {'cartray_attempt_nonce': None}),
    ('success_url', 'https://other.example/success'), ('success_url', None),
    ('cancel_url', 'https://other.example/cancel'), ('cancel_url', None),
]


@pytest.mark.parametrize('field,value', MALFORMED)
def test_initial_and_later_binding_reject_same_malformed_snapshots(field, value):
    attempt, spec, raw = fixture()
    if field.startswith('snapshot-'):
        raw = value
    else:
        raw[field] = deepcopy(value)
    probe = RecoveryProbe(raw)
    with pytest.raises(SettlementInconsistency, match='^provider binding mismatch$'):
        asyncio.run(probe.resume_session(attempt, spec))
    assert probe.events == [('get', '/v1/checkout/sessions/cs_test_binding', {})]
    before = deepcopy(probe.events)
    with pytest.raises(SettlementInconsistency, match='^latest provider binding mismatch$'):
        probe._binding(raw, attempt, spec)
    assert probe.events == before, 'later binding validation is also read/write free'


@pytest.mark.parametrize('customer_id,observed_customer', [
    ('cus_bound', 'cus_bound'), (None, None), (None, 'cus_unbound'),
])
def test_valid_bound_and_legacy_unbound_snapshots_reach_projection(customer_id, observed_customer):
    attempt, spec, raw = fixture(customer_id)
    raw['customer'] = observed_customer
    probe = RecoveryProbe(raw)
    probe._binding(raw, attempt, spec)
    assert probe.events == []
    with pytest.raises(BindingAccepted):
        asyncio.run(probe.resume_session(attempt, spec))
    assert probe.events == [
        ('get', '/v1/checkout/sessions/cs_test_binding', {}),
        ('projection', attempt['session_id'], raw['metadata']),
    ]


def test_invalid_checkpoint_is_rejected_before_even_the_initial_read():
    attempt, spec, raw = fixture()
    attempt['response_pi_state'] = 'invalid'
    probe = RecoveryProbe(raw)
    with pytest.raises(SettlementInconsistency, match='invalid checkpoint PaymentIntent'):
        asyncio.run(probe.resume_session(attempt, spec))
    assert probe.events == []
