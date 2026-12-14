"""Offline invoice configuration and immutable pending-checkout rollback safety."""

import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest
from test_merchant_inputs import Installation, catalogue_revision, merchant, plan_merchant
from test_operations import operations, planned
from topology import graph

POLICY = {
    'seller_name': 'Test Supplier', 'tax_id_label': 'ABN', 'tax_id_value': '12345678901',
    'tax_rate_id': 'txr_Test', 'tax_country': 'AU', 'tax_percentage': '10.0',
    'currency': 'aud', 'footer': 'Test invoice only',
}


@pytest.mark.parametrize('value', [
    {}, POLICY | {'extra': 'no'}, {k: v for k, v in POLICY.items() if k != 'footer'},
    POLICY | {'tax_rate_id': 'tax_Test'}, POLICY | {'tax_country': 'au'},
    POLICY | {'currency': 'AUD'}, POLICY | {'tax_percentage': 10},
    POLICY | {'tax_percentage': '1e1'}, POLICY | {'seller_name': False},
    json.dumps(POLICY), False,
])
def test_strict_invoice_configuration(tmp_path, value):
    with pytest.raises(ValueError):
        operations.validate_config(planned(tmp_path).config | {'invoice_policy': value})


def test_default_off_hash_and_bindings_are_unchanged(tmp_path):
    install = plan_merchant(tmp_path, merchant(tmp_path / 'merchant'), mapped=True)
    install.state.update(workers_subdomain='sandbox', pages_subdomain='shop.example.test')
    install.db = lambda _: 'local-only'
    install.config.pop('invoice_policy', None)
    baseline = install.merchant_config_hash()
    old_nodes, _ = graph(install)
    install.config = operations.validate_config(install.config)
    assert install.config['invoice_policy'] is None
    assert install.merchant_config_hash() == baseline
    assert graph(install)[0] == old_nodes
    assert 'CARTRAY_INVOICE_POLICY' not in old_nodes['source']['vars']
    install.config = operations.validate_config(install.config | {'invoice_policy': POLICY})
    assert install.config['invoice_policy'] == POLICY
    assert install.config['invoice_policy'] is not POLICY
    assert install.merchant_config_hash() != baseline
    nodes, _ = graph(install)
    assert json.loads(nodes['source']['vars']['CARTRAY_INVOICE_POLICY']) == POLICY
    assert all('CARTRAY_INVOICE_POLICY' not in node['vars'] for role, node in nodes.items() if role != 'source')


def test_policy_reconfiguration_resume_update_disable_and_restore(tmp_path):
    install = plan_merchant(tmp_path, merchant(tmp_path / 'original'), mapped=True)
    previous = install.catalogue_config()
    authority = {key: copy.deepcopy(install.state.get(key)) for key in
                 ('resources', 'secret_fingerprints', 'activation_authorized')}
    values = catalogue_revision(tmp_path / 'replacement')
    for policy in (POLICY, POLICY | {'footer': 'Revised footer'}, None):
        result = install.reconfigure_catalogue(values | {'invoice_policy': policy})
        install = Installation(install.directory)
        assert install.config['invoice_policy'] == policy
        assert result['resources_changed'] is False
        assert {key: install.state.get(key) for key in authority} == authority
        assert install.config['account_id'] == 'a' * 32
        if policy:
            assert install.catalogue_config()['invoice_policy'] == policy
            install.reconfigure_catalogue(values)
            assert install.config['invoice_policy'] == policy
    install.use_catalogue_config(previous | {'invoice_policy': POLICY})
    assert install.config['invoice_policy'] == POLICY
    install.use_catalogue_config(previous)
    assert install.config['invoice_policy'] is None


@pytest.fixture
def checkout_database(tmp_path):
    install = planned(tmp_path)
    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript(
        'CREATE TABLE orders(order_id TEXT PRIMARY KEY, invoice_creation_enabled INTEGER, invoice_policy_json TEXT);'
        'CREATE TABLE checkout_sessions(order_id TEXT PRIMARY KEY, state TEXT);')
    def query(_database, sql, params=()):
        return [dict(row) for row in connection.execute(sql, params)]
    install.db = lambda _: 'local-only'
    install.api = SimpleNamespace(query=query)
    yield install, connection
    connection.close()


@pytest.mark.parametrize('enabled,state,blocked', [
    (1, 'creating', True), (0, 'creating', False),
    (1, 'session_created', True), (0, 'session_created', False),
    (1, 'sealed', True), (0, 'sealed', False),
    (1, 'redirect_issued', False), (1, 'expired', False),
])
@pytest.mark.parametrize('snapshot', [None, json.dumps(POLICY)])
def test_pending_invoice_rollback_is_independent_of_current_configuration(checkout_database, enabled, state,
                                                                         blocked, snapshot):
    install, db = checkout_database
    assert install.config['invoice_policy'] is None
    db.execute('INSERT INTO orders VALUES (?,?,?)', ('order', enabled, snapshot if enabled else None))
    db.execute('INSERT INTO checkout_sessions VALUES (?,?)', ('order', state))
    blocked = blocked or (enabled and snapshot is not None)
    before = list(db.iterdump())
    if blocked:
        for capability in (None, 0, True, '1'):
            with pytest.raises(ValueError, match='pending invoice-enabled'):
                install.check_invoice_policy_rollback({'checkout_invoice_policy_version': capability})
        install.state['releases'] = [{}]
        install.check_schema = lambda: None
        install.require_post_purchase_off = lambda: None
        before_state = copy.deepcopy(install.state)
        with pytest.raises(ValueError, match='pending invoice-enabled'):
            install.rollback(0)
        assert install.state == before_state
    else:
        install.check_invoice_policy_rollback({})
    install.check_invoice_policy_rollback({'checkout_invoice_policy_version': 1})
    assert list(db.iterdump()) == before


def test_full_snapshot_requires_capability_without_checkout_session(checkout_database):
    install, db = checkout_database
    assert install.config['invoice_policy'] is None
    db.execute('INSERT INTO orders VALUES (?,?,?)', ('purchased', 1, json.dumps(POLICY)))
    with pytest.raises(ValueError, match='purchased invoice snapshots'):
        install.check_invoice_policy_rollback({})
    install.check_invoice_policy_rollback({'checkout_invoice_policy_version': 1})


@pytest.mark.parametrize('state,blocked', [
    ('creating', True), ('session_created', True), ('sealed', True),
    ('redirect_issued', False), ('expired', False),
])
def test_pre_0013_bare_flag_does_not_query_missing_snapshot_column(checkout_database, state, blocked):
    install, db = checkout_database
    db.execute('ALTER TABLE orders DROP COLUMN invoice_policy_json')
    db.execute('INSERT INTO orders VALUES (?,?)', ('legacy', 1))
    db.execute('INSERT INTO checkout_sessions VALUES (?,?)', ('legacy', state))
    if blocked:
        with pytest.raises(ValueError, match='pending invoice-enabled'):
            install.check_invoice_policy_rollback({})
    else:
        install.check_invoice_policy_rollback({})


def test_pre_0012_schema_requires_positive_inspection(checkout_database):
    install, db = checkout_database
    db.execute('ALTER TABLE orders DROP COLUMN invoice_creation_enabled')
    with pytest.raises(ValueError, match='inconsistent commerce schema'):
        install.check_invoice_policy_rollback({})
    db.execute('ALTER TABLE orders DROP COLUMN invoice_policy_json')
    install.check_invoice_policy_rollback({})
    db.execute('DROP TABLE checkout_sessions')
    with pytest.raises(ValueError, match='commerce schema'):
        install.check_invoice_policy_rollback({})


def test_schema_and_pending_query_failures_are_not_swallowed(checkout_database):
    install, _ = checkout_database
    original = install.api.query
    for failing in ('SELECT name', 'SELECT EXISTS'):
        def query(database, sql, params=()):
            if sql.startswith(failing):
                raise RuntimeError('database unavailable')
            return original(database, sql, params)
        install.api.query = query
        with pytest.raises(RuntimeError, match='database unavailable'):
            install.check_invoice_policy_rollback({})


def test_new_release_records_full_invoice_snapshot_capability(tmp_path):
    from test_lifecycle import build_at, lifecycle

    install, _, _, _, _ = lifecycle(tmp_path)
    build = build_at(install, 'a' * 40)
    assert build['checkout_invoice_policy_version'] == 1
    install.deploy()
    assert install.state['releases'][-1]['checkout_invoice_policy_version'] == 1


@pytest.mark.parametrize('location', ['current', 'deployment', 'release'])
def test_live_invoice_policy_prevents_checkout_race(checkout_database, location):
    install, _ = checkout_database
    if location == 'current':
        install.config['invoice_policy'] = POLICY
    elif location == 'deployment':
        install.state['deployment'] = {'catalogue_config': {'invoice_policy': POLICY}}
    else:
        install.state['deployment'] = {'versions': {'source': 'invoice-source'}}
        install.state['releases'] = [{'versions': {'source': 'invoice-source'},
                                      'catalogue_config': {'invoice_policy': POLICY}}]
    with pytest.raises(ValueError, match='configured/deployed'):
        install.check_invoice_policy_rollback({})
    install.check_invoice_policy_rollback({'checkout_invoice_policy_version': 1})


def test_legacy_merchant_policy_is_hashed_but_off_remains_unset(tmp_path):
    install = planned(tmp_path)
    assert install.merchant_config_hash() is None
    install.config['invoice_policy'] = POLICY
    assert install.merchant_config_hash() is not None


@pytest.mark.parametrize('target_policy', [None, POLICY | {'footer': 'Earlier policy'}])
def test_legacy_rollback_restores_capable_target_policy(tmp_path, target_policy):
    from test_lifecycle import build_at, lifecycle

    install, _, _, _, _ = lifecycle(tmp_path)
    assert 'merchant_inputs' not in install.config
    install.config['invoice_policy'] = target_policy
    install.state['config']['invoice_policy'] = target_policy
    first = build_at(install, 'a' * 40)
    assert first['catalogue_config'] is None
    assert first['checkout_invoice_policy_version'] == 1
    assert first['invoice_policy'] == target_policy
    install.deploy()
    install.config['invoice_policy'] = POLICY
    install.state['config']['invoice_policy'] = POLICY
    build_at(install, 'b' * 40)
    install.deploy()
    if target_policy is not None:
        install.state['releases'][0].pop('invoice_policy')
        with pytest.raises(ValueError, match='invoice policy snapshot is unavailable'):
            install.rollback(0)
        assert install.config['invoice_policy'] == POLICY
        install.state['releases'][0]['invoice_policy'] = target_policy
    install.rollback(0)
    assert install.config['invoice_policy'] == target_policy
    assert install.state['config']['invoice_policy'] == target_policy
    nodes, _ = graph(install)
    encoded = nodes['source']['vars'].get('CARTRAY_INVOICE_POLICY')
    assert (json.loads(encoded) if encoded is not None else None) == target_policy
    assert install.merchant_config_hash() == first['merchant_config_sha256']
    if target_policy is None:
        assert install.merchant_config_hash() is None


@pytest.mark.parametrize('field,value', [
    ('account_id', 'b' * 32), ('stripe_account_id', 'acct_Other'),
    ('fulfilment', {'buckets': {}}), ('post_purchase_email_provider', 'cloudflare'),
])
def test_invoice_reconfiguration_cannot_mutate_authority(tmp_path, field, value):
    install = plan_merchant(tmp_path, merchant(tmp_path / 'original'), mapped=True)
    before = copy.deepcopy(install.state)
    values = catalogue_revision(tmp_path / 'replacement') | {'invoice_policy': POLICY, field: value}
    with pytest.raises(ValueError, match='catalogue configuration requires'):
        install.reconfigure_catalogue(values)
    assert install.state == before
