"""Offline merchant opt-in, retained release identity and rollback boundaries."""

import copy
import sqlite3
from types import SimpleNamespace

import pytest
from test_merchant_inputs import Installation, catalogue_revision, merchant, plan_merchant
from test_operations import operations, planned
from topology import graph


@pytest.mark.parametrize('value', [None, 0, 1, 'true', {}, []])
def test_only_explicit_boolean_is_accepted(tmp_path, value):
    with pytest.raises(ValueError, match='checkout_name_required must be a bool'):
        operations.validate_config(planned(tmp_path).config | {'checkout_name_required': value})


@pytest.mark.parametrize('merchant_inputs', [False, True])
def test_default_off_preserves_identity_and_native_graph(tmp_path, merchant_inputs):
    install = (plan_merchant(tmp_path, merchant(tmp_path / 'merchant'), mapped=True)
               if merchant_inputs else planned(tmp_path))
    install.state.update(workers_subdomain='sandbox', pages_subdomain='shop.example.test')
    install.db = lambda _: 'offline'
    install.config.pop('checkout_name_required', None)
    before = install.merchant_config_hash()
    nodes = graph(install)
    install.config = operations.validate_config(install.config)
    assert install.config['checkout_name_required'] is False
    assert install.merchant_config_hash() == before
    assert graph(install) == nodes
    install.config['checkout_name_required'] = True
    assert install.merchant_config_hash() != before
    updated = graph(install)[0]
    assert updated['source']['vars']['CARTRAY_CHECKOUT_NAME_REQUIRED'] == 'true'
    assert all('CARTRAY_CHECKOUT_NAME_REQUIRED' not in node['vars']
               for role, node in updated.items() if role != 'source')
    assert {role: node for role, node in updated.items() if role != 'source'} == {
        role: node for role, node in nodes[0].items() if role != 'source'}


def test_reconfiguration_resume_disable_and_retained_catalogue_restore(tmp_path):
    install = plan_merchant(tmp_path, merchant(tmp_path / 'original'), mapped=True)
    previous = install.catalogue_config()
    authority = {key: copy.deepcopy(install.state.get(key)) for key in
                 ('resources', 'secret_fingerprints', 'activation_authorized', 'automation_paused')}
    values = catalogue_revision(tmp_path / 'replacement')
    for enabled in (True, False):
        result = install.reconfigure_catalogue(values | {'checkout_name_required': enabled})
        install = Installation(install.directory)
        assert install.config['checkout_name_required'] is enabled
        assert result['resources_changed'] is False
        assert {key: install.state.get(key) for key in authority} == authority
        if enabled:
            retained = install.catalogue_config()
            install.reconfigure_catalogue(values)
            assert install.config['checkout_name_required'] is True
    install.use_catalogue_config(retained)
    assert install.config['checkout_name_required'] is True
    install.use_catalogue_config(previous)
    assert install.config['checkout_name_required'] is False


def test_release_records_capability_and_policy_with_supported_rollback(tmp_path):
    from test_lifecycle import build_at, lifecycle

    install, _, _, _, _ = lifecycle(tmp_path)
    install.config['checkout_name_required'] = True
    install.state['config']['checkout_name_required'] = True
    enabled = build_at(install, 'a' * 40)
    assert enabled['checkout_name_collection_version'] == 1
    assert enabled['checkout_name_required'] is True
    install.deploy()
    install.config['checkout_name_required'] = False
    install.state['config']['checkout_name_required'] = False
    build_at(install, 'b' * 40)
    install.deploy()
    install.rollback(0)
    assert install.config['checkout_name_required'] is True
    assert install.state['config']['checkout_name_required'] is True


@pytest.mark.parametrize('source', ['history', 'configured', 'deployed', 'retained-source'])
def test_rollback_rejects_incapable_release_before_mutation(tmp_path, source):
    install = planned(tmp_path)
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE orders(order_id TEXT PRIMARY KEY, checkout_name_required INTEGER)')
    if source == 'history':
        db.execute("INSERT INTO orders VALUES ('frozen',1)")
    elif source == 'configured':
        install.config['checkout_name_required'] = True
    elif source == 'deployed':
        install.state['deployment'] = {'catalogue_config': {'checkout_name_required': True}}
    else:
        install.state['deployment'] = {'versions': {'source': 'native-source'}}
        install.state['releases'] = [{'versions': {'source': 'native-source'}, 'checkout_name_required': True}]
    install.db = lambda _: 'offline'
    install.api = SimpleNamespace(query=lambda _, sql: [dict(row) for row in db.execute(sql)])
    before = copy.deepcopy(install.state)
    for capability in (None, 0, True, '1'):
        with pytest.raises(ValueError, match='checkout name policy requires a capable release'):
            install.check_checkout_name_rollback({'checkout_name_collection_version': capability})
    install.check_checkout_name_rollback({'checkout_name_collection_version': 1})
    assert install.state == before
    db.close()


def test_pre_migration_schema_remains_compatible_when_default_off(tmp_path):
    install = planned(tmp_path)
    install.db = lambda _: 'offline'
    install.api = SimpleNamespace(query=lambda *_: [{'name': 'order_id'}])
    install.check_checkout_name_rollback({})
    install.api = SimpleNamespace(query=lambda *_: [])
    with pytest.raises(ValueError, match='cannot verify checkout name policy history'):
        install.check_checkout_name_rollback({})
