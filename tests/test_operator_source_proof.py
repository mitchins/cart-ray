"""Producer input boundaries; actual offline builds are qualified separately."""

import copy
import csv
import importlib.util
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cartray.source_provenance import canonical, digest, settings_digest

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
    assert settings['usage_model'] == 'standard'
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


@pytest.fixture
def proof_inputs(tmp_path, profile, monkeypatch):
    profile.update(schema='cartray.operator-proof-profile.v1',
                   bootstrap_source_version='11111111-1111-4111-8111-111111111111')
    native = tmp_path / 'native'
    migrations = native / 'migrations'
    migrations.mkdir(parents=True)
    for number in range(15):
        (migrations / f'{number:04}.sql').write_text('-- fixture')
    for name in ('predecessor', 'successor'):
        commerce = tmp_path / name / 'commerce'
        commerce.mkdir(parents=True)
        (commerce / 'catalogue.csv').write_text(name)
    lock = tmp_path / 'preflight-lock.json'
    lock.write_bytes(b'{"schema":1}\n')
    context = {'operation_id': '55555555-5555-4555-8555-555555555555',
               'claim_id': '66666666-6666-4666-8666-666666666666', 'request_sha256': 'a' * 64,
               'native_source': 'b' * 40, 'predecessor_source_version': profile['bootstrap_source_version'],
               'predecessor_merchant_inputs_sha256': producer.package_digest(tmp_path / 'predecessor/commerce'),
               'merchant_inputs_sha256': producer.package_digest(tmp_path / 'successor/commerce'),
               'catalogue_lock_sha256': digest(lock.read_bytes())}
    profile_path, context_path = tmp_path / 'profile.json', tmp_path / 'context.json'
    profile_path.write_bytes(canonical(profile))
    context_path.write_bytes(canonical(context))
    wheels = tmp_path / 'wheels'
    wheels.mkdir()
    args = SimpleNamespace(native_root=native, profile=profile_path, context=context_path,
                           profile_sha256=digest(profile_path.read_bytes()), preflight_lock=lock,
                           predecessor_merchant_input=tmp_path / 'predecessor/commerce',
                           merchant_input=tmp_path / 'successor/commerce', locked_wheelhouse=wheels,
                           output=tmp_path / 'output')
    calls = []
    monkeypatch.setattr(producer.subprocess, 'check_output', lambda *_args, **_kwargs: context['native_source'])

    def build(command, **kwargs):
        calls.append((command, kwargs))
        if command[0] == 'git':
            return
        output = Path(command[command.index('--output') + 1])
        bundle = output / 'bundle'
        bundle.mkdir(parents=True)
        merchant = Path(command[command.index('--merchant-input') + 1])
        (bundle / 'worker.py').write_bytes((merchant / 'catalogue.csv').read_bytes())
        (bundle / 'README.md').write_text('not uploaded')
        (bundle / 'wrangler.toml').write_text('not uploaded')
        receipt = {'source_commit': context['native_source'], 'profile': 'merchant-stripe-test',
                   'catalogue_lock_sha256': context['catalogue_lock_sha256'], 'worker_name': profile['source_worker'],
                   'account_id': profile['account_id'], 'commerce_d1_id': profile['database_uuid'],
                   'merchant_input_sha256': '1' * 64}
        (output / 'receipt.json').write_bytes(canonical(receipt))

    # Unit boundary only: actual isolated builder reproducibility is separately
    # qualified with the same production CLI, not inferred from this double.
    monkeypatch.setattr(producer.subprocess, 'run', build)
    return SimpleNamespace(args=args, profile=profile, context=context, calls=calls)


def test_producer_emits_context_bound_distinct_variants_with_sanitized_offline_children(proof_inputs, monkeypatch):
    for key in ('CLOUDFLARE_API_TOKEN', 'STRIPE_API_KEY', 'UV_PROJECT_ENVIRONMENT', 'VIRTUAL_ENV'):
        monkeypatch.setenv(key, 'must-not-reach-builder')
    result = producer.build_proof(proof_inputs.args)
    path = proof_inputs.args.output / 'operator-source-proof.json'
    manifest = producer.read_json(path)
    assert result == {'operator_source_proof_sha256': digest(path.read_bytes())}
    assert manifest['expectations']['predecessor']['modules'] != manifest['expectations']['successor']['modules']
    assert path.stat().st_mode & 0o777 == 0o400
    builds = proof_inputs.calls[1:]
    assert len(builds) == 2
    for command, kwargs in builds:
        assert '--offline' in command
        assert command[command.index('--preflight-lock') + 1] == str(proof_inputs.args.preflight_lock)
        env = kwargs['env']
        assert env['GIT_CONFIG_VALUE_0'] == str(proof_inputs.args.native_root)
        assert env['UV_OFFLINE'] == 'true'
        assert env['NPM_CONFIG_OFFLINE'] == 'true'
        assert not any(key in env for key in ('CLOUDFLARE_API_TOKEN', 'STRIPE_API_KEY',
                                              'UV_PROJECT_ENVIRONMENT', 'VIRTUAL_ENV'))


@pytest.mark.parametrize('mutation', ['outside', 'alternate', 'link', 'traversal', 'oversize', 'changed'])
def test_unsealed_lock_rejects_before_any_builder_invocation(proof_inputs, mutation):
    args = proof_inputs.args
    if mutation == 'outside':
        args.preflight_lock = args.native_root / 'preflight-lock.json'
        args.preflight_lock.write_bytes(b'outside')
    elif mutation == 'alternate':
        args.preflight_lock = args.profile.parent / 'alternate.json'
        args.preflight_lock.write_bytes(b'alternate')
    elif mutation == 'link':
        args.preflight_lock.unlink()
        args.preflight_lock.symlink_to(args.context)
    elif mutation == 'traversal':
        args.preflight_lock = args.native_root / '..' / 'preflight-lock.json'
    else:
        args.preflight_lock.write_bytes(b'x' * (131073 if mutation == 'oversize' else 1))
    with pytest.raises(ValueError):
        producer.build_proof(args)
    assert len(proof_inputs.calls) == 1  # Only the read-only clean-Git check.
    assert not args.output.exists()


@pytest.mark.parametrize('mutation', ['profile-pin', 'native-pin', 'schema16', 'package-pin', 'output-exists'])
def test_producer_rejects_input_drift_before_building(proof_inputs, mutation):
    args = proof_inputs.args
    if mutation == 'profile-pin':
        args.profile_sha256 = '0' * 64
    elif mutation == 'native-pin':
        context = producer.read_json(args.context)
        context['native_source'] = '0' * 40
        args.context.write_bytes(canonical(context))
    elif mutation == 'schema16':
        (args.native_root / 'migrations/0016.sql').write_text('-- unauthorized')
    elif mutation == 'package-pin':
        (args.predecessor_merchant_input / 'catalogue.csv').write_text('changed')
    else:
        args.output.mkdir()
    with pytest.raises(ValueError):
        producer.build_proof(args)
    assert not any(command[0] != 'git' for command, _ in proof_inputs.calls)


def test_summary_only_shared_lock_deliberately_rejects_commercial_catalogue_changes(tmp_path, monkeypatch):
    from cartray.errors import CatalogueValidationError

    fixtures = ROOT / 'catalogue/real-test-subset'
    with (fixtures / 'catalogue.csv').open(newline='') as stream:
        rows = list(csv.DictReader(stream))
    rows[0]['title'] += ' Commercial change outside summary-only scope'
    catalogue = tmp_path / 'catalogue.csv'
    with catalogue.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    output = tmp_path / 'compiled.py'
    monkeypatch.setattr(sys, 'argv', ['compile_catalogue', '--catalogue', str(catalogue),
        '--preflight-lock', str(fixtures / 'stripe-test-preflight.lock.json'),
        '--fulfilment-expansions', str(fixtures / 'fulfilment-expansions.json'),
        '--presentation', str(fixtures / 'catalogue-presentation.csv'),
        '--product-assets', str(ROOT / 'storefront/assets/products'), '--output', str(output)])
    with pytest.raises(CatalogueValidationError, match='catalogue does not match reviewed preflight'):
        runpy.run_path(str(ROOT / 'scripts/compile_catalogue.py'), run_name='__main__')
    assert not output.exists()
