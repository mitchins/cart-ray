import asyncio
import sys
from types import SimpleNamespace

import pytest

from cartray.stripe import StripeApiClient, StripeApiError
from cartray.workers_transport import WorkersFetchTransport


@pytest.mark.parametrize('status', [400, 429, 500, 502, 503])
def test_error_http_status_does_not_require_json(monkeypatch, status):
    async def invalid_json():
        raise AssertionError('HTTP error classification must not parse the body')

    async def fetch(url, **kwargs):
        assert url == 'https://api.stripe.com/v1/customers'
        assert kwargs['method'] == 'POST'
        return SimpleNamespace(status=status, json=invalid_json)

    monkeypatch.setitem(sys.modules, 'workers', SimpleNamespace(fetch=fetch))
    client = StripeApiClient('rk_test_synthetic', WorkersFetchTransport())
    with pytest.raises(StripeApiError) as caught:
        asyncio.run(client.post('/v1/customers', {'email': 'a@example.com'}, idempotency_key='synthetic'))
    assert caught.value.status == status


@pytest.mark.parametrize('payload', [None, [], 'upstream failure'])
def test_api_client_keeps_failure_status_for_non_object_transport_payload(payload):
    class Transport:
        async def request(self, *_args, **_kwargs):
            return 500, payload

    with pytest.raises(StripeApiError) as caught:
        asyncio.run(StripeApiClient('rk_test_synthetic', Transport()).post('/v1/customers', {}))
    assert caught.value.status == 500


@pytest.mark.parametrize('cancel_fails', [False, True])
def test_error_body_cancel_preserves_status_even_if_cleanup_fails(monkeypatch, cancel_fails):
    cancelled = []

    async def cancel():
        cancelled.append(True)
        if cancel_fails:
            raise RuntimeError('synthetic cancellation failure')

    async def fetch(*_args, **_kwargs):
        return SimpleNamespace(status=502, body=SimpleNamespace(cancel=cancel))

    monkeypatch.setitem(sys.modules, 'workers', SimpleNamespace(fetch=fetch))
    assert asyncio.run(WorkersFetchTransport().request('POST', '/v1/customers', headers={})) == (
        502, {'error': 'Stripe request failed'})
    assert cancelled == [True]


@pytest.mark.parametrize('payload', [None, [], 'invalid'])
def test_success_requires_object_payload(monkeypatch, payload):
    async def json_body():
        return payload

    async def fetch(*_args, **_kwargs):
        return SimpleNamespace(status=200, json=json_body)

    monkeypatch.setitem(sys.modules, 'workers', SimpleNamespace(fetch=fetch))
    with pytest.raises(RuntimeError, match='non-object API response'):
        asyncio.run(WorkersFetchTransport().request('GET', '/v1/customers/cus_synthetic', headers={}))


@pytest.mark.parametrize('proxy', [False, True])
def test_success_retains_strict_object_conversion(monkeypatch, proxy):
    expected = {'id': 'cus_synthetic', 'email': 'a@example.com'}

    async def json_body():
        return SimpleNamespace(to_py=lambda: expected) if proxy else expected

    async def fetch(*_args, **_kwargs):
        return SimpleNamespace(status=200, json=json_body)

    monkeypatch.setitem(sys.modules, 'workers', SimpleNamespace(fetch=fetch))
    assert asyncio.run(WorkersFetchTransport().request('GET', '/v1/customers/cus_synthetic', headers={})) == (
        200, expected)
