"""Offline private admission configuration, independent of mail delivery."""

import copy
import json
import sys
from unittest.mock import patch

import pytest
from test_merchant_inputs import Installation, catalogue_revision, merchant, plan_merchant
from test_operations import migrated, operations, planned
from topology import graph, secret_bindings

POLICY = {'mode': 'allow', 'addresses': ['buyer@example.test'], 'domains': ['sandbox.test']}


@pytest.mark.parametrize('size', [5120, 5121])
def test_policy_secret_serialized_size_boundary(tmp_path, size):
    install = planned(tmp_path)
    vault = install.vault(create=True) | {'webhook_secret': 'whsec_offline'}
    install.vault = lambda: vault
    install.credentials = {'stripe_test_key': 'sk_test_offline'}
    policy = {'mode': 'allow', 'domains': ['a.test']}
    encoded = json.dumps(policy, separators=(',', ':'))
    # Duplicate rules normalize away, but still consume serialized secret bytes.
    count, extra = divmod(size - len(encoded.encode('utf-8')), 9)
    policy['domains'] += ['a.test'] * count
    policy['domains'][0] = 'a' * (extra + 1) + '.test'
    install.config['checkout_email_policy'] = policy
    if size > 5120:
        with pytest.raises(ValueError, match='5KB UTF-8 limit'):
            secret_bindings(install, 'source')
    else:
        bindings = secret_bindings(install, 'source')
        value = next(item['text'] for item in bindings if item['name'] == 'CARTRAY_CHECKOUT_EMAIL_POLICY')
        assert len(value.encode('utf-8')) == size


def test_large_valid_domain_list_rejected_by_config_preflight(tmp_path):
    install = planned(tmp_path)
    config = install.config | {
        'checkout_email_policy': {'mode': 'allow', 'domains': [f'd{i:04d}.example.test' for i in range(400)]}
    }
    with pytest.raises(ValueError, match='5KB UTF-8 limit'):
        operations.validate_config(config)


@pytest.mark.parametrize('size', [5120, 5121])
def test_normalized_policy_preflight_matches_binding_size(tmp_path, size):
    install = planned(tmp_path)
    policy = {'mode': 'allow', 'addresses': [],
              'domains': [f'd{i:04d}.example.test' for i in range(240)]}
    length = len(json.dumps(policy, separators=(',', ':')).encode('utf-8'))
    policy['domains'][0] = 'x' * (size - length) + policy['domains'][0]
    assert len(json.dumps(policy, separators=(',', ':')).encode('utf-8')) == size
    config = install.config | {'checkout_email_policy': policy}
    if size > 5120:
        with pytest.raises(ValueError, match='5KB UTF-8 limit'):
            operations.validate_config(config)
    else:
        install.config = operations.validate_config(config)
        vault = install.vault(create=True) | {'webhook_secret': 'whsec_offline'}
        install.vault = lambda: vault
        install.credentials = {'stripe_test_key': 'sk_test_offline'}
        expected = json.dumps(install.config['checkout_email_policy'], separators=(',', ':'))
        bindings = secret_bindings(install, 'source')
        value = next(item['text'] for item in bindings if item['name'] == 'CARTRAY_CHECKOUT_EMAIL_POLICY')
        assert value == expected
        assert len(value.encode('utf-8')) == 5120


def test_preflight_measures_normalized_not_raw_policy(tmp_path):
    policy = {'mode': 'allow', 'domains': ['EXAMPLE.TEST'] * 600}
    assert len(json.dumps(policy, separators=(',', ':')).encode('utf-8')) > 5120
    config = operations.validate_config(planned(tmp_path).config | {'checkout_email_policy': policy})
    assert config['checkout_email_policy'] == {
        'mode': 'allow', 'addresses': [], 'domains': ['example.test'],
    }


@pytest.mark.parametrize('value', [False, '', '{}', {}, {'mode': 'allow'},
    POLICY | {'mode': 'whitelist'}, POLICY | {'extra': True},
    POLICY | {'addresses': 'buyer@example.test'}, POLICY | {'domains': ['*.test']},
    POLICY | {'domains': ['éxample.test']}, POLICY | {'addresses': ['not-an-email']}])
def test_invalid_configuration(tmp_path, value):
    config = planned(tmp_path).config | {'checkout_email_policy': value}
    with pytest.raises(ValueError, match='checkout email policy'):
        operations.validate_config(config)


def test_unset_preserves_hash_graph_and_sending(tmp_path):
    install = planned(tmp_path)
    install.state.update(workers_subdomain='sandbox', pages_subdomain='shop.example.test')
    install.db = lambda _: 'offline'
    install.config.pop('checkout_email_policy', None)
    before = install.merchant_config_hash()
    nodes = graph(install)
    install.config = operations.validate_config(install.config)
    assert install.config['checkout_email_policy'] is None
    assert install.merchant_config_hash() == before
    assert graph(install) == nodes
    assert all('CARTRAY_CHECKOUT_EMAIL_POLICY' not in node['vars'] for node in nodes[0].values())


@pytest.mark.parametrize('mode', ['allow', 'deny'])
def test_private_binding_public_boolean_and_paused_reconfigure(tmp_path, mode):
    install = plan_merchant(tmp_path, merchant(tmp_path / 'merchant'), mapped=True)
    install.state.update(workers_subdomain='sandbox', pages_subdomain='shop.example.test')
    install.db = lambda _: 'offline'
    original_hash = install.merchant_config_hash()
    before_nodes = graph(install)[0]
    authority = {key: copy.deepcopy(install.state.get(key)) for key in
                 ('resources', 'secret_fingerprints', 'activation_authorized', 'automation_paused')}
    values = catalogue_revision(tmp_path / 'replacement')
    policy = POLICY | {'mode': mode}
    install.reconfigure_catalogue(values | {'checkout_email_policy': policy})
    install = Installation(install.directory)
    install.state.update(workers_subdomain='sandbox', pages_subdomain='shop.example.test')
    install.db = lambda _: 'offline'
    assert install.config['checkout_email_policy'] == policy
    assert install.merchant_config_hash() != original_hash
    assert {key: install.state.get(key) for key in authority} == authority
    nodes = graph(install)[0]
    assert all('CARTRAY_CHECKOUT_EMAIL_POLICY' not in node['vars'] for node in nodes.values())
    install.credentials = {'stripe_test_key': 'sk_test_fixture'}
    vault = install.vault(create=True)
    vault['webhook_secret'] = 'whsec_fixture'
    operations.atomic_json(install.vault_path, vault)
    bindings = secret_bindings(install, 'source')
    binding = next(item for item in bindings if item['name'] == 'CARTRAY_CHECKOUT_EMAIL_POLICY')
    assert binding['type'] == 'secret_text'
    assert json.loads(binding['text']) == policy
    assert not any(item['name'] == 'CARTRAY_CHECKOUT_EMAIL_POLICY'
                   for item in secret_bindings(install, 'reviews'))
    assert {role: node for role, node in nodes.items() if role != 'source'} == {
        role: node for role, node in before_nodes.items() if role != 'source'}
    install.api = None
    install.state['urls'] = {'source': 'https://sandbox.example.test'}
    install.config['storefront_origin'] = 'https://shop.example.test'
    install.deploy_storefront({'commit': 'fixture'})
    output = install.directory / 'releases/fixture/storefront'
    public = (output / 'storefront-config.js').read_text()
    assert '"checkoutEmailRequired": true' in public
    for path in output.rglob('*'):
        if path.is_file():
            data = path.read_bytes()
            assert b'buyer@example.test' not in data
            assert b'sandbox.test' not in data
            assert b'CARTRAY_CHECKOUT_EMAIL_POLICY' not in data
    install.reconfigure_catalogue(values | {'checkout_email_policy': None})
    assert install.config['checkout_email_policy'] is None


def test_release_capability_and_rollback(tmp_path):
    from test_lifecycle import build_at, lifecycle

    install, _, _, _, _ = lifecycle(tmp_path)
    install.config['checkout_email_policy'] = POLICY
    install.state['config']['checkout_email_policy'] = POLICY
    release = build_at(install, 'a' * 40)
    assert release['checkout_email_policy_version'] == 1
    assert release['checkout_email_policy'] == POLICY
    install.deploy()
    assert install.state['releases'][-1]['checkout_email_policy'] == POLICY
    install.check_schema()
    with pytest.raises(ValueError, match='capable release'):
        install.check_checkout_email_policy_rollback({})
    install.check_checkout_email_policy_rollback(release)


def test_schema15_and_conflicting_history_fail_closed(tmp_path):
    install, database = migrated(tmp_path)
    assert install.migrate()['commerce'] == 15
    columns = database.query(install.db('commerce'), 'PRAGMA table_info(orders)')
    assert any(row['name'] == 'email_admission_json' for row in columns)
    database.query(install.db('commerce'),
        "UPDATE cartray_operator_migrations SET checksum='issue116-conflict' "
        "WHERE namespace='commerce' AND position=14")
    with pytest.raises(ValueError, match='changed migration'):
        install.migrate()
    with pytest.raises(ValueError, match='live migration ledger'):
        install.check_schema()


def test_refused_invoice_rollback_does_not_change_email_policy(tmp_path):
    from test_invoice_policy import POLICY as INVOICE_POLICY
    from test_lifecycle import build_at, lifecycle

    install, _, _, _, _ = lifecycle(tmp_path)
    install.config['invoice_policy'] = INVOICE_POLICY
    install.state['config']['invoice_policy'] = INVOICE_POLICY
    build_at(install, 'a' * 40)
    install.deploy()
    install.config['checkout_email_policy'] = POLICY
    install.state['config']['checkout_email_policy'] = POLICY
    build_at(install, 'b' * 40)
    install.deploy()
    install.state['releases'][0].pop('invoice_policy')
    with pytest.raises(ValueError, match='invoice policy snapshot is unavailable'):
        install.rollback(0)
    assert install.config['checkout_email_policy'] == POLICY
    assert install.state['config']['checkout_email_policy'] == POLICY
    assert install.config['invoice_policy'] == INVOICE_POLICY


@pytest.mark.parametrize('change', ['truncate', 'checksum', 'path'])
def test_mutually_consistent_ledgers_must_match_source(tmp_path, change):
    install, database = migrated(tmp_path)
    install.migrate()
    ledger = install.state['migration_ledgers']['commerce']
    if change == 'truncate':
        database.query(install.db('commerce'),
                       "DELETE FROM cartray_operator_migrations WHERE namespace='commerce' AND position=15")
        ledger.pop()
    else:
        ledger[-1][change] = 'incompatible-issue116'
        database.query(install.db('commerce'),
                       f"UPDATE cartray_operator_migrations SET {change}=? WHERE namespace='commerce' AND position=15",
                       ['incompatible-issue116'])
    with pytest.raises(ValueError, match='differs from source'):
        install.check_schema()
    with pytest.raises(ValueError, match='differs from source'):
        install.build()


@pytest.mark.parametrize('command', ['build', 'receipt', 'rollback'])
def test_cli_redacts_nested_rules_without_mutating_private_result(tmp_path, capsys, command):
    install = planned(tmp_path)
    result = {'checkout_email_policy': POLICY, 'checkout_email_policy_version': 1,
              'catalogue_config': {'checkout_email_policy': POLICY},
              'releases': [{'checkout_email_policy': POLICY}],
              'vars': {'CARTRAY_CHECKOUT_EMAIL_POLICY': json.dumps(POLICY)}}
    before = copy.deepcopy(result)
    args = ['operate.py', '--directory', str(install.directory), command]
    with (patch.object(sys, 'argv', args),
          patch.object(operations, 'Installation', return_value=install),
          patch.object(install, command, return_value=result)):
        operations.main()
    output = capsys.readouterr().out
    assert 'buyer@example.test' not in output
    assert 'sandbox.test' not in output
    assert json.loads(output)['checkout_email_policy_version'] == 1
    assert result == before


@pytest.mark.parametrize('command', ['plan', 'reconfigure-catalogue'])
@pytest.mark.parametrize('policy', [
    '"checkout_email_policy":{"mode":"allow","mode":"deny","domains":["example.test"]}',
    '"checkout_email_policy":null,"checkout_email_policy":{"mode":"deny","domains":["example.test"]}',
    '"checkout_email_policy":{"mode":"allow","domains":["example.test"]},"checkout_email_policy":null',
    '"checkout_email_policy":{"mode":"allow","domains":["example.test"],"domains":["other.test"]}',
])
def test_config_file_entrypoints_reject_duplicate_policy_keys(tmp_path, capsys, command, policy):
    install = planned(tmp_path)
    config = tmp_path / 'duplicate.json'
    config.write_text('{' + policy + '}')
    directory = tmp_path / 'new-install' if command == 'plan' else install.directory
    args = ['operate.py', '--directory', str(directory), command, '--config', str(config)]
    with (patch.object(sys, 'argv', args),
          patch.object(install, 'reconfigure_catalogue') as action,
          patch.object(operations, 'Installation', return_value=install) as constructor):
        with pytest.raises(SystemExit) as error:
            operations.main()
    assert error.value.code != 0
    assert not action.called
    assert not constructor.plan.called
    output = capsys.readouterr()
    assert 'duplicate configuration field' in output.err
    assert 'example.test' not in output.err


def test_inventory_duplicate_policy_keys_rejected(tmp_path):
    install = planned(tmp_path)
    original = install.state_path.read_text()
    install.state_path.write_text(original.replace('"config": {',
        '"config": {"checkout_email_policy":null,"checkout_email_policy":null,', 1))
    with pytest.raises(ValueError, match='duplicate configuration field'):
        Installation(install.directory)


@pytest.mark.parametrize('capability', [None, False, 0, 2, '1'])
def test_policy_off_with_persisted_admission_requires_capability(tmp_path, capability):
    install, database = migrated(tmp_path)
    install.migrate()
    database.query(install.db('commerce'),
        "INSERT INTO orders(order_id,checkout_request_id,request_fingerprint,manifest_version,"
        "items_digest,currency,subtotal_minor,created_at,email_admission_json) "
        "VALUES('history','history','fp','v1','digest','aud',1100,1,'{}')")
    assert install.config['checkout_email_policy'] is None
    with pytest.raises(ValueError, match='capable release'):
        install.check_checkout_email_policy_rollback({'checkout_email_policy_version': capability})
    install.check_checkout_email_policy_rollback({'checkout_email_policy_version': 1})


def test_policy_binding_doctor_requires_secret_type_and_rejects_stale_binding(tmp_path):
    from test_lifecycle import build_at, lifecycle

    install, provider, _, _, _ = lifecycle(tmp_path)
    install.config['checkout_email_policy'] = POLICY
    install.state['config']['checkout_email_policy'] = POLICY
    build_at(install, 'a' * 40)
    install.deploy()
    nodes, _ = graph(install)
    actual = provider.version(install.name('source'))
    version = actual['id']
    assert install.worker_binding_errors('source', nodes['source'], actual, version) == []
    bindings = actual['resources']['bindings']
    next(item for item in bindings if item['name'] == 'CARTRAY_CHECKOUT_EMAIL_POLICY')['type'] = 'plain_text'
    assert any('wrong secret type' in error for error in
               install.worker_binding_errors('source', nodes['source'], actual, version))
    install.config['checkout_email_policy'] = None
    assert any('unexpected policy binding' in error for error in
               install.worker_binding_errors('source', nodes['source'], actual, version))


def test_actual_fresh_and_cached_build_cli_keeps_rules_only_in_protected_release(tmp_path, capsys):
    from types import SimpleNamespace

    from test_lifecycle import lifecycle

    install, _, _, _, _ = lifecycle(tmp_path)
    install.config['checkout_email_policy'] = POLICY
    install.state['config']['checkout_email_policy'] = POLICY
    args = ['operate.py', '--directory', str(install.directory), 'build']
    for _ in range(2):
        with (patch.object(sys, 'argv', args),
              patch.object(operations, 'Installation', return_value=install),
              patch.object(operations.subprocess, 'check_output', return_value='a' * 40 + '\n'),
              patch.object(operations.subprocess, 'run', return_value=SimpleNamespace(returncode=0))):
            operations.main()
        output = capsys.readouterr().out
        assert 'buyer@example.test' not in output
        assert 'sandbox.test' not in output
        assert 'checkout_email_policy' not in json.loads(output)
        protected = install.directory / 'releases' / install.state['build'] / 'build.json'
        assert json.loads(protected.read_text())['checkout_email_policy'] == POLICY
        assert protected.stat().st_mode & 0o777 == 0o600


def test_single_null_cli_disable_is_preserved(tmp_path, capsys):
    install = planned(tmp_path)
    config = tmp_path / 'disable.json'
    config.write_text('{"checkout_email_policy":null}')
    args = ['operate.py', '--directory', str(install.directory),
            'reconfigure-catalogue', '--config', str(config)]
    with (patch.object(sys, 'argv', args),
          patch.object(operations, 'Installation', return_value=install),
          patch.object(install, 'reconfigure_catalogue', return_value={'changed': True}) as action):
        operations.main()
    action.assert_called_once_with({'checkout_email_policy': None})
