"""Regressions for the three independently confirmed metadata review findings."""

import copy
import json

import pytest
from test_metadata_readback import VERSION, remote  # noqa: F401
from test_operations import operations

from cartray.order_reviews import StoreReviewSubject

# isort: split
from topology import graph, secret_bindings


def test_mutable_inventory_cannot_enroll_a_different_live_source(remote):  # noqa: F811 -- imported fixture
    unapproved = '33333333-3333-4333-8333-333333333333'
    remote.actual['id'] = unapproved
    remote.env['CF_VERSION_METADATA'].id = unapproved
    remote.op.state['deployment']['versions']['source'] = unapproved
    with pytest.raises(ValueError):
        remote.op.read_operator_metadata('migration-namespaces')
    assert not any(event[0] in ('private', 'sqlite') for event in remote.events)


def test_pause_recovers_lost_off_publish_ack_without_republishing_source(remote, monkeypatch):  # noqa: F811
    op = remote.op
    on = '33333333-3333-4333-8333-333333333333'
    handler_on = '44444444-4444-4444-8444-444444444444'
    handler_off = '55555555-5555-4555-8555-555555555555'
    op.state['pages_subdomain'] = 'shop.example.test'
    op.state.update(phase='post-purchase-transition', post_purchase_modes={'source': 'test', 'post-purchase': 'test'})
    deployment = {'commit': 'a' * 40, 'release_id': 'baseline', 'complete': True,
                  'versions': {'source': on, 'post-purchase': handler_on, 'reviews': VERSION},
                  'post_purchase_disabled_versions': {'source': VERSION, 'post-purchase': handler_off}}
    transition = {'operation': 'disable', 'enable_versions': {'source': on, 'post-purchase': handler_on}}
    op.state.update(deployment=deployment, post_purchase_transition=transition)
    operations.atomic_json(op.directory / 'releases/baseline/build.json', {'commit': 'a' * 40})
    # Artifact/handoff setup is outside this regression. The real identity guard,
    # transition classifier, version/binding checks and publication logic run.
    monkeypatch.setattr(op, 'check_post_purchase_release', lambda *_: None)
    snapshots = {}
    for mode, versions in (('test', {'source': on, 'post-purchase': handler_on}),
                           ('disabled', {'source': VERSION, 'post-purchase': handler_off})):
        nodes, _ = graph(op, post_purchase_modes={'source': mode, 'post-purchase': mode})
        for role, version in versions.items():
            bindings = copy.deepcopy(nodes[role]['bindings'] + secret_bindings(op, role))
            for binding in bindings:
                if binding['type'] == 'd1':
                    binding['database_id'] = binding.pop('id')
                if binding['type'] == 'secret_text':
                    binding.pop('text')
            snapshots[version] = {'id': version, 'resources': {'bindings': bindings}}
    active = {op.name('source'): on, op.name('post-purchase'): handler_on}
    calls = []

    def request(path, method='GET', body=None):
        calls.append(('request', path, method))
        if '/versions/' in path:
            return copy.deepcopy(snapshots[path.rsplit('/', 1)[1]])
        assert path.endswith('/subdomain')
        return {'enabled': False, 'previews_enabled': False}

    def publish(name, version):
        calls.append(('publish', name, version))
        active[name] = version
        if name == op.name('source'):
            remote.env['CF_VERSION_METADATA'].id = version
            raise operations.CloudError('source OFF publish acknowledgment lost')

    op.api.version = lambda name: copy.deepcopy(snapshots[active[name]])
    op.api.request, op.api.publish = request, publish
    def content(name, version):
        calls.append(('content', name, version))
        return {'id': version, 'main_module': 'worker.py', 'compatibility_date': '2026-08-31',
                'compatibility_flags': ['python_workers'], 'bindings': snapshots[version]['resources']['bindings']}
    op.api.source_version_content = content
    monkeypatch.setattr('post_purchase_operator.time.sleep', lambda seconds: calls.append(('settle', seconds)))
    before = list(remote.connection.iterdump())
    with pytest.raises(operations.CloudError, match='acknowledgment lost'):
        op.set_post_purchase_version('source', VERSION, 'disabled', deployment, transition)
    assert deployment['versions']['source'] == on and active[op.name('source')] == VERSION
    assert op.post_purchase_disable()['modes'] == {'source': 'disabled', 'post-purchase': 'disabled'}
    publications = [event for event in calls if event[0] == 'publish']
    assert publications == [('publish', op.name('source'), VERSION),
                            ('publish', op.name('post-purchase'), handler_off)]
    assert list(remote.connection.iterdump()) == before


def test_configured_leading_hyphen_subject_survives_both_read_transports(remote):  # noqa: F811 -- imported fixture
    subject = {'subject_id': '-shop', 'path': '/reviews/', 'name': 'Shop'}
    assert StoreReviewSubject.parse(json.dumps(subject)).subject_id == '-shop'
    op, selected = remote.op, remote.op.metadata_readback
    op.config['store_review_subject'] = subject
    direct_query, guarded_query = remote.cloud.query, op.api.query
    op.metadata_readback, op.api.query = None, direct_query
    op.seed_subjects()
    failures = []
    for mode, transport, query in (('D1', None, direct_query), ('Worker', selected, guarded_query)):
        op.metadata_readback, op.api.query = transport, query
        try:
            op.verify_existing_review_subjects()
        except ValueError as error:
            failures.append((mode, str(error)))
    assert failures == []


@pytest.mark.parametrize('already_live', [False, True])
def test_test_restoration_always_uses_successor_authority_before_effects(remote, monkeypatch, already_live):  # noqa: F811
    op = remote.op
    target = '33333333-3333-4333-8333-333333333333'
    before = list(remote.connection.iterdump())
    checks = []
    monkeypatch.setattr(op, 'post_purchase_live_version', lambda *_: target if already_live else VERSION)
    monkeypatch.setattr(op, 'check_post_purchase_version', lambda *_args, **_kwargs: None)

    def verify(version, **kwargs):
        checks.append((version, kwargs))
        # Content/variant rejection is exercised by the real verifier tests;
        # this checks the native transition's authorization boundary and ordering.
        assert kwargs == {'mode': 'test', 'successor': True}
        raise ValueError('unapproved successor bytes')

    monkeypatch.setattr(op.metadata_readback.source_provenance, 'verify', verify)
    op.api.request = lambda *_: {'id': target}
    op.api.publish = lambda *_: pytest.fail('must reject before publish')
    monkeypatch.setattr(op, 'set_worker_visibility', lambda *_: pytest.fail('must reject before visibility effects'))
    with pytest.raises(ValueError, match='unapproved successor'):
        op.set_post_purchase_version('source', target, 'test',
                                     {'post_purchase_disabled_versions': {'source': VERSION}},
                                     {'operation': 'activate'})
    assert checks == [(target, {'mode': 'test', 'successor': True})]
    assert list(remote.connection.iterdump()) == before


def test_live_test_recovery_is_checked_before_the_transition_publish_loop(remote, monkeypatch):  # noqa: F811
    op = remote.op
    target = '33333333-3333-4333-8333-333333333333'
    checks = []
    op.api.version = lambda name: {'id': target}
    monkeypatch.setattr(op, 'check_post_purchase_version', lambda *_args, **_kwargs: None)

    def verify(version, **kwargs):
        checks.append((version, kwargs))
        raise ValueError('unapproved successor bytes')

    monkeypatch.setattr(op.metadata_readback.source_provenance, 'verify', verify)
    with pytest.raises(ValueError, match='unapproved successor'):
        op.post_purchase_live_version('source',
                                     {'versions': {'source': target},
                                      'post_purchase_disabled_versions': {'source': VERSION}},
                                     {'operation': 'activate'})
    assert checks == [(target, {'mode': 'test', 'successor': True})]
