"""Data-only source provenance verification; provider content is never executed."""

import base64
import copy
from types import SimpleNamespace

import pytest

from cartray import source_provenance as proof

BOOTSTRAP = '11111111-1111-4111-8111-111111111111'
PREDECESSOR = '22222222-2222-4222-8222-222222222222'
SUCCESSOR = '33333333-3333-4333-8333-333333333333'
DATABASE = '44444444-4444-4444-8444-444444444444'


def version(identifier, body=b'approved', mode='disabled'):
    return {'id': identifier, 'main_module': 'worker.py', 'compatibility_date': '2026-08-31',
            'compatibility_flags': ['python_workers'],
            'bindings': [{'name': 'DB', 'type': 'd1', 'database_id': DATABASE},
                         {'name': 'CARTRAY_POST_PURCHASE_MODE', 'type': 'plain_text', 'text': mode},
                         {'name': 'CARTRAY_POST_PURCHASE_TOKEN', 'type': 'secret_text'},
                         {'name': 'CF_VERSION_METADATA', 'type': 'version_metadata'}],
            'modules': [{'name': 'worker.py', 'content_type': 'text/x-python',
                         'content_base64': base64.b64encode(body).decode()}]}


@pytest.fixture
def provenance():
    context = {'operation_id': '55555555-5555-4555-8555-555555555555',
               'claim_id': '66666666-6666-4666-8666-666666666666', 'request_sha256': 'a' * 64,
               'native_source': 'b' * 40, 'profile_sha256': 'c' * 64, 'catalogue_lock_sha256': 'd' * 64,
               'merchant_inputs_sha256': 'e' * 64, 'predecessor_merchant_inputs_sha256': 'f' * 64,
               'predecessor_source_version': PREDECESSOR}
    identity = {'source_version': BOOTSTRAP, 'account_id': 'a' * 32, 'source_worker': 'fixed-test-source',
                'database': {'uuid': DATABASE}}
    expected = version(SUCCESSOR)
    manifest = {'schema': 'cartray.operator-source-proof.v1', **context,
                'account_id': identity['account_id'], 'source_worker': identity['source_worker'],
                'database_uuid': DATABASE, 'bootstrap_source_version': BOOTSTRAP,
                'main_module': 'worker.py', 'compatibility_date': '2026-08-31',
                'compatibility_flags': ['python_workers'], 'expectations': {}}
    for name, field in (('predecessor', 'predecessor_merchant_inputs_sha256'), ('successor', 'merchant_inputs_sha256')):
        manifest['expectations'][name] = {
            'merchant_inputs_sha256': context[field], 'commerce_input_sha256': '1' * 64,
            'modules': proof.module_manifest(expected['modules'], provider=True),
            'settings_sha256': {mode: proof.settings_digest(expected, mode=mode) for mode in ('disabled', 'test')}}
    versions = {SUCCESSOR: expected, PREDECESSOR: version(PREDECESSOR, b'accepted older code', 'test'),
                BOOTSTRAP: version(BOOTSTRAP, b'bootstrap code', 'test')}
    calls = []

    def content(name, identifier):
        calls.append((name, identifier))
        return copy.deepcopy(versions[identifier])

    verifier = proof.SourceProvenance(SimpleNamespace(source_version_content=content), identity)
    # This typed root-produced input boundary is separate from the strict filesystem
    # loader tests; it is not an inventory/build-record source of authority.
    verifier.proof = proof.validate_proof(manifest, context, identity)
    return SimpleNamespace(verifier=verifier, manifest=manifest, context=context, identity=identity,
                           versions=versions, calls=calls)


def test_bootstrap_is_the_only_default_anchor(provenance):
    verifier = proof.SourceProvenance(provenance.verifier.api, provenance.identity)
    verifier.verify(BOOTSTRAP)
    with pytest.raises(ValueError, match='independent source provenance'):
        verifier.verify(SUCCESSOR)
    assert provenance.calls == []


@pytest.mark.parametrize('mode', ['disabled', 'test'])
def test_independently_approved_successors_are_not_permanently_version_pinned(provenance, mode):
    provenance.versions[SUCCESSOR] = version(SUCCESSOR, mode=mode)
    provenance.verifier.verify(SUCCESSOR, mode=mode)
    provenance.verifier.verify(SUCCESSOR, mode=mode)
    assert provenance.calls == [('fixed-test-source', SUCCESSOR)]


def test_known_predecessor_can_have_an_off_clone_without_changing_code(provenance):
    provenance.versions[SUCCESSOR] = version(SUCCESSOR, b'accepted older code', 'disabled')
    provenance.verifier.verify(SUCCESSOR, mode='disabled')
    assert provenance.calls == [('fixed-test-source', SUCCESSOR), ('fixed-test-source', PREDECESSOR)]


def test_replacement_deployment_cannot_use_predecessor_bytes_or_metadata_cache(provenance):
    expected = provenance.manifest['expectations']['successor']
    expected['modules'] = proof.module_manifest(version(SUCCESSOR, b'new catalogue')['modules'], provider=True)
    provenance.verifier.verify(SUCCESSOR)  # Legitimate predecessor metadata eligibility is insufficient.
    with pytest.raises(ValueError, match='successor'):
        provenance.verifier.verify(SUCCESSOR, mode='disabled', successor=True)
    with pytest.raises(ValueError, match='successor'):
        provenance.verifier.verify(PREDECESSOR, mode='disabled', successor=True)


@pytest.mark.parametrize('anchor', [BOOTSTRAP, PREDECESSOR])
def test_explicit_mode_is_enforced_for_anchors_and_cache_hits(provenance, anchor):
    provenance.verifier.verify(anchor)
    provenance.verifier.verify(anchor, mode='test')
    with pytest.raises(ValueError, match='mode'):
        provenance.verifier.verify(anchor, mode='disabled')


def test_successor_deployment_accepts_only_the_exact_successor_variant(provenance):
    provenance.verifier.verify(SUCCESSOR, mode='disabled', successor=True)
    with pytest.raises(ValueError, match='mode'):
        provenance.verifier.verify(SUCCESSOR, mode='test', successor=True)


def test_actual_provider_standard_model_is_explicitly_bound_with_default_equivalence(provenance):
    actual = provenance.versions[SUCCESSOR]
    absent = proof.source_settings(actual)
    assert absent['usage_model'] == 'standard'
    actual['usage_model'] = 'standard'
    actual['env'] = {item['name']: {key: value for key, value in item.items() if key != 'name'}
                     for item in actual['bindings']}
    assert proof.source_settings(actual) == absent
    assert proof.settings_digest(actual) == proof.digest(proof.canonical(absent))
    provenance.verifier.verify(SUCCESSOR, mode='disabled', successor=True)


@pytest.mark.parametrize('model', ['bundled', 'unbound', 'future', '', None, False, {}])
def test_only_the_approved_standard_usage_model_is_supported(provenance, model):
    provenance.versions[SUCCESSOR]['usage_model'] = model
    with pytest.raises(ValueError, match='unsupported source execution'):
        provenance.verifier.verify(SUCCESSOR, mode='disabled', successor=True)


@pytest.mark.parametrize('field,value', [
    ('limits', {'cpu_ms': 1, 'subrequests': 0}),
    ('placement', {'mode': 'smart'}),
    ('cache_options', {'enabled': True}),
    ('containers', [{'class_name': 'Unexpected'}]),
    ('exports', {'default': {'cache': {'enabled': True}, 'type': 'worker'}}),
    ('usage_model', 'unbound'),
    ('package_dependencies', [{'name': 'unapproved', 'installedVersion': '1.0'}]),
    ('future_execution_setting', False),
])
@pytest.mark.parametrize('successor', [False, True])
def test_unrepresented_execution_fields_reject_for_successor_and_predecessor_clone(
        provenance, field, value, successor):
    if not successor:
        provenance.versions[SUCCESSOR] = version(SUCCESSOR, b'accepted older code', 'disabled')
    provenance.versions[SUCCESSOR][field] = value
    with pytest.raises(ValueError, match='unsupported source execution'):
        provenance.verifier.verify(SUCCESSOR, mode='disabled', successor=successor)


def test_observational_metadata_and_matching_binding_alias_do_not_change_settings(provenance):
    actual = provenance.versions[SUCCESSOR]
    expected = proof.settings_digest(actual)
    actual.update(number=3, created_on='2026-12-30T00:00:00Z', author_id='operator', author_email='a@example.test',
                  source='wrangler', startup_time_ms=10, annotations={'workers/tag': 'approved'}, urls=[])
    actual['env'] = {item['name']: {key: value for key, value in item.items() if key != 'name'}
                     for item in actual['bindings']}
    assert proof.settings_digest(actual) == expected
    provenance.verifier.verify(SUCCESSOR, mode='disabled', successor=True)


def test_provider_binding_alias_cannot_hide_different_configuration(provenance):
    actual = provenance.versions[SUCCESSOR]
    actual['env'] = {'DB': {'type': 'd1', 'database_id': BOOTSTRAP}}
    with pytest.raises(ValueError, match='binding alias'):
        provenance.verifier.verify(SUCCESSOR, mode='disabled', successor=True)


def test_explicit_null_binding_alias_is_not_an_absent_alias(provenance):
    provenance.versions[SUCCESSOR]['env'] = None
    with pytest.raises(ValueError, match='binding alias'):
        proof.source_settings(provenance.versions[SUCCESSOR])


@pytest.mark.parametrize('alias_limit', [True, 1.0])
def test_binding_alias_comparison_preserves_json_scalar_types(provenance, alias_limit):
    actual = provenance.versions[SUCCESSOR]
    actual['bindings'].append({'name': 'RATE', 'type': 'ratelimit', 'namespace_id': '123',
                               'simple': {'limit': 1, 'period': 60}})
    actual['env'] = {item['name']: {key: copy.deepcopy(value) for key, value in item.items() if key != 'name'}
                     for item in actual['bindings']}
    actual['env']['RATE']['simple']['limit'] = alias_limit
    with pytest.raises(ValueError, match='binding alias'):
        proof.source_settings(actual)


def test_binding_projection_cannot_discard_unknown_runtime_fields(provenance):
    provenance.versions[SUCCESSOR]['bindings'][0]['future_runtime_target'] = 'different'
    with pytest.raises(ValueError, match='unsupported source binding fields'):
        provenance.verifier.verify(SUCCESSOR, mode='disabled', successor=True)


@pytest.mark.parametrize('mutation', ['code', 'type', 'duplicate', 'extra-binding', 'db', 'mode',
                                     'entrypoint', 'flags'])
def test_unapproved_provider_bytes_or_configuration_are_rejected(provenance, mutation):
    actual = provenance.versions[SUCCESSOR]
    if mutation == 'code':
        actual['modules'][0]['content_base64'] = base64.b64encode(b'unapproved').decode()
    elif mutation == 'type':
        actual['modules'][0]['content_type'] = 'application/javascript+module'
    elif mutation == 'duplicate':
        actual['modules'].append(dict(actual['modules'][0]))
    elif mutation == 'extra-binding':
        actual['bindings'].append({'name': 'UNAPPROVED', 'type': 'plain_text', 'text': 'extra'})
    elif mutation == 'db':
        actual['bindings'][0]['database_id'] = BOOTSTRAP
    elif mutation == 'mode':
        actual['bindings'][1]['text'] = 'live'
    elif mutation == 'entrypoint':
        actual['main_module'] = 'other.py'
    else:
        actual['compatibility_flags'].append('unexpected_runtime_behavior')
    with pytest.raises(ValueError):
        provenance.verifier.verify(SUCCESSOR)


@pytest.mark.parametrize('field', sorted(proof.CONTEXT_FIELDS))
def test_root_proof_cannot_be_replayed_under_a_different_accepted_context(provenance, field):
    context = dict(provenance.context)
    context[field] = SUCCESSOR if field.endswith('_id') or field.endswith('_version') else '0' * len(context[field])
    with pytest.raises(ValueError):
        proof.validate_proof(provenance.manifest, context, provenance.identity)


def test_release_owned_proof_file_is_not_a_root_authority(provenance, tmp_path, monkeypatch):
    directory = tmp_path / 'native-proofs'
    directory.mkdir(mode=0o755)
    path = directory / (provenance.context['operation_id'] + '.json')
    path.write_bytes(proof.canonical(provenance.manifest))
    path.chmod(0o444)
    monkeypatch.setattr(proof, 'PROOF_ROOT', directory)
    with pytest.raises(ValueError, match='root protected'):
        proof.load_proof(provenance.context, provenance.identity)


def test_extra_root_proof_fields_or_duplicate_module_names_reject(provenance):
    changed = copy.deepcopy(provenance.manifest)
    changed['allow_any_version'] = True
    with pytest.raises(ValueError):
        proof.validate_proof(changed, provenance.context, provenance.identity)
    changed = copy.deepcopy(provenance.manifest)
    changed['expectations']['successor']['modules'] *= 2
    with pytest.raises(ValueError):
        proof.validate_proof(changed, provenance.context, provenance.identity)
