"""Optional actual pinned-runtime proof; source is an offline git archive, never fetched."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

LEGACY_PROOF = r'''
import asyncio
import json
import sqlite3
import sys
from pathlib import Path
import cartray.checkout
from cartray.canonical import CanonicalItem
from cartray.catalogue import CsvCatalogueSourceAdapter, FixturePriceResolver, build_catalogue_from_source
from cartray.checkout import CheckoutService
from cartray.gateway import FakePaymentGateway
from cartray.models import CheckoutRequest, CheckoutSpec
from cartray.store import SqliteOrderStore
legacy, fixtures, database = map(Path, sys.argv[1:])
assert Path(cartray.checkout.__file__).resolve().is_relative_to(legacy.resolve())
assert 'checkout_name_required' not in CheckoutSpec.__dataclass_fields__
products = asyncio.run(build_catalogue_from_source(CsvCatalogueSourceAdapter(fixtures / 'catalogue.csv'),
    FixturePriceResolver.from_json(fixtures / 'price-resolutions.json'),
    {key: tuple(value) for key, value in json.loads((fixtures / 'fulfilment-expansions.json').read_text()).items()}))
store = SqliteOrderStore(sqlite3.connect(database))
gateway = FakePaymentGateway()
service = CheckoutService(products, store, gateway)
request = CheckoutRequest('pre126-schema16', products.version, (CanonicalItem('TEST-FREE', 1),))
first = asyncio.run(service.checkout(request))
assert asyncio.run(service.checkout(request)) == first
assert len(gateway.requests) == 1
assert store.connection.execute('SELECT checkout_name_required FROM orders').fetchone()[0] == 0
frozen = json.loads(store.connection.execute('SELECT spec_json FROM checkout_creation_attempts').fetchone()[0])
assert 'checkout_name_required' not in frozen['spec']
assert store.connection.execute('SELECT count(*) FROM orders').fetchone()[0] == 1
print('Actual pre-126 runtime: schema-0016 default-off checkout/reload/retry PASS; one order and one Session')
'''


def test_actual_pre126_runtime_on_0016_schema(tmp_path):
    source = os.environ.get('CARTRAY_PRE126_SOURCE')
    if source is None:
        pytest.skip('set CARTRAY_PRE126_SOURCE to offline archive of pinned 4bdeb51 src; see fallback runbook')
    root = Path(__file__).parents[1]
    legacy = Path(source).resolve(strict=True)
    database = tmp_path / 'commerce.sqlite'
    with sqlite3.connect(database) as connection:
        for migration in sorted((root / 'migrations').glob('*.sql')):
            connection.executescript(migration.read_text())
    env = {key: value for key, value in os.environ.items() if not key.startswith(('CLOUDFLARE_', 'CF_', 'STRIPE_'))}
    env['PYTHONPATH'] = str(legacy / 'src')
    result = subprocess.run([sys.executable, '-c', LEGACY_PROOF, str(legacy), str(root / 'fixtures'), str(database)],
                            cwd=tmp_path, env=env, check=True, capture_output=True, text=True)
    assert 'checkout/reload/retry PASS' in result.stdout
