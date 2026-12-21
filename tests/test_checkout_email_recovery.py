"""Combined admission/Customer/Session authority, using synthetic transports only."""

import asyncio
import json
import sqlite3
import sys
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from test_creation_attempts import backend as backend
from test_invoice_snapshot import policy

from cartray.attempts import AttemptLedger
from cartray.canonical import CanonicalItem, projection_metadata
from cartray.catalogue import Catalogue
from cartray.checkout import CheckoutService
from cartray.checkout_email_policy import CheckoutEmailPolicy
from cartray.errors import CheckoutInProgress, CheckoutRecoveryRequired, IdempotencyConflict
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRedirect, CheckoutRequest, CheckoutSpec
from cartray.store import CUSTOMER_SCHEMA
from cartray.stripe import (
    CheckoutMetadataSealer,
    CheckoutMetadataVerifier,
    StripeApiClient,
    StripeApiError,
    StripeCheckoutGateway,
    _checkout_session_form,
)

run = asyncio.run
ALLOW = CheckoutEmailPolicy('allow', domains=('example.com',))


class Signer:
    async def sign(self, payload):
        return bytes(64)


class Verifier:
    async def verify(self, payload, signature):
        return signature == bytes(64)


class Transport:
    def __init__(self, product, *, lose_customer=False, lose_session=False, lose_seal=False, mismatch=False,
                 customer_status=200):
        self.product = product
        self.lose_customer, self.lose_session, self.lose_seal = lose_customer, lose_session, lose_seal
        self.mismatch = mismatch
        self.customer_status = customer_status
        self.calls = []
        self.customer = None
        self.raw = None

    async def request(self, method, path, *, headers, body=None):
        form = {k: v[0] for k, v in parse_qs(body or '').items()}
        self.calls.append((method, path, dict(headers), form))
        if path == '/v1/customers' and method == 'POST':
            if self.customer_status != 200:
                return self.customer_status, {'error': {'message': 'synthetic provider failure'}}
            self.customer = {'id': 'cus_synthetic', 'email': form['email']}
            if self.lose_customer:
                self.lose_customer = False
                raise TimeoutError('Customer response lost after creation')
            return 200, dict(self.customer)
        if path == '/v1/customers/cus_synthetic' and method == 'GET':
            return 200, dict(self.customer)
        if path == '/v1/checkout/sessions' and method == 'POST':
            invoice = form.get('invoice_creation[enabled]') == 'true'
            data = {'custom_fields': [
                {'name': form[f'invoice_creation[invoice_data][custom_fields][{i}][name]'],
                 'value': form[f'invoice_creation[invoice_data][custom_fields][{i}][value]']} for i in range(2)
            ], 'footer': form.get('invoice_creation[invoice_data][footer]'),
                'rendering_options': {'amount_tax_display': 'include_inclusive_tax'}} if invoice else {}
            self.raw = {'id': 'cs_test_email', 'url': 'https://checkout.stripe.com/c/pay/email',
                'livemode': False, 'mode': 'payment', 'status': 'open', 'payment_status': 'unpaid',
                'payment_intent': None, 'currency': 'aud', 'amount_total': self.product.price.amount_minor,
                'customer': 'cus_other' if self.mismatch else form['customer'],
                'customer_details': {'email': self.customer['email']},
                'customer_creation': 'if_required',
                'billing_address_collection': form.get('billing_address_collection'),
                'invoice_creation': {'enabled': invoice, 'invoice_data': data},
                'client_reference_id': form['client_reference_id'],
                'metadata': {'cartray_attempt_nonce': form['metadata[cartray_attempt_nonce]']},
                'success_url': form['success_url'], 'cancel_url': form['cancel_url']}
            if self.lose_session:
                self.lose_session = False
                raise TimeoutError('Session response lost after creation')
            return 200, dict(self.raw)
        if path.startswith('/v1/checkout/sessions/cs_test_email/line_items'):
            return 200, {'data': [{'id': 'li_email', 'quantity': 1, 'currency': 'aud', 'taxes': [],
                'price': {'id': self.product.price.stripe_price_id, 'unit_amount': self.product.price.amount_minor,
                          'currency': 'aud', 'tax_behavior': 'inclusive'}}], 'has_more': False}
        if path == '/v1/checkout/sessions/cs_test_email' and method == 'POST':
            if self.lose_seal:
                self.lose_seal = False
                raise TimeoutError('sealing interrupted')
            self.raw['metadata'].update({k[9:-1]: v for k, v in form.items()})
            return 200, dict(self.raw)
        if path == '/v1/checkout/sessions/cs_test_email' and method == 'GET':
            return 200, dict(self.raw)
        raise AssertionError((method, path))

    def posts(self, path):
        return [call for call in self.calls if call[:2] == ('POST', path)]


def setup(backend, catalogue, product='TEST-TEMPLATE', *, invoice=False, **transport_options):
    transport = Transport(catalogue.product(product), **transport_options)
    gateway = StripeCheckoutGateway(StripeApiClient('rk_test_synthetic', transport),
        CheckoutMetadataSealer('test', 'synthetic', Signer()),
        CheckoutMetadataVerifier('test', {'synthetic': Verifier()}))
    service = CheckoutService(catalogue, backend[0], gateway, email_policy=ALLOW,
                              invoice_policy=policy() if invoice else None)
    request = CheckoutRequest('email-recovery', catalogue.version, (CanonicalItem(product, 1),), email='a@example.com')
    return service, request, transport


def test_customer_loss_replays_identical_request_before_session_freeze(backend, fixture_catalogue, monkeypatch):
    monkeypatch.setattr('time.time', lambda: 1000000)
    service, request, transport = setup(backend, fixture_catalogue, lose_customer=True)
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_retryable_pre_submission'):
        run(service.checkout(request))
    conn = backend[1]
    for table in ('orders', 'checkout_sessions', 'checkout_customer_preparations'):
        assert conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 1
    assert conn.execute('SELECT count(*) FROM checkout_creation_attempts').fetchone()[0] == 0
    result = run(service.checkout(request))
    assert result.session_id == 'cs_test_email'
    first, second = transport.posts('/v1/customers')
    assert first[2]['Idempotency-Key'] == second[2]['Idempotency-Key']
    assert first[3] == second[3] == {'email': 'a@example.com'}
    frozen = json.loads(conn.execute('SELECT spec_json FROM checkout_creation_attempts').fetchone()[0])
    assert frozen['spec']['customer_id'] == 'cus_synthetic'
    assert 'bind_customer' not in frozen['spec']
    assert len(transport.posts('/v1/checkout/sessions')) == 1


@pytest.mark.parametrize('status', [500, 502, 503])
def test_customer_server_error_requires_reconciliation_with_original_preparation(backend, fixture_catalogue, status):
    service, request, transport = setup(backend, fixture_catalogue, customer_status=status)
    for _ in range(2):
        with pytest.raises(CheckoutRecoveryRequired, match='checkout_outcome_unresolved') as caught:
            run(service.checkout(request))
        assert caught.value.attempt_state == 'prepared'
        assert caught.value.retryable is False
        assert caught.value.retry_after_seconds is None
        assert isinstance(caught.value.__cause__, StripeApiError)
        assert caught.value.__cause__.status == status
    first, second = transport.posts('/v1/customers')
    assert first[2]['Idempotency-Key'] == second[2]['Idempotency-Key']
    assert first[3] == second[3] == {'email': 'a@example.com'}
    for table in ('orders', 'checkout_sessions', 'checkout_customer_preparations'):
        assert backend[1].execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 1
    for table in ('checkout_customer_bindings', 'checkout_creation_attempts'):
        assert backend[1].execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
    assert not transport.posts('/v1/checkout/sessions')


def test_lost_customer_then_server_error_preserves_identity_on_denied_email(
        backend, fixture_catalogue, monkeypatch):
    from unittest.mock import AsyncMock

    from test_worker import STORE_ENV, FramedTestClient

    from cartray.worker import create_app

    service, request, transport = setup(backend, fixture_catalogue, lose_customer=True)
    request = replace(request, checkout_request_id='checkout_' + 'c' * 32)

    async def factory(_env):
        return service

    client = FramedTestClient(create_app(factory), env=STORE_ENV)
    payload = {'checkout_request_id': request.checkout_request_id,
               'manifest_version': request.manifest_version,
               'items': [{'product_key': item.product_key, 'quantity': item.quantity} for item in request.items]}

    def submit(address):
        status, _headers, body = client.request('POST', '/checkout',
            json_data={**payload, 'email': address}, headers={'cf-connecting-ip': '192.0.2.1'})
        return status, json.loads(body)

    status, body = submit(request.email)
    assert status == 503
    assert body['code'] == 'checkout_retryable_pre_submission'
    conn = backend[1]
    original_order = tuple(conn.execute('SELECT * FROM orders').fetchone())
    original_preparation = tuple(conn.execute('SELECT * FROM checkout_customer_preparations').fetchone())
    order_id = conn.execute('SELECT order_id FROM orders').fetchone()[0]

    # Scripted transport outcomes qualify classification, not provider replay behavior.
    transport.customer_status = 500
    status, body = submit(request.email)
    assert status == 409
    assert body == {'code': 'checkout_outcome_unresolved', 'attempt_state': 'prepared',
                    'preserve_attempt': True, 'retryable': False}
    assert len(transport.posts('/v1/customers')) == 2
    assert not transport.posts('/v1/checkout/sessions')
    assert conn.execute('SELECT count(*) FROM checkout_creation_attempts').fetchone()[0] == 0

    before = list(transport.calls)
    lookup = AsyncMock(wraps=service.store.find_order_by_request)
    with monkeypatch.context() as patch:
        patch.setattr(service.store, 'find_order_by_request', lookup)
        status, body = submit('outside@outside.invalid')
    assert status == 409
    assert body['code'] == 'idempotency_conflict', 'existing admission is not a fresh email_admission refusal'
    assert body['preserve_attempt'] is True
    assert body['retryable'] is False
    lookup.assert_not_called()
    assert transport.calls == before
    assert tuple(conn.execute('SELECT * FROM orders').fetchone()) == original_order
    assert tuple(conn.execute('SELECT * FROM checkout_customer_preparations').fetchone()) == original_preparation
    assert conn.execute('SELECT count(*) FROM orders').fetchone()[0] == 1
    assert conn.execute('SELECT count(*) FROM checkout_sessions').fetchone()[0] == 1

    transport.customer_status = 200
    status, body = submit(request.email)
    assert status == 201
    assert body['session_id'] == 'cs_test_email'
    customer_posts = transport.posts('/v1/customers')
    assert len(customer_posts) == 3
    assert all(call[2]['Idempotency-Key'] == customer_posts[0][2]['Idempotency-Key'] for call in customer_posts)
    assert all(call[3] == {'email': request.email} for call in customer_posts)
    assert len(transport.posts('/v1/checkout/sessions')) == 1
    assert conn.execute('SELECT order_id FROM checkout_creation_attempts').fetchone()[0] == order_id
    assert tuple(conn.execute('SELECT * FROM orders').fetchone()) == original_order
    assert tuple(conn.execute('SELECT * FROM checkout_customer_preparations').fetchone()) == original_preparation


def test_customer_rate_limit_retains_bounded_identical_retry(backend, fixture_catalogue):
    service, request, transport = setup(backend, fixture_catalogue, customer_status=429)
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_retryable_pre_submission') as caught:
        run(service.checkout(request))
    assert caught.value.retryable is True
    transport.customer_status = 200
    assert run(service.checkout(request)).session_id == 'cs_test_email'
    first, second = transport.posts('/v1/customers')
    assert first[2]['Idempotency-Key'] == second[2]['Idempotency-Key']
    assert first[3] == second[3]


@pytest.mark.parametrize('status', [429, 500, 502, 503])
@pytest.mark.parametrize('body_kind', ['html', 'empty', 'null', 'array'])
def test_customer_worker_http_errors_preserve_recovery_authority(
        backend, fixture_catalogue, monkeypatch, status, body_kind):
    from cartray.workers_transport import WorkersFetchTransport

    calls = []

    async def json_body():
        if body_kind in {'html', 'empty'}:
            raise ValueError('non-JSON response')
        return None if body_kind == 'null' else []

    async def fetch(url, **kwargs):
        assert url == 'https://api.stripe.com/v1/customers'
        calls.append(kwargs)
        return SimpleNamespace(status=status, json=json_body)

    monkeypatch.setitem(sys.modules, 'workers', SimpleNamespace(fetch=fetch))
    service, request, _transport = setup(backend, fixture_catalogue)
    client = replace(service.gateway.client, transport=WorkersFetchTransport())
    service.gateway = replace(service.gateway, client=client)
    code = 'checkout_retryable_pre_submission' if status == 429 else 'checkout_outcome_unresolved'
    for _ in range(2):
        with pytest.raises(CheckoutRecoveryRequired, match=code) as caught:
            run(service.checkout(request))
        assert caught.value.attempt_state == 'prepared'
        assert caught.value.retryable is (status == 429)
        assert caught.value.retry_after_seconds == (2 if status == 429 else None)
    assert calls[0]['body'] == calls[1]['body']
    assert calls[0]['headers']['Idempotency-Key'] == calls[1]['headers']['Idempotency-Key']
    assert backend[1].execute('SELECT count(*) FROM checkout_customer_preparations').fetchone()[0] == 1
    assert backend[1].execute('SELECT count(*) FROM checkout_creation_attempts').fetchone()[0] == 0


@pytest.mark.parametrize('elapsed,allowed', [(23*3600-1, True), (23*3600, False), (24*3600, False), (-1, False)])
def test_customer_replay_uses_original_cutoff_not_retry_time(backend, fixture_catalogue, monkeypatch, elapsed, allowed):
    now = [1000000]
    monkeypatch.setattr('time.time', lambda: now[0])
    service, request, transport = setup(backend, fixture_catalogue, lose_customer=True)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    now[0] += elapsed
    if allowed:
        run(service.checkout(request))
    else:
        with pytest.raises(CheckoutRecoveryRequired, match='checkout_binding_conflict'):
            run(service.checkout(request))
    assert len(transport.posts('/v1/customers')) == (2 if allowed else 1)
    assert backend[1].execute('SELECT prepared_at FROM checkout_customer_preparations').fetchone()[0] == 1000000


@pytest.mark.parametrize('boundary', ['customer', 'session'])
@pytest.mark.parametrize('change', ['price', 'policy', 'invoice'])
def test_current_authorization_prevents_fresh_work_on_retry(backend, fixture_catalogue, boundary, change, monkeypatch):
    service, request, transport = setup(backend, fixture_catalogue, lose_customer=boundary == 'customer', invoice=True)
    if boundary == 'session':
        async def fail_before_transport(*args):
            raise TimeoutError('before Session transport')
        monkeypatch.setattr(type(service.gateway), 'submit_create', fail_before_transport)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    before = len(transport.calls)
    preflights = []

    async def observe_preflight(*args):
        preflights.append(args)

    service.invoice_preflight = observe_preflight
    if change == 'price':
        product = fixture_catalogue.product('TEST-TEMPLATE')
        service.catalogue = Catalogue('sha256:changed', {**fixture_catalogue.products,
            'TEST-TEMPLATE': replace(product, price=replace(product.price, amount_minor=product.price.amount_minor+1))})
    elif change == 'policy':
        service.email_policy = CheckoutEmailPolicy('deny', domains=('example.com',))
    else:
        async def reject(*args):
            from cartray.errors import CheckoutValidationError
            raise CheckoutValidationError('recorded invoice policy rejected')
        service.invoice_preflight = reject
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_authorization_blocked') as caught:
        run(service.checkout(request))
    assert caught.value.retryable is False
    assert len(transport.calls) == before
    assert preflights == []


def test_unknown_session_never_replays_customer_or_session(backend, fixture_catalogue):
    service, request, transport = setup(backend, fixture_catalogue, lose_session=True)
    for _ in range(2):
        with pytest.raises(CheckoutRecoveryRequired, match='checkout_outcome_unresolved'):
            run(service.checkout(request))
    assert len(transport.posts('/v1/customers')) == len(transport.posts('/v1/checkout/sessions')) == 1
    assert backend[1].execute('SELECT phase FROM checkout_creation_attempts').fetchone()[0] == 'submission_unknown'


@pytest.mark.parametrize('product,invoice', [('TEST-TEMPLATE', False), ('TEST-TEMPLATE', True), ('TEST-FREE', False)])
@pytest.mark.parametrize('issued', [False, True])
def test_known_session_recovers_without_current_prices_or_admission(
        backend, fixture_catalogue, monkeypatch, product, invoice, issued):
    now = [1000000]
    monkeypatch.setattr('time.time', lambda: now[0])
    service, request, transport = setup(backend, fixture_catalogue, product, invoice=invoice, lose_seal=not issued)
    if issued:
        run(service.checkout(request))
    else:
        with pytest.raises(CheckoutRecoveryRequired, match='checkout_resume_pending'):
            run(service.checkout(request))
    service.catalogue = Catalogue('sha256:removed', {})
    service.email_policy = CheckoutEmailPolicy('deny', domains=('example.com',))
    now[0] += 24 * 3600
    assert run(service.checkout(request)).session_id == 'cs_test_email'
    assert len(transport.posts('/v1/customers')) == len(transport.posts('/v1/checkout/sessions')) == 1
    form = transport.posts('/v1/checkout/sessions')[0][3]
    assert form['customer'] == 'cus_synthetic'
    assert 'customer_email' not in form and 'customer_creation' not in form
    if invoice:
        assert form['customer_update[address]'] == 'auto'
        assert form['invoice_creation[enabled]'] == 'true'


def test_session_checkpoint_precedes_customer_mismatch_rejection(backend, fixture_catalogue):
    service, request, transport = setup(backend, fixture_catalogue, mismatch=True)
    for _ in range(2):
        with pytest.raises(CheckoutRecoveryRequired, match='checkout_binding_conflict'):
            run(service.checkout(request))
    row = backend[1].execute('SELECT phase,session_id FROM checkout_creation_attempts').fetchone()
    assert tuple(row) == ('session_known', 'cs_test_email')
    assert backend[1].execute('SELECT external_session_id FROM checkout_sessions').fetchone()[0] == 'cs_test_email'
    assert len(transport.posts('/v1/checkout/sessions')) == 1


@pytest.mark.parametrize('change', ['id', 'email', 'deleted'])
def test_changed_customer_blocks_prepared_session(backend, fixture_catalogue, monkeypatch, change):
    service, request, transport = setup(backend, fixture_catalogue)
    async def fail_before_transport(*args):
        raise TimeoutError('prepared Session interrupted')
    monkeypatch.setattr(type(service.gateway), 'submit_create', fail_before_transport)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    transport.customer[change] = {'id': 'cus_other', 'email': 'other@example.com', 'deleted': True}[change]
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_binding_conflict'):
        run(service.checkout(request))
    assert not transport.posts('/v1/checkout/sessions')


def test_marker_insert_failure_rolls_back_admitted_order_and_shell(backend, fixture_catalogue):
    store, conn = backend
    conn.executescript("""CREATE TRIGGER fail_customer_marker BEFORE INSERT ON checkout_customer_preparations
        BEGIN SELECT RAISE(ABORT, 'synthetic marker failure'); END;""")
    service, request, transport = setup(backend, fixture_catalogue)
    with pytest.raises(Exception):
        run(service.checkout(request))
    for table in ('orders', 'order_items', 'checkout_sessions', 'checkout_customer_preparations', 'outbox'):
        assert conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
    assert transport.calls == []


@pytest.mark.parametrize('already_attached', [False, True])
def test_customer_marker_cannot_use_no_ledger_attachment(backend, fixture_catalogue, already_attached):
    service, request, transport = setup(backend, fixture_catalogue, lose_customer=True)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    order_id = backend[1].execute('SELECT order_id FROM orders').fetchone()[0]
    if already_attached:
        backend[1].execute("UPDATE checkout_sessions SET state='redirect_issued', "
                          "external_session_id='cs_test_bypass', "
                          "redirect_url='https://checkout.stripe.com/bypass'")
        backend[1].commit()
    with pytest.raises(CheckoutInProgress):
        run(backend[0].attach_redirect(order_id, CheckoutRedirect('cs_test_bypass', 'https://checkout.stripe.com/bypass')))
    assert backend[1].execute('SELECT external_session_id FROM checkout_sessions').fetchone()[0] == (
        'cs_test_bypass' if already_attached else None)
    for table in ('checkout_customer_preparations',):
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            backend[1].execute(f'UPDATE {table} SET prepared_at=0')


def test_conditional_session_preparation_loser_reloads_winner(backend, fixture_catalogue):
    store, conn = backend
    service = CheckoutService(fixture_catalogue, store, FakePaymentGateway(), email_policy=ALLOW)
    request = CheckoutRequest('race-preparation', fixture_catalogue.version, (CanonicalItem('TEST-FREE', 1),),
                              email='a@example.com')
    order = replace(service._reconstruct_order(request), email_admission_json=ALLOW.admit(request.email))
    marker = service.gateway.prepare_customer(order.order_id, order.email_admission_json)
    run(store.start_or_load(order, nonce='original', customer_preparation=marker))
    ledger = AttemptLedger(store)
    run(ledger.bind_customer(order, 'cus_synthetic'))
    spec = CheckoutSpec(order.order_id, 'unallocated', tuple((i.stripe_price_id, i.quantity) for i in order.items),
        'https://store.invalid/success', 'https://store.invalid/cancel', projection_metadata(order_id=order.order_id,
        catalogue_version=order.manifest_version, items=request.items, nonce='original'),
        email_admission_json=order.email_admission_json, customer_id='cus_synthetic')
    preparations = [service._prepare_session(order, spec) for _ in range(2)]
    first = run(ledger.prepare_customer_session(order, preparations[0], now=100))
    loser = run(ledger.prepare_customer_session(order, preparations[1], now=101))
    assert first['attempt_id'] == loser['attempt_id'] == preparations[0].attempt_id
    assert conn.execute('SELECT count(*) FROM checkout_creation_attempts').fetchone()[0] == 1
    assert json.loads(first['spec_json'])['spec']['customer_id'] == 'cus_synthetic'
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE checkout_customer_bindings SET customer_id='cus_other'")


def test_customer_schema_matches_additive_migration_and_14_is_unchanged():
    from hashlib import sha256
    migrations = Path(__file__).parents[1] / 'migrations'
    migration = (migrations / '0015_checkout_email_admission.sql').read_text()
    assert CUSTOMER_SCHEMA.replace(' IF NOT EXISTS', '').strip() == migration.split(';', 1)[1].strip()
    assert sha256((migrations / '0014_checkout_creation_attempts.sql').read_bytes()).hexdigest() == (
        'ddaac14f96ee4323183cc8ff890a9daf2f069a2d9e67048b1d31db14947a0073')


def test_scalar_customer_form_is_frozen_and_has_no_callback():
    from test_stripe import invoice_contract_spec
    spec = replace(invoice_contract_spec(), email_admission_json=ALLOW.admit('a@example.com'), customer_id='cus_bound')
    assert not any(callable(value) for value in asdict(spec).values())
    assert _checkout_session_form(spec)['customer'] == 'cus_bound'


def test_concurrent_customer_resolution_freezes_one_winning_session(backend, fixture_catalogue, monkeypatch):
    async def exercise():
        first_entered, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        if hasattr(backend[0], 'database'):
            database = backend[0].database
            execute = database._execute_sql
            statement_lock = asyncio.Lock()

            async def serialized_statement(sql, params):
                # MockD1 uses worker threads on one SQLite connection; real D1 serializes statements.
                async with statement_lock:
                    return await execute(sql, params)

            monkeypatch.setattr(database, '_execute_sql', serialized_statement)

        class PausedGateway(FakePaymentGateway):
            resolutions = 0

            async def resolve_customer(self, order, preparation, customer_id):
                if customer_id is None:
                    self.resolutions += 1
                    first_entered.set()
                    if self.resolutions == 2:
                        entered.set()
                    await release.wait()
                return 'cus_shared'

        gateway = PausedGateway()
        services = [CheckoutService(fixture_catalogue, backend[0], gateway, email_policy=ALLOW) for _ in range(2)]
        request = CheckoutRequest('same-admitted-request', fixture_catalogue.version,
                                  (CanonicalItem('TEST-FREE', 1),), email='a@example.com')
        tasks = [asyncio.create_task(services[0].checkout(request))]
        await asyncio.wait_for(first_entered.wait(), 2)
        tasks.append(asyncio.create_task(services[1].checkout(request)))
        try:
            await asyncio.wait_for(entered.wait(), 2)
        finally:
            release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert any(isinstance(result, CheckoutRedirect) for result in results), results
        assert all(isinstance(result, (CheckoutRedirect, CheckoutRecoveryRequired)) for result in results), results
        assert len(gateway.requests) == 1
        result = await services[0].checkout(request)
        assert result == next(value for value in results if isinstance(value, CheckoutRedirect))
        assert backend[1].execute('SELECT count(*) FROM orders').fetchone()[0] == 1
        assert backend[1].execute('SELECT count(*) FROM checkout_customer_preparations').fetchone()[0] == 1
        assert backend[1].execute('SELECT count(*) FROM checkout_creation_attempts').fetchone()[0] == 1
    run(exercise())


def test_customer_binding_ack_loss_reloads_without_another_customer_post(backend, fixture_catalogue, monkeypatch):
    service, request, transport = setup(backend, fixture_catalogue)
    write = AttemptLedger._write
    fail = [True]

    async def lose_ack(self, sql, *args):
        changed = await write(self, sql, *args)
        if fail[0] and 'INSERT OR IGNORE INTO checkout_customer_bindings' in sql:
            fail[0] = False
            raise TimeoutError('binding committed, acknowledgement lost')
        return changed

    monkeypatch.setattr(AttemptLedger, '_write', lose_ack)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    run(service.checkout(request))
    assert len(transport.posts('/v1/customers')) == len(transport.posts('/v1/checkout/sessions')) == 1


def test_customer_reply_reauthorization_precedes_session_preparation(backend, fixture_catalogue):
    service, request, transport = setup(backend, fixture_catalogue)
    original = transport.request

    async def changed_after_customer(method, path, **kwargs):
        result = await original(method, path, **kwargs)
        if path == '/v1/customers' and method == 'POST':
            service.email_policy = CheckoutEmailPolicy('deny', domains=('example.com',))
        return result

    transport.request = changed_after_customer
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_authorization_blocked'):
        run(service.checkout(request))
    assert not transport.posts('/v1/checkout/sessions')
    assert backend[1].execute('SELECT count(*) FROM checkout_creation_attempts').fetchone()[0] == 0
    assert backend[1].execute('SELECT customer_id FROM checkout_customer_bindings').fetchone()[0] == 'cus_synthetic'


def test_session_preparation_ack_loss_adopts_exact_winner(backend, fixture_catalogue, monkeypatch):
    service, request, transport = setup(backend, fixture_catalogue)
    write = AttemptLedger._write
    fail = [True]

    async def lose_ack(self, sql, *args):
        changed = await write(self, sql, *args)
        if fail[0] and 'INSERT INTO checkout_creation_attempts' in sql:
            fail[0] = False
            raise TimeoutError('Session preparation committed, acknowledgement lost')
        return changed

    monkeypatch.setattr(AttemptLedger, '_write', lose_ack)
    run(service.checkout(request))
    attempt = backend[1].execute('SELECT * FROM checkout_creation_attempts').fetchone()
    assert transport.posts('/v1/checkout/sessions')[0][2]['Idempotency-Key'] == attempt['idempotency_key']
    assert len(transport.posts('/v1/checkout/sessions')) == 1


def test_positive_customer_marker_does_not_adopt_session_without_ledger(backend, fixture_catalogue):
    service, request, transport = setup(backend, fixture_catalogue, lose_customer=True)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    backend[1].execute("UPDATE checkout_sessions SET state='session_created', external_session_id='cs_test_historical'")
    backend[1].commit()
    calls = len(transport.calls)
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_binding_conflict'):
        run(service.checkout(request))
    assert len(transport.calls) == calls


def test_preflight_cannot_change_admission_then_dispatch_customer(backend, fixture_catalogue):
    service, request, transport = setup(backend, fixture_catalogue, invoice=True)
    calls = []

    async def preflight(*args):
        calls.append(args)
        if len(calls) == 2:
            service.email_policy = CheckoutEmailPolicy('deny', domains=('example.com',))

    service.invoice_preflight = preflight
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_authorization_blocked'):
        run(service.checkout(request))
    assert len(calls) == 2
    assert transport.calls == []


def test_committed_order_ack_loss_retains_original_customer_marker(backend, fixture_catalogue, monkeypatch):
    service, request, transport = setup(backend, fixture_catalogue)
    start = backend[0].start_or_load
    fail = [True]

    async def lose_ack(*args, **kwargs):
        result = await start(*args, **kwargs)
        if fail[0]:
            fail[0] = False
            raise TimeoutError('order, shell and Customer marker committed, acknowledgement lost')
        return result

    monkeypatch.setattr(backend[0], 'start_or_load', lose_ack)
    with pytest.raises(TimeoutError):
        run(service.checkout(request))
    original = tuple(backend[1].execute('SELECT * FROM checkout_customer_preparations').fetchone())
    assert transport.calls == []
    run(service.checkout(request))
    assert tuple(backend[1].execute('SELECT * FROM checkout_customer_preparations').fetchone()) == original
    assert len(transport.posts('/v1/customers')) == 1


def test_bound_customer_survives_cutoff_without_reposting_customer(backend, fixture_catalogue, monkeypatch):
    now = [1000000]
    monkeypatch.setattr('time.time', lambda: now[0])
    service, request, transport = setup(backend, fixture_catalogue)
    submit = type(service.gateway).submit_create

    async def fail_before_transport(*args):
        raise TimeoutError('Session not submitted')

    monkeypatch.setattr(type(service.gateway), 'submit_create', fail_before_transport)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    now[0] += 24 * 3600
    monkeypatch.setattr(type(service.gateway), 'submit_create', submit)
    run(service.checkout(request))
    assert len(transport.posts('/v1/customers')) == 1
    assert len(transport.posts('/v1/checkout/sessions')) == 1


def test_default_off_creates_no_customer_marker_or_binding(backend, fixture_catalogue):
    service = CheckoutService(fixture_catalogue, backend[0], FakePaymentGateway())
    request = CheckoutRequest('disabled-email', fixture_catalogue.version, (CanonicalItem('TEST-FREE', 1),))
    run(service.checkout(request))
    for table in ('checkout_customer_preparations', 'checkout_customer_bindings'):
        assert backend[1].execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0


@pytest.mark.parametrize('enabled', [False, True])
def test_omitted_email_resumes_frozen_admission_without_changing_customer(backend, fixture_catalogue, enabled):
    service, request, transport = setup(backend, fixture_catalogue, lose_customer=True)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    if not enabled:
        service.email_policy = None
    run(service.checkout(replace(request, email=None)))
    posts = transport.posts('/v1/customers')
    assert posts[0][2]['Idempotency-Key'] == posts[1][2]['Idempotency-Key']
    assert posts[0][3] == posts[1][3] == {'email': 'a@example.com'}
    assert run(service.checkout(replace(request, email=None))).session_id == 'cs_test_email'
    with pytest.raises(IdempotencyConflict):
        run(service.checkout(replace(request, email='other@example.com')))
    service.email_policy = CheckoutEmailPolicy('deny', domains=('example.com',))
    before = len(transport.calls)
    assert run(service.checkout(replace(request, email=None))).session_id == 'cs_test_email'
    assert len(transport.calls) == before


@pytest.mark.parametrize('entrypoint', ['known', 'sweep'])
@pytest.mark.parametrize('email_value', ['a@example.com', 'outside@outside.invalid', None])
@pytest.mark.parametrize('product', ['TEST-TEMPLATE', 'TEST-FREE'])
def test_reconciliation_enforces_admission_before_confirmation(
    backend, fixture_catalogue, entrypoint, email_value, product,
):
    import time

    from cartray.errors import SettlementInconsistency
    from cartray.reconciliation import StripeReconciliationService
    from cartray.stripe import StripeCheckoutSessionRetriever

    service, request, transport = setup(backend, fixture_catalogue, product)
    run(service.checkout(request))
    transport.raw.update(status='complete', payment_status='no_payment_required' if product == 'TEST-FREE' else 'paid',
                         customer_details={'email': email_value})
    order_id = backend[1].execute('SELECT order_id FROM orders').fetchone()[0]
    reconciler = StripeReconciliationService(backend[0], StripeCheckoutSessionRetriever(service.gateway.client),
                                             service.gateway.projection_verifier)
    now = int(time.time()) + 4000
    allowed = email_value == 'a@example.com'
    if entrypoint == 'known':
        if allowed:
            run(reconciler.reconcile_known(order_id, 'cs_test_email', now=now))
        else:
            with pytest.raises(SettlementInconsistency, match='authoritative email'):
                run(reconciler.reconcile_known(order_id, 'cs_test_email', now=now))
    else:
        result = run(reconciler.reconcile(now=now))
        assert result.claimed == 1
        assert result.confirmed == int(allowed)
        assert result.failures == int(not allowed)
    assert backend[1].execute('SELECT settlement_state FROM checkout_sessions').fetchone()[0] == (
        'confirmed' if allowed else 'pending')
    confirmed = backend[1].execute("SELECT count(*) FROM outbox WHERE event_type='OrderConfirmed'").fetchone()[0]
    assert confirmed == int(allowed)


@pytest.mark.parametrize('error_type', [ValueError, TypeError, KeyError])
def test_invalid_local_preparation_is_not_a_retryable_outage(backend, fixture_catalogue, monkeypatch, error_type):
    service, request, transport = setup(backend, fixture_catalogue)
    async def invalid(*args, **kwargs):
        raise error_type('invalid local preparation')
    monkeypatch.setattr(AttemptLedger, 'prepare_customer_session', invalid)
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_binding_conflict') as error:
        run(service.checkout(request))
    assert error.value.retryable is False
    assert not transport.posts('/v1/checkout/sessions')
