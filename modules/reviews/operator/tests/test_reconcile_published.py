"""Positive provider readback can finalize known deployments, never publish again."""
import copy
import json
import shutil
import subprocess
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest
from test_operations import operations, planned

# isort: split
# The existing standalone operator loader establishes its module path.
from cloud import API, CloudError
from reconcile_published import OFF, ROLES, ReadConfirmedAPI, reconcile_published_deployment

from cartray.source_provenance import canonical, digest

COMMIT = 'a' * 40
RELEASE = COMMIT + '-' + 'b' * 64
VERSIONS = {role: f'{index:08d}-1111-4111-8111-111111111111'
            for index, role in enumerate(sorted(ROLES), 1)}


def git(root, *args):
    return subprocess.check_output(
        ['/usr/bin/git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
         '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgSign=false', *args],
        cwd=root, text=True, timeout=15,
    ).strip()


@pytest.fixture(scope='module')
def runtime_repo(tmp_path_factory):
    root = tmp_path_factory.mktemp('runtime')
    git(root, 'init', '-q')
    for relative in ('src/cartray/store.py', 'modules/reviews/gateway/worker.mjs'):
        path = root / relative
        path.parent.mkdir(parents=True)
        path.write_text('original runtime\n')
    git(root, 'add', '.')
    git(root, 'commit', '-qm', 'original runtime')
    return root, git(root, 'rev-parse', 'HEAD')


@pytest.fixture
def case(tmp_path, monkeypatch, runtime_repo):
    root, commit = runtime_repo
    monkeypatch.setattr('reconcile_published.ROOT', root)
    release = commit + '-' + 'b' * 64
    lock = tmp_path / 'preflight.json'
    lock.write_bytes(b'{}')
    names = {role: 'fixed-' + role for role in ROLES}
    calls = []
    visibility = {'enabled': False, 'previews_enabled': False}
    schedules = [{'cron': '* * * * *'}, {'cron': '0 * * * *'}]

    def request(_self, path, method='GET', data=None, **_kwargs):
        calls.append((method, path, data))
        assert method == 'GET' and data is None
        for role, name in names.items():
            prefix = f'workers/scripts/{name}/'
            if path == prefix + 'deployments':
                return [{'created_on': '2026-12-30', 'versions': [
                    {'version_id': VERSIONS[role], 'percentage': 100}]}]
            if path == prefix + 'versions/' + VERSIONS[role]:
                return {'id': VERSIONS[role]}
            if path == prefix + 'subdomain':
                return copy.deepcopy(visibility)
        if path == f'workers/scripts/{names["source"]}/schedules':
            return {'schedules': copy.deepcopy(schedules)}
        pytest.fail('unexpected provider path')

    monkeypatch.setattr(API, 'request', request)
    build = {'commit': commit, 'release_id': release, 'merchant_inputs_sha256': 'c' * 64, 'schema': {},
             'merchant_lock_sha256': digest(lock.read_bytes()),
             'suppression_key_fingerprint': 'f' * 64}
    directory = tmp_path / 'releases' / release
    directory.mkdir(parents=True)
    (directory / 'build.json').write_text(json.dumps(build))
    op = SimpleNamespace(directory=tmp_path, roles=ROLES,
        api=API('d' * 32, 'private-test-token'), name=lambda role: names[role],
        state={'build': release, 'post_purchase_modes': copy.deepcopy(OFF), 'migration_ledgers': {}, 'releases': [],
               'suppression_pinned': True, 'secret_fingerprints': {'recipient_hash': 'f' * 64},
               'deployment': {'commit': commit, 'release_id': release,
                              'versions': dict(VERSIONS), 'complete': False}},
        config={'merchant_inputs': str(tmp_path / 'merchant'), 'preflight_lock': str(lock),
                'merchant_inputs_sha256': 'c' * 64, 'storefront_origin': 'https://shop.example.test'})
    op.metadata_readback = SimpleNamespace(readback_origin='https://shop.example.test',
        source_provenance=SimpleNamespace(api=op.api, verify=Mock(), proof={'native_source': commit,
                                                          'merchant_inputs_sha256': 'c' * 64}),
        live_identity=lambda: VERSIONS['source'])
    op.check_post_purchase_version = lambda role, mode, actual, expected: (
        actual['id'] == expected and mode == 'disabled') or pytest.fail('disabled contract differs')
    # Exercise the real completion ordering and durable inventory, without external services.
    op.state_path = tmp_path / 'inventory.json'
    op.has_post_purchase = op.consolidated = True
    for name in ('save', 'worker_visibility_errors', 'set_worker_visibility', 'record_post_purchase_off'):
        setattr(op, name, MethodType(getattr(operations.Installation, name), op))
    for name in ('vault', 'verify_existing_review_subjects', 'require_post_purchase_off', 'ensure_pages_subdomain',
                 'check_schema', 'verify_merchant_inputs', 'pin_suppression', 'check_resource_config_compatibility',
                 'merchant_config_hash', 'post_purchase_actions', 'check_post_purchase_release',
                 'check_post_purchase_handoff', 'provider_ready', 'check_current_post_purchase_off',
                 'artifact_modules', 'render', 'deploy_storefront', 'post_purchase_visibility_errors'):
        setattr(op, name, Mock(return_value=None))
    monkeypatch.setattr(operations, 'graph', lambda *_args, **_kwargs: ({role: {} for role in ROLES}, {}))
    op.deploy = Mock(wraps=MethodType(operations.Installation.deploy, op))
    op.save()
    return SimpleNamespace(op=op, calls=calls, visibility=visibility, schedules=schedules,
        kwargs={'expected_release_id': release,
        'expected_build_sha256': digest(canonical(build)), 'expected_versions': dict(VERSIONS)})


@pytest.mark.parametrize('change', ['operator', 'gateway', 'core', 'missing-commit'])
def test_tools_checkout_must_preserve_original_runtime(case, runtime_repo, tmp_path, monkeypatch, change):
    root = tmp_path / 'tools'
    if change == 'missing-commit':
        root.mkdir()
        git(root, 'init', '-q')
    else:
        shutil.copytree(runtime_repo[0], root)
        relative = {'operator': 'modules/reviews/operator/operate.py', 'core': 'src/cartray/store.py',
                    'gateway': 'modules/reviews/gateway/worker.mjs'}[change]
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('changed\n')
        git(root, 'add', '.')
        git(root, 'commit', '-qm', change)
    monkeypatch.setattr('reconcile_published.ROOT', root)
    if change == 'operator':
        reconcile_published_deployment(case.op, **case.kwargs)
        case.op.deploy.assert_called_once()
        return
    before = case.op.state_path.read_bytes()
    with pytest.raises(ValueError, match='retained runtime inputs'):
        reconcile_published_deployment(case.op, **case.kwargs)
    assert not case.calls and case.op.state_path.read_bytes() == before
    case.op.deploy.assert_not_called()


@pytest.mark.parametrize('key', ['merchant_inputs', 'storefront_origin'])
def test_reference_or_nonexternal_build_cannot_start_recovery(case, key):
    del case.op.config[key]
    with pytest.raises(ValueError, match='checkpoint'):
        reconcile_published_deployment(case.op, **case.kwargs)
    assert not case.calls
    case.op.deploy.assert_not_called()


def test_installation_callback_exception_leaves_inventory_incomplete(tmp_path, monkeypatch):
    op = planned(tmp_path)
    versions = {role: VERSIONS[role] for role in op.roles}
    op.state.update(build=RELEASE, deployment={'commit': COMMIT, 'release_id': RELEASE,
                                              'versions': versions, 'complete': False})
    op.save()
    release = op.directory / 'releases' / RELEASE
    release.mkdir(parents=True, exist_ok=True)
    (release / 'build.json').write_text(json.dumps({
        'commit': COMMIT, 'release_id': RELEASE, 'schema': op.state.get('migration_ledgers'),
        'artifacts': {role: {} for role in op.roles},
    }))
    op.api = Mock()
    monkeypatch.setattr(operations, 'graph', lambda *_args, **_kwargs: ({role: {} for role in op.roles}, {}))
    for name in ('ensure_pages_subdomain', 'check_schema', 'pin_suppression', 'render',
                 'verify_existing_review_subjects', 'deploy_storefront'):
        monkeypatch.setattr(op, name, Mock())

    def reject_completion():
        assert op.state['deployment']['complete'] is False
        raise RuntimeError('final readback rejected')

    with pytest.raises(RuntimeError, match='final readback rejected'):
        op.deploy(verify_existing_review_subjects=True, before_complete=reject_completion)
    op.deploy_storefront.assert_called_once()
    persisted = operations.Installation(op.directory).state
    assert persisted['phase'] == 'deploying'
    assert persisted['deployment']['complete'] is False
    assert persisted['deployment']['versions'] == versions
    assert persisted['releases'] == []


def test_known_deployment_finalizes_using_only_provider_gets_and_replays_readonly(case):
    original = case.op.api
    result = reconcile_published_deployment(case.op, **case.kwargs)
    assert result['provider_mutations'] == 0 and len(result['read_confirmed_actions']) == 4
    assert result['native']['versions'] == VERSIONS
    assert all(method == 'GET' and data is None for method, _path, data in case.calls)
    assert case.op.api is case.op.metadata_readback.source_provenance.api is original
    assert json.loads(case.op.state_path.read_bytes())['deployment']['complete'] is True
    case.op.metadata_readback.source_provenance.verify.assert_called_with(
        VERSIONS['source'], mode='disabled', successor=True)
    assert case.op.verify_existing_review_subjects.call_count == 2
    case.op.provider_ready.assert_called_once()
    assert result['control_plane_gets'] == len(case.calls)
    again = reconcile_published_deployment(case.op, **case.kwargs)
    assert again['native'] == result['native'] and again['read_confirmed_actions'] == []
    case.op.deploy.assert_called_once()
    assert case.op.verify_existing_review_subjects.call_count == 3
    case.op.vault.assert_called_with(create=False)
    case.op.pin_suppression.assert_called_with(allow_create=False)


@pytest.mark.parametrize('drift', ['verify_merchant_inputs', 'check_schema', 'vault', 'check_post_purchase_release',
                                   'pin_suppression', 'verify_existing_review_subjects', 'unpinned', 'recipient',
                                   *sorted(ROLES)])
def test_completed_replay_requalifies_without_writes_or_redeploy(case, drift):
    op = case.op
    reconcile_published_deployment(op, **case.kwargs)
    before = op.state_path.read_bytes()
    original = op.api
    if drift == 'unpinned':
        op.state['suppression_pinned'] = False
    elif drift == 'recipient':
        op.state['secret_fingerprints']['recipient_hash'] = '0' * 64
    elif drift in ROLES:
        def verify_artifact(role, _build):
            if role == drift:
                raise ValueError('artifact drift')
        op.artifact_modules.side_effect = verify_artifact
    else:
        getattr(op, drift).side_effect = ValueError('qualification drift')
    with pytest.raises(ValueError, match='drift|checkpoint|independent publication proof'):
        reconcile_published_deployment(op, **case.kwargs)
    op.deploy.assert_called_once()
    assert op.state_path.read_bytes() == before
    assert op.api is op.metadata_readback.source_provenance.api is original


@pytest.mark.parametrize('change', ['partial', 'pending', 'test-mode', 'wrong-build', 'wrong-proof'])
def test_uncertain_or_changed_checkpoint_cannot_start_finalization(case, change):
    if change == 'partial':
        case.op.state['deployment']['versions'].pop('reviews')
    elif change == 'pending':
        case.op.state['deployment']['metadata_source_publish_pending'] = VERSIONS['source']
    elif change == 'test-mode':
        case.op.state['post_purchase_modes']['source'] = 'test'
    elif change == 'wrong-build':
        case.kwargs['expected_build_sha256'] = 'e' * 64
    else:
        case.op.metadata_readback.source_provenance.proof['native_source'] = 'e' * 40
    with pytest.raises(ValueError):
        reconcile_published_deployment(case.op, **case.kwargs)
    case.op.deploy.assert_not_called()
    assert not case.calls


@pytest.mark.parametrize('kind', ['visibility', 'schedules', 'upload', 'publish', 'other-write', 'outside-scope'])
def test_guard_refuses_any_unapplied_or_unrecognised_action(case, kind):
    guarded = ReadConfirmedAPI(case.op.api.account, case.op.api.token,
                               {role: case.op.name(role) for role in ROLES})
    path = f'workers/scripts/{case.op.name("source")}/'
    with pytest.raises(ValueError):
        if kind == 'visibility':
            case.visibility['enabled'] = True
            guarded.request(path + 'subdomain', 'POST', {'enabled': False, 'previews_enabled': False})
        elif kind == 'schedules':
            guarded.request(path + 'schedules', 'PUT', [{'cron': '5 * * * *'}])
        elif kind == 'upload':
            guarded.upload('anything')
        elif kind == 'publish':
            guarded.publish('anything')
        elif kind == 'other-write':
            guarded.request(path + 'deployments', 'POST', {})
        else:
            guarded.request('workers/scripts/other/subdomain')
    assert all(method == 'GET' for method, _path, _data in case.calls)


def test_provider_429_holds_without_deployment_or_retry_and_restores_adapter(case, monkeypatch):
    original = case.op.api

    def limited(*_args, **_kwargs):
        case.calls.append(('GET', 'limited', None))
        raise CloudError('HTTP 429')

    monkeypatch.setattr(API, 'request', limited)
    with pytest.raises(CloudError, match='429'):
        reconcile_published_deployment(case.op, **case.kwargs)
    assert case.calls == [('GET', 'limited', None)]
    case.op.deploy.assert_not_called()
    assert case.op.api is case.op.metadata_readback.source_provenance.api is original


def test_predecessor_only_proof_cannot_start_recovery(case):
    proof = case.op.metadata_readback.source_provenance
    proof.verify.side_effect = ValueError('successor mismatch')
    with pytest.raises(ValueError, match='successor mismatch'):
        reconcile_published_deployment(case.op, **case.kwargs)
    proof.verify.assert_called_once_with(VERSIONS['source'], mode='disabled', successor=True)
    case.op.deploy.assert_not_called()


@pytest.mark.parametrize('failure', ['429', 'reviews', 'visibility', 'schedules'])
def test_final_readback_failure_never_persists_completion(case, monkeypatch, failure):
    op = case.op
    original = op.api
    request = API.request

    def late_failure(api, path, *args, **kwargs):
        result = request(api, path, *args, **kwargs)
        if op.deploy_storefront.called:
            if failure == '429' and path.endswith('/schedules'):
                raise CloudError('HTTP 429')
            if failure == 'reviews' and path.endswith('/versions/' + VERSIONS['reviews']):
                result['id'] = VERSIONS['source']
            if failure == 'visibility' and path.endswith('fixed-reviews/subdomain'):
                result['previews_enabled'] = True
            if failure == 'schedules' and path.endswith('/schedules'):
                result['schedules'].pop()
        return result

    monkeypatch.setattr(API, 'request', late_failure)
    with pytest.raises((CloudError, ValueError), match='429|identity or visibility|schedules differ'):
        reconcile_published_deployment(op, **case.kwargs)
    op.deploy_storefront.assert_called_once()
    for state in (op.state, json.loads(op.state_path.read_bytes())):
        assert state['deployment']['complete'] is False
        assert state['phase'] == 'deploying' and not state['releases']
    assert op.api is op.metadata_readback.source_provenance.api is original


def test_completed_replay_rejects_schedule_drift_without_deploy(case):
    reconcile_published_deployment(case.op, **case.kwargs)
    before = case.op.state_path.read_bytes()
    case.schedules[1] = case.schedules[0]
    with pytest.raises(ValueError, match='schedules differ'):
        reconcile_published_deployment(case.op, **case.kwargs)
    case.op.deploy.assert_called_once()
    assert case.op.state_path.read_bytes() == before
