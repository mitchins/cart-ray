"""Exact-order operator tests: real native SQL/claims, mocked provider and OFF API."""
import asyncio
import json
import os
import stat
import subprocess
import sys
from copy import deepcopy
from types import SimpleNamespace

import first_send as subject
import operate
import pytest
from merchant_inputs import tree_hash
from test_post_purchase_operator import ACCOUNT, deployed  # noqa: F401

from cartray.canonical import CanonicalItem, items_digest, projection_metadata
from cartray.models import CheckoutOrder, CheckoutRedirect, OrderItem
from cartray.post_purchase import OrderReceiptDispatcher, drain_confirmed_d1
from cartray.store import SqliteOrderStore

ORDER = 'cr_' + 'a' * 32
SESSION = 'cs_test_exact'


@pytest.fixture
def case(deployed, monkeypatch, tmp_path):  # noqa: F811 -- imported pytest fixture
    installation, api, _ = deployed
    installation.directory.chmod(0o700)  # Explicit private fixture, never repair operator directories in production.
    # Match the installer's actual esbuild artifact shape, not a raw-source impostor.
    bundle = installation.directory / 'releases/first/post-purchase.mjs'
    subprocess.run([os.environ.get('ESBUILD_BINARY', str(subject.ROOT / 'node_modules/.bin/esbuild')),
        str(subject.ROOT / 'modules/post-purchase/transactional-email/worker.mjs'),
        '--bundle', '--format=esm', '--outfile=' + str(bundle)], check=True, capture_output=True)
    build_path = bundle.with_name('build.json')
    build = json.loads(build_path.read_text())
    build['artifacts']['post-purchase']['post-purchase.mjs'] = subject.sha(bundle.read_bytes())
    build_path.write_text(json.dumps(build))
    store = SqliteOrderStore.in_memory()
    db = store.connection
    for name in ['0006_post_purchase_actions.sql', '0007_post_purchase_checkpoint.sql',
                 '0008_post_purchase_recovery.sql', '0009_order_access.sql', '0010_receipt_handover.sql']:
        db.executescript((subject.ROOT / 'migrations' / name).read_text())
    db.executescript((subject.ROOT / 'modules/reviews/migrations/0034_order_review_messages.sql').read_text())
    merchant = installation.config['store_key']
    db.execute('INSERT INTO post_purchase_installation VALUES (1,?,?)', (merchant, 'test'))
    db.execute('INSERT INTO post_purchase_checkpoint VALUES (1,?,?,0,0)', (merchant, 'test'))
    item = OrderItem('EP-UAT-171', 1, 'price_test', 100, ('resource-one',))
    order = CheckoutOrder(ORDER, 'exact-request', 'fingerprint', 'sha256:' + 'b' * 64,
        (item,), items_digest((CanonicalItem('EP-UAT-171', 1),)), 'aud', 100)
    asyncio.run(store.start_or_load(order, nonce='nonce'))
    asyncio.run(store.attach_redirect(ORDER, CheckoutRedirect(SESSION, 'https://checkout.stripe.com/test')))
    asyncio.run(store.confirm_settlement(order_id=ORDER, session_id=SESSION, event_id='evt_test',
        payload={}, payload_sha256='sha256:test', payment_status='paid', amount_total_minor=100))
    api.db = db
    original_request = api.request
    writes = []
    fail_acceptance = []
    fail_claim_response = []
    before_acceptance = []

    def request(path, method='GET', body=None):
        if path == 'd1/database/database/query':
            sql = body['sql']
            if "SET state='accepted'" in sql:
                for callback in before_acceptance:
                    callback()
            if 'SET state=\'accepted\'' in sql and fail_acceptance:
                raise OSError('synthetic acceptance persistence failure')
            if "SET state='uncertain'" in sql and fail_acceptance == ['all']:
                raise OSError('synthetic uncertainty persistence failure')
            cursor = db.execute(sql, body['params'])
            rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
            changes = max(cursor.rowcount, 0)
            db.commit()
            if not sql.lstrip().startswith('SELECT'):
                writes.append(sql)
            if 'INSERT OR IGNORE INTO post_purchase_executions' in sql and fail_claim_response:
                raise OSError('claim committed but its response was lost')
            return [{'success': True, 'results': rows, 'meta': {'changes': changes}}]
        return original_request(path, method, body)

    monkeypatch.setattr(api, 'request', request)
    real_sleep = asyncio.sleep

    async def settle_sleep(seconds):
        if seconds != subject.SETTLE_SECONDS:
            await real_sleep(seconds)
    monkeypatch.setattr(subject.asyncio, 'sleep', settle_sleep)
    metadata = {**projection_metadata(order_id=ORDER, catalogue_version=order.manifest_version,
        items=(CanonicalItem('EP-UAT-171', 1),), nonce='nonce'),
        'cr_kid': installation.config['namespace'], 'cr_signature': 'A' * 86}
    session = {'id': SESSION, 'livemode': False, 'mode': 'payment', 'status': 'complete',
        'payment_status': 'paid', 'amount_total': 100, 'currency': 'aud', 'metadata': metadata,
        'customer_details': {'email': installation.credentials['approved_test_email']}}
    lines = {'has_more': False, 'data': [{'id': 'li_one', 'quantity': 1,
        'price': {'id': 'price_test', 'unit_amount': 100, 'currency': 'aud'}}]}
    stripe_calls = []

    def stripe(_key, path):
        stripe_calls.append(path)
        if path == 'account':
            return {'id': ACCOUNT}
        if path.startswith(f'checkout/sessions/{SESSION}/line_items?'):
            return deepcopy(lines)
        assert path == f'checkout/sessions/{SESSION}'
        return deepcopy(session)

    monkeypatch.setattr(subject, 'stripe', stripe)
    phases = []
    envelopes = []
    outcomes = {}

    def runner(payload):
        phases.append(payload['phase'])
        if payload['phase'] == 'verify':
            return {'verified': outcomes.get('signature', True)}
        assert payload['env']['DELIVERY_MODE'] == 'disabled'
        assert payload['handler'] == {'path': str(bundle), 'sha256': subject.sha(bundle.read_bytes())}
        assert payload['env']['ENVIRONMENT'] == 'test'
        assert set(payload['envelope']) == {'type', 'merchant', 'environment', 'order_id',
                                           'session_id', 'access_url', 'items'}
        assert payload['envelope']['order_id'] == ORDER
        assert payload['envelope']['type'] == 'order_confirmation'
        envelopes.append(deepcopy(payload['envelope']))
        assert payload['grant']['items_sha256'] == subject.sha(
            json.dumps(payload['envelope']['items'], separators=(',', ':'), ensure_ascii=False).encode())
        purchaser_hash = subject.sha(session['customer_details']['email'].lower().encode())
        assert payload['grant']['purchaser_sha256'] == purchaser_hash
        if payload['phase'] == 'evidence':
            return {'purchaser_sha256': 'wrong' if outcomes.get('recipient') else payload['grant']['purchaser_sha256']}

        def event(name, **fields):
            value = {'schema': 'cartray-first-send-order-v1', 'event': name,
                'operation_id': payload['grant']['operation_id'], 'environment': 'test',
                'merchant': merchant, 'order_id': ORDER, 'provider': 'smtp2go', 'delivered': False, **fields}
            os.write(payload['journal']['fd'], (json.dumps(value) + '\n').encode())
            os.fsync(payload['journal']['fd'])

        event('provider_attempt_started')
        if outcomes.get('send_error'):
            raise TimeoutError('ambiguous provider outcome')
        if outcomes.get('crash'):
            raise KeyboardInterrupt('simulated process interruption after claim')
        if outcomes.get('invalid_ack'):
            raise ValueError('provider acknowledgement exceeds native reference limit')
        event('provider_accepted', provider_reference='provider-fixture')
        if outcomes.get('ipc_loss'):
            raise TimeoutError('accepted acknowledgement journaled but IPC result lost')
        return {'accepted': True, 'provider_reference': 'provider-fixture'}

    receipt_path = installation.directory / subject.RECEIPT_DIRECTORY / 'operation.jsonl'
    state = installation.state_path.read_bytes()
    vault = installation.vault_path.read_bytes()
    checkpoint = db.execute('SELECT * FROM post_purchase_checkpoint').fetchall()
    grants = db.execute('SELECT * FROM review_invitation_checkout_choices').fetchall()
    review_grants = db.execute('SELECT * FROM review_invitation_checkout_grants').fetchall()
    messages = db.execute('SELECT * FROM order_review_messages').fetchall()
    events = deepcopy(api.events)
    yield SimpleNamespace(**locals())
    assert installation.state_path.read_bytes() == state
    assert installation.vault_path.read_bytes() == vault
    assert db.execute('SELECT * FROM post_purchase_checkpoint').fetchall() == checkpoint
    assert db.execute('SELECT * FROM review_invitation_checkout_choices').fetchall() == grants
    assert db.execute('SELECT * FROM review_invitation_checkout_grants').fetchall() == review_grants
    assert db.execute('SELECT * FROM order_review_messages').fetchall() == messages
    assert api.events == events
    assert all('order_review' not in sql and 'review_invitation' not in sql for sql in writes)
    db.close()


def execute(case):
    return subject.first_send_order(case.installation, ORDER, ORDER, case.receipt_path.name, runner=case.runner)


def test_exact_order_accepted_is_not_delivery_and_later_drain_does_not_send(case):
    assert execute(case) == {'status': 'ACCEPTED_NOT_DELIVERED', 'provider_accepted': True, 'delivered': False}
    assert case.phases == ['verify', 'evidence', 'send']
    assert case.envelopes[-1]['items'] == [{'product_key': 'EP-UAT-171', 'quantity': 1, 'title': 'Product'}]
    assert case.db.execute('SELECT workflow_key,state FROM post_purchase_executions').fetchall()[0][:] == (
        'order-receipt', 'accepted')
    records = [json.loads(line) for line in case.receipt_path.read_text().splitlines()]
    assert records[0]['status'] == 'HOLD'
    assert records[-1]['checkpoint_unchanged'] and records[-1]['hosted_off_unchanged']
    assert case.receipt_path.stat().st_mode & 0o777 == 0o600
    for secret in ['sk_test_', 'api-fixture', case.session['customer_details']['email']]:
        assert secret not in case.receipt_path.read_text()
    assert [row['event'] for row in records if 'event' in row] == [
        'provider_attempt_started', 'provider_accepted', 'ledger_accepted']
    assert records[2]['provider_reference'] == 'provider-fixture'
    assert len({row['operation_id'] for row in records}) == 1
    async def fail(_purchase):
        pytest.fail('later ordinary drain must not resend')
    # An ordinary drain uses its ordinary database, not the first-send write restriction.
    ordinary = NativeDatabase(case.db)
    dispatcher = OrderReceiptDispatcher(ordinary, case.merchant, 'test', {'receipt': fail})
    asyncio.run(drain_confirmed_d1(dispatcher))
    case.db.execute('UPDATE post_purchase_checkpoint SET last_outbox_id=0')


@pytest.mark.parametrize('kind', ['legacy', 'accepted', 'uncertain', 'claimed'])
def test_existing_claim_forbids_first_send_before_provider_reads(case, kind):
    workflow = 'legacy-workflow' if kind == 'legacy' else 'order-receipt'
    state = 'accepted' if kind == 'legacy' else kind
    case.db.execute('INSERT INTO post_purchase_executions VALUES (?,?,?,?,?,?,NULL,1,1)',
        (case.merchant, 'test', ORDER, workflow, 'digest', state))
    case.db.commit()
    assert execute(case)['status'] == 'HOLD'
    assert not case.phases and not case.stripe_calls


@pytest.mark.parametrize('failure', ['payment', 'items', 'nonce', 'signature', 'event', 'recipient', 'off', 'vault'])
def test_preclaim_failures_have_no_claim_or_send(case, failure):
    if failure == 'payment':
        case.session['payment_status'] = 'unpaid'
    elif failure == 'items':
        case.lines['data'][0]['quantity'] = 2
    elif failure == 'nonce':
        case.metadata['cr_nonce'] = 'wrong'
    elif failure == 'event':
        case.db.execute("UPDATE outbox SET payload_json='{}' WHERE event_type='OrderConfirmed'")
        case.db.commit()
    elif failure in ('signature', 'recipient'):
        case.outcomes[failure] = False if failure == 'signature' else True
    elif failure == 'off':
        case.api.active[case.installation.name('source')] = 'unrecorded-version'
    else:
        case.installation.vault_path.write_text('{}')
    try:
        assert execute(case)['status'] == 'HOLD'
        assert 'send' not in case.phases
        assert case.db.execute('SELECT count(*) FROM post_purchase_executions').fetchone()[0] == 0
    finally:
        if failure == 'vault':
            case.installation.vault_path.write_bytes(case.vault)


@pytest.mark.parametrize('failure', [
    'send_error', 'persist_after_acceptance', 'persist_all', 'claim_response', 'crash', 'ipc_loss', 'invalid_ack'])
def test_ambiguity_or_crash_keeps_native_claim_and_prevents_retry(case, failure):
    if failure == 'persist_after_acceptance':
        case.fail_acceptance.append(True)
    elif failure == 'persist_all':
        case.fail_acceptance.append('all')
    elif failure == 'claim_response':
        case.fail_claim_response.append(True)
    else:
        case.outcomes[failure] = True
    if failure == 'crash':
        with pytest.raises(KeyboardInterrupt):
            execute(case)
    else:
        result = execute(case)
        assert result['status'] == 'HOLD'
        accepted = True if failure in ('persist_after_acceptance', 'persist_all', 'ipc_loss') else (
            None if failure in ('send_error', 'invalid_ack') else False)
        assert result['provider_accepted'] is accepted
    state = case.db.execute('SELECT state FROM post_purchase_executions').fetchone()[0]
    assert state in ('claimed', 'uncertain')
    final = json.loads(case.receipt_path.read_text().splitlines()[-1])
    if failure in ('send_error', 'crash', 'invalid_ack'):
        assert final['provider_outcome'] == 'unknown' and final['ledger_outcome'] == 'unresolved'
    if failure in ('persist_after_acceptance', 'persist_all', 'ipc_loss'):
        assert final['provider_outcome'] == 'accepted' and final['ledger_outcome'] == 'unresolved'
    count = case.phases.count('send')
    result = subject.first_send_order(case.installation, ORDER, ORDER,
        'retry.jsonl', runner=case.runner)
    assert result['status'] == 'HOLD' and case.phases.count('send') == count


def test_concurrent_native_claims_yield_at_most_one_send(case, monkeypatch):
    original = subject.Statement.all

    async def interleaved(statement):
        await asyncio.sleep(0)
        return await original(statement)
    monkeypatch.setattr(subject.Statement, 'all', interleaved)

    async def race():
        receipts = [{'status': 'HOLD', 'provider_accepted': False, 'operation_id': char * 32} for char in ('a', 'b')]
        accepted = []
        fd = subject.open_receipt(case.installation.directory, case.receipt_path.name)
        try:
            await asyncio.gather(*(subject.send(case.installation, ORDER, case.runner, receipt,
                journal={'fd': fd, 'operation_id': receipt['operation_id'], 'order_id': ORDER},
                record_ledger=lambda: accepted.append(True)) for receipt in receipts))
        finally:
            os.close(fd)
        assert accepted == [True]
        return receipts
    receipts = asyncio.run(race())
    assert sum(r['status'] == 'ACCEPTED_NOT_DELIVERED' for r in receipts) == 1
    assert case.phases.count('send') == 1
    assert sum('INSERT OR IGNORE INTO post_purchase_executions' in sql for sql in case.writes) == 2


class NativeDatabase:
    def __init__(self, connection):
        self.connection = connection

    def prepare(self, sql):
        database = self

        class Statement:
            def bind(self, *params):
                self.params = params
                return self

            async def all(self):
                cursor = database.connection.execute(sql, self.params)
                rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
                database.connection.commit()
                return {'results': rows, 'meta': {'changes': max(cursor.rowcount, 0)}}

            async def run(self):
                return await self.all()
        return Statement()


def test_first_send_database_cannot_advance_checkpoint_or_write_reviews(case):
    database = subject.Database(case.api, 'database', ORDER, merchant=case.merchant)
    for sql in ['UPDATE post_purchase_checkpoint SET last_outbox_id=1',
                'INSERT INTO order_review_messages VALUES (?)', 'DELETE FROM post_purchase_executions']:
        with pytest.raises(ValueError, match='refuses'):
            database.prepare(sql)


def native_parameters(merchant):
    return (
        (merchant, 'test', ORDER, subject.sha(f'order-receipt-v1:{merchant}:test:{ORDER}'.encode()),
         1, 1, merchant, 'test', ORDER),
        ('reference', 1, merchant, 'test', ORDER),
        (1, merchant, 'test', ORDER, 'order-receipt'),
        (merchant, 'test', ORDER, 'd' * 64, ORDER, merchant, 'test'),
    )


def test_dry_run_adapter_rejects_every_native_mutation_before_any_api_call(case):
    calls = []
    api = SimpleNamespace(request=lambda *args: calls.append(args))
    database = subject.Database(api, 'database', ORDER, merchant=case.merchant, dry_run=True)
    for sql in subject.NATIVE_MUTATIONS:
        with pytest.raises(ValueError, match='refuses'):
            database.prepare(sql)
    for sql in ['SELECT 1; DELETE FROM order_access', 'WITH x AS (SELECT 1) UPDATE order_access SET revoked_at=0',
                'PRAGMA foreign_keys=OFF', 'SELECT 1 /* comment */']:
        with pytest.raises(ValueError, match='refuses'):
            database.prepare(sql)
    database.dry_run = False
    statement = database.prepare(subject.NATIVE_MUTATIONS[0]).bind(*native_parameters(case.merchant)[0])
    database.dry_run = True
    with pytest.raises(ValueError, match='identity'):
        asyncio.run(statement.run())
    assert not calls


def test_send_adapter_accepts_only_exact_native_shapes_and_scope_positions(case):
    calls = []

    def request(*args):
        calls.append(args)
        return [{'success': True, 'results': [], 'meta': {'changes': 0}}]
    database = subject.Database(SimpleNamespace(request=request), 'database', ORDER, merchant=case.merchant)
    identities = ((0, 1, 2, 6, 7, 8), (2, 3, 4), (1, 2, 3, 4), (0, 1, 2, 4, 5, 6))
    for sql, params, positions in zip(
            subject.NATIVE_MUTATIONS, native_parameters(case.merchant), identities, strict=True):
        asyncio.run(database.prepare(sql).bind(*params).run())
        for position in positions:
            bad = list(params)
            bad[position] = 'wrong-scope'
            # The actual order remains elsewhere, but never substitutes for its exact scope position.
            with pytest.raises(ValueError, match='identity'):
                asyncio.run(database.prepare(sql).bind(*bad).run())
        for suffix in (' OR 1=1', '; SELECT 1', ' -- changed predicate'):
            with pytest.raises(ValueError, match='refuses'):
                database.prepare(sql + suffix)
    assert len(calls) == len(subject.NATIVE_MUTATIONS)


@pytest.mark.parametrize('dry_run', [False, True])
@pytest.mark.parametrize('unavailable_at', ['before', 'after'])
def test_reviews_fingerprint_unavailable_is_unresolved_hold(case, monkeypatch, dry_run, unavailable_at):
    original = case.api.request
    reads = []

    def request(path, method='GET', body=None):
        if body and body.get('sql', '').startswith('SELECT * FROM order_review_messages'):
            reads.append(True)
            if len(reads) == (1 if unavailable_at == 'before' else 2):
                raise OSError('scoped Reviews schema/read unavailable')
        return original(path, method, body)
    monkeypatch.setattr(case.api, 'request', request)
    result = subject.first_send_order(case.installation, ORDER, None if dry_run else ORDER,
                                     case.receipt_path.name, runner=case.runner, dry_run=dry_run)
    assert result['status'] == 'HOLD'
    final = json.loads(case.receipt_path.read_text().splitlines()[-1])
    assert final['reviews_unchanged'] is None and final['reviews_status'] == 'unresolved'
    if unavailable_at == 'before' or dry_run:
        assert 'send' not in case.phases and not case.writes


def insert_review_message(case, merchant):
    case.db.execute('INSERT INTO order_review_messages '
        '(merchant_id,environment,order_id,recipient_hash,invitation_token,unsubscribe_token,settings_json,state,'
        'provider_reference,created_at) VALUES (?,?,?,?,?,?,?,\'pending\',?,1)',
        (merchant, 'test', ORDER, 'private-recipient'.ljust(64, 'x'),
         (merchant + '-invitation').ljust(64, 'x'), (merchant + '-unsubscribe').ljust(64, 'x'),
         '{}', 'private-review-provider'))
    case.db.commit()


def test_reviews_all_scoped_fields_are_hashed_with_boundaries_but_never_recorded_raw(case):
    insert_review_message(case, case.merchant)
    try:
        database = subject.Database(case.api, 'database', ORDER, merchant=case.merchant, dry_run=True)
        before = asyncio.run(subject.reviews_fingerprints(database, case.merchant, ORDER))
        for table, fingerprint in before.items():
            rows = [dict(row) for row in case.db.execute(f'SELECT * FROM {table} WHERE order_id=?', (ORDER,))]
            expected = {'merchant': case.merchant, 'environment': 'test',
                        'order_id': ORDER, 'table': table, 'rows': rows}
            assert fingerprint['sha256'] == subject.sha(json.dumps(
                expected, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode())
        insert_review_message(case, 'other-merchant')
        assert asyncio.run(subject.reviews_fingerprints(database, case.merchant, ORDER)) == before
        different = asyncio.run(subject.reviews_fingerprints(database, 'other-merchant', ORDER))
        assert different['review_invitation_checkout_choices'] != before['review_invitation_checkout_choices']
        original = case.runner

        def runner(payload):
            result = original(payload)
            if payload['phase'] == 'evidence':
                case.db.execute('UPDATE order_review_messages SET provider_reference=? WHERE merchant_id=? '
                    'AND environment=? AND order_id=?', ('changed-private-reference', case.merchant, 'test', ORDER))
                case.db.commit()
            return result
        result = subject.first_send_order(case.installation, ORDER, None, case.receipt_path.name,
                                         runner=runner, dry_run=True)
        assert result['status'] == 'HOLD' and not case.writes
        final = json.loads(case.receipt_path.read_text().splitlines()[-1])
        assert final['reviews_unchanged'] is False
        for value in ['private-recipient', 'invitation', 'unsubscribe', 'private-review-provider',
                      'changed-private-reference']:
            # Table names contain "invitation"; capabilities themselves never appear.
            if value in ('invitation', 'unsubscribe'):
                value = (case.merchant + '-' + value).ljust(64, 'x')
            assert value not in case.receipt_path.read_text()
    finally:
        case.db.execute('DELETE FROM order_review_messages')
        case.db.commit()


def test_exact_grant_and_exclusive_receipt_required(case):
    with pytest.raises(ValueError, match='matching TEST'):
        subject.first_send_order(case.installation, ORDER, 'different', case.receipt_path.name, runner=case.runner)
    case.receipt_path.parent.mkdir(mode=0o700)
    case.receipt_path.write_text('retain')
    with pytest.raises(FileExistsError):
        execute(case)
    assert case.receipt_path.read_text() == 'retain'
    assert not case.phases


@pytest.mark.parametrize('deployed', ['resources'], indirect=True)
@pytest.mark.parametrize('failure', ['unverified', 'missing', 'revoked', None])
def test_resource_mapping_and_nonrevoked_core_access_required_before_send(case, failure):
    if failure != 'unverified':
        resources = {} if failure == 'missing' else {'resource-one': {
            'provider': 'external', 'url': 'https://resources.example.test/purchased', 'filename': 'Purchased file'}}
        raw = json.dumps(resources)
        case.installation.credentials['fulfilment_resources'] = raw
        path = case.installation.directory / 'releases/first/build.json'
        build = json.loads(path.read_text())
        build.update(resource_config_encoding='bounded-secrets-v1', resource_config_sha256=subject.sha(raw.encode()))
        path.write_text(json.dumps(build))
        if failure == 'revoked':
            case.db.execute('INSERT INTO order_access VALUES (?,?,?,?,?)',
                            (case.merchant, 'test', ORDER, 'digest', 123))
            case.db.commit()
    result = execute(case)
    if failure:
        assert result['status'] == 'HOLD' and 'send' not in case.phases
        assert case.db.execute('SELECT count(*) FROM post_purchase_executions').fetchone()[0] == 0
    else:
        assert result['provider_accepted']
        row = case.db.execute('SELECT revoked_at FROM order_access WHERE order_id=?', (ORDER,)).fetchone()
        assert row['revoked_at'] is None


def test_cli_wires_only_exact_test_order_grant(case, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(operate, 'Installation', lambda *_args: case.installation)
    monkeypatch.setattr(case.installation, 'first_send_order',
                        lambda *args: calls.append(args) or {'status': 'ACCEPTED_NOT_DELIVERED'})
    monkeypatch.setattr(sys, 'argv', ['operate.py', '--directory', str(case.installation.directory),
        'first-send-order', '--order', ORDER, '--confirm-test-order', ORDER, '--receipt', case.receipt_path.name])
    operate.main()
    assert calls == [(ORDER, ORDER, case.receipt_path.name)]
    assert json.loads(capsys.readouterr().out) == {'status': 'ACCEPTED_NOT_DELIVERED'}
    assert not case.phases


def test_actual_merchant_csv_tampering_fails_before_claim_even_with_declared_hash(case):
    path = subject.Path(case.installation.config['merchant_inputs']) / 'commerce/catalogue.csv'
    before = path.read_bytes()
    try:
        path.write_bytes(before.replace(b',Product,', b',Unapproved title,'))
        assert execute(case)['status'] == 'HOLD'
        assert not case.phases and not case.stripe_calls
        assert case.db.execute('SELECT count(*) FROM post_purchase_executions').fetchone()[0] == 0
    finally:
        path.write_bytes(before)


def test_preflight_pins_the_retained_bundle_and_rejects_changed_artifact_bytes(case):
    versions, handler, _snapshot = subject.preflight(case.installation)
    path = subject.Path(handler['path'])
    before = path.read_bytes()
    assert versions == case.installation.state['deployment']['versions']
    assert handler['sha256'] == subject.sha(before)
    assert handler['sha256'] != subject.sha(
        (subject.ROOT / 'modules/post-purchase/transactional-email/worker.mjs').read_bytes())
    try:
        path.write_bytes(before + b'\n// changed retained artifact\n')
        assert execute(case)['status'] == 'HOLD'
        assert not case.phases and not case.writes
    finally:
        path.write_bytes(before)


def test_merchant_snapshot_declared_fingerprint_must_match_retained_build(case):
    original = case.installation.config['merchant_inputs_sha256']
    try:
        case.installation.config['merchant_inputs_sha256'] = '0' * 64
        case.installation.state['config']['merchant_inputs_sha256'] = '0' * 64
        assert execute(case)['status'] == 'HOLD'
        assert not case.phases and not case.stripe_calls
    finally:
        case.installation.config['merchant_inputs_sha256'] = original
        case.installation.state['config']['merchant_inputs_sha256'] = original


def test_receipt_titles_use_native_printable_whitespace_and_100_character_cap():
    title = subject.purchase_title({'EP-UAT-171': ' Friendly\t\x00title ' + 'x' * 150}, 'EP-UAT-171')
    assert title == ('Friendly title ' + 'x' * 150)[:100]


def test_receipt_title_missing_from_verified_metadata_never_exposes_product_key():
    assert subject.purchase_title({}, 'EP-UAT-171') == subject.PURCHASED_ITEM


def test_unicode_receipt_titles_pass_registered_js_verifier_but_changed_titles_fail(case, monkeypatch):
    monkeypatch.setattr(subject, 'purchase_title', lambda _names, _key: 'Équipe – Révision')
    original = case.runner
    checks = []

    def runner(payload):
        if payload['phase'] == 'evidence':
            script = '''const fs=require('node:fs');
            (async()=>{
              const {run}=await import(process.argv[1]); const input=JSON.parse(fs.readFileSync(0,'utf8'));
              const fake=async url=>Response.json(url.endsWith('/account')?{id:input.env.STRIPE_ACCOUNT_ID}:
                {id:input.envelope.session_id,livemode:false,mode:'payment',status:'complete',payment_status:'paid',
                 amount_total:100,metadata:{cr_order_id:input.envelope.order_id},
                 customer_details:{email:input.env.APPROVED_TEST_RECIPIENT}});
              const result=await run(input,fake); const changed=structuredClone(input);
              changed.envelope.items[0].title+=' changed'; let rejected=false;
              try{await run(changed,fake);}catch{rejected=true;}
              process.stdout.write(JSON.stringify({result,rejected}));
            })().catch(()=>{process.exitCode=1;});'''
            result = subprocess.run(['node', '-e', script, subject.RUNNER.as_uri()], input=json.dumps(payload),
                                    text=True, capture_output=True, check=True)
            checked = json.loads(result.stdout)
            assert checked == {'result': {'purchaser_sha256': payload['grant']['purchaser_sha256']}, 'rejected': True}
            checks.append(payload['phase'])
        return original(payload)

    case.runner = runner
    assert execute(case)['provider_accepted']
    assert checks == ['evidence']


@pytest.mark.parametrize('deployed', ['resources'], indirect=True)
def test_dry_run_validates_full_plan_without_dispatch_issuance_or_d1_writes(case, monkeypatch):
    raw = json.dumps({'resource-one': {'provider': 'external',
        'url': 'https://resources.example.test/purchased', 'filename': 'Purchased file'}})
    case.installation.credentials['fulfilment_resources'] = raw
    path = case.installation.directory / 'releases/first/build.json'
    build = json.loads(path.read_text())
    build.update(resource_config_encoding='bounded-secrets-v1', resource_config_sha256=subject.sha(raw.encode()))
    path.write_text(json.dumps(build))

    def forbidden(*_args, **_kwargs):
        pytest.fail('plan must not dispatch or issue a capability')
    monkeypatch.setattr(subject.OrderReceiptDispatcher, 'dispatch', forbidden)
    monkeypatch.setattr(subject, 'issue_order_access', forbidden)
    result = subject.first_send_order(case.installation, ORDER, None, case.receipt_path.name,
                                     runner=case.runner, dry_run=True)
    assert result == {'status': 'PLAN_NO_SEND', 'provider_accepted': False, 'delivered': False}
    assert case.phases == ['verify', 'evidence'] and not case.writes
    assert case.db.execute('SELECT count(*) FROM post_purchase_executions').fetchone()[0] == 0
    assert case.db.execute('SELECT count(*) FROM order_access').fetchone()[0] == 0
    receipt = json.loads(case.receipt_path.read_text().splitlines()[-1])
    assert receipt['projection_verified'] and receipt['purchaser_verified']
    assert receipt['resource_mapping_verified']
    assert receipt['checkpoint_unchanged'] and receipt['hosted_off_unchanged']
    assert receipt['reviews_unchanged'] and receipt['reviews_before'] == receipt['reviews_after']
    assert receipt['merchant_inputs_sha256'] == case.installation.config['merchant_inputs_sha256']


def test_send_without_repeat_grant_is_rejected_even_after_plan(case):
    with pytest.raises(ValueError, match='matching TEST'):
        subject.first_send_order(case.installation, ORDER, None, case.receipt_path.name, runner=case.runner)
    assert not case.receipt_path.exists() and not case.phases


@pytest.mark.parametrize(('method', 'stage', 'kind'), [
    ('require_post_purchase_off', 'installation_policy', 'mismatch'),
    ('assert_resources', 'remote_resource_identity', 'access_denied'),
    ('check_post_purchase_release', 'retained_release', 'mismatch'),
    ('retained_titles', 'merchant_inputs', 'mismatch'),
    ('check_post_purchase_handoff', 'credential_handoff', 'mismatch'),
    ('check_resource_config_compatibility', 'resource_mapping', 'mismatch'),
    ('check_current_post_purchase_off', 'active_off_bindings', 'transport'),
    ('artifact_modules', 'artifact_integrity', 'mismatch'),
    ('post_purchase_fence', 'checkpoint_classification', 'unclassified'),
])
def test_early_preflight_failure_records_fixed_diagnostic_without_private_values(
        case, monkeypatch, capsys, method, stage, kind):
    secret = 'never-print-provider-body-or-token'
    errors = {
        'mismatch': ValueError(secret),
        'access_denied': subject.CloudError('Cloudflare HTTP 401 ' + secret),
        'transport': subject.CloudError('Cloudflare unavailable ' + secret),
        'unclassified': RuntimeError(secret),
    }

    def fail(*_args, **_kwargs):
        raise errors[kind]

    target = subject if method == 'retained_titles' else case.installation
    monkeypatch.setattr(target, method, fail)
    monkeypatch.setattr(operate, 'Installation', lambda *_args: case.installation)
    monkeypatch.setattr(sys, 'argv', ['operate.py', '--directory', str(case.installation.directory),
        'first-send-order', '--order', ORDER, '--dry-run', '--receipt', case.receipt_path.name])
    with pytest.raises(SystemExit) as error:
        operate.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {'status': 'HOLD', 'provider_accepted': False, 'delivered': False}
    raw = case.receipt_path.read_text()
    final = json.loads(raw.splitlines()[-1])
    assert final['failure_stage'] == stage and final['failure_category'] == kind
    assert final['provider_outcome'] == 'not_attempted'
    assert final['reviews_status'] == 'not_observed' and final['reviews_unchanged'] is None
    assert secret not in raw + captured.out + captured.err
    assert not case.phases and not case.stripe_calls and not case.writes


def test_cli_dry_run_does_not_require_send_grant(case, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(operate, 'Installation', lambda *_args: case.installation)
    monkeypatch.setattr(case.installation, 'first_send_order',
                        lambda *args, **kwargs: calls.append((args, kwargs)) or {'status': 'PLAN_NO_SEND'})
    monkeypatch.setattr(sys, 'argv', ['operate.py', '--directory', str(case.installation.directory),
        'first-send-order', '--order', ORDER, '--dry-run', '--receipt', case.receipt_path.name])
    operate.main()
    assert calls == [((ORDER, None, case.receipt_path.name), {'dry_run': True})]
    assert json.loads(capsys.readouterr().out) == {'status': 'PLAN_NO_SEND'}


@pytest.mark.parametrize('accepted', [False, True])
def test_cli_unresolved_first_send_exits_nonzero_without_exposing_provider_data(case, monkeypatch, capsys, accepted):
    monkeypatch.setattr(operate, 'Installation', lambda *_args: case.installation)
    result = {'status': 'HOLD', 'provider_accepted': accepted, 'delivered': False}
    monkeypatch.setattr(case.installation, 'first_send_order', lambda *_args, **_kwargs: result)
    monkeypatch.setattr(sys, 'argv', ['operate.py', '--directory', str(case.installation.directory),
        'first-send-order', '--order', ORDER, '--confirm-test-order', ORDER, '--receipt', case.receipt_path.name])
    with pytest.raises(SystemExit) as error:
        operate.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == result
    assert 'do not retry' in captured.err


@pytest.mark.parametrize(('dry_run', 'status', 'success'), [
    (True, 'PLAN_NO_SEND', True), (False, 'ACCEPTED_NOT_DELIVERED', True),
    (True, 'ACCEPTED_NOT_DELIVERED', False), (False, 'PLAN_NO_SEND', False)])
def test_cli_success_status_must_match_requested_mode(case, monkeypatch, capsys, dry_run, status, success):
    monkeypatch.setattr(operate, 'Installation', lambda *_args: case.installation)
    monkeypatch.setattr(case.installation, 'first_send_order', lambda *_args, **_kwargs: {'status': status})
    args = ['operate.py', '--directory', str(case.installation.directory), 'first-send-order',
            '--order', ORDER, '--receipt', case.receipt_path.name]
    args += ['--dry-run'] if dry_run else ['--confirm-test-order', ORDER]
    monkeypatch.setattr(sys, 'argv', args)
    if success:
        operate.main()
    else:
        with pytest.raises(SystemExit) as error:
            operate.main()
        assert error.value.code == 2
    assert json.loads(capsys.readouterr().out) == {'status': status}


@pytest.mark.parametrize('failure', ['persistence', 'crash'])
def test_accepted_reference_is_privately_fsynced_before_native_update_or_crash(case, monkeypatch, failure):
    synced = []
    fsync = subject.os.fsync

    def observe_sync(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            synced.append(json.loads(case.receipt_path.read_text().splitlines()[-1]))
    monkeypatch.setattr(subject.os, 'fsync', observe_sync)

    def boundary():
        acknowledgement = synced[-1]
        assert acknowledgement['event'] == 'provider_accepted'
        assert acknowledgement['provider_reference'] == 'provider-fixture'
        assert not acknowledgement['delivered']
        assert set(acknowledgement) == {'schema', 'event', 'operation_id', 'environment', 'order_id', 'merchant',
            'provider', 'provider_reference', 'delivered'}
        state = case.db.execute('SELECT state,provider_reference FROM post_purchase_executions').fetchone()
        assert tuple(state) == ('claimed', None)
        if failure == 'crash':
            raise KeyboardInterrupt('crash after durable acknowledgement, before native acceptance update')
        raise OSError('acceptance update failed after durable acknowledgement')
    case.before_acceptance.append(boundary)
    if failure == 'crash':
        with pytest.raises(KeyboardInterrupt):
            execute(case)
    else:
        result = execute(case)
        assert result == {'status': 'HOLD', 'provider_accepted': True, 'delivered': False}
        assert 'provider_reference' not in result
    rows = [json.loads(line) for line in case.receipt_path.read_text().splitlines()]
    assert rows[2]['event'] == 'provider_accepted'
    assert rows[2]['provider_reference'] == 'provider-fixture'
    assert not any(row.get('event') == 'ledger_accepted' for row in rows)
    state = case.db.execute('SELECT state,provider_reference FROM post_purchase_executions').fetchone()
    assert state['state'] in ('claimed', 'uncertain') and state['provider_reference'] is None
    count = case.phases.count('send')
    assert subject.first_send_order(case.installation, ORDER, ORDER,
        'retry-ack.jsonl', runner=case.runner)['status'] == 'HOLD'
    assert case.phases.count('send') == count


@pytest.mark.parametrize('name', ['/absolute.jsonl', '../escape.jsonl', 'child/file.jsonl', 'child\\file.jsonl',
                                  '.', '..', '', '.hidden.jsonl'])
def test_receipt_basename_rejected_before_credentials_or_provider(case, monkeypatch, name):
    def forbidden(*_args, **_kwargs):
        pytest.fail('invalid destination must not load credentials or call providers')
    monkeypatch.setattr(operate, 'read_private', forbidden)
    monkeypatch.setattr(operate, 'Installation', forbidden)
    monkeypatch.setattr(case.api, 'request', forbidden)
    monkeypatch.setattr(sys, 'argv', ['operate.py', '--directory', str(case.installation.directory),
        '--credentials', '/must-not-be-read.json', 'first-send-order', '--order', ORDER,
        '--dry-run', '--receipt', name])
    with pytest.raises(SystemExit) as error:
        operate.main()
    assert error.value.code == 2
    assert not case.phases
    assert not case.stripe_calls
    assert not case.writes


@pytest.mark.parametrize('kind', ['installation_symlink', 'parent_symlink', 'root_symlink', 'file_symlink',
                                  'root_permissions', 'installation_permissions', 'wrong_owner'])
def test_receipt_root_rejects_untrusted_destinations_before_any_api(case, monkeypatch, tmp_path, kind):
    def forbidden(*_args, **_kwargs):
        pytest.fail('unsafe destination must fail before API/provider work')
    monkeypatch.setattr(case.api, 'request', forbidden)
    installation = case.installation
    root = case.receipt_path.parent
    outside = tmp_path / 'outside'
    outside.mkdir(mode=0o700)
    if kind in ('installation_symlink', 'parent_symlink'):
        alias = tmp_path / 'alias'
        target = installation.directory if kind == 'installation_symlink' else installation.directory.parent
        alias.symlink_to(target, target_is_directory=True)
        directory = alias if kind == 'installation_symlink' else alias / installation.directory.name
        installation = SimpleNamespace(directory=directory)
    elif kind == 'root_symlink':
        root.symlink_to(outside, target_is_directory=True)
    elif kind == 'file_symlink':
        root.mkdir(mode=0o700)
        target = outside / 'untouched'
        target.write_text('retain')
        case.receipt_path.symlink_to(target)
    elif kind == 'installation_permissions':
        installation.directory.chmod(0o755)
    else:
        root.mkdir(mode=0o755 if kind == 'root_permissions' else 0o700)
        if kind == 'wrong_owner':
            original = os.fstat
            expected = root.stat()

            def changed_owner(fd):
                info = original(fd)
                if (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
                    return SimpleNamespace(st_uid=os.geteuid() + 1, st_mode=info.st_mode)
                return info
            monkeypatch.setattr(subject.os, 'fstat', changed_owner)
    with pytest.raises((ValueError, OSError)):
        subject.first_send_order(installation, ORDER, ORDER, case.receipt_path.name, runner=case.runner)
    assert not case.phases
    assert not case.stripe_calls
    assert not case.writes
    if kind == 'root_permissions':
        assert stat.S_IMODE(root.stat().st_mode) == 0o755
    if kind == 'installation_permissions':
        assert stat.S_IMODE(installation.directory.stat().st_mode) == 0o755
        installation.directory.chmod(0o700)
    if kind == 'file_symlink':
        assert target.read_text() == 'retain'


def test_positive_journal_is_exclusive_private_and_inside_fixed_root(case):
    assert execute(case)['provider_accepted']
    assert case.receipt_path.parent == case.installation.directory / subject.RECEIPT_DIRECTORY
    assert stat.S_IMODE(case.receipt_path.parent.stat().st_mode) == 0o700
    assert case.receipt_path.parent.stat().st_uid == os.geteuid()
    assert stat.S_IMODE(case.receipt_path.stat().st_mode) == 0o600


def test_new_receipt_parent_is_synced_before_provider_attempt(case, monkeypatch):
    synced = []
    fsync = os.fsync
    base = case.installation.directory.stat()

    def observe(fd):
        fsync(fd)
        info = os.fstat(fd)
        synced.append((info.st_dev, info.st_ino))

    runner = case.runner

    def checked_runner(payload):
        if payload['phase'] == 'send':
            root = case.receipt_path.parent.stat()
            assert (base.st_dev, base.st_ino) in synced
            assert (root.st_dev, root.st_ino) in synced
            assert synced.index((base.st_dev, base.st_ino)) < synced.index((root.st_dev, root.st_ino))
        return runner(payload)

    monkeypatch.setattr(subject.os, 'fsync', observe)
    assert subject.first_send_order(case.installation, ORDER, ORDER,
        case.receipt_path.name, runner=checked_runner)['provider_accepted']


def test_receipt_parent_sync_failure_stops_before_any_api(case, monkeypatch):
    def fail(_fd):
        raise OSError('parent sync failed')

    def forbidden(*_args, **_kwargs):
        pytest.fail('parent sync failure must stop before API calls')

    monkeypatch.setattr(subject.os, 'fsync', fail)
    monkeypatch.setattr(case.api, 'request', forbidden)
    with pytest.raises(OSError, match='parent sync failed'):
        execute(case)
    assert not case.phases
    assert not case.stripe_calls
    assert not case.writes


def test_descriptor_snapshot_preserves_native_fingerprint_order_and_capture(tmp_path, monkeypatch):
    for name in ('a/z', 'a-b', 'a.txt', 'commerce/catalogue.csv',
                 'storefront/site-config.js', 'storefront/storefront-config.js'):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
    expected = tree_hash(tmp_path)

    def forbidden(_path):
        pytest.fail('snapshot must not reopen paths for reads or a second tree hash')

    monkeypatch.setattr(subject.Path, 'read_bytes', forbidden)
    checksum, captured = subject.snapshot_bytes(tmp_path)
    assert checksum == expected
    assert set(captured) == {'commerce/catalogue.csv', 'storefront/site-config.js',
                             'storefront/storefront-config.js'}
    assert captured['commerce/catalogue.csv'] == b'commerce/catalogue.csv'


@pytest.mark.parametrize('swap', ['file_symlink', 'file_replacement', 'directory_symlink',
                                'directory_replacement', 'file_fifo'])
def test_snapshot_open_races_stop_before_claim_or_provider(case, monkeypatch, swap):
    root = subject.Path(case.installation.config['merchant_inputs'])
    target = root / ('commerce' if swap.startswith('directory') else 'commerce/catalogue.csv')
    original_open = os.open
    swapped = False

    def replace(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if not swapped and dir_fd is not None and path == target.name:
            swapped = True
            retained = target.with_name(target.name + '-retained')
            target.rename(retained)
            if swap.endswith('symlink'):
                target.symlink_to(retained, target_is_directory=swap.startswith('directory'))
            elif swap == 'file_fifo':
                os.mkfifo(target)
            elif swap == 'directory_replacement':
                target.mkdir()
            else:
                target.write_bytes(retained.read_bytes())
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(subject.os, 'open', replace)
    assert execute(case)['status'] == 'HOLD'
    assert swapped
    assert not case.phases
    assert not case.stripe_calls
    assert not case.writes


def test_snapshot_opened_oversize_file_rejected_without_read(tmp_path, monkeypatch):
    path = tmp_path / 'large'
    with path.open('wb') as stream:
        stream.truncate(subject.SNAPSHOT_MAX_BYTES + 1)

    def forbidden(*_args):
        pytest.fail('oversize opened file must not be read')

    monkeypatch.setattr(subject.os, 'read', forbidden)
    with pytest.raises(ValueError, match='bounded byte count'):
        subject.snapshot_bytes(tmp_path)


def test_snapshot_mutation_during_descriptor_read_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / 'mutable'
    path.write_bytes(b'approved')
    original_read = os.read
    changed = False

    def mutate(fd, count):
        nonlocal changed
        raw = original_read(fd, count)
        if not changed:
            changed = True
            path.write_bytes(b'replaced bytes')
        return raw

    monkeypatch.setattr(subject.os, 'read', mutate)
    with pytest.raises(ValueError, match='changed while reading'):
        subject.snapshot_bytes(tmp_path)


@pytest.mark.parametrize('kind', ['hidden', 'symlink', 'special', 'entries', 'bytes'])
def test_snapshot_descriptor_walk_rejects_unsafe_or_unbounded_entries(tmp_path, monkeypatch, kind):
    if kind == 'hidden':
        (tmp_path / '.hidden').mkdir()
    elif kind == 'symlink':
        (tmp_path / 'link').symlink_to(tmp_path, target_is_directory=True)
    elif kind == 'special':
        os.mkfifo(tmp_path / 'fifo')
    else:
        (tmp_path / 'one').write_bytes(b'12')
        (tmp_path / 'two').write_bytes(b'34')
        monkeypatch.setattr(subject, 'SNAPSHOT_MAX_ENTRIES' if kind == 'entries' else 'SNAPSHOT_MAX_BYTES', 1)
    with pytest.raises(ValueError):
        subject.snapshot_bytes(tmp_path)


@pytest.mark.parametrize('kind', ['root_permissions', 'root_symlink', 'final_symlink', 'existing', 'parent_symlink'])
def test_cli_directory_precheck_precedes_credentials_json_load(case, monkeypatch, tmp_path, kind):
    root = case.receipt_path.parent
    directory = case.installation.directory
    outside = tmp_path / 'outside-cli'
    outside.mkdir(mode=0o700)
    if kind == 'root_symlink':
        root.symlink_to(outside, target_is_directory=True)
    elif kind == 'parent_symlink':
        alias = tmp_path / 'parent-alias'
        alias.symlink_to(directory.parent, target_is_directory=True)
        directory = alias / directory.name
    else:
        root.mkdir(mode=0o755 if kind == 'root_permissions' else 0o700)
        if kind == 'existing':
            case.receipt_path.write_text('retain')
        elif kind == 'final_symlink':
            case.receipt_path.symlink_to(outside / 'missing')

    def forbidden(*_args, **_kwargs):
        pytest.fail('unsafe CLI directory must not load credentials or inspect providers')
    monkeypatch.setattr(operate, 'read_private', forbidden)
    monkeypatch.setattr(operate, 'Installation', forbidden)
    monkeypatch.setattr(case.api, 'request', forbidden)
    monkeypatch.setattr(sys, 'argv', ['operate.py', '--directory', str(directory),
        '--credentials', '/must-not-be-read.json', 'first-send-order', '--order', ORDER,
        '--dry-run', '--receipt', case.receipt_path.name])
    with pytest.raises(SystemExit) as error:
        operate.main()
    assert error.value.code == 1
    assert not case.phases
    assert not case.stripe_calls
    assert not case.writes


def repin_fixture_snapshot(case):
    """Model independently approved retained bytes, not a runtime override or hash repair."""
    root = subject.Path(case.installation.config['merchant_inputs'])
    checksum = tree_hash(root)
    case.installation.config['merchant_inputs_sha256'] = checksum
    case.installation.state['config']['merchant_inputs_sha256'] = checksum
    case.installation.state['deployment']['catalogue_config']['merchant_inputs_sha256'] = checksum
    path = case.installation.directory / 'releases/first/build.json'
    build = json.loads(path.read_text())
    build['merchant_inputs_sha256'] = checksum
    build['catalogue_config']['merchant_inputs_sha256'] = checksum
    path.write_text(json.dumps(build))


def test_retained_only_reviews_client_drift_passes_first_send_but_latest_validator_rejects(case, monkeypatch):
    root = subject.Path(case.installation.config['merchant_inputs'])
    site = root / 'storefront'
    for dest, source in operate.REVIEW_CLIENT_FILES.items():
        (site / dest).write_bytes((subject.ROOT / source).read_bytes())
    (site / 'review').mkdir()
    for filename, mode in [('index.html', 'review'), ('manage.html', 'manage')]:
        (site / 'review' / filename).write_text(
            f'<section data-native-review="{mode}"><div id="content"></div><p id="message"></p>'
            '<dialog id="confirm-dialog"><button data-dialog-cancel></button>'
            '<button data-dialog-confirm></button></dialog></section>'
            '<script type="module" src="/theme/review-presenter.mjs"></script>')
    reader = site / 'theme/reviews.mjs'
    reader.write_bytes(reader.read_bytes() + b'\n// approved retained reader, older than the checkout\n')
    repin_fixture_snapshot(case)
    for dest, source in {**operate.CORE_CLIENT_FILES, **operate.REVIEW_CLIENT_FILES}.items():
        same = (site / dest).read_bytes() == (subject.ROOT / source).read_bytes()
        assert same is (dest != 'theme/reviews.mjs')
    case.installation.config['reviews_enabled'] = True
    try:
        with pytest.raises(ValueError, match='review client differs'):
            case.installation.verify_merchant_inputs()
    finally:
        case.installation.config['reviews_enabled'] = False
    parsed = []
    original = subject.parse_retained_titles

    def parse(*args):
        parsed.append(True)
        return original(*args)
    monkeypatch.setattr(subject, 'parse_retained_titles', parse)
    result = subject.first_send_order(case.installation, ORDER, None, case.receipt_path.name,
                                     runner=case.runner, dry_run=True)
    assert result['status'] == 'PLAN_NO_SEND'
    assert parsed == [True]
    assert not case.writes
    assert 'send' not in case.phases


@pytest.mark.parametrize('failure', ['file_drift', 'pin_disagreement', 'symlink', 'identity', 'catalogue'])
def test_retained_snapshot_rejects_drift_unsafe_paths_and_identity_before_claim(case, failure):
    root = subject.Path(case.installation.config['merchant_inputs'])
    saved = root.with_name(root.name + '-saved')
    if failure == 'file_drift':
        path = root / 'storefront/theme/core-storefront.js'
        path.write_bytes(path.read_bytes() + b'\n// unauthorized drift\n')
    elif failure == 'pin_disagreement':
        case.installation.state['config']['merchant_inputs_sha256'] = '0' * 64
    elif failure == 'symlink':
        root.rename(saved)
        root.symlink_to(saved, target_is_directory=True)
    elif failure == 'identity':
        path = root / 'storefront/storefront-config.js'
        path.write_text(path.read_text().replace('Merchant', 'Wrong merchant'))
        repin_fixture_snapshot(case)
    else:
        path = root / 'commerce/catalogue.csv'
        path.write_bytes(path.read_bytes() + path.read_bytes().splitlines(keepends=True)[1])
        repin_fixture_snapshot(case)
    try:
        assert execute(case)['status'] == 'HOLD'
        assert not case.stripe_calls
        assert not case.phases
        assert not case.writes
    finally:
        if failure == 'symlink':
            root.unlink()
            saved.rename(root)
