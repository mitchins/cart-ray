import asyncio
import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_checkout import checkout, valid_request

from cartray.attempts import AttemptLedger
from cartray.canonical import CanonicalItem
from cartray.checkout_email_policy import CheckoutEmailPolicy, email
from cartray.errors import CheckoutValidationError, IdempotencyConflict, SettlementInconsistency
from cartray.models import CheckoutRequest
from cartray.settlement import StripeSettlementService


@pytest.mark.parametrize('value', ['a@sub.example.com', 'a@example.com.evil', 'a@examp1e.com',
    'a@EXAMPLE.COM.', 'a@xn--example.com', 'a@éxample.com', 'a@@example.com', 'a..b@example.com',
    'a*@example.com', None, 42])
def test_exact_allow_rejects(value):
    policy = CheckoutEmailPolicy('allow', domains=('example.com',))
    with pytest.raises(CheckoutValidationError):
        policy.admit(value)


def test_normalization_exact_address_and_deny():
    policy = CheckoutEmailPolicy('allow', addresses=('A.B+tag@EXAMPLE.COM',))
    assert json.loads(policy.admit(' A.B+TAG@example.com '))['email'] == 'a.b+tag@example.com'
    for value in ('ab+tag@example.com', 'a.b@example.com'):
        with pytest.raises(CheckoutValidationError):
            policy.admit(value)
    deny = CheckoutEmailPolicy('deny', domains=('example.com',))
    assert deny.admit('a@sub.example.com')
    with pytest.raises(CheckoutValidationError):
        deny.admit('A@EXAMPLE.COM')
    assert email('A.B+tag@EXAMPLE.COM') == 'a.b+tag@example.com'


@pytest.mark.parametrize('raw', ['null', '{}', '{"mode":"allow"}',
    '{"mode":"allow","domains":["*.example.com"]}',
    '{"mode":"allow","mode":"deny","domains":["example.com"]}',
    '{"mode":"allow","domains":"example.com"}',
    '{"mode":"allow","domains":["example.com"],"enabled":true}'])
def test_bad_configuration_fails_closed(raw):
    with pytest.raises(CheckoutValidationError):
        CheckoutEmailPolicy.from_json(raw)


@pytest.mark.parametrize('product', ['TEST-FREE', 'TEST-TEMPLATE'])
def test_admission_immutable_retry_and_tightening(checkout_service, product):
    service, gateway = checkout_service
    service.email_policy = CheckoutEmailPolicy('allow', domains=('example.com',))
    request = replace(valid_request(service.catalogue), items=(CanonicalItem(product, 1),))
    for value in (None, 'a@outside.invalid'):
        rejected = replace(request, email=value)
        with pytest.raises(CheckoutValidationError):
            checkout(service, rejected)
    assert gateway.requests == []
    request = replace(request, email='A@example.com')
    redirect = checkout(service, request)
    assert checkout(service, replace(request, email=' a@EXAMPLE.COM ')) == redirect
    spec = gateway.requests[0]
    order = asyncio.run(service.store.load_order(spec.order_id))
    assert order.email_admission_json == spec.email_admission_json
    changed = replace(request, email='b@example.com')
    with pytest.raises(IdempotencyConflict):
        checkout(service, changed)
    service.email_policy = CheckoutEmailPolicy('deny', domains=('example.com',))
    assert checkout(service, request) == redirect
    assert len(gateway.requests) == 1
    with pytest.raises(sqlite3.IntegrityError):
        service.store.connection.execute('UPDATE orders SET email_admission_json=NULL')


def test_disabled_legacy_and_caller_injection(checkout_service):
    service, gateway = checkout_service
    request = valid_request(service.catalogue)
    assert checkout(service, request) == checkout(service, replace(request, email='not validated when off'))
    assert gateway.requests[0].email_admission_json is None
    payload = {'checkout_request_id': 'request', 'manifest_version': service.catalogue.version,
               'items': [{'product_key': 'TEST-FREE', 'quantity': 1}], 'email': 'a@example.com'}
    assert CheckoutRequest.from_payload(payload).email == 'a@example.com'
    for key in ('email_policy', 'email_admission_json', 'customer_id'):
        with pytest.raises(CheckoutValidationError):
            CheckoutRequest.from_payload({**payload, key: 'injected'})


def test_old_order_cannot_create_unchecked_session(checkout_service):
    service, gateway = checkout_service
    request = valid_request(service.catalogue)
    checkout(service, request)
    service.email_policy = CheckoutEmailPolicy('allow', domains=('example.com',))
    admitted = replace(request, email='a@example.com')
    with pytest.raises(IdempotencyConflict):
        checkout(service, admitted)
    assert len(gateway.requests) == 1


@pytest.mark.parametrize('value', [None, 'outside@example.com', 42])
def test_authoritative_email_mismatch_holds_before_fulfilment(checkout_service, value):
    service, gateway = checkout_service
    service.email_policy = CheckoutEmailPolicy('allow', domains=('example.com',))
    checkout(service, replace(valid_request(service.catalogue), email='a@example.com'))
    order = asyncio.run(service.store.load_order(gateway.requests[0].order_id))
    context = SimpleNamespace(order=order)
    session = SimpleNamespace(status='complete', customer_details_email=value)
    with pytest.raises(SettlementInconsistency, match='authoritative email'):
        StripeSettlementService._reconcile(context, session, ())


@pytest.mark.parametrize('product,amount,status', [('TEST-FREE', 0, 'no_payment_required'),
                                                 ('TEST-TEMPLATE', 2500, 'paid')])
def test_frozen_settlement_not_rechecked_against_tightened_policy(checkout_service, product, amount, status):
    from test_settlement import _checkout_session
    service, gateway = checkout_service
    service.email_policy = CheckoutEmailPolicy('allow', domains=('example.com',))
    request = replace(valid_request(service.catalogue), email='a@example.com', items=(CanonicalItem(product, 1),))
    _spec, session, _event = _checkout_session(
        service, gateway, request, payment_status=status, amount_total_minor=amount)
    context = asyncio.run(service.store.settlement_context(gateway.requests[0].order_id))
    service.email_policy = CheckoutEmailPolicy('deny', domains=('example.com',))
    session = replace(session, customer_details_email='A@EXAMPLE.COM')
    from cartray.canonical import parse_projection_items
    StripeSettlementService._reconcile(context, session, parse_projection_items(session.metadata))


def test_d1_admission_and_old_schema_fail_closed(fixture_catalogue):
    from pathlib import Path

    from kinglet import MockD1Database

    from cartray.checkout import CheckoutService
    from cartray.gateway import FakePaymentGateway
    from cartray.store import D1OrderStore
    database = MockD1Database()
    migrations = sorted((Path(__file__).parents[1] / 'migrations').glob('*.sql'))
    for migration in migrations[:-1]:
        database.conn.executescript(migration.read_text())
    gateway = FakePaymentGateway()
    service = CheckoutService(fixture_catalogue, D1OrderStore(database), gateway,
                              email_policy=CheckoutEmailPolicy('allow', domains=('example.com',)))
    request = replace(valid_request(fixture_catalogue), email='a@example.com')
    with pytest.raises(Exception):
        checkout(service, request)
    assert not gateway.requests
    database.conn.executescript(migrations[-1].read_text())
    checkout(service, request)
    order_id = gateway.requests[0].order_id
    assert asyncio.run(service.store.load_order(order_id)).email_admission_json
    assert asyncio.run(AttemptLedger(service.store).customer_binding(order_id))
    with pytest.raises(Exception):
        database.conn.execute("UPDATE checkout_customer_bindings SET customer_id='cus_changed'")


def test_direct_api_and_public_boolean(checkout_service):
    from kinglet import TestClient
    from test_worker import STORE_ENV, FramedTestClient

    from cartray.worker import create_app
    service, gateway = checkout_service
    service.email_policy = CheckoutEmailPolicy('allow', domains=('example.com',))
    async def factory(_env):
        return service
    client = FramedTestClient(create_app(factory), env=STORE_ENV)
    headers = {'cf-connecting-ip': '192.0.2.1'}
    payload = {'checkout_request_id': 'api-email', 'manifest_version': service.catalogue.version,
               'items': [{'product_key': 'TEST-FREE', 'quantity': 1}]}
    assert client.request('POST', '/checkout', json_data=payload, headers=headers)[0] == 400
    assert not gateway.requests
    assert client.request('POST', '/checkout', json_data={**payload, 'email': 'a@example.com'},
                          headers=headers)[0] == 201
    catalogue = SimpleNamespace(public_manifest=lambda: {'products': []})
    for raw, status in [('{"mode":"allow","domains":["example.com"]}', 200), ('{}', 503)]:
        env = {**STORE_ENV, 'CARTRAY_CHECKOUT_EMAIL_POLICY': raw}
        public = TestClient(create_app(catalogue_factory=lambda _env: catalogue), env=env)
        actual, _headers, body = public.request('GET', '/catalogue')
        assert actual == status
        assert 'example.com' not in body
        if status == 200:
            assert json.loads(body)['checkout_email_required'] is True


def test_malformed_server_configuration_is_unavailable_not_buyer_rejection(fixture_catalogue):
    from test_worker import STORE_ENV, FramedTestClient

    from cartray.worker import create_app
    env = {**STORE_ENV, 'CARTRAY_CHECKOUT_EMAIL_POLICY': '{}'}
    client = FramedTestClient(create_app(), env=env)
    payload = {'checkout_request_id': 'existing-request', 'manifest_version': fixture_catalogue.version,
               'items': [{'product_key': 'TEST-FREE', 'quantity': 1}], 'email': 'a@example.com'}
    status, _headers, body = client.request('POST', '/checkout', json_data=payload,
                                           headers={'cf-connecting-ip': '192.0.2.1'})
    assert status == 503
    assert json.loads(body)['code'] == 'checkout_outcome_unresolved'


def test_existing_request_recovers_frozen_admission_but_rejects_changed_cart(checkout_service):
    from test_worker import STORE_ENV, FramedTestClient

    from cartray.worker import create_app
    service, gateway = checkout_service
    service.email_policy = CheckoutEmailPolicy('allow', domains=('example.com',))
    request = replace(valid_request(service.catalogue), email='a@example.com')
    checkout(service, request)
    async def factory(_env):
        return service
    client = FramedTestClient(create_app(factory), env=STORE_ENV)
    payload = {'checkout_request_id': request.checkout_request_id, 'manifest_version': service.catalogue.version,
               'items': [{'product_key': item.product_key, 'quantity': item.quantity} for item in request.items],
               'email': 'a@example.com'}
    headers = {'cf-connecting-ip': '192.0.2.1'}
    assert client.request('POST', '/checkout', json_data=payload, headers=headers)[0] == 201
    service.email_policy = CheckoutEmailPolicy('deny', domains=('example.com',))
    assert client.request('POST', '/checkout', json_data=payload, headers=headers)[0] == 201
    changed = {**payload, 'items': [{'product_key': 'TEST-FREE', 'quantity': 1}]}
    status, _headers, body = client.request('POST', '/checkout', json_data=changed, headers=headers)
    assert status == 409
    assert json.loads(body)['code'] == 'idempotency_conflict'
    assert len(gateway.requests) == 1


def test_email_mismatch_records_distinct_private_diagnostic(checkout_service):
    from test_settlement import _checkout_session, _service
    service, gateway = checkout_service
    service.email_policy = CheckoutEmailPolicy('allow', domains=('example.com',))
    request = replace(valid_request(service.catalogue), email='a@example.com')
    spec, session, event = _checkout_session(service, gateway, request, payment_status='paid', amount_total_minor=5000)
    settlement = _service(service.store, session).settle(event)
    with pytest.raises(SettlementInconsistency):
        asyncio.run(settlement)
    row = service.store.connection.execute('SELECT processing_error FROM stripe_events WHERE stripe_event_id=?',
                                            (event.event_id,)).fetchone()
    assert row['processing_error'] == 'email_admission_mismatch'
    assert asyncio.run(service.store.settlement_context(spec.order_id)).settlement_state == 'pending'


@pytest.mark.parametrize('client_kind', ['native', 'gel'])
@pytest.mark.parametrize('rejection', ['admission', 'stale_catalogue', 'quantity'])
def test_real_server_rejection_code_drives_native_recovery(checkout_service, tmp_path, client_kind, rejection):
    import shutil
    import subprocess
    from pathlib import Path

    from test_worker import STORE_ENV, FramedTestClient

    from cartray.worker import create_app

    service, gateway = checkout_service
    service.email_policy = CheckoutEmailPolicy('allow', domains=('example.com',))
    async def factory(_env):
        return service
    client = FramedTestClient(create_app(factory), env=STORE_ENV)
    payload = {'checkout_request_id': 'checkout_' + 'd' * 32, 'manifest_version': 'sha256:' + '0' * 64,
               'items': [{'product_key': 'TEST-FREE', 'quantity': 1}],
               'email': 'outside@outside.invalid' if rejection == 'admission' else 'buyer@example.com'}
    if rejection == 'quantity':
        payload['manifest_version'] = service.catalogue.version
        payload['items'][0]['quantity'] = service.catalogue.product('TEST-FREE').source.max_quantity + 1
    status, _headers, body = client.request('POST', '/checkout', json_data=payload,
                                           headers={'cf-connecting-ip': '192.0.2.1'})
    assert status == 400
    response = json.loads(body)
    if rejection == 'admission':
        assert response['code'] == 'email_admission'
    elif rejection == 'stale_catalogue':
        assert response['error'] == 'catalogue refresh required'
        assert response['preserve_attempt'] is True
    else:
        assert response['error'] == 'quantity exceeds policy: TEST-FREE'
        assert response['preserve_attempt'] is True
    assert gateway.requests == []
    root = Path(__file__).parents[1]
    shutil.copyfile(root / 'storefront/app.js', tmp_path / 'core-storefront.js')
    shutil.copyfile(root / 'examples/gel-theme-pack/src/cartray-adapter.mjs', tmp_path / 'adapter.mjs')
    (tmp_path / 'package.json').write_text('{"type":"module"}')
    script = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createCheckoutAndStorePending} from './core-storefront.js';
import {createAdapter} from './adapter.mjs';
const {payload,response,clientKind}=JSON.parse(readFileSync(0,'utf8'));
const {email,...frozen}=payload;
const config={checkoutEnabled:true,checkoutEmailRequired:true,apiBaseUrl:'https://coupled.synthetic.invalid'};
const values=new Map();
const storage={getItem:k=>values.get(k)??null,setItem:(k,v)=>values.set(k,v),removeItem:k=>values.delete(k)};
const key='cartray.browser-attempt.v1:'+encodeURIComponent(config.apiBaseUrl);
const record={phase:'submitted',catalogueVersion:payload.manifest_version,revision:1,
  items:payload.items.map(item=>[item.product_key,item.quantity]),payload:frozen};
const original=JSON.stringify(record);storage.setItem(key,original);
const catalogue={version:payload.manifest_version,products:[{product_key:'TEST-FREE',title:'Synthetic',
  amount_minor:0,currency:'AUD',max_quantity:1}]};
globalThis.window={CARTRAY_STOREFRONT:config,localStorage:storage};
globalThis.location={search:'',pathname:'/cart/'};
Object.defineProperty(globalThis,'navigator',{configurable:true,value:{locks:{request:async(_key,fn)=>fn()}}});
let posts=0;
globalThis.fetch=async(url,init)=>{
  if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
  posts++;assert.deepEqual(JSON.parse(init.body),payload);
  return {ok:false,status:400,json:async()=>response};
};
let adapter;
if(clientKind==='gel')adapter=await createAdapter({preview:false,
  gel:{identity:{currency:'AUD'}},catalogue:{products:[]}});
const action=clientKind==='gel'?()=>adapter.checkout({email}):()=>createCheckoutAndStorePending({
  configuration:config,catalogueVersion:record.catalogueVersion,cart:new Map(record.items),revision:1,
  requestId:frozen.checkout_request_id,expectedRequestId:frozen.checkout_request_id,storage,email});
await assert.rejects(action());assert.equal(posts,1);
assert.deepEqual(JSON.parse(storage.getItem(key)).payload,JSON.parse(original).payload);
if(adapter)assert.equal(adapter.attemptPending,true);
assert.ok(![...values.values()].some(value=>value.includes(email)));
"""
    subprocess.run(['node', '--input-type=module', '-e', script], cwd=tmp_path,
                   input=json.dumps({'payload': payload, 'response': response, 'clientKind': client_kind}),
                   text=True, check=True, capture_output=True)
