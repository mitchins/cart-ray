"""Read-only deployment preflight against real SQLite, with all actions tracked."""

import copy
import sys
from unittest.mock import patch

import pytest
from test_lifecycle import build_at, lifecycle
from test_operations import operations


def prepared(tmp_path, *, reviews=True, seed=True):
    install, provider, database, _, _ = lifecycle(tmp_path, reviews)
    if reviews:
        install.config['store_review_subject'] = {
            'subject_id': 'merchant-store', 'path': '/reviews/', 'name': 'Merchant'}
    build_at(install, 'a' * 40)
    if seed:
        install.seed_subjects()
    events = []
    query = provider.query

    def tracked_query(db, sql, params=()):
        events.append(('query', db, sql, list(params)))
        return query(db, sql, params)

    provider.query = tracked_query
    for name in ('request', 'upload', 'publish', 'version'):
        original = getattr(provider, name)

        def tracked(*args, _name=name, _original=original, **kwargs):
            events.append((_name, args, kwargs))
            return _original(*args, **kwargs)

        setattr(provider, name, tracked)
    return install, provider, database, events


def snapshot(install, database):
    return {key: list(connection.iterdump()) for key, (_, connection) in database.databases.items()}


@pytest.mark.parametrize('verify_only', [False, True])
def test_deploy_preserves_counters_and_default_seeding(tmp_path, verify_only):
    install, provider, database, events = prepared(tmp_path, seed=verify_only)
    if verify_only:
        provider.query(install.db('reviews'), 'UPDATE native_publication_versions SET '
                       'version=7,contribution_count=5,rated_count=3,rating_sum=12')
    before = snapshot(install, database)
    writes = database.writes
    events.clear()
    install.deploy(verify_existing_review_subjects=verify_only)
    queries = [event[2] for event in events if event[0] == 'query']
    if verify_only:
        assert all(sql.startswith('SELECT') for sql in queries)
        assert database.writes == writes
        assert snapshot(install, database) == before
        assert sum('FROM native_publication_versions' in sql for sql in queries) == 6
        assert all(event[0] == 'query' for event in events[:9])
    else:
        assert sum(sql.startswith('INSERT') for sql in queries) == 9
        assert provider.query(install.db('reviews'), 'SELECT COUNT(*) n FROM review_subjects') == [{'n': 3}]
    assert len(provider.active) == 2


CHANGES = [
    "DELETE FROM review_subjects WHERE subject_id='acorn-growing-kit'",
    "UPDATE review_subjects SET store_key='other' WHERE subject_id='acorn-growing-kit'",
    "UPDATE review_subjects SET environment='live' WHERE subject_id='acorn-growing-kit'",
    "UPDATE review_subjects SET subject_id='other' WHERE subject_id='acorn-growing-kit'",
    "UPDATE review_subjects SET kind='service' WHERE subject_id='acorn-growing-kit'",
    "UPDATE review_subjects SET canonical_path='/other/' WHERE subject_id='acorn-growing-kit'",
    "UPDATE review_subjects SET canonical_path='/PRODUCTS/ACORN-GROWING-KIT/' WHERE subject_id='acorn-growing-kit'",
    "UPDATE review_subject_display_names SET public_name='Changed' WHERE subject_id='acorn-growing-kit'",
    "DELETE FROM review_subject_display_names WHERE subject_id='merchant-store'",
    "UPDATE review_subjects SET kind='product' WHERE subject_id='merchant-store'",
    "DELETE FROM native_publication_versions WHERE subject_id='woodland-planter'",
    "INSERT INTO review_subjects VALUES ('acorn-store','test','other','product','/PRODUCTS/ACORN-GROWING-KIT/')",
]


@pytest.mark.parametrize('change', CHANGES)
def test_bad_existing_records_fail_before_any_effect(tmp_path, monkeypatch, change):
    install, provider, database, events = prepared(tmp_path)
    if change.startswith(('DELETE FROM review_subjects', 'UPDATE review_subjects SET store_key=',
                          'UPDATE review_subjects SET environment=', 'UPDATE review_subjects SET subject_id=')):
        provider.query(install.db('reviews'),
                       "DELETE FROM review_subject_display_names WHERE subject_id='acorn-growing-kit'")
    provider.query(install.db('reviews'), change)
    state = copy.deepcopy(install.state)
    before = snapshot(install, database)
    writes = database.writes
    for name in ('save', 'require_post_purchase_off', 'ensure_pages_subdomain', 'check_schema',
                 'verify_merchant_inputs', 'pin_suppression', 'render', 'deploy_storefront'):
        monkeypatch.setattr(install, name, lambda *a, **kw: pytest.fail('effect before preflight'))
    events.clear()
    with pytest.raises(ValueError, match='missing, ambiguous or changed'):
        install.deploy(verify_existing_review_subjects=True)
    assert events and all(event[0] == 'query' and event[2].startswith('SELECT') for event in events)
    assert install.state == state
    assert snapshot(install, database) == before
    assert database.writes == writes


@pytest.mark.parametrize('table', ['review_subjects', 'review_subject_display_names', 'native_publication_versions'])
def test_duplicate_rows_fail_closed_using_real_sqlite(tmp_path, table):
    install, provider, database, events = prepared(tmp_path)
    connection = database.databases[install.db('reviews')][1]
    # A malformed legacy table cannot express duplicates under today's primary key.
    connection.execute(f'ALTER TABLE {table} RENAME TO original_{table}')
    connection.execute(f'CREATE TABLE {table} AS SELECT * FROM original_{table}')
    connection.execute(f'INSERT INTO {table} SELECT * FROM original_{table}')
    connection.commit()
    events.clear()
    with pytest.raises(ValueError, match='ambiguous'):
        install.deploy(verify_existing_review_subjects=True)
    assert all(event[0] == 'query' and event[2].startswith('SELECT') for event in events)


def test_no_reviews_does_not_access_review_tables(tmp_path):
    install, provider, database, events = prepared(tmp_path, reviews=False)
    install.deploy(verify_existing_review_subjects=True)
    assert not any(event[0] == 'query' and 'review_subject' in event[2] for event in events)
    assert len(provider.active) == 1


def test_custom_subject_configuration_and_store_scope(tmp_path):
    install, provider, database, events = prepared(tmp_path, seed=False)
    install.config['store_key'] = 'configured-merchant'
    install.config['subject_details'] = [('custom-product', '/custom/', 'Custom product')]
    install.seed_subjects()
    events.clear()
    before = snapshot(install, database)
    install.verify_existing_review_subjects()
    assert len(events) == 6
    assert all(event[3][:2] == ['configured-merchant', 'test'] for event in events)
    assert snapshot(install, database) == before


def test_empty_subject_configuration_does_not_seed_defaults(tmp_path):
    install, provider, database, events = prepared(tmp_path, seed=False)
    install.config['subject_details'] = []
    install.config.pop('store_review_subject')
    events.clear()
    install.verify_existing_review_subjects()
    assert events == []


def test_seed_point_rechecks_without_repair(tmp_path, monkeypatch):
    install, provider, database, events = prepared(tmp_path)
    render = install.render

    def changed_after_preflight(*args):
        render(*args)
        connection = database.databases[install.db('reviews')][1]
        connection.execute("DELETE FROM native_publication_versions WHERE subject_id='merchant-store'")
        connection.commit()

    monkeypatch.setattr(install, 'render', changed_after_preflight)
    monkeypatch.setattr(install, 'deploy_storefront', lambda *_: pytest.fail('must recheck before storefront'))
    writes = database.writes
    with pytest.raises(ValueError, match='publication counter'):
        install.deploy(verify_existing_review_subjects=True)
    assert database.writes == writes
    assert not any(event[0] == 'query' and not event[2].startswith('SELECT') for event in events)


@pytest.mark.parametrize('flag', [False, True])
def test_cli_deploy_dispatches_explicit_mode(tmp_path, flag):
    args = ['operate.py', '--directory', str(tmp_path / 'installation'), 'deploy']
    if flag:
        args.append('--verify-existing-review-subjects')
    with (patch.object(sys, 'argv', args), patch.object(operations, 'Installation') as installation):
        installation.return_value.deploy.return_value = {}
        operations.main()
        installation.return_value.deploy.assert_called_once_with(verify_existing_review_subjects=flag)


@pytest.mark.parametrize('suffix', [
    ['verify', '--verify-existing-review-subjects'],
    ['deploy', '--verify-existing-review-subjects=true'],
    ['--verify-existing-review-subjects', 'deploy'],
])
def test_cli_rejects_invalid_mode_before_directory_effects(tmp_path, suffix):
    directory = tmp_path / 'not-created'
    with patch.object(sys, 'argv', ['operate.py', '--directory', str(directory), *suffix]):
        with pytest.raises(SystemExit) as error:
            operations.main()
    assert error.value.code == 2
    assert not directory.exists()
