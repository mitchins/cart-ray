"""Independent expected source artifacts and immutable provider version checks."""

import base64
import hashlib
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from uuid import UUID

PROOF_ROOT = Path('/opt/scs-ep-uat-release/native-proofs')
ROOT_UID = 0
MAX_PROOF = 2 * 1024 * 1024
MAX_MODULE_BYTES = 20 * 1024 * 1024
CONTEXT_FIELDS = {'operation_id', 'request_sha256', 'claim_id', 'native_source',
                  'predecessor_source_version', 'predecessor_merchant_inputs_sha256',
                  'merchant_inputs_sha256', 'catalogue_lock_sha256', 'profile_sha256'}
PROOF_FIELDS = CONTEXT_FIELDS | {'schema', 'account_id', 'source_worker', 'database_uuid',
                                 'bootstrap_source_version', 'main_module', 'compatibility_date',
                                 'compatibility_flags', 'expectations'}
DEFAULT_USAGE_MODEL = 'standard'
SETTINGS_FIELDS = {'main_module', 'compatibility_date', 'compatibility_flags', 'bindings', 'usage_model'}
VERSION_METADATA_FIELDS = {'id', 'modules', 'number', 'created_on', 'author_id', 'author_email',
                           'annotations', 'source', 'startup_time_ms', 'urls'}
EMPTY_EXECUTION_FIELDS = {'assets': {}, 'migrations': {}, 'migration_tag': '', 'main_script_base64': '',
                          'limits': {}, 'placement': {}, 'cache_options': {}, 'containers': [], 'exports': {},
                          'exports_reconciliation': {}, 'package_dependencies': []}
BINDING_FIELDS = {'plain_text': {'name', 'type', 'text'}, 'd1': {'name', 'type', 'id', 'database_id'},
                  'service': {'name', 'type', 'service', 'environment', 'entrypoint'},
                  'ratelimit': {'name', 'type', 'namespace_id', 'simple'},
                  'r2_bucket': {'name', 'type', 'bucket_name', 'jurisdiction'},
                  'secret_text': {'name', 'type', 'text'}, 'version_metadata': {'name', 'type'}}


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate provenance key')
        result[key] = value
    return result


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def hex_digest(value, length=64):
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{' + str(length) + '}', value):
        raise ValueError('invalid provenance digest')
    return value


def uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError('invalid provenance UUID')
    return value


def module_type(name):
    return ('text/x-python' if name.endswith('.py') else
            'application/javascript+module' if name.endswith('.mjs') else 'application/octet-stream')


def module_name(name):
    if (not isinstance(name, str) or not name or len(name) > 1024 or '\\' in name or '\x00' in name
            or PurePosixPath(name).is_absolute() or any(part in ('', '.', '..') for part in name.split('/'))):
        raise ValueError('invalid provenance module name')
    return name


def module_manifest(modules, *, provider=False):
    if not isinstance(modules, list) or not 1 <= len(modules) <= 4096:
        raise ValueError('source modules unavailable or exceed bound')
    result, total = {}, 0
    for item in modules:
        fields = {'name', 'content_type', 'content_base64'} if provider else {'name', 'content_type', 'sha256'}
        if not isinstance(item, dict) or set(item) != fields:
            raise ValueError('invalid source module fields')
        name = module_name(item['name'])
        if name in result or item['content_type'] != module_type(name):
            raise ValueError('ambiguous or unsupported source module')
        if provider:
            value = item['content_base64']
            if not isinstance(value, str) or len(value) > MAX_MODULE_BYTES * 2:
                raise ValueError('source module exceeds bound')
            raw = base64.b64decode(value, validate=True)
            total += len(raw)
            if total > MAX_MODULE_BYTES:
                raise ValueError('source modules exceed bound')
            sha = digest(raw)
        else:
            sha = hex_digest(item['sha256'])
        result[name] = {'name': name, 'content_type': item['content_type'], 'sha256': sha}
    if 'worker.py' not in result:
        raise ValueError('source main module missing')
    return [result[name] for name in sorted(result)]


def normalized_bindings(bindings, *, mode=None):
    if not isinstance(bindings, list) or not 1 <= len(bindings) <= 256:
        raise ValueError('source bindings unavailable or exceed bound')
    result = {}
    for item in bindings:
        if not isinstance(item, dict) or not isinstance(item.get('name'), str) or item['name'] in result:
            raise ValueError('invalid or ambiguous source binding')
        name, kind = item['name'], item.get('type')
        if set(item) - BINDING_FIELDS.get(kind, {'name', 'type'}):
            raise ValueError('unsupported source binding fields')
        value = {'name': name, 'type': kind}
        if kind == 'plain_text':
            if not isinstance(item.get('text'), str):
                raise ValueError('invalid source text binding')
            value['text'] = item['text']
            if name == 'CARTRAY_POST_PURCHASE_MODE' and mode is not None:
                value['text'] = mode
        elif kind == 'd1':
            value['database_id'] = uuid(item.get('database_id', item.get('id')))
            if item.get('id', value['database_id']) != value['database_id']:
                raise ValueError('ambiguous source database binding')
        elif kind == 'service':
            if (not isinstance(item.get('service'), str) or item.get('entrypoint') not in (None, '')
                    or item.get('environment') not in (None, '', 'production')):
                raise ValueError('unsupported source service target')
            value.update(service=item['service'], environment='production')
        elif kind == 'ratelimit':
            simple = item.get('simple')
            if (not isinstance(simple, dict) or set(simple) - {'limit', 'period', 'mitigation_timeout'}
                    or any(type(simple.get(key)) is not int or simple[key] <= 0 for key in ('limit', 'period'))
                    or simple.get('mitigation_timeout') not in (None, 0)):
                raise ValueError('unsupported source rate limit')
            value.update(namespace_id=str(item['namespace_id']),
                         simple={key: simple[key] for key in ('limit', 'period')})
        elif kind == 'r2_bucket':
            if not isinstance(item.get('bucket_name'), str) or item.get('jurisdiction') not in (None, '', 'default'):
                raise ValueError('unsupported source bucket')
            value['bucket_name'] = item['bucket_name']
        elif kind not in ('secret_text', 'version_metadata'):
            raise ValueError('unsupported source binding type')
        result[name] = value
    if result.get('CARTRAY_POST_PURCHASE_MODE', {}).get('text') not in ('disabled', 'test'):
        raise ValueError('source delivery mode unavailable')
    return [result[name] for name in sorted(result)]


def source_settings(value, *, mode=None):
    if (not isinstance(value, dict) or value.get('main_module') != 'worker.py'
            or set(value) - SETTINGS_FIELDS - VERSION_METADATA_FIELDS - EMPTY_EXECUTION_FIELDS.keys() - {'env'}
            or value.get('usage_model', DEFAULT_USAGE_MODEL) != DEFAULT_USAGE_MODEL
            or not isinstance(value.get('compatibility_date'), str)
            or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value['compatibility_date'])
            or not isinstance(value.get('compatibility_flags'), list)
            or any(not isinstance(flag, str) for flag in value['compatibility_flags'])
            or len(value['compatibility_flags']) != len(set(value['compatibility_flags']))
            or any(value.get(key) is not None and value[key] != empty
                   for key, empty in EMPTY_EXECUTION_FIELDS.items())):
        raise ValueError('unsupported source execution configuration')
    bindings = normalized_bindings(value.get('bindings'), mode=mode)
    if 'env' in value:
        alias = {item['name']: {key: field for key, field in item.items() if key != 'name'}
                 for item in value['bindings']}
        if not isinstance(value['env'], dict) or canonical(value['env']) != canonical(alias):
            raise ValueError('source binding alias differs from bindings')
    return {'main_module': 'worker.py', 'compatibility_date': value['compatibility_date'],
            'compatibility_flags': sorted(value['compatibility_flags']),
            'bindings': bindings, 'usage_model': DEFAULT_USAGE_MODEL}


def settings_digest(value, *, mode=None):
    return digest(canonical(source_settings(value, mode=mode)))


def validate_context(value):
    if not isinstance(value, dict) or set(value) != CONTEXT_FIELDS:
        raise ValueError('independent source context is incomplete')
    for key in ('operation_id', 'claim_id', 'predecessor_source_version'):
        uuid(value[key])
    for key in CONTEXT_FIELDS - {'operation_id', 'claim_id', 'predecessor_source_version'}:
        hex_digest(value[key], 40 if key == 'native_source' else 64)
    return value


def validate_proof(value, context, identity):
    validate_context(context)
    if (not isinstance(value, dict) or set(value) != PROOF_FIELDS
            or value['schema'] != 'cartray.operator-source-proof.v1'
            or any(value[key] != expected for key, expected in context.items())
            or value['account_id'] != identity['account_id'] or value['source_worker'] != identity['source_worker']
            or value['database_uuid'] != identity['database']['uuid']
            or value['bootstrap_source_version'] != identity['source_version']
            or value['main_module'] != 'worker.py'
            or not isinstance(value['compatibility_date'], str)
            or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value['compatibility_date'])
            or not isinstance(value['compatibility_flags'], list)
            or any(not isinstance(flag, str) for flag in value['compatibility_flags'])
            or value['compatibility_flags'] != sorted(set(value['compatibility_flags']))
            or not isinstance(value['expectations'], dict)
            or set(value['expectations']) != {'predecessor', 'successor'}):
        raise ValueError('independent source proof scope/context differs')
    for name, expected_hash in (('predecessor', context['predecessor_merchant_inputs_sha256']),
                                ('successor', context['merchant_inputs_sha256'])):
        expected = value['expectations'][name]
        if (not isinstance(expected, dict) or set(expected) != {
                'merchant_inputs_sha256', 'commerce_input_sha256', 'modules', 'settings_sha256'}
                or expected['merchant_inputs_sha256'] != expected_hash
                or not isinstance(expected['settings_sha256'], dict)
                or set(expected['settings_sha256']) != {'disabled', 'test'}):
            raise ValueError('independent source expectation differs')
        hex_digest(expected['commerce_input_sha256'])
        for sha in expected['settings_sha256'].values():
            hex_digest(sha)
        if module_manifest(expected['modules']) != expected['modules']:
            raise ValueError('source expectation modules must be canonical')
    return value


def load_proof(context, identity):
    validate_context(context)
    path = PROOF_ROOT / (context['operation_id'] + '.json')
    for parent in (path, *path.parents):
        info = parent.lstat()
        if (info.st_uid != ROOT_UID or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode)
                or (parent != path and not stat.S_ISDIR(info.st_mode))):
            raise ValueError('source proof authority is not root protected')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o444 or info.st_size > MAX_PROOF):
            raise ValueError('source proof file is not independently protected')
        raw = stream.read(MAX_PROOF + 1)
    if len(raw) > MAX_PROOF:
        raise ValueError('source proof exceeds bound')
    return validate_proof(json.loads(raw, object_pairs_hook=unique_keys), context, identity)


class SourceProvenance:
    def __init__(self, api, identity, context=None):
        self.api, self.identity = api, identity
        self.proof = load_proof(context, identity) if context is not None else None
        self.verified = {}

    def content(self, version):
        uuid(version)
        result = self.api.source_version_content(self.identity['source_worker'], version)
        if not isinstance(result, dict) or result.get('id') != version:
            raise ValueError('immutable source version differs')
        return result

    def verify(self, version, *, mode=None, successor=False):
        uuid(version)
        if mode not in (None, 'disabled', 'test'):
            raise ValueError('unsupported source mode')
        anchors = {self.identity['source_version']}
        if self.proof is not None:
            anchors.add(self.proof['predecessor_source_version'])
        if version in anchors and mode is None and not successor:
            return
        # Metadata eligibility must never authorize replacement deployment.
        key = (version, successor)
        if key in self.verified:
            if mode is not None and self.verified[key] != mode:
                raise ValueError('source successor mode differs')
            return
        if self.proof is None and (version not in anchors or successor):
            raise ValueError('independent source provenance is required for successor versions')
        actual = self.content(version)
        settings = source_settings(actual)
        observed_mode = next(item['text'] for item in settings['bindings']
                             if item['name'] == 'CARTRAY_POST_PURCHASE_MODE')
        if mode is not None and mode != observed_mode:
            raise ValueError('source successor mode differs')
        if version in anchors and not successor:
            self.verified[key] = observed_mode
            return
        modules = module_manifest(actual.get('modules'), provider=True)
        sha = digest(canonical(settings))
        expectations = self.proof['expectations']
        allowed = [expectations['successor']] if successor else expectations.values()
        if any(modules == expected['modules'] and sha == expected['settings_sha256'][observed_mode]
               for expected in allowed):
            self.verified[key] = observed_mode
            return
        if successor:
            raise ValueError('replacement source does not match the independent successor expectation')
        # A previously accepted immutable predecessor may have an older build.
        # Its exact code/config can change only the established delivery mode.
        predecessor = self.content(self.proof['predecessor_source_version'])
        if (modules == module_manifest(predecessor.get('modules'), provider=True)
                and settings == source_settings(predecessor, mode=observed_mode)):
            self.verified[key] = observed_mode
            return
        raise ValueError('immutable source modules/configuration lack independent provenance')
