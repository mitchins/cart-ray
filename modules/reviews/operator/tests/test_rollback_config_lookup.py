"""Shared lookup retains every snapshot; policy decisions remain independent."""

import sqlite3
from types import SimpleNamespace

import pytest
from test_operations import planned

POLICIES = [
    ('invoice_policy', 'checkout_invoice_policy_version', 'check_invoice_policy_rollback', {'marker': 'invoice'}),
    ('checkout_email_policy', 'checkout_email_policy_version', 'check_checkout_email_policy_rollback',
     {'mode': 'allow'}),
    ('checkout_name_required', 'checkout_name_collection_version', 'check_checkout_name_rollback', True),
]


@pytest.mark.parametrize('count', [0, 1, 3])
def test_lookup_keeps_all_matches_in_order_with_legacy_fallback(tmp_path, count):
    install = planned(tmp_path)
    catalogue = {'checkout_name_required': False}
    install.state['deployment'] = {'versions': {'source': 'same'}, 'catalogue_config': catalogue}
    matching = [{'versions': {'source': 'same'}, 'checkout_name_required': True},
                {'versions': {'source': 'same'}, 'catalogue_config': {'checkout_name_required': False}},
                {'versions': {'source': 'same'}, 'catalogue_config': {}, 'checkout_name_required': True}][:count]
    install.state['releases'] = [{'versions': {'source': 'other'}, 'checkout_name_required': True}, *matching]
    expected = [catalogue, *(row.get('catalogue_config') or row for row in matching)]
    actual = list(install._deployed_release_configs())
    assert actual == expected
    assert all(a is b for a, b in zip(actual, expected, strict=True))
    install.state['deployment'] = {'catalogue_config': catalogue}
    assert list(install._deployed_release_configs()) == [catalogue]


@pytest.mark.parametrize('field,capability,method,policy', POLICIES)
@pytest.mark.parametrize('location', ['none', 'current', 'deployment', 'legacy', 'multiple', 'other',
                                    'target-root', 'target-catalogue', 'history'])
def test_guards_preserve_policy_specific_sources_and_target_semantics(
    tmp_path, field, capability, method, policy, location,
):
    install = planned(tmp_path)
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript('CREATE TABLE orders(order_id TEXT, invoice_creation_enabled INTEGER, invoice_policy_json TEXT,'
                     'email_admission_json TEXT, checkout_name_required INTEGER);'
                     'CREATE TABLE checkout_sessions(order_id TEXT,state TEXT);')
    install.db = lambda _: 'offline'
    install.api = SimpleNamespace(query=lambda _, sql: [dict(row) for row in db.execute(sql)])
    release = {}
    if location == 'current':
        install.config[field] = policy
    elif location == 'deployment':
        install.state['deployment'] = {'catalogue_config': {field: policy}}
    elif location in ('legacy', 'multiple', 'other'):
        install.state['deployment'] = {'versions': {'source': 'same'}}
        install.state['releases'] = [{'versions': {'source': 'other' if location == 'other' else 'same'},
                                      field: policy}]
        if location == 'multiple':
            inactive = False if field.endswith('required') else None
            install.state['releases'].insert(0, {'versions': {'source': 'same'},
                                                'catalogue_config': {field: inactive}})
    elif location.startswith('target-'):
        release = {field: policy} if location == 'target-root' else {'catalogue_config': {field: policy}}
    elif location == 'history':
        db.execute("INSERT INTO orders VALUES ('order',1,NULL,'{}',1)")
        db.execute("INSERT INTO checkout_sessions VALUES ('order','creating')")
    blocked = location not in ('none', 'other') and not (field == 'invoice_policy' and location.startswith('target-'))
    guard = getattr(install, method)
    if blocked:
        with pytest.raises(ValueError, match='capable release'):
            guard(release)
    else:
        guard(release)
    guard(release | {capability: 1})
    db.close()


@pytest.mark.parametrize('field,capability,method,policy', POLICIES)
def test_schema_errors_precede_shared_lookup(tmp_path, monkeypatch, field, capability, method, policy):
    install = planned(tmp_path)
    install.db = lambda _: 'offline'
    install.api = SimpleNamespace(query=lambda *_: [])
    def forbidden():
        raise AssertionError('lookup must not run before schema validation')
    monkeypatch.setattr(install, '_deployed_release_configs', forbidden)
    with pytest.raises(ValueError, match='schema'):
        getattr(install, method)({capability: 1})
