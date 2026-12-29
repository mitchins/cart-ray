"""Offline operator lifecycle proof, never a claim about a hosted installation."""

import asyncio
import copy
import json
from unittest.mock import patch

import pytest
from test_lifecycle import build_at, lifecycle
from test_operations import operations

from cartray.canonical import CanonicalItem
from cartray.catalogue import CsvCatalogueSourceAdapter, FixturePriceResolver, build_catalogue_from_source
from cartray.checkout import CheckoutService
from cartray.errors import CheckoutRecoveryRequired
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRequest
from cartray.store import SqliteOrderStore


def catalogue():
    root = operations.ROOT / 'fixtures'
    return asyncio.run(build_catalogue_from_source(CsvCatalogueSourceAdapter(root / 'catalogue.csv'),
        FixturePriceResolver.from_json(root / 'price-resolutions.json'),
        {key: tuple(value) for key, value in json.loads((root / 'fulfilment-expansions.json').read_text()).items()}))


def reopen(install):
    fresh = operations.Installation(install.directory, install.credentials, api=install.api)
    for seam in ('run', 'execute_file', 'verifier', 'private'):
        setattr(fresh, seam, getattr(install, seam))
    return fresh


@pytest.mark.parametrize('reviews', [False, True])
def test_pre0016_inventory_is_rejected_even_off_without_mutating_release_or_runtime(tmp_path, reviews):
    current_migrations = operations.Installation.migrations
    def historical_inventory(self):
        chains = current_migrations(self)
        return {role: [path for path in paths if path.name != '0016_checkout_name_collection.sql']
                for role, paths in chains.items()}
    # Only the isolated source inventory is historical: real migrate/build/deploy
    # create the ledger and release record. No stored ledger or release is edited.
    with patch.object(operations.Installation, 'migrations', historical_inventory):
        install, provider, database, _, _ = lifecycle(tmp_path, reviews)
        install.state['config']['reviews_enabled'] = reviews
        install.save()
        build_at(install, 'a' * 40)
        install.deploy()
        install.verify()
    with pytest.raises(ValueError, match='differs from source'):
        build_at(install, 'b' * 40)
    install.migrate()
    install = reopen(install)
    assert len(install.state['migration_ledgers']['commerce']) == 16
    assert len(install.state['releases'][0]['schema']['commerce']) == 15
    assert install.config['checkout_name_required'] is False
    before_state, before_runtime = copy.deepcopy(install.state), copy.deepcopy(provider.active)
    before_config, before_calls = copy.deepcopy(install.config), list(provider.calls)
    connection = database.databases[install.db('commerce')][1]
    before_data = list(connection.iterdump())
    with pytest.raises(ValueError, match='rollback schema/key contract is incompatible'):
        install.rollback(0)
    install = reopen(install)
    assert install.state == before_state
    assert install.config == before_config
    assert provider.active == before_runtime
    assert all(method == 'GET' for _, method in provider.calls[len(before_calls):])
    assert list(connection.iterdump()) == before_data


@pytest.mark.parametrize('reviews', [False, True])
def test_same_ledger_fallback_restores_off_and_recovers_frozen_named_attempt(tmp_path, reviews):
    install, provider, database, _, _ = lifecycle(tmp_path, reviews)
    install.state['config']['reviews_enabled'] = reviews
    install.save()
    a = build_at(install, 'a' * 40)
    install.deploy()
    install.verify()
    install = reopen(install)
    assert len(install.state['releases']) == 1
    with pytest.raises(ValueError, match='not in this installation inventory'):
        install.rollback(-2)
    install = reopen(install)
    # A is not a fallback just because it was verified. A second distinct OFF
    # successor is deployed, and the operator must actually accept rollback to A.
    successor = build_at(install, 'f' * 40)
    install.deploy()
    install.verify()
    assert a['schema'] == successor['schema'] == install.state['migration_ledgers']
    install = reopen(install)
    assert install.rollback(0)['rollback_commit'] == a['commit']
    install = reopen(install)
    assert install.config['checkout_name_required'] is False
    assert install.state['deployment']['commit'] == a['commit']
    install.verify()
    install.config['checkout_name_required'] = True
    install.state['config']['checkout_name_required'] = True
    enabled = build_at(install, 'b' * 40)
    install.deploy()
    install.verify()
    assert enabled['release_id'] != successor['release_id']

    class InterruptedGateway(FakePaymentGateway):
        interrupted = True

        def __init__(self):
            super().__init__()
            self.successful_resume_specs = []

        async def resume_session(self, attempt, spec):
            if self.interrupted:
                raise TimeoutError('synthetic interruption after positive Session checkpoint')
            result = await super().resume_session(attempt, spec)
            self.successful_resume_specs.append(spec)
            return result

    connection = database.databases[install.db('commerce')][1]
    gateway = InterruptedGateway()
    products = catalogue()
    service = CheckoutService(products, SqliteOrderStore(connection), gateway, checkout_name_required=True)
    request = CheckoutRequest('fallback-named-free', products.version, (CanonicalItem('TEST-FREE', 1),))
    with pytest.raises(CheckoutRecoveryRequired, match='checkout_resume_pending'):
        asyncio.run(service.checkout(request))
    frozen = dict(connection.execute('SELECT * FROM checkout_creation_attempts').fetchone())
    order = tuple(connection.execute('SELECT * FROM orders').fetchone())
    assert json.loads(frozen['spec_json'])['spec']['checkout_name_required'] is True
    assert len(gateway.requests) == 1
    before_data = list(connection.iterdump())
    releases = copy.deepcopy(install.state['releases'])
    resources = copy.deepcopy(install.state['resources'])
    fingerprints = copy.deepcopy(install.state['secret_fingerprints'])
    keys = install.vault()
    install = reopen(install)
    result = install.rollback(0)
    install = reopen(install)
    install.verify()
    assert result['database_rewind'] is False
    assert install.config['checkout_name_required'] is False
    assert install.state['config']['checkout_name_required'] is False
    assert install.state['deployment']['versions'] == releases[0]['versions']
    assert install.state['deployment']['commit'] == a['commit']
    assert install.state['deployment']['sending'] is False
    assert all(provider.active[install.name(role)] == version for role, version in releases[0]['versions'].items())
    assert install.state['releases'] == releases
    assert install.state['resources'] == resources
    assert install.state['secret_fingerprints'] == fingerprints
    assert install.vault() == keys
    assert list(connection.iterdump()) == before_data

    gateway.interrupted = False
    recovery = CheckoutService(products, SqliteOrderStore(connection), gateway,
                               checkout_name_required=install.config['checkout_name_required'])
    redirect = asyncio.run(recovery.checkout(request))
    assert redirect.session_id == frozen['session_id']
    assert tuple(connection.execute('SELECT * FROM orders').fetchone()) == order
    assert connection.execute('SELECT count(*) FROM orders').fetchone()[0] == 1
    assert len(gateway.requests) == 1
    resumed = connection.execute('SELECT * FROM checkout_creation_attempts').fetchone()
    for field in ('attempt_id', 'spec_json', 'spec_digest', 'idempotency_key', 'binding_nonce'):
        assert resumed[field] == frozen[field]
    assert len(gateway.successful_resume_specs) == 1
    actual_spec = gateway.successful_resume_specs[0]
    assert actual_spec.checkout_name_required is True
    assert actual_spec.idempotency_key == frozen['idempotency_key']
    assert actual_spec.metadata == json.loads(frozen['spec_json'])['spec']['metadata']
    assert install.state['releases'] == releases
