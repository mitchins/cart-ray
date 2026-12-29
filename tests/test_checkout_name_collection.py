"""Native contact-name policy; all Stripe requests use synthetic transports."""

import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode

import pytest
from test_checkout_email_recovery import setup
from test_creation_attempts import backend as backend

from cartray import worker
from cartray.attempts import PreparedAttempt
from cartray.canonical import projection_metadata
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutRecoveryRequired, CheckoutValidationError, SettlementInconsistency
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRequest, CheckoutSpec
from cartray.reconciliation import StripeReconciliationService
from cartray.store import SqliteOrderStore
from cartray.stripe import StripeCheckoutSessionRetriever, _checkout_session_form

run = asyncio.run
NAME_FIELDS = {
    'name_collection[individual][enabled]': 'true',
    'name_collection[individual][optional]': 'false',
}


def native_setup(backend, catalogue, **options):
    service, request, transport = setup(backend, catalogue, **options)
    service.checkout_name_required = True
    original = transport.request

    async def respond(method, path, *, headers, body=None):
        status, raw = await original(method, path, headers=headers, body=body)
        if method == 'POST' and path == '/v1/checkout/sessions':
            form = parse_qs(body)
            if form.get('name_collection[individual][enabled]') == ['true']:
                transport.raw['name_collection'] = {'individual': {'enabled': True, 'optional': False}}
                raw = dict(transport.raw)
        return status, raw

    transport.request = respond
    return service, request, transport


@pytest.mark.parametrize('product', ['TEST-FREE', 'TEST-TEMPLATE'])
@pytest.mark.parametrize('invoice', [False, True])
def test_native_name_collection_preserves_customer_email_and_invoice_policy(
    backend, fixture_catalogue, product, invoice,
):
    service, request, transport = native_setup(backend, fixture_catalogue, product=product, invoice=invoice)
    result = run(service.checkout(request))
    assert result.session_id == 'cs_test_email'
    form = transport.posts('/v1/checkout/sessions')[0][3]
    assert form.items() >= NAME_FIELDS.items()
    assert form['customer'] == 'cus_synthetic'
    assert form['customer_update[name]'] == 'auto'
    assert transport.posts('/v1/customers')[0][3] == {'email': 'a@example.com'}
    assert 'customer_email' not in form and 'customer_creation' not in form
    paid_invoice = invoice and product != 'TEST-FREE'
    assert ('invoice_creation[enabled]' in form) is paid_invoice
    assert ('customer_update[address]' in form) is paid_invoice
    assert ('billing_address_collection' in form) is paid_invoice
    assert not any('business' in key or 'custom_fields' in key and 'invoice' not in key for key in form)
    order_id = backend[1].execute('SELECT order_id FROM orders').fetchone()[0]
    order = run(backend[0].load_order(order_id))
    assert order.checkout_name_required is True
    assert order.subtotal_minor == fixture_catalogue.product(product).price.amount_minor
    service.checkout_name_required = False
    assert run(service.checkout(request)) == result
    assert len(transport.posts('/v1/customers')) == len(transport.posts('/v1/checkout/sessions')) == 1
    with pytest.raises(sqlite3.IntegrityError, match='immutable'):
        backend[1].execute('UPDATE orders SET checkout_name_required=0')


@pytest.mark.parametrize('original_required', [False, True])
def test_customer_response_loss_freezes_policy_before_session_preparation(
    backend, fixture_catalogue, original_required,
):
    service, request, transport = native_setup(backend, fixture_catalogue, product='TEST-FREE', lose_customer=True)
    service.checkout_name_required = original_required
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    service.checkout_name_required = not original_required
    run(service.checkout(request))
    assert transport.posts('/v1/customers')[0][3] == transport.posts('/v1/customers')[1][3]
    form = transport.posts('/v1/checkout/sessions')[0][3]
    assert ('name_collection[individual][enabled]' in form) is original_required
    assert ('customer_update[name]' in form) is original_required
    frozen = json.loads(backend[1].execute('SELECT spec_json FROM checkout_creation_attempts').fetchone()[0])
    assert frozen['spec']['checkout_name_required'] is original_required


@pytest.mark.parametrize('response', [None, {}, {'individual': {'enabled': False, 'optional': False}},
                                    {'individual': {'enabled': True, 'optional': True}}])
def test_known_session_recovery_rejects_missing_or_weakened_name_policy(backend, fixture_catalogue, response):
    service, request, transport = native_setup(backend, fixture_catalogue, product='TEST-FREE', lose_seal=True)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    frozen = backend[1].execute('SELECT spec_json FROM checkout_creation_attempts').fetchone()[0]
    transport.raw['name_collection'] = response
    service.checkout_name_required = False
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    assert len(transport.posts('/v1/checkout/sessions')) == 1
    assert len(transport.posts('/v1/customers')) == 1
    assert backend[1].execute('SELECT spec_json FROM checkout_creation_attempts').fetchone()[0] == frozen


def test_known_session_retains_required_name_policy_after_configuration_disabled(backend, fixture_catalogue):
    service, request, transport = native_setup(backend, fixture_catalogue, product='TEST-FREE', lose_seal=True)
    with pytest.raises(CheckoutRecoveryRequired):
        run(service.checkout(request))
    frozen = backend[1].execute('SELECT spec_json FROM checkout_creation_attempts').fetchone()[0]
    service.checkout_name_required = False
    run(service.checkout(request))
    assert len(transport.posts('/v1/checkout/sessions')) == 1
    assert backend[1].execute('SELECT spec_json FROM checkout_creation_attempts').fetchone()[0] == frozen


def test_unknown_submission_never_reposts_after_policy_change(backend, fixture_catalogue):
    service, request, transport = native_setup(backend, fixture_catalogue, product='TEST-FREE', lose_session=True)
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_outcome_unresolved'):
        run(service.checkout(request))
    frozen = backend[1].execute('SELECT spec_json FROM checkout_creation_attempts').fetchone()[0]
    service.checkout_name_required = False
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_outcome_unresolved'):
        run(service.checkout(request))
    assert len(transport.posts('/v1/customers')) == len(transport.posts('/v1/checkout/sessions')) == 1
    assert backend[1].execute('SELECT spec_json FROM checkout_creation_attempts').fetchone()[0] == frozen


@pytest.mark.parametrize('admitted', [False, True])
def test_named_free_checkout_preserves_admission_and_single_confirmation(backend, fixture_catalogue, admitted):
    service, request, transport = native_setup(backend, fixture_catalogue, product='TEST-FREE')
    run(service.checkout(request))
    transport.raw.update(status='complete', payment_status='no_payment_required', amount_total=0,
        customer_details={'email': 'a@example.com' if admitted else 'outside@outside.invalid',
                          'name': 'Synthetic Learner', 'individual_name': 'Synthetic Learner'})
    order_id = backend[1].execute('SELECT order_id FROM orders').fetchone()[0]
    reconciler = StripeReconciliationService(backend[0], StripeCheckoutSessionRetriever(service.gateway.client),
                                             service.gateway.projection_verifier)
    if admitted:
        for _ in range(2):
            run(reconciler.reconcile_known(order_id, 'cs_test_email', now=int(time.time()) + 4000))
    else:
        with pytest.raises(SettlementInconsistency, match='authoritative email'):
            run(reconciler.reconcile_known(order_id, 'cs_test_email', now=int(time.time()) + 4000))
    assert backend[1].execute('SELECT settlement_state FROM checkout_sessions').fetchone()[0] == (
        'confirmed' if admitted else 'pending')
    confirmed = backend[1].execute("SELECT count(*) FROM outbox WHERE event_type='OrderConfirmed'").fetchone()[0]
    assert confirmed == int(admitted)
    assert len(transport.posts('/v1/customers')) == len(transport.posts('/v1/checkout/sessions')) == 1


def test_name_collection_without_admission_does_not_force_customer_or_invoice(backend, fixture_catalogue):
    gateway = FakePaymentGateway()
    service = CheckoutService(fixture_catalogue, backend[0], gateway, checkout_name_required=True)
    request = CheckoutRequest.from_payload({'checkout_request_id': 'native-name',
        'manifest_version': fixture_catalogue.version, 'items': [{'product_key': 'TEST-FREE', 'quantity': 1}]})
    run(service.checkout(request))
    spec = gateway.requests[0]
    form = _checkout_session_form(spec)
    legacy = _checkout_session_form(replace(spec, checkout_name_required=False))
    assert form == legacy | NAME_FIELDS
    assert urlencode(legacy).encode() == urlencode({k: v for k, v in form.items() if k not in NAME_FIELDS}).encode()
    assert not any('customer' in key or 'invoice' in key or 'billing' in key for key in form)


def test_legacy_preparation_defaults_off_and_policy_tampering_rejected(backend, fixture_catalogue):
    service = CheckoutService(fixture_catalogue, backend[0], FakePaymentGateway())
    request = CheckoutRequest.from_payload({'checkout_request_id': 'legacy-name',
        'manifest_version': fixture_catalogue.version, 'items': [{'product_key': 'TEST-FREE', 'quantity': 1}]})
    order = service._reconstruct_order(request)
    spec = CheckoutSpec(order.order_id, 'unallocated', tuple((i.stripe_price_id, i.quantity) for i in order.items),
        'https://store.invalid/success', 'https://store.invalid/cancel', projection_metadata(order_id=order.order_id,
        catalogue_version=order.manifest_version, items=request.items, nonce='original'))
    prepared = service._prepare_session(order, spec)
    raw = json.loads(prepared.spec_json)
    del raw['spec']['checkout_name_required']
    encoded = json.dumps(raw, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    legacy = replace(prepared, spec_json=encoded, spec_digest=sha256(encoded.encode()).hexdigest())
    legacy.validate_order(order, 'original')
    with pytest.raises(ValueError, match='immutable order'):
        legacy.validate_order(replace(order, checkout_name_required=True), 'original')
    assert isinstance(legacy, PreparedAttempt)


@pytest.mark.parametrize('value', [None, 0, 1, 'true', {}, []])
def test_non_boolean_policy_rejected_before_writes(backend, fixture_catalogue, value):
    before = backend[1].total_changes
    with pytest.raises(CheckoutValidationError, match='checkout_name_required'):
        CheckoutService(fixture_catalogue, backend[0], FakePaymentGateway(), checkout_name_required=value)
    assert backend[1].total_changes == before
    service = CheckoutService(fixture_catalogue, backend[0], FakePaymentGateway())
    request = CheckoutRequest.from_payload({'checkout_request_id': 'strict-name',
        'manifest_version': fixture_catalogue.version, 'items': [{'product_key': 'TEST-FREE', 'quantity': 1}]})
    order = service._reconstruct_order(request)
    with pytest.raises(CheckoutValidationError, match='checkout_name_required'):
        replace(order, checkout_name_required=value)
    with pytest.raises(CheckoutValidationError, match='checkout_name_required'):
        CheckoutSpec('order', 'key', (), 'https://store.invalid/success', 'https://store.invalid/cancel', {},
                     checkout_name_required=value)


@pytest.mark.parametrize('value', [True, False, 1, '', 'TRUE', 'yes', '{}'])
def test_invalid_environment_fails_before_provider_initialization(monkeypatch, value):
    def forbidden(_):
        raise AssertionError('must validate configuration before initializing provider')
    monkeypatch.setattr(worker, '_stripe_client', forbidden)
    with pytest.raises(RuntimeError, match='checkout name configuration unavailable'):
        run(worker.checkout_service_from_environment(SimpleNamespace(CARTRAY_CHECKOUT_NAME_REQUIRED=value)))


def test_browser_cannot_choose_name_policy():
    with pytest.raises(CheckoutValidationError):
        CheckoutRequest.from_payload({'checkout_request_id': 'injected', 'manifest_version': 'v1', 'items': [],
                                      'checkout_name_required': False})


@pytest.mark.parametrize('configured', [None, 'false', 'true'])
def test_valid_environment_selects_native_policy_without_provider_requests(monkeypatch, backend, configured):
    from test_invoice_snapshot import factory_environment

    monkeypatch.setattr(worker, '_require_locked_catalogue', lambda: None)
    monkeypatch.setattr(worker, '_stripe_client', lambda _: SimpleNamespace())
    monkeypatch.setattr(worker, 'WorkersEd25519Signer', lambda _: object())
    monkeypatch.setattr(worker, '_projection_verifiers', lambda _: {})
    monkeypatch.setattr(worker, 'D1OrderStore', lambda _: backend[0])
    env = factory_environment(**({'CARTRAY_CHECKOUT_NAME_REQUIRED': configured} if configured is not None else {}))
    service = run(worker.checkout_service_from_environment(env))
    assert service.checkout_name_required is (configured == 'true')
    assert backend[1].execute('SELECT count(*) FROM orders').fetchone()[0] == 0


@pytest.mark.parametrize('upgrade', ['migration', 'sqlite-open'])
def test_existing_order_defaults_off_and_policy_is_checked_and_immutable(upgrade):
    db = sqlite3.connect(':memory:')
    migrations = Path(__file__).parents[1] / 'migrations'
    for path in sorted(migrations.glob('*.sql')):
        if path.name[:4] <= '0015':
            db.executescript(path.read_text())
    insert = ('INSERT INTO orders (order_id,checkout_request_id,request_fingerprint,manifest_version,'
              'items_digest,currency,subtotal_minor,created_at) VALUES (?,?,?,?,?,?,?,?)')
    db.execute(insert, ('legacy', 'legacy', 'fp', 'v1', 'digest', 'aud', 0, 1))
    db.commit()
    if upgrade == 'migration':
        db.executescript((migrations / '0016_checkout_name_collection.sql').read_text())
    else:
        SqliteOrderStore(db)
    assert db.execute('SELECT checkout_name_required FROM orders').fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError, match='immutable'):
        db.execute('UPDATE orders SET checkout_name_required=1')
    bad_insert = insert.replace('created_at)', 'created_at,checkout_name_required)').replace('?,?,?,?,?,?,?,?',
                                                                                         '?,?,?,?,?,?,?,?,?')
    for invalid in (None, -1, 2, 'true'):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(bad_insert, ('invalid', 'invalid', 'fp', 'v1', 'digest', 'aud', 0, 1, invalid))
    db.close()
