"""Producer input boundaries; actual offline builds are qualified separately."""

import copy
import importlib.util
from pathlib import Path

import pytest

from cartray.source_provenance import settings_digest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('operator_source_proof', ROOT / 'scripts/build_operator_source_proof.py')
producer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(producer)


@pytest.fixture
def profile():
    return {'account_id': 'a' * 32, 'source_worker': 'fixed-test-source',
            'database_uuid': '44444444-4444-4444-8444-444444444444',
            'required_secret_bindings': ['CARTRAY_POST_PURCHASE_TOKEN'],
            'wrangler_config': '''name = "fixed-test-source"
account_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
main = "src/cartray/worker.py"
workers_dev = false
compatibility_date = "2026-08-31"
compatibility_flags = ["python_workers"]
[build]
command = "uv run python scripts/sync_worker_source.py"
[version_metadata]
binding = "CF_VERSION_METADATA"
[vars]
CARTRAY_ENVIRONMENT = "test"
CARTRAY_POST_PURCHASE_MODE = "disabled"
CARTRAY_SOURCE_API_PATH = "/private-source"
[[d1_databases]]
binding = "DB"
database_id = "44444444-4444-4444-8444-444444444444"
'''}


def test_actual_native_private_setting_is_required_and_mode_only_changes_its_binding(profile):
    settings = producer.profile_settings(profile)
    assert settings_digest(settings, mode='disabled') != settings_digest(settings, mode='test')
    for change in ('workers_dev = true', 'workers_dev = "false"', ''):
        changed = {**profile, 'wrangler_config': profile['wrangler_config'].replace('workers_dev = false', change)}
        with pytest.raises(ValueError, match='fixed private OFF'):
            producer.profile_settings(changed)


@pytest.mark.parametrize('old,new', [
    ('CARTRAY_ENVIRONMENT = "test"', 'CARTRAY_ENVIRONMENT = "production"'),
    ('CARTRAY_POST_PURCHASE_MODE = "disabled"', 'CARTRAY_POST_PURCHASE_MODE = "test"'),
    ('CARTRAY_SOURCE_API_PATH = "/private-source"', 'CARTRAY_SOURCE_API_PATH = "/"'),
    ('binding = "DB"', 'binding = "OTHER"'),
    ('[vars]', '[vars]\nSTRIPE_API_KEY = "must-not-export"'),
    ('[build]', 'unexpected_capability = true\n[build]'),
])
def test_wrong_scope_secrets_or_unrepresented_capabilities_are_rejected(profile, old, new):
    profile['wrangler_config'] = profile['wrangler_config'].replace(old, new)
    with pytest.raises(ValueError):
        producer.profile_settings(profile)


def test_secret_binding_names_cannot_duplicate_or_contain_values(profile):
    for names in ([], ['CARTRAY_POST_PURCHASE_TOKEN'] * 2, ['secret-value']):
        changed = copy.deepcopy(profile)
        changed['required_secret_bindings'] = names
        with pytest.raises(ValueError):
            producer.profile_settings(changed)


def test_package_hash_covers_full_package_not_only_commerce_and_rejects_links(tmp_path):
    commerce = tmp_path / 'package/commerce'
    commerce.mkdir(parents=True)
    (commerce / 'catalogue.csv').write_text('catalogue')
    before = producer.package_digest(commerce)
    other = commerce.parent / 'presentation.json'
    other.write_text('changed outside commerce')
    assert producer.package_digest(commerce) != before
    other.unlink()
    other.symlink_to(commerce / 'catalogue.csv')
    with pytest.raises(ValueError, match='unsafe sealed package'):
        producer.package_digest(commerce)


def test_duplicate_json_and_symlink_inputs_reject(tmp_path):
    path = tmp_path / 'context.json'
    path.write_text('{"operation_id":1,"operation_id":2}')
    with pytest.raises(ValueError, match='duplicate'):
        producer.read_json(path)
    link = tmp_path / 'link'
    link.symlink_to(path)
    with pytest.raises(ValueError, match='unsafe'):
        producer.read_json(link)
