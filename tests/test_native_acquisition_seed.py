"""The native Workerd acquisition seed must fit the actual commerce migrations."""

import sqlite3
from pathlib import Path


def test_synthetic_acquisition_seed_imports_into_migrated_schema_default_off(tmp_path, monkeypatch):
    root = Path(__file__).parents[1]
    monkeypatch.syspath_prepend(str(root / 'modules/reviews/tests'))
    from native_acquisition_workerd import synthetic_settlement

    seed = tmp_path / 'synthetic.sql'
    _manifest, event_ids, order_ids = synthetic_settlement(seed)
    with sqlite3.connect(':memory:') as db:
        for migration in sorted((root / 'migrations').glob('*.sql')):
            db.executescript(migration.read_text())
        db.executescript(seed.read_text())
        assert len(order_ids) == 2
        assert db.execute('SELECT count(*) FROM orders').fetchone()[0] == len(order_ids)
        assert len(event_ids) == 2
        assert db.execute('SELECT count(*) FROM stripe_events').fetchone()[0] == len(event_ids)
        assert db.execute('SELECT checkout_name_required,invoice_creation_enabled,invoice_policy_json,'
                          'email_admission_json FROM orders').fetchall() == [(0, 0, None, None)] * 2
        confirmed = db.execute(
            "SELECT count(*) FROM checkout_sessions WHERE settlement_state='confirmed'"
        ).fetchone()[0]
        assert confirmed == 2
        assert db.execute("SELECT count(*) FROM outbox WHERE event_type='OrderConfirmed'").fetchone()[0] == 2
