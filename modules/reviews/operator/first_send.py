"""Explicit TEST exact-order first send; never activates or drains an installation."""
import asyncio
import base64
import csv
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

from cloud import CloudError, stripe
from post_purchase_operator import OFF, SETTLE_SECONDS
from topology import graph, secret_bindings

from cartray.order_access import issue_order_access
from cartray.post_purchase import OrderReceiptDispatcher
from cartray.settlement import StripeSettlementService, _is_settled
from cartray.store import D1OrderStore, _results
from cartray.stripe import CheckoutMetadataVerifier, StripeCheckoutSessionRetriever

ROOT = Path(__file__).resolve().parents[3]
RUNNER = Path(__file__).with_name('first_send_runner.mjs')

# Comparison-only copies of the four native mutation shapes; execution remains in core helpers.
NATIVE_MUTATIONS = (
    "INSERT OR IGNORE INTO post_purchase_executions "
    "(merchant_id,environment,order_id,workflow_key,action_digest,state,created_at,updated_at) "
    "SELECT ?,?,?,'order-receipt',?,'claimed',?,? WHERE NOT EXISTS ( "
    "SELECT 1 FROM post_purchase_executions WHERE merchant_id=? AND environment=? AND order_id=?)",
    "UPDATE post_purchase_executions SET state='accepted',provider_reference=?,updated_at=? "
    "WHERE merchant_id=? AND environment=? AND order_id=? AND workflow_key='order-receipt' AND state='claimed'",
    "UPDATE post_purchase_executions SET state='uncertain',updated_at=? "
    "WHERE merchant_id=? AND environment=? AND order_id=? AND workflow_key=? AND state='claimed'",
    "INSERT OR IGNORE INTO order_access(merchant,environment,order_id,token_digest) "
    "SELECT ?,?,?,? WHERE EXISTS ( SELECT 1 FROM checkout_sessions s JOIN outbox o ON o.order_id=s.order_id "
    "WHERE s.order_id=? AND s.settlement_state='confirmed' AND o.event_type='OrderConfirmed') "
    "AND EXISTS (SELECT 1 FROM post_purchase_installation WHERE singleton=1 AND merchant_id=? AND environment=?)",
)


def sha(value):
    return hashlib.sha256(value).hexdigest()


def local_runner(payload):
    """Only stdin carries credentials; never retain subprocess output on failure."""
    result = subprocess.run(['node', str(RUNNER)], input=json.dumps(payload), capture_output=True,
        text=True, timeout=20, check=False,
        pass_fds=(payload['journal']['fd'],) if payload.get('phase') == 'send' else (),
        env={key: os.environ[key] for key in ('PATH', 'HOME') if key in os.environ})
    if result.returncode or len(result.stdout) > 4096:
        raise ValueError('local registered handler failed; inspect native receipt claim before any further action')
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise ValueError('local registered handler returned an invalid result') from None


class Database:
    """Preserve native D1 statement results, including atomic claim change counts; no retry."""

    def __init__(self, api, identifier, order_id, *, merchant, dry_run=False):
        self.api, self.identifier, self.order_id = api, identifier, order_id
        self.merchant, self.dry_run = merchant, dry_run

    def prepare(self, sql):
        normalized = ' '.join(sql.split())
        read = normalized.startswith('SELECT ')
        if (any(marker in normalized for marker in (';', '--', '/*'))
                or (read and re.search(r'\b(?:INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER|PRAGMA)\b', normalized))
                or (not read and (self.dry_run or normalized not in NATIVE_MUTATIONS))):
            raise ValueError('first send refuses non-native mutation')
        return Statement(self, sql, read)

    def validate_mutation(self, sql, params):
        shape = NATIVE_MUTATIONS.index(' '.join(sql.split()))
        lengths = (9, 5, 5, 7)
        identities = (
            {0: self.merchant, 1: 'test', 2: self.order_id, 6: self.merchant, 7: 'test', 8: self.order_id},
            {2: self.merchant, 3: 'test', 4: self.order_id},
            {1: self.merchant, 2: 'test', 3: self.order_id, 4: 'order-receipt'},
            {0: self.merchant, 1: 'test', 2: self.order_id, 4: self.order_id, 5: self.merchant, 6: 'test'},
        )
        if (self.dry_run or len(params) != lengths[shape]
                or any(params[index] != value for index, value in identities[shape].items())):
            raise ValueError('native mutation identity differs from exact-order TEST grant')
        if shape == 0:
            expected = sha(f'order-receipt-v1:{self.merchant}:test:{self.order_id}'.encode())
            valid = params[3] == expected and type(params[4]) is int and params[4] > 0 and params[4] == params[5]
        elif shape == 1:
            valid = (isinstance(params[0], str) and 0 < len(params[0]) <= 256
                     and type(params[1]) is int and params[1] > 0)
        elif shape == 2:
            valid = type(params[0]) is int and params[0] > 0
        else:
            valid = isinstance(params[3], str) and re.fullmatch('[a-f0-9]{64}', params[3])
        if not valid:
            raise ValueError('native mutation parameters differ from the approved shape')


class Statement:
    def __init__(self, database, sql, read):
        self.database, self.sql, self.read, self.params = database, sql, read, ()

    def bind(self, *params):
        self.params = params
        return self

    async def all(self):
        if not self.read:
            self.database.validate_mutation(self.sql, self.params)
        result = self.database.api.request(f'd1/database/{self.database.identifier}/query', 'POST',
            {'sql': self.sql, 'params': list(self.params)})
        if (not isinstance(result, list) or len(result) != 1 or result[0].get('success') is not True
                or not isinstance(result[0].get('results'), list)
                or type(result[0].get('meta', {}).get('changes')) is not int):
            raise ValueError('native D1 result unavailable; do not retry an unresolved claim')
        if self.read and result[0]['meta']['changes'] != 0:
            raise ValueError('first-send read reported a mutation')
        return result[0]

    async def run(self):
        return await self.all()


class StripeReader:
    def __init__(self, key):
        self.key, self.session = key, None

    async def get(self, path, params):
        value = stripe(self.key, path.removeprefix('/v1/') + ('?' + urlencode(params) if params else ''))
        if '/line_items' not in path:
            self.session = value
        return value


class ProjectionVerifier:
    def __init__(self, public_key, runner):
        self.public_key, self.runner = public_key, runner

    async def verify(self, payload, signature):
        return self.runner({'phase': 'verify', 'public_key': self.public_key,
            'payload': base64.b64encode(payload).decode(), 'signature': base64.b64encode(signature).decode()}) == {
                'verified': True}


def preflight(installation, observe=None):
    observe = observe or (lambda _stage: None)
    observe('installation_policy')
    installation.require_post_purchase_off()
    if not installation.has_post_purchase or not installation.consolidated:
        raise ValueError('first send requires the retained consolidated TEST receipt installation')
    deployment, _, build = installation.post_purchase_runtime(observe=observe)
    observe('merchant_inputs')
    installation.verify_merchant_inputs()
    if build.get('merchant_inputs_sha256') != installation.config.get('merchant_inputs_sha256'):
        raise ValueError('first send requires the retained verified merchant snapshot')
    observe('credential_handoff')
    installation.check_post_purchase_handoff()
    observe('resource_mapping')
    installation.check_resource_config_compatibility(build)
    if 'fulfilment' in installation.config and build.get('resource_config_sha256') != sha(
            installation.credentials['fulfilment_resources'].encode()):
        raise ValueError('first send requires the retained resource mapping fingerprint')
    observe('active_off_bindings')
    installation.check_current_post_purchase_off()
    observe('artifact_integrity')
    installation.artifact_modules('source', build)
    modules = installation.artifact_modules('post-purchase', build)
    if len(modules) != 1 or modules[0][0] != 'post-purchase.mjs':
        raise ValueError('retained registered handler must be the exact bundled module')
    path = installation.directory / 'releases' / build.get('release_id', build['commit']) / 'post-purchase.mjs'
    if path.is_symlink() or not path.is_absolute():
        raise ValueError('retained registered handler must be an explicit regular artifact')
    handler = {'path': str(path), 'sha256': build['artifacts']['post-purchase']['post-purchase.mjs']}
    return dict(deployment['versions']), handler


def receipt_titles(installation):
    """Display metadata only, read from the actual verified retained merchant CSV."""
    installation.verify_merchant_inputs()
    if 'merchant_inputs' not in installation.config:
        return {}
    path = Path(installation.config['merchant_inputs']) / 'commerce/catalogue.csv'
    with path.open(encoding='utf-8', newline='') as stream:
        return {row['product_key']: row['title'] for row in csv.DictReader(stream)}


async def reviews_fingerprints(database, merchant, order_id):
    """Hash complete exact-scope rows; no raw choices, message tokens or references leave memory."""
    result = {}
    for table in ('review_invitation_checkout_choices', 'review_invitation_checkout_grants', 'order_review_messages'):
        scope, params = ('merchant_id=? AND environment=? AND order_id=?', (merchant, 'test', order_id)) if (
            table == 'order_review_messages') else ('order_id=?', (order_id,))
        rows = _results(await database.prepare(f'SELECT * FROM {table} WHERE {scope}').bind(*params).all())
        if len(rows) > 1:
            raise ValueError('Reviews fingerprint scope is ambiguous')
        value = {'merchant': merchant, 'environment': 'test', 'order_id': order_id, 'table': table, 'rows': rows}
        result[table] = {'rows': len(rows), 'sha256': sha(json.dumps(
            value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode())}
    return result


async def send(installation, order_id, runner, receipt, *, dry_run=False, journal=None, record_ledger=None):
    if not dry_run and (journal is None or record_ledger is None):
        raise ValueError('first send requires a durable private operation journal')
    def observe(stage):
        receipt['stage'] = stage

    versions, retained_handler = preflight(installation, observe)
    expected = (versions, retained_handler)
    observe('checkpoint_classification')
    fence = installation.post_purchase_fence()
    if fence['status'] != 'retained':
        raise ValueError('retained installation/checkpoint required; never initialise a first-send fence')
    checkpoint = {key: fence[key] for key in ('activation_watermark', 'last_outbox_id')}
    observe('settle_delay')
    time.sleep(SETTLE_SECONDS)
    if preflight(installation, observe) != expected:
        raise ValueError('OFF deployment changed while settling')
    merchant = installation.config['store_key']
    db = Database(installation.api, installation.db('commerce'), order_id, merchant=merchant, dry_run=dry_run)

    async def rows(sql, *params):
        return _results(await db.prepare(sql).bind(*params).all())

    observe('reviews_observation')
    receipt['reviews_before'] = await reviews_fingerprints(db, merchant, order_id)
    observe('confirmed_order')
    claims = await rows('SELECT workflow_key,state FROM post_purchase_executions '
        'WHERE merchant_id=? AND environment=? AND order_id=?', merchant, 'test', order_id)
    if claims:
        raise ValueError('existing receipt or legacy claim: first send forbidden, never retry')
    context = await D1OrderStore(db).settlement_context(order_id)
    order = context.order
    if context.settlement_state != 'confirmed' or context.settlement_session_id != context.checkout_session_id:
        raise ValueError('order lacks confirmed settlement identity')
    events = await rows("SELECT payload_json FROM outbox WHERE order_id=? AND event_type='OrderConfirmed'", order_id)
    if len(events) != 1 or json.loads(events[0]['payload_json']) != {
            'order_id': order_id, 'session_id': context.checkout_session_id, 'items_digest': order.items_digest}:
        raise ValueError('immutable OrderConfirmed event mismatch')
    if 'fulfilment' in installation.config:
        resources = json.loads(installation.credentials['fulfilment_resources'])
        if any(resource not in resources for item in order.items for resource in item.fulfilment_resources):
            raise ValueError('purchased resource missing from the retained resource mapping')
        existing_access = await rows('SELECT revoked_at FROM order_access WHERE merchant=? AND environment=? '
            'AND order_id=?', merchant, 'test', order_id)
        if any(row['revoked_at'] is not None for row in existing_access):
            raise ValueError('revoked order access cannot be reissued')
    vault = installation.vault()
    observe('stripe_payment')
    installation.provider_ready()
    reader = StripeReader(vault['post_purchase_stripe_test_key'])
    session = await StripeCheckoutSessionRetriever(reader).retrieve(context.checkout_session_id)
    if (session.livemode or not session.session_id.startswith('cs_test_')
            or session.mode != 'payment' or session.metadata.get('cr_order_id') != order_id
            or not _is_settled(session.amount_total_minor, session.status, session.payment_status)
            or session.amount_total_minor != order.subtotal_minor):
        raise ValueError('authoritative Stripe TEST payment mismatch')
    observe('signed_projection')
    verifier = CheckoutMetadataVerifier('test', {
        installation.config['namespace']: ProjectionVerifier(vault['signing_public'], runner)})
    projection = await verifier.verify(session_id=session.session_id, metadata=session.metadata)
    StripeSettlementService._reconcile(context, session, projection)
    nodes, _ = graph(installation, versions, post_purchase_modes=OFF)
    env = {**nodes['post-purchase']['vars'],
           **{item['name']: item['text'] for item in secret_bindings(installation, 'post-purchase')}}
    if env.get('DELIVERY_MODE') != 'disabled' or env.get('ENVIRONMENT') != 'test':
        raise ValueError('local handler must originate in the retained OFF TEST graph')
    names = receipt_titles(installation)

    def title(key):
        value = names.get(key, 'Purchased item')
        if not isinstance(value, str):
            return 'Purchased item'
        value = ' '.join(''.join(char if char.isprintable() else ' ' for char in value).split())
        return value[:100] or 'Purchased item'

    envelope = {'type': 'order_confirmation', 'merchant': merchant, 'environment': 'test',
        'order_id': order_id, 'session_id': session.session_id, 'access_url': None,
        'items': [{'product_key': item.product_key, 'quantity': item.quantity, 'title': title(item.product_key)}
                  for item in order.items]}
    email = reader.session.get('customer_details', {}).get('email')
    if not isinstance(email, str) or not email or not email.isascii():
        raise ValueError('Stripe purchaser unavailable')
    grant = {'schema': 1, 'operation_id': receipt['operation_id'],
        'environment': 'test', 'merchant': merchant, 'order_id': order_id,
        'session_id': session.session_id, 'purchaser_sha256': sha(email.lower().encode()),
        'items_sha256': sha(json.dumps(envelope['items'], separators=(',', ':'), ensure_ascii=False).encode())}
    observe('recipient_evidence')
    evidence = runner({'phase': 'evidence', 'env': env, 'envelope': envelope, 'grant': grant,
                       'handler': retained_handler})
    if evidence != {'purchaser_sha256': grant['purchaser_sha256']}:
        raise ValueError('registered handler purchaser evidence mismatch')
    receipt.update(purchaser_verified=True, merchant=merchant, database_id=installation.db('commerce'),
        account_id=installation.config['account_id'], off_versions=versions, checkpoint_before=checkpoint,
        merchant_inputs_sha256=installation.config.get('merchant_inputs_sha256'), projection_verified=True,
        resource_mapping_verified='fulfilment' in installation.config,
        retained_handler_sha256=retained_handler['sha256'])
    if preflight(installation, observe) != expected:
        raise ValueError('OFF deployment changed before claim')

    async def handler(purchase):
        if (purchase.order_id != order_id or purchase.session_id != session.session_id
                or purchase.items != tuple((item.product_key, item.quantity) for item in order.items)):
            raise ValueError('native claimed purchase differs from the exact-order grant')
        if 'fulfilment' in installation.config:
            token = await issue_order_access(db, vault['order_access'], merchant, 'test', order_id)
            envelope['access_url'] = env['STOREFRONT_ORIGIN'] + nodes['source']['vars']['CARTRAY_ORDER_ACCESS_PATH'] \
                + '#token=' + token
        outcome = runner({'phase': 'send', 'env': env, 'envelope': envelope, 'grant': grant, 'journal': journal,
                          'handler': retained_handler})
        reference = outcome.get('provider_reference')
        if (outcome.get('accepted') is not True or not isinstance(reference, str)
                or not 0 < len(reference) <= 256):
            raise ValueError('provider acceptance unconfirmed')
        receipt['provider_accepted'] = True
        receipt['provider_reference_sha256'] = sha(reference.encode())
        return reference

    if dry_run:
        receipt['status'] = 'PLAN_NO_SEND'
    else:
        observe('native_receipt_dispatch')
        dispatcher = OrderReceiptDispatcher(db, merchant, 'test', {'receipt': handler})
        result = await dispatcher.dispatch(order_id, max_new_claims=1)
        receipt['native_outcome'] = result['receipt']
        receipt['status'] = 'ACCEPTED_NOT_DELIVERED' if result == {'receipt': 'accepted'} else 'HOLD'
        if result == {'receipt': 'accepted'}:
            record_ledger()
    observe('checkpoint_readback')
    after = installation.post_purchase_fence()
    receipt['checkpoint_unchanged'] = all(after[key] == value for key, value in checkpoint.items())
    receipt['hosted_off_unchanged'] = preflight(installation, observe) == expected
    if not receipt['checkpoint_unchanged'] or not receipt['hosted_off_unchanged']:
        receipt['status'] = 'HOLD'


def failure_category(error):
    if isinstance(error, (PermissionError, CloudError)) and (
            isinstance(error, PermissionError) or re.search(r'\bHTTP (401|403)\b', str(error))):
        return 'access_denied'
    if isinstance(error, (ValueError, FileNotFoundError)):
        return 'mismatch'
    if isinstance(error, OSError) or (isinstance(error, CloudError) and 'unavailable' in str(error)):
        return 'transport'
    return 'unclassified'


def first_send_order(installation, order_id, confirm_test_order, output, *, runner=local_runner, dry_run=False):
    if (not re.fullmatch(r'cr_[a-f0-9]{32}', order_id or '')
            or (not dry_run and confirm_test_order != order_id)):
        raise ValueError('explicit matching TEST exact-order grant required')
    output = Path(output)
    if not output.is_absolute():
        raise ValueError('operation receipt must be a new absolute protected path')
    receipt = {'schema': 'cartray-first-send-order-v1', 'environment': 'test', 'order_id': order_id,
               'operation_id': uuid4().hex,
               'started_at': int(time.time()), 'dry_run': dry_run, 'status': 'HOLD',
               'provider_accepted': False, 'delivered': False, 'reviews_unchanged': None}
    # Append-only intent and outcome: a crash leaves HOLD evidence, not a retry grant.
    fd = os.open(output, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a') as stream:
        os.fchmod(stream.fileno(), 0o600)

        def record(event=None):
            stream.write(json.dumps(receipt if event is None else event, sort_keys=True) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

        def ledger_accepted():
            record({'schema': receipt['schema'], 'event': 'ledger_accepted', 'environment': 'test',
                'operation_id': receipt['operation_id'], 'order_id': order_id,
                'observed_at': int(time.time()), 'delivered': False})

        def reconcile_journal():
            raw = os.pread(fd, 1048577, 0)
            if len(raw) > 1048576:
                raise ValueError('operation journal exceeds bound')
            events = [json.loads(line) for line in raw.splitlines()]
            events = [event for event in events if event.get('operation_id') == receipt['operation_id']]
            attempted = any(event.get('event') == 'provider_attempt_started' for event in events)
            accepted = [event for event in events if event.get('event') == 'provider_accepted']
            persisted = any(event.get('event') == 'ledger_accepted' for event in events)
            receipt['provider_outcome'] = 'accepted' if accepted else 'unknown' if attempted else 'not_attempted'
            receipt['provider_accepted'] = True if accepted else None if attempted else False
            receipt['ledger_outcome'] = 'accepted' if persisted else 'unresolved' if attempted else 'not_attempted'
            if accepted:
                receipt['provider_reference_sha256'] = sha(accepted[-1]['provider_reference'].encode())
            if attempted and not persisted:
                receipt['status'] = 'HOLD'

        record()
        try:
            asyncio.run(send(installation, order_id, runner, receipt,
                dry_run=dry_run, journal={'fd': fd, 'operation_id': receipt['operation_id'], 'order_id': order_id},
                record_ledger=ledger_accepted))
        except Exception as error:
            receipt.update(status='HOLD', failure_stage=receipt.get('stage', 'initialization'),
                           failure_category=failure_category(error),
                           error='first send stopped; inspect exact-order native ledger; do not retry')
        finally:
            try:
                if 'reviews_before' not in receipt:
                    receipt.update(status='HOLD', reviews_status=(
                        'unresolved' if receipt.get('stage') == 'reviews_observation' else 'not_observed'))
                else:
                    database = Database(installation.api, installation.db('commerce'), order_id,
                                        merchant=installation.config['store_key'], dry_run=True)
                    receipt['reviews_after'] = asyncio.run(reviews_fingerprints(
                        database, installation.config['store_key'], order_id))
                    receipt['reviews_unchanged'] = receipt['reviews_before'] == receipt['reviews_after']
                    if not receipt['reviews_unchanged']:
                        receipt['status'] = 'HOLD'
            except Exception:
                receipt.update(status='HOLD', reviews_unchanged=None, reviews_status='unresolved')
            try:
                reconcile_journal()
            except Exception:
                receipt.update(status='HOLD', provider_accepted=None,
                               error='operation journal unresolved; inspect native ledger; do not retry')
            record()
    return {key: receipt[key] for key in ('status', 'provider_accepted', 'delivered')}
