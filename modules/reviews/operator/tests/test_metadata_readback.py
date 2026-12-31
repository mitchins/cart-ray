"""Fixed Worker/native readbacks with actual SQLite, HTTP framing and API tracking."""

import base64
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
from kinglet import MockD1Database, TestClient
from test_lifecycle import lifecycle
from test_operations import operations

from cartray.worker import create_app

# isort: split
# The fixture imports above establish the standalone operator module path.
from metadata_readback import MetadataReadback, load_identity

DB = '11111111-1111-4111-8111-111111111111'
VERSION = '22222222-2222-4222-8222-222222222222'
TOKEN = 'bounded-existing-token-' * 3


@pytest.fixture
def remote(tmp_path):
    op, provider, cloud, _, _ = lifecycle(tmp_path)
    op.seed_subjects()
    old_db = op.db('commerce')
    cloud.databases[DB] = cloud.databases.pop(old_db)
    op.state['resources'] = {key: value for key, value in op.state['resources'].items()
                             if not key.startswith('database:')}
    op.state['resources']['database:commerce'] = {'id': DB, 'name': op.name('commerce')}
    vault = op.vault()
    op.config.update(source_mode='private', source_api_path='/api/commerce', store_key='acorn-store',
                     post_purchase_config='fixture')
    op.post_purchase_actions = lambda: {}
    for field in op.post_purchase_vault_fields:
        vault[field] = TOKEN if field == 'post_purchase_token' else 'fixture'
        op.state['secret_fingerprints'][field] = operations.digest(vault[field].encode())
    operations.atomic_json(op.vault_path, vault)
    op.state['deployment'] = {'versions': {'source': VERSION}}
    provider.account = op.config['account_id']
    evidence = {
        'schema': 'ep.existing-uat-database-identity.v1', 'authority': 'existing-operator-oauth-read-only',
        'account_id': op.config['account_id'], 'credentials_exported': False,
        'database': {'uuid': DB, 'name': op.name('commerce')},
        'db_binding': {'name': 'DB', 'type': 'd1', 'database_id': DB, 'id': DB},
        'inventory_sha256': 'a' * 64, 'observed_at': '2026-12-29T23:38:28+00:00',
        'source_worker': op.name('source'), 'source_version': VERSION,
    }
    path = tmp_path / 'identity.json'
    operations.atomic_json(path, evidence)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    actual = {'id': VERSION, 'resources': {'bindings': [
        {'name': 'DB', 'type': 'd1', 'database_id': DB},
        {'name': 'CF_VERSION_METADATA', 'type': 'version_metadata'},
        {'name': 'CARTRAY_POST_PURCHASE_TOKEN', 'type': 'secret_text'},
        *[{'name': name, 'type': 'plain_text', 'text': value} for name, value in (
            ('CARTRAY_ENVIRONMENT', 'test'), ('CARTRAY_INSTALLATION_ID', op.config['namespace']),
            ('CARTRAY_MERCHANT_ID', op.config['store_key']), ('CARTRAY_SOURCE_API_PATH', '/api/commerce'))],
    ]}}
    connection = cloud.databases[DB][1]
    database = MockD1Database()
    connection.backup(database.conn)
    connection.close()
    connection = database.conn
    cloud.databases[DB] = (cloud.databases[DB][0], connection)
    env = {'DB': database, 'CF_VERSION_METADATA': SimpleNamespace(id=VERSION),
           'CARTRAY_ENVIRONMENT': 'test', 'CARTRAY_POST_PURCHASE_MODE': 'disabled',
           'CARTRAY_POST_PURCHASE_TOKEN': TOKEN, 'CARTRAY_MERCHANT_ID': op.config['store_key'],
           'CARTRAY_SOURCE_API_PATH': '/api/commerce',
           'CARTRAY_INSTALLATION_ID': op.config['namespace']}
    client = TestClient(create_app(), env=env)
    events = []
    connection.set_trace_callback(lambda sql: events.append(('sqlite', sql)))

    def version(name):
        events.append(('version', name))
        return copy.deepcopy(actual)

    def request(url, method='GET', *args, **kwargs):
        events.append(('request', url, method))
        assert url == f'workers/scripts/{op.name("source")}/subdomain' and method == 'GET'
        return {'enabled': False, 'previews_enabled': False}

    def no_d1_rest(*args, **kwargs):
        pytest.fail('remote metadata must not use D1 REST or SQL interception')

    def send(payload, headers=None, raw=None):
        body = json.dumps(payload) if raw is None else raw
        return client.request('POST', '/internal/operator-readback', data=body,
                              headers={'content-type': 'application/json', 'content-length': str(len(body.encode())),
                                       'authorization': 'Bearer ' + TOKEN, **(headers or {})})

    def private(service, route, body=None, token=None, method='POST'):
        events.append(('private', service, route, body))
        assert service == 'SOURCE' and route == '/internal/operator-readback' and method == 'POST'
        assert token == TOKEN
        status, _, raw = send(body)
        if status != 200:
            raise operations.CloudError('fixed metadata unavailable')
        return json.loads(raw)

    provider.version, provider.request, provider.query = version, request, no_d1_rest
    op.private = private
    op.metadata_readback = MetadataReadback(op, path, digest)
    return SimpleNamespace(op=op, cloud=cloud, actual=actual, events=events, env=env, evidence=evidence,
                           path=path, digest=digest, connection=connection, send=send)


def test_fixed_metadata_preserves_actual_schema_suppression_subjects_and_fence(remote):
    before = list(remote.connection.iterdump())
    remote.events.clear()
    remote.op.check_schema()
    remote.op.pin_suppression()
    remote.op.verify_existing_review_subjects()
    assert remote.op.post_purchase_fence()['status'] == 'uninitialised'
    events = list(remote.events)
    assert list(remote.connection.iterdump()) == before
    reads = [event for event in events if event[0] == 'private']
    assert reads and all(set(event[3]) == {'operation', 'arguments'} for event in reads)
    assert all(event[1].startswith('SELECT') for event in events if event[0] == 'sqlite')
    subject_reads = sum(event[3]['operation'].startswith('review-') for event in reads)
    assert sum(event[0] == 'version' for event in events) >= 2 * (len(reads) - subject_reads) + 2


@pytest.fixture(params=['private', 'https'])
def batch_remote(remote, request, monkeypatch):
    if request.param == 'https':
        remote.op.config['storefront_origin'] = 'https://shop.example.test'
        remote.op.metadata_readback.readback_origin = 'https://shop.example.test'

        def https(origin, payload, token):
            assert origin == 'https://shop.example.test'
            return remote.op.private('SOURCE', '/internal/operator-readback', payload, token)

        monkeypatch.setattr('metadata_readback.read_https', https)
    return remote


def test_subject_batch_93_subjects_preserves_visibility_but_batches_identity_gets(batch_remote, monkeypatch):
    from cloud import API

    monkeypatch.setattr('metadata_readback.monotonic', lambda: 100.0)
    remote = batch_remote
    subjects = [(f'batch-{i}', f'/products/batch-{i}/', f'Batch {i}') for i in range(93)]
    remote.op.config['subject_details'] = subjects
    remote.op.config.pop('store_review_subject', None)
    db = remote.connection
    db.executemany("INSERT INTO review_subjects VALUES ('acorn-store','test',?,'product',?)",
                   [(subject, path) for subject, path, _ in subjects])
    db.executemany("INSERT INTO review_subject_display_names VALUES ('acorn-store','test',?,?)",
                   [(subject, name) for subject, _, name in subjects])
    db.executemany("INSERT INTO native_publication_versions VALUES ('acorn-store','test',?,9,4,2,8)",
                   [(subject,) for subject, _, _ in subjects])
    db.commit()
    before = list(db.iterdump())
    provider = remote.op.api

    def request(path, method='GET', data=None, **kwargs):
        remote.events.append(('api-get', path, method))
        assert method == 'GET' and data is None
        prefix = f'workers/scripts/{remote.op.name("source")}'
        if path == prefix + '/deployments':
            return [{'created_on': '2026-12-30', 'versions': [{'version_id': VERSION, 'percentage': 100}]}]
        if path == prefix + '/versions/' + VERSION:
            return copy.deepcopy(remote.actual)
        assert path == prefix + '/subdomain'
        return {'enabled': False, 'previews_enabled': False}

    provider.request = request
    provider.version = lambda name: API.version(provider, name)
    remote.events.clear()
    remote.op.verify_existing_review_subjects()
    assert sum(event[0] == 'api-get' for event in remote.events) == 6 + 279
    reads = [event for event in remote.events if event[0] == 'private']
    assert len(reads) == 279
    assert {event[3]['operation'] for event in reads} == {'review-subject', 'review-name', 'review-counter'}
    assert all(event[1].startswith('SELECT') for event in remote.events if event[0] == 'sqlite')
    assert list(db.iterdump()) == before


@pytest.mark.parametrize('change', ['response-version', 'response-scope', 'response-rows',
                                  'end-version', 'end-binding', 'end-visibility', 'body'])
def test_batch_failures_never_allow_caller_effects_and_clear_batch(batch_remote, change):
    remote = batch_remote
    private = remote.op.private
    body_error = RuntimeError('body failed')

    def changed(*args):
        result = private(*args)
        if change == 'response-version':
            result['version_id'] = '33333333-3333-4333-8333-333333333333'
        elif change == 'response-scope':
            result['store_key'] = 'other'
        elif change == 'response-rows':
            result['rows'] = [{'unexpected': True}]
        elif change == 'end-version':
            remote.actual['id'] = '33333333-3333-4333-8333-333333333333'
        elif change == 'end-binding':
            remote.actual['resources']['bindings'][0]['database_id'] = '33333333-3333-4333-8333-333333333333'
        elif change == 'end-visibility':
            remote.op.api.request = lambda *_: {'enabled': True, 'previews_enabled': False}
        elif change == 'body':
            raise body_error
        return result

    remote.op.private = changed
    effects = []
    before = list(remote.connection.iterdump())
    with pytest.raises((ValueError, RuntimeError)) as error:
        remote.op.verify_existing_review_subjects()
        effects.append('after verification')
    if change == 'body':
        assert error.value is body_error
    assert not effects
    assert remote.op.metadata_readback._batch_version is None
    assert sum(event[0] == 'version' for event in remote.events) == 2
    assert list(remote.connection.iterdump()) == before


def test_batch_rejects_nested_use_and_ordinary_reads_remain_bracketed(remote):
    adapter = remote.op.metadata_readback
    with adapter.batch():
        with pytest.raises(ValueError, match='nested'):
            with adapter.batch():
                pytest.fail('nested body ran')
        remote.op.read_operator_metadata('migration-namespaces')
    assert sum(event[0] == 'version' for event in remote.events) == 2
    remote.events.clear()
    remote.op.read_operator_metadata('migration-namespaces')
    assert sum(event[0] == 'version' for event in remote.events) == 2


@pytest.mark.parametrize('public_observation', [2, 3])
def test_transient_public_visibility_with_private_batch_boundaries_still_rejects(batch_remote, monkeypatch,
                                                                              public_observation):
    remote = batch_remote
    observations = []

    def visibility(_role):
        observations.append(len(observations) + 1)
        return ['source is public'] if len(observations) == public_observation else []

    monkeypatch.setattr(remote.op, 'worker_visibility_errors', visibility)
    effects = []
    with pytest.raises(ValueError, match='remain private'):
        remote.op.verify_existing_review_subjects()
        effects.append('deployment may proceed')
    assert not effects
    assert len([event for event in remote.events if event[0] == 'private']) == public_observation - 1
    assert remote.op.metadata_readback._batch_version is None
    assert remote.op.metadata_readback._batch_visibility_at is None


@pytest.mark.parametrize('gap', [1.01, -0.01])
def test_idle_or_invalid_boundary_is_rechecked_before_next_read(batch_remote, monkeypatch, gap):
    remote = batch_remote
    clock = [100.0]
    monkeypatch.setattr('metadata_readback.monotonic', lambda: clock[0])
    reads = []
    private = remote.op.private

    def observed(*args):
        reads.append(args)
        return private(*args)

    monkeypatch.setattr(remote.op, 'private', observed)
    with pytest.raises(ValueError, match='remain private'):
        with remote.op.metadata_readback.batch():
            remote.op.read_operator_metadata('migration-namespaces')
            clock[0] += gap
            monkeypatch.setattr(remote.op, 'worker_visibility_errors', lambda _role: ['source is public'])
            remote.op.read_operator_metadata('migration-namespaces')
    assert len(reads) == 1
    assert remote.op.metadata_readback._batch_version is None
    assert remote.op.metadata_readback._batch_visibility_at is None


def test_visibility_rate_limit_stops_before_further_reads_without_retry(batch_remote, monkeypatch):
    from cloud import CloudError

    remote = batch_remote
    observations = []

    def visibility(_role):
        observations.append('GET')
        if len(observations) == 2:
            raise CloudError('HTTP 429')
        return []

    monkeypatch.setattr(remote.op, 'worker_visibility_errors', visibility)
    effects = []
    with pytest.raises(CloudError, match='429'):
        remote.op.verify_existing_review_subjects()
        effects.append('deployment may proceed')
    assert not effects
    assert len([event for event in remote.events if event[0] == 'private']) == 1
    assert observations == ['GET', 'GET', 'GET']  # Entry, failed boundary, mandatory closing check; no retry.
    assert remote.op.metadata_readback._batch_version is None
    assert remote.op.metadata_readback._batch_visibility_at is None


def test_vault_delay_cannot_dispatch_using_an_expired_boundary(batch_remote, monkeypatch):
    remote = batch_remote
    clock = [100.0]
    monkeypatch.setattr('metadata_readback.monotonic', lambda: clock[0])
    vault = remote.op.vault
    reads = []
    private = remote.op.private

    def delayed_vault():
        clock[0] += 1.01
        return vault()

    def observed(*args):
        reads.append(args)
        return private(*args)

    monkeypatch.setattr(remote.op, 'vault', delayed_vault)
    monkeypatch.setattr(remote.op, 'private', observed)
    monkeypatch.setattr(remote.op, 'worker_visibility_errors',
                        lambda _role: ['source is public'] if clock[0] > 100.0 else [])
    with pytest.raises(ValueError, match='remain private'):
        remote.op.verify_existing_review_subjects()
    assert not reads
    assert remote.op.metadata_readback._batch_version is None
    assert remote.op.metadata_readback._batch_visibility_at is None


@pytest.mark.parametrize('failure', ['statement', 'scope', 'vault'])
def test_caught_early_failure_cannot_reuse_the_previous_visibility_boundary(batch_remote, monkeypatch, failure):
    remote = batch_remote
    monkeypatch.setattr('metadata_readback.monotonic', lambda: 100.0)
    with pytest.raises(ValueError, match='remain private'):
        with remote.op.metadata_readback.batch():
            with monkeypatch.context() as faults:
                operation = 'migration-namespaces'
                if failure == 'statement':
                    operation = 'raw-sql'
                elif failure == 'scope':
                    faults.setitem(remote.op.config, 'account_id', 'other-account')
                else:
                    def unavailable():
                        raise RuntimeError('vault unavailable')
                    faults.setattr(remote.op, 'vault', unavailable)
                with pytest.raises((ValueError, RuntimeError)):
                    remote.op.read_operator_metadata(operation)
            assert remote.op.metadata_readback._batch_visibility_at is None
            monkeypatch.setattr(remote.op, 'worker_visibility_errors', lambda _role: ['source is public'])
            remote.op.read_operator_metadata('migration-namespaces')
    assert not [event for event in remote.events if event[0] == 'private']
    assert remote.op.metadata_readback._batch_version is None
    assert remote.op.metadata_readback._batch_visibility_at is None


def test_batch_body_and_end_failures_are_both_preserved(remote):
    body_error = RuntimeError('body failed')
    with pytest.raises(ValueError, match='remain private') as error:
        with remote.op.metadata_readback.batch():
            remote.op.api.request = lambda *_: {'enabled': True, 'previews_enabled': False}
            raise body_error
    assert error.value.__context__ is body_error
    assert remote.op.metadata_readback._batch_version is None


def test_batch_rejects_different_trusted_end_version(remote, monkeypatch):
    adapter = remote.op.metadata_readback
    identities = iter([VERSION, '33333333-3333-4333-8333-333333333333'])
    monkeypatch.setattr(adapter, 'live_identity', lambda: next(identities))
    with pytest.raises(ValueError, match='source changed'):
        with adapter.batch():
            remote.op.read_operator_metadata('migration-namespaces')
    assert adapter._batch_version is None


@pytest.mark.parametrize('mutation', ['uuid', 'duplicate', 'version', 'scope', 'auth', 'version-binding'])
def test_live_control_plane_drift_rejects_before_any_worker_read(remote, mutation):
    bindings = remote.actual['resources']['bindings']
    if mutation == 'uuid':
        bindings[0]['database_id'] = '33333333-3333-4333-8333-333333333333'
    elif mutation == 'duplicate':
        bindings.append(dict(bindings[0]))
    elif mutation == 'version':
        remote.actual['id'] = '33333333-3333-4333-8333-333333333333'
    elif mutation == 'scope':
        next(item for item in bindings if item['name'] == 'CARTRAY_ENVIRONMENT')['text'] = 'live'
    else:
        name = 'CARTRAY_POST_PURCHASE_TOKEN' if mutation == 'auth' else 'CF_VERSION_METADATA'
        bindings[:] = [item for item in bindings if item['name'] != name]
    with pytest.raises(ValueError):
        remote.op.read_operator_metadata('migration-namespaces')
    assert not any(event[0] in ('private', 'sqlite') for event in remote.events)


def test_binding_is_rechecked_after_worker_observation(remote):
    private = remote.op.private

    def drift(*args):
        result = private(*args)
        remote.actual['resources']['bindings'][0]['database_id'] = '33333333-3333-4333-8333-333333333333'
        return result

    remote.op.private = drift
    with pytest.raises(ValueError, match='binding differs'):
        remote.op.read_operator_metadata('migration-namespaces')


def test_worker_version_must_agree_with_independent_control_plane(remote):
    remote.env['CF_VERSION_METADATA'].id = '33333333-3333-4333-8333-333333333333'
    with pytest.raises(ValueError, match='response identity'):
        remote.op.read_operator_metadata('migration-namespaces')


@pytest.mark.parametrize('payload', [
    {'operation': 'SELECT * FROM orders', 'arguments': {}},
    {'operation': 'migration-namespaces', 'arguments': {}, 'sql': 'DELETE FROM orders'},
    {'operation': 'migration-ledger', 'arguments': {'namespace': 'orders'}},
    {'operation': 'review-counter', 'arguments': {'subject_id': 'x', 'store_key': 'other'}},
    {'operation': 'suppression-current', 'arguments': {'database_id': DB}},
    {'operation': [], 'arguments': {}},
])
def test_endpoint_rejects_sql_or_other_scope_without_a_query(remote, payload):
    status, _, _ = remote.send(payload)
    assert status == 404
    assert not any(event[0] == 'sqlite' for event in remote.events)


@pytest.mark.parametrize('change', ['token', 'environment', 'missing-token', 'version', 'duplicate-json', 'large',
                                  'public-source'])
def test_endpoint_auth_framing_and_environment_fail_closed(remote, change):
    headers, raw = {}, None
    if change == 'token':
        headers['authorization'] = 'Bearer wrong'
    elif change == 'environment':
        remote.env['CARTRAY_ENVIRONMENT'] = 'live'
    elif change == 'missing-token':
        remote.env['CARTRAY_POST_PURCHASE_TOKEN'] = ''
    elif change == 'version':
        remote.env['CF_VERSION_METADATA'].id = ''
    elif change == 'duplicate-json':
        raw = '{"operation":"migration-namespaces","operation":"post-purchase-fence","arguments":{}}'
    elif change == 'public-source':
        remote.env['CARTRAY_SOURCE_API_PATH'] = ''
    else:
        raw = ' ' * 4097
    status, _, _ = remote.send({'operation': 'migration-namespaces', 'arguments': {}}, headers, raw)
    assert status == 404
    assert not any(event[0] == 'sqlite' for event in remote.events)


def test_pin_is_required_and_evidence_cannot_be_substituted(remote):
    with pytest.raises(ValueError, match='digest'):
        load_identity(remote.path, 'b' * 64)
    remote.path.chmod(0o666)
    with pytest.raises(ValueError, match='protected'):
        load_identity(remote.path, remote.digest)


@pytest.mark.parametrize('field', ['account_id', 'source_worker', 'database'])
def test_independently_captured_scope_must_match_installation(remote, field):
    evidence = dict(remote.evidence)
    evidence[field] = {'uuid': DB, 'name': 'wrong-name'} if field == 'database' else 'wrong'
    operations.atomic_json(remote.path, evidence)
    digest = hashlib.sha256(remote.path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match='pinned'):
        MetadataReadback(remote.op, remote.path, digest)


def test_remote_subject_failure_precedes_deployment_effects(remote, monkeypatch):
    remote.connection.execute("DELETE FROM native_publication_versions WHERE subject_id='acorn-growing-kit'")
    remote.connection.commit()
    monkeypatch.setattr(remote.op, 'require_post_purchase_off', lambda: pytest.fail('deployment effect'))
    with pytest.raises(ValueError, match='publication counter'):
        remote.op.deploy(verify_existing_review_subjects=True)


def test_remote_counters_preserve_nonzero_values(remote):
    remote.connection.execute('UPDATE native_publication_versions SET '
                              'version=9,contribution_count=4,rated_count=2,rating_sum=8')
    remote.connection.commit()
    before = list(remote.connection.iterdump())
    remote.op.verify_existing_review_subjects()
    assert list(remote.connection.iterdump()) == before


def test_endpoint_does_not_silently_truncate_metadata(remote):
    remote.connection.executemany('INSERT INTO cartray_operator_migrations VALUES (?,?,?,?)',
                                 [(f'foreign-{i}', 1, f'foreign-{i}', 'foreign') for i in range(257)])
    remote.connection.commit()
    status, _, _ = remote.send({'operation': 'migration-namespaces', 'arguments': {}})
    assert status == 404


@pytest.mark.parametrize('change,method', [
    ("UPDATE cartray_operator_migrations SET checksum='changed' WHERE namespace='commerce' AND position=1",
     'check_schema'),
    ("INSERT INTO post_purchase_installation VALUES (1,'foreign','test')", 'post_purchase_fence'),
])
def test_native_ledger_suppression_and_fence_guards_remain_authoritative(remote, change, method):
    remote.connection.execute(change)
    remote.connection.commit()
    with pytest.raises(ValueError):
        getattr(remote.op, method)()


def test_private_visibility_is_independently_enforced(remote):
    remote.op.api.request = lambda *_: {'enabled': True, 'previews_enabled': False}
    with pytest.raises(ValueError, match='remain private'):
        remote.op.read_operator_metadata('migration-namespaces')
    assert not any(event[0] == 'private' for event in remote.events)


def test_suppression_guard_compares_real_registry_to_vault_derived_check(remote):
    vault = remote.op.vault()
    vault['recipient_hash'] = 'changed-fixture-key-' * 3
    operations.atomic_json(remote.op.vault_path, vault)
    remote.op.state['secret_fingerprints']['recipient_hash'] = operations.digest(vault['recipient_hash'].encode())
    with pytest.raises(ValueError, match='suppression key identity mismatch'):
        remote.op.pin_suppression()


@pytest.mark.parametrize('method', ['migrate', 'seed_subjects', 'receipt', 'deploy'])
def test_metadata_only_unsupported_operation_rejects_before_any_action(remote, method):
    with pytest.raises(ValueError, match='metadata'):
        getattr(remote.op, method)()
    assert remote.events == []


def stage_release(remote, monkeypatch):
    op = remote.op
    op.state['deployment'].update(commit='a' * 40, release_id='prior', complete=True)
    op.state['build'] = 'next'
    op.state['pages_subdomain'] = 'shop.example.test'
    build = {'commit': 'b' * 40, 'release_id': 'next', 'schema': op.state['migration_ledgers'],
             'merchant_config_sha256': op.merchant_config_hash()}
    operations.atomic_json(op.directory / 'releases/next/build.json', build)
    # These fixture boundaries concern retained artifacts/provider handoff, not
    # the real schema, suppression, subject or live control-plane identity guards.
    for name in ('ensure_pages_subdomain', 'check_post_purchase_release', 'check_post_purchase_handoff',
                 'provider_ready', 'check_current_post_purchase_off'):
        monkeypatch.setattr(op, name, lambda *args: None)
    monkeypatch.setattr(op, 'artifact_modules', lambda *args: [])
    monkeypatch.setattr(op, 'set_worker_visibility', lambda *args: remote.events.append(('visibility', args)))


def test_interrupted_deployment_retains_proven_predecessor(remote, monkeypatch):
    stage_release(remote, monkeypatch)

    def interrupted(*args):
        raise operations.CloudError('interrupted before replacement source')

    monkeypatch.setattr(remote.op, 'upload_worker', interrupted)
    with pytest.raises(operations.CloudError, match='interrupted'):
        remote.op.deploy(verify_existing_review_subjects=True)
    progress = remote.op.state['deployment']
    assert progress['versions'] == {} and progress['metadata_predecessor_source'] == VERSION
    assert progress['complete'] is False and remote.op.state['phase'] == 'deploying'
    persisted = json.loads(remote.op.state_path.read_text())
    assert persisted['deployment']['metadata_predecessor_source'] == VERSION
    remote.op.verify_existing_review_subjects()


@pytest.mark.parametrize(('published', 'successor_matches'), [(False, True), (True, True), (False, False)])
def test_unknown_source_publish_is_held_not_implicitly_trusted_or_repeated(
        remote, monkeypatch, published, successor_matches):
    stage_release(remote, monkeypatch)
    target = '33333333-3333-4333-8333-333333333333'
    from cartray.source_provenance import module_manifest, settings_digest, validate_proof

    # This scenario concerns acknowledgment recovery after an approved upload.
    # Supply a typed independent-root expectation, not an inventory enrollment.
    context = {'operation_id': '66666666-6666-4666-8666-666666666666',
               'claim_id': '77777777-7777-4777-8777-777777777777', 'request_sha256': 'a' * 64,
               'native_source': 'b' * 40, 'profile_sha256': 'c' * 64, 'catalogue_lock_sha256': 'd' * 64,
               'merchant_inputs_sha256': 'e' * 64, 'predecessor_merchant_inputs_sha256': 'f' * 64,
               'predecessor_source_version': VERSION}
    content = {'id': target, 'main_module': 'worker.py', 'compatibility_date': '2026-08-31',
               'compatibility_flags': ['python_workers'],
               'bindings': [*remote.actual['resources']['bindings'],
                            {'name': 'CARTRAY_POST_PURCHASE_MODE', 'type': 'plain_text', 'text': 'disabled'}],
               'modules': [{'name': 'worker.py', 'content_type': 'text/x-python',
                            'content_base64': base64.b64encode(b'approved fixture source').decode()}]}
    identity = remote.op.metadata_readback.identity
    approval = {'schema': 'cartray.operator-source-proof.v1', **context, 'account_id': identity['account_id'],
                'source_worker': identity['source_worker'], 'database_uuid': identity['database']['uuid'],
                'bootstrap_source_version': VERSION, 'main_module': 'worker.py',
                'compatibility_date': '2026-08-31', 'compatibility_flags': ['python_workers'], 'expectations': {}}
    for name, field in (('predecessor', 'predecessor_merchant_inputs_sha256'), ('successor', 'merchant_inputs_sha256')):
        approval['expectations'][name] = {
            'merchant_inputs_sha256': context[field], 'commerce_input_sha256': '1' * 64,
            'modules': module_manifest(content['modules'], provider=True),
            'settings_sha256': {mode: settings_digest(content, mode=mode) for mode in ('disabled', 'test')}}
    if not successor_matches:
        successor = copy.deepcopy(content['modules'])
        successor[0]['content_base64'] = base64.b64encode(b'distinct approved successor catalogue').decode()
        approval['expectations']['successor']['modules'] = module_manifest(successor, provider=True)
    remote.op.metadata_readback.source_provenance.proof = validate_proof(approval, context, identity)

    def actual_content(name, version):
        remote.events.append(('version-content', name, version))
        assert name == remote.op.name('source') and version == target
        return copy.deepcopy(content)

    remote.op.api.source_version_content = actual_content
    monkeypatch.setattr(remote.op, 'upload_worker', lambda *args: {'id': target})

    def lost_ack(name, version):
        remote.events.append(('publish', name, version))
        if name == remote.op.name('source'):
            if published:
                remote.actual['id'] = version
                remote.env['CF_VERSION_METADATA'].id = version
            raise operations.CloudError('publish acknowledgement lost')

    remote.op.api.publish = lost_ack
    if not successor_matches:
        before = list(remote.connection.iterdump())
        with pytest.raises(ValueError, match='independent successor expectation'):
            remote.op.deploy(verify_existing_review_subjects=True)
        assert not any(event[0] == 'publish' and event[1] == remote.op.name('source') for event in remote.events)
        assert not remote.op.state['deployment'].get('metadata_source_publish_pending')
        assert list(remote.connection.iterdump()) == before
        return
    with pytest.raises(operations.CloudError, match='acknowledgement'):
        remote.op.deploy(verify_existing_review_subjects=True)
    progress = remote.op.state['deployment']
    assert progress['metadata_source_publish_pending'] == target
    assert 'source' not in progress['versions']
    persisted = json.loads(remote.op.state_path.read_text())
    assert persisted['deployment']['metadata_source_publish_pending'] == target
    remote.events.clear()
    with pytest.raises(ValueError, match='requires operator reconciliation'):
        remote.op.deploy(verify_existing_review_subjects=True)
    with pytest.raises(ValueError, match='requires operator reconciliation'):
        remote.op.verify_existing_review_subjects()
    assert remote.events == []
