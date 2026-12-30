"""Pinned HTTPS adapter: real Worker/SQLite protocol, no network or SQL stand-ins."""

import io
import json
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from types import SimpleNamespace

import pytest
from test_metadata_readback import TOKEN, remote  # noqa: F401
from test_operations import operations

# isort: split
import operator_https_readback as transport
from cloud import CloudError, NoRedirect
from metadata_readback import MetadataReadback

ORIGIN = 'https://shop.example.test'
URL = ORIGIN + '/api/commerce/operator-readback'


class Response(io.BytesIO):
    def __init__(self, body, *, status=200, url=URL):
        super().__init__(body)
        self.status, self.url = status, url
        self.headers = Message()
        self.headers['Content-Type'] = 'application/json; charset=utf-8'
        self.headers['Content-Length'] = str(len(body))
        self.headers['Cache-Control'] = 'no-store'

    def geturl(self):
        return self.url


@pytest.fixture
def https(remote, monkeypatch):  # noqa: F811 -- imported real SQLite/Worker fixture
    remote.op.config['storefront_origin'] = ORIGIN
    remote.op.metadata_readback = MetadataReadback(remote.op, remote.path, remote.digest, readback_origin=ORIGIN)
    remote.op.private = lambda *_args, **_kwargs: pytest.fail('HTTPS must never fall back to private bindings')
    state = SimpleNamespace(requests=[], handlers=[], transform=lambda response: response,
                            authorization=None, failure=None)

    def open_request(request, *, timeout):
        state.requests.append((request, timeout))
        if state.failure:
            raise state.failure
        assert request.full_url == URL
        assert request.method == 'POST'
        assert request.get_header('Authorization') == 'Bearer ' + TOKEN
        assert request.get_header('Content-type') == 'application/json'
        assert request.get_header('Content-length') == str(len(request.data))
        assert request.get_header('Accept-encoding') == 'identity'
        assert request.get_header('Cache-control') == 'no-store'
        assert request.get_header('User-agent') == 'CartRay-Operator/1.0'
        assert timeout == transport.TIMEOUT_SECONDS
        payload = json.loads(request.data)
        headers = {} if state.authorization is None else {'authorization': state.authorization}
        status, _, raw = remote.send(payload, headers=headers, raw=request.data.decode('utf-8'))
        return state.transform(Response(raw.encode() if isinstance(raw, str) else raw, status=status))

    def opener(*handlers):
        state.handlers.append(handlers)
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(transport.urllib.request, 'build_opener', opener)
    return SimpleNamespace(remote=remote, state=state)


def test_https_keeps_all_seven_real_sqlite_operations_and_before_after_identity(https):
    op, fixture = https.remote.op, https.remote
    before = list(fixture.connection.iterdump())
    fixture.events.clear()
    op.check_schema()
    op.pin_suppression()
    op.verify_existing_review_subjects()
    assert op.post_purchase_fence()['status'] == 'uninitialised'
    payloads = [json.loads(request.data) for request, _ in https.state.requests]
    events = list(fixture.events)
    assert {payload['operation'] for payload in payloads} == {
        'migration-namespaces', 'migration-ledger', 'suppression-current', 'post-purchase-fence',
        'review-subject', 'review-name', 'review-counter'}
    assert all(set(payload) == {'operation', 'arguments'} for payload in payloads)
    assert list(fixture.connection.iterdump()) == before
    assert all(event[1].lstrip().startswith('SELECT') for event in events if event[0] == 'sqlite')
    subject_reads = sum(payload['operation'].startswith('review-') for payload in payloads)
    assert sum(event[0] == 'version' for event in events) >= 2 * (len(payloads) - subject_reads) + 2
    for handlers in https.state.handlers:
        assert any(isinstance(handler, NoRedirect) for handler in handlers)
        assert next(handler.proxies for handler in handlers if isinstance(handler, urllib.request.ProxyHandler)) == {}


@pytest.mark.parametrize('origin', [
    '', False, 1, 'http://shop.example.test', 'https://user@shop.example.test',
    'https://shop.example.test/', 'https://shop.example.test/path', 'https://shop.example.test?x=1',
    'https://shop.example.test?', 'https://shop.example.test#', 'https://shop.example.test:443',
    'https://shop.example.test:80', 'https://SHOP.example.test', ' https://shop.example.test',
    'https://shop.example.test\n', 'https://shop.example.test\\@evil.test',
    'https://shop.example.test%2fevil.test', 'https://shop.example.test.evil.test',
])
def test_bad_or_unpinned_destination_rejects_before_api_vault_or_http(remote, monkeypatch, origin):  # noqa: F811
    remote.op.config['storefront_origin'] = ORIGIN
    monkeypatch.setattr(remote.op, 'vault', lambda: pytest.fail('invalid destination must not load token'))
    with pytest.raises(ValueError):
        MetadataReadback(remote.op, remote.path, remote.digest, readback_origin=origin)
    assert remote.events == []


def test_constructor_requires_independent_identity_before_installation_access(tmp_path):
    with pytest.raises(ValueError, match='independent identity'):
        operations.Installation(tmp_path / 'not-an-installation', operator_readback_origin=ORIGIN)


def test_constructor_forwards_explicit_pin_without_persisting_it(remote, monkeypatch):  # noqa: F811
    import metadata_readback

    calls, selected = [], object()
    before = remote.op.state_path.read_bytes()

    def select(*args):
        calls.append(args)
        return selected

    # Constructor forwarding only; all actual identity/origin checks run against
    # the real MetadataReadback class in the other tests.
    monkeypatch.setattr(metadata_readback, 'MetadataReadback', select)
    context = {'separate': 'trusted-context'}
    instance = operations.Installation(remote.op.directory, api=remote.op.api,
        operator_identity_evidence=remote.path, operator_identity_sha256=remote.digest,
        operator_source_context=context, operator_readback_origin=ORIGIN)
    assert instance.metadata_readback is selected
    assert calls == [(instance, remote.path, remote.digest, context, ORIGIN)]
    assert remote.op.state_path.read_bytes() == before


def test_inventory_mutation_cannot_retarget_https_or_trigger_any_request(https, monkeypatch):
    op = https.remote.op
    op.config['storefront_origin'] = 'https://evil.example.test'
    monkeypatch.setattr(op, 'vault', lambda: pytest.fail('mutated inventory must not load token'))
    with pytest.raises(ValueError, match='scope'):
        op.read_operator_metadata('migration-namespaces')
    assert https.state.requests == []


@pytest.mark.parametrize('change', ['scope', 'version'])
def test_https_postread_identity_drift_rejects(https, change):
    def transform(response):
        if change == 'scope':
            https.remote.op.config['storefront_origin'] = 'https://evil.example.test'
        else:
            https.remote.actual['id'] = '33333333-3333-4333-8333-333333333333'
        return response

    https.state.transform = transform
    with pytest.raises(ValueError):
        https.remote.op.read_operator_metadata('migration-namespaces')
    assert len(https.state.requests) == 1


@pytest.mark.parametrize('mutation', ['operation', 'version_id', 'store_key', 'installation_id', 'format', 'rows'])
def test_https_response_scope_and_row_contract_remain_authoritative(https, mutation):
    def transform(response):
        payload = json.loads(response.getvalue())
        payload[mutation] = [] if mutation == 'rows' else 'wrong'
        if mutation == 'rows':
            payload['rows'] = [{'wrong': 1}]
        return Response(json.dumps(payload).encode())

    https.state.transform = transform
    with pytest.raises(ValueError):
        https.remote.op.read_operator_metadata('migration-namespaces')


@pytest.mark.parametrize('mutation', ['status', 'url', 'mime', 'encoding', 'cache', 'duplicate-header',
                                     'length', 'oversize', 'undeclared-oversize', 'truncated',
                                     'json', 'utf8', 'duplicate-json', 'nan'])
def test_strict_http_response_failures_never_fall_back_or_expose_body(https, mutation):
    def transform(response):
        if mutation == 'status':
            response.status = 503
        elif mutation == 'url':
            response.url = 'https://evil.test/'
        elif mutation in ('mime', 'encoding', 'cache', 'duplicate-header', 'length', 'oversize', 'truncated'):
            field, value = {
                'mime': ('Content-Type', 'text/html'), 'encoding': ('Content-Encoding', 'gzip'),
                'cache': ('Cache-Control', 'public'), 'duplicate-header': ('Content-Length', '1'),
                'length': ('Content-Length', '-1'), 'oversize': ('Content-Length', '131073'),
                'truncated': ('Content-Length', str(len(response.getvalue()) + 1)),
            }[mutation]
            if mutation != 'duplicate-header' and field in response.headers:
                del response.headers[field]
            response.headers[field] = value
        else:
            body = {'json': b'not JSON: secret-reflection', 'utf8': b'\xff',
                    'duplicate-json': b'{"format":1,"format":1}', 'nan': b'{"value":NaN}',
                    'undeclared-oversize': b'x' * 131073}[mutation]
            response = Response(body)
            if mutation == 'undeclared-oversize':
                del response.headers['Content-Length']
        return response

    https.state.transform = transform
    with pytest.raises(CloudError) as error:
        https.remote.op.read_operator_metadata('migration-namespaces')
    assert 'secret-reflection' not in str(error.value)
    assert TOKEN not in str(error.value)
    assert len(https.state.requests) == 1


@pytest.mark.parametrize('failure', [TimeoutError('secret-reflection'), urllib.error.URLError('secret-reflection'),
                                   urllib.error.HTTPError(URL, 403, 'secret-reflection', {}, io.BytesIO(b'secret'))])
def test_network_and_http_errors_are_bounded_safe_and_have_no_fallback(https, failure):
    https.state.failure = failure
    with pytest.raises(CloudError) as error:
        https.remote.op.read_operator_metadata('migration-namespaces')
    assert 'secret-reflection' not in str(error.value)
    assert TOKEN not in str(error.value)
    assert len(https.state.requests) == 1


def test_wrong_auth_real_worker_rejects_without_database_read(https):
    https.state.authorization = 'Bearer wrong-token'
    https.remote.events.clear()
    with pytest.raises(CloudError):
        https.remote.op.read_operator_metadata('migration-namespaces')
    assert not any(event[0] == 'sqlite' for event in https.remote.events)


@pytest.mark.parametrize('operation,arguments', [('SELECT * FROM review_subjects', {}),
                                               ('migration-namespaces', {'database': 'other'})])
def test_sql_or_scope_injection_rejects_before_https(https, operation, arguments):
    with pytest.raises(ValueError):
        https.remote.op.metadata_readback.read(operation, arguments)
    assert https.state.requests == []


@pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
def test_real_urllib_redirect_handler_never_forwards_bearer(remote, monkeypatch, status):  # noqa: F811
    remote.op.config['storefront_origin'] = ORIGIN
    remote.op.metadata_readback = MetadataReadback(remote.op, remote.path, remote.digest, readback_origin=ORIGIN)
    remote.op.private = lambda *_: pytest.fail('redirect must not fall back')
    calls = []
    monkeypatch.setenv('https_proxy', 'http://untrusted.proxy.test:1234')

    def https_open(_handler, request):
        calls.append(request)
        assert not request.has_proxy()
        headers = Message()
        headers['Location'] = 'https://evil.test/steal'
        response = urllib.response.addinfourl(io.BytesIO(b''), headers, request.full_url, status)
        response.msg = 'Redirect'
        return response

    monkeypatch.setattr(urllib.request.HTTPSHandler, 'https_open', https_open)
    with pytest.raises(CloudError, match='redirect refused'):
        remote.op.read_operator_metadata('migration-namespaces')
    assert len(calls) == 1
    assert calls[0].full_url == URL


def test_default_private_binding_transport_is_unchanged(remote, monkeypatch):  # noqa: F811
    monkeypatch.setattr(transport.urllib.request, 'build_opener', lambda *_: pytest.fail('default must not use HTTPS'))
    remote.op.read_operator_metadata('migration-namespaces')
    assert any(event[0] == 'private' for event in remote.events)


@pytest.mark.parametrize('token', ['', 'x' * 31, 'x' * 513, 'x' * 32 + '\n', 'x' * 32 + ' '])
def test_invalid_authentication_never_constructs_http_opener(monkeypatch, token):
    monkeypatch.setattr(transport.urllib.request, 'build_opener', lambda *_: pytest.fail('must not send token'))
    with pytest.raises(ValueError, match='authentication'):
        transport.read_https(ORIGIN, {'operation': 'migration-namespaces', 'arguments': {}}, token)


def test_oversized_request_never_constructs_http_opener(monkeypatch):
    monkeypatch.setattr(transport.urllib.request, 'build_opener', lambda *_: pytest.fail('must not send request'))
    with pytest.raises(ValueError, match='request exceeds'):
        transport.read_https(ORIGIN, {'operation': 'review-subject',
                                     'arguments': {'subject_id': 'shop', 'canonical_path': '/' + 'a' * 4096}}, TOKEN)
