"""Build independent schema15 source expectations inside the existing isolated renderer."""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from cartray.fingerprints import fingerprint_entries
from cartray.source_provenance import (
    CONTEXT_FIELDS,
    DEFAULT_USAGE_MODEL,
    canonical,
    digest,
    hex_digest,
    module_manifest,
    module_type,
    settings_digest,
    unique_keys,
    uuid,
    validate_proof,
)

PROFILE_FIELDS = {'schema', 'account_id', 'source_worker', 'database_uuid',
                  'bootstrap_source_version', 'required_secret_bindings', 'wrangler_config'}


def read_bytes(path, limit=2 * 1024 * 1024):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError('unsafe or oversized proof input')
    return path.read_bytes()


def read_json(path, limit=2 * 1024 * 1024):
    return json.loads(read_bytes(path, limit), object_pairs_hook=unique_keys)


def sealed_lock(profile, selected):
    root = profile.parent.resolve(strict=True)
    path = selected.resolve(strict=True)
    if (not path.is_relative_to(root) or path != root / 'preflight-lock.json'
            or selected.is_symlink() or selected.absolute() != path):
        raise ValueError('preflight lock must be the unlinked sealed profile sibling')
    return path, read_bytes(path, 131072)


def package_digest(commerce):
    if commerce.name != 'commerce' or commerce.is_symlink() or not commerce.is_dir():
        raise ValueError('expected a sealed package commerce directory')
    root, entries, size = commerce.parent, [], 0
    for path in sorted(root.rglob('*')):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError('unsafe sealed package')
        if path.is_file():
            size += path.stat().st_size
            if len(entries) >= 20000 or size > 256 * 1024 * 1024:
                raise ValueError('sealed package exceeds bound')
            entries.append((path.relative_to(root), path.read_bytes()))
    return fingerprint_entries(entries)


def profile_settings(profile):
    raw = profile['wrangler_config']
    if not isinstance(raw, str) or len(raw.encode()) > 65536:
        raise ValueError('invalid source proof configuration')
    config = tomllib.loads(raw)
    variables = config.get('vars', {})
    if (config.get('account_id') != profile['account_id'] or config.get('name') != profile['source_worker']
            or config.get('workers_dev') is not False
            or variables.get('CARTRAY_ENVIRONMENT') != 'test'
            or variables.get('CARTRAY_POST_PURCHASE_MODE') != 'disabled'
            or not re.fullmatch(r'/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*',
                                variables.get('CARTRAY_SOURCE_API_PATH', ''))):
        raise ValueError('source proof profile is not the fixed private OFF scope')
    bindings = []
    for name, value in variables.items():
        if not isinstance(value, str) or re.search(r'SECRET|PASSWORD|PRIVATE|API_KEY|TOKEN', name, re.I):
            raise ValueError('source profile must contain non-secret text configuration only')
        bindings.append({'name': name, 'type': 'plain_text', 'text': value})
    for db in config.get('d1_databases', []):
        bindings.append({'name': db['binding'], 'type': 'd1', 'database_id': db['database_id']})
    databases = [b for b in bindings if b['type'] == 'd1']
    if databases != [{'name': 'DB', 'type': 'd1', 'database_id': profile['database_uuid']}]:
        raise ValueError('source profile database differs')
    for service in config.get('services', []):
        bindings.append({'name': service['binding'], 'type': 'service', 'service': service['service'],
                         **{key: service[key] for key in ('environment', 'entrypoint') if key in service}})
    for rate in config.get('ratelimits', []):
        bindings.append({'name': rate['name'], 'type': 'ratelimit',
                         'namespace_id': rate['namespace_id'], 'simple': rate['simple']})
    for bucket in config.get('r2_buckets', []):
        bindings.append({'name': bucket['binding'], 'type': 'r2_bucket', 'bucket_name': bucket['bucket_name'],
                         **({'jurisdiction': bucket['jurisdiction']} if 'jurisdiction' in bucket else {})})
    if config.get('version_metadata'):
        bindings.append({'name': config['version_metadata']['binding'], 'type': 'version_metadata'})
    names = profile['required_secret_bindings']
    if (not isinstance(names, list) or not 1 <= len(names) <= 256
            or any(not isinstance(name, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', name) for name in names)
            or len(set(names)) != len(names)
            or 'CARTRAY_POST_PURCHASE_TOKEN' not in names):
        raise ValueError('invalid source secret-binding names')
    bindings += [{'name': name, 'type': 'secret_text'} for name in names]
    settings = {'main_module': 'worker.py', 'compatibility_date': config['compatibility_date'],
                'compatibility_flags': config['compatibility_flags'], 'bindings': bindings,
                'usage_model': DEFAULT_USAGE_MODEL}
    # Validate all represented settings and prohibit unrepresented capabilities.
    allowed = {'name', 'account_id', 'main', 'compatibility_date', 'compatibility_flags', 'build', 'vars',
               'd1_databases', 'services', 'ratelimits', 'r2_buckets', 'version_metadata', 'secrets', 'workers_dev'}
    if set(config) - allowed:
        raise ValueError('unsupported source proof configuration fields')
    for mode in ('disabled', 'test'):
        settings_digest(settings, mode=mode)
    return settings


def build_proof(args):
    hex_digest(args.profile_sha256)
    if digest(read_bytes(args.profile, 131072)) != args.profile_sha256:
        raise ValueError('protected source profile digest differs')
    profile, context = read_json(args.profile, 131072), read_json(args.context, 131072)
    if (not isinstance(profile, dict) or set(profile) != PROFILE_FIELDS
            or profile['schema'] != 'cartray.operator-proof-profile.v1'
            or not isinstance(context, dict) or set(context) != CONTEXT_FIELDS - {'profile_sha256'}):
        raise ValueError('invalid source proof input schema')
    uuid(profile['database_uuid'])
    uuid(profile['bootstrap_source_version'])
    settings = profile_settings(profile)
    root = args.native_root.resolve(strict=True)
    git = ['git', '-c', 'safe.directory=' + str(root)]
    head = subprocess.check_output([*git, 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
    if head != context['native_source'] or len(list((root / 'migrations').glob('*.sql'))) != 15:
        raise ValueError('source proof requires the pinned schema15 native checkout')
    subprocess.run([*git, 'diff', '--quiet', 'HEAD'], cwd=root, check=True)
    lock_path, lock_bytes = sealed_lock(args.profile, args.preflight_lock)
    if digest(lock_bytes) != context['catalogue_lock_sha256']:
        raise ValueError('source proof lock differs')
    context = {**context, 'profile_sha256': args.profile_sha256}
    from cartray.source_provenance import validate_context
    validate_context(context)
    if args.output.exists() or args.output.is_symlink():
        raise ValueError('proof output must not exist')
    args.output.mkdir(mode=0o700, parents=True)
    # Only fixed tool/cache paths survive. Credentials and active venv overrides
    # never enter the offline native builder subprocess.
    keys = ('PATH', 'HOME', 'LANG', 'TMPDIR', 'UV_CACHE_DIR', 'UV_PYTHON_INSTALL_DIR', 'NPM_CONFIG_CACHE')
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(PYTHONPATH=str(root / 'src'), UV_OFFLINE='true', NPM_CONFIG_OFFLINE='true', npm_config_offline='true',
               WRANGLER_SEND_METRICS='false', NPM_CONFIG_AUDIT='false', NPM_CONFIG_FUND='false',
               UV_PYTHON_DOWNLOADS='never', GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='safe.directory',
               GIT_CONFIG_VALUE_0=str(root))
    expectations = {}
    for name, commerce, expected_package in (
            ('predecessor', args.predecessor_merchant_input, context['predecessor_merchant_inputs_sha256']),
            ('successor', args.merchant_input, context['merchant_inputs_sha256'])):
        if package_digest(commerce) != expected_package:
            raise ValueError('source proof sealed package differs')
        output = args.output / name
        with tempfile.TemporaryDirectory(prefix='native-proof-config-') as tmp:
            config = Path(tmp) / 'source.toml'
            config.write_text(profile['wrangler_config'])
            subprocess.run([sys.executable, str(root / 'scripts/build_acorn_commerce.py'),
                            '--preflight-lock', str(lock_path),
                            '--merchant-input', str(commerce.resolve()), '--wrangler-config', str(config),
                            '--output', str(output.resolve()), '--offline',
                            '--locked-wheelhouse', str(args.locked_wheelhouse.resolve(strict=True))],
                           cwd=root, env=env, check=True)
        receipt = read_json(output / 'receipt.json')
        if (receipt.get('source_commit') != head or receipt.get('profile') != 'merchant-stripe-test'
                or receipt.get('catalogue_lock_sha256') != context['catalogue_lock_sha256']
                or receipt.get('worker_name') != profile['source_worker']
                or receipt.get('account_id') != profile['account_id']
                or receipt.get('commerce_d1_id') != profile['database_uuid']):
            raise ValueError('isolated native builder receipt differs')
        modules = []
        bundle = output / 'bundle'
        for path in sorted(bundle.rglob('*')):
            if path.is_symlink() or (not path.is_file() and not path.is_dir()):
                raise ValueError('unsafe native artifact')
            if path.is_file() and path.relative_to(bundle).as_posix() not in ('wrangler.toml', 'README.md'):
                relative = path.relative_to(bundle).as_posix()
                modules.append({'name': relative, 'content_type': module_type(relative),
                                'sha256': digest(path.read_bytes())})
        if package_digest(commerce) != expected_package:
            raise ValueError('source proof inputs changed during build')
        expectations[name] = {'merchant_inputs_sha256': expected_package,
                              'commerce_input_sha256': hex_digest(receipt.get('merchant_input_sha256')),
                              'modules': module_manifest(modules),
                              'settings_sha256': {mode: settings_digest(settings, mode=mode)
                                                 for mode in ('disabled', 'test')}}
    scope = {key: profile[key] for key in ('account_id', 'source_worker', 'database_uuid', 'bootstrap_source_version')}
    proof = {'schema': 'cartray.operator-source-proof.v1', **context, **scope,
             'main_module': 'worker.py', 'compatibility_date': settings['compatibility_date'],
             'compatibility_flags': sorted(settings['compatibility_flags']), 'expectations': expectations}
    identity = {'account_id': profile['account_id'], 'source_worker': profile['source_worker'],
                'database': {'uuid': profile['database_uuid']}, 'source_version': profile['bootstrap_source_version']}
    validate_proof(proof, context, identity)
    raw = canonical(proof)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError('source proof exceeds bound')
    path = args.output / 'operator-source-proof.json'
    path.write_bytes(raw)
    path.chmod(stat.S_IRUSR)
    return {'operator_source_proof_sha256': digest(raw)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('native-root', 'profile', 'context', 'predecessor-merchant-input', 'merchant-input',
                 'preflight-lock', 'locked-wheelhouse', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--profile-sha256', required=True)
    print(json.dumps(build_proof(parser.parse_args())))


if __name__ == '__main__':
    main()
