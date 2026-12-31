"""Finish an already-published external-storefront deployment without provider writes."""
import json
import os
import re
import subprocess
from pathlib import Path
from time import monotonic

from cloud import API, CloudError

from cartray.source_provenance import canonical, digest, unique_keys

ROOT = Path(__file__).resolve().parents[3]
ROLES = {'source', 'reviews', 'post-purchase'}
OFF = {'source': 'disabled', 'post-purchase': 'disabled'}
SOURCE_CRONS = ['* * * * *', '0 * * * *']


class ReadConfirmedAPI(API):
    """Guard Cloudflare only: forward fixed-Worker GETs and read-confirm known settings."""

    def __init__(self, account, token, names):
        super().__init__(account, token)
        if set(names) != ROLES or any(not re.fullmatch(r'[a-z0-9][a-z0-9_-]{1,150}', name)
                                     for name in names.values()):
            raise ValueError('reconciliation requires three fixed Worker names')
        self.names = dict(names)
        self.started = monotonic()
        self.gets = 0
        self.confirmed = []

    def request(self, path, method='GET', data=None, raw=False, headers=None, envelope=False):
        if monotonic() - self.started > 900 or self.gets >= 900:
            raise CloudError('read-confirmed recovery budget exhausted; preserve the original operation')
        allowed = any(path.startswith(prefix + name + '/') for name in self.names.values()
                      for prefix in ('workers/scripts/', 'workers/workers/'))
        if not allowed or headers is not None or any(value in path for value in ('..', '%', '#', '\\')):
            raise ValueError('reconciliation provider path is outside the fixed Workers')
        if method == 'GET' and data is None:
            self.gets += 1
            return super().request(path, method, data, raw=raw, headers=headers, envelope=envelope)
        if raw or headers is not None or envelope:
            raise ValueError('reconciliation cannot forward provider mutation options')
        visibility = {f'workers/scripts/{name}/subdomain' for name in self.names.values()}
        if (method == 'POST' and path in visibility and type(data) is dict
                and set(data) == {'enabled', 'previews_enabled'}
                and all(value is False for value in data.values())):
            actual = self.request(path)
            if (type(actual) is not dict or actual.get('enabled') is not False
                    or actual.get('previews_enabled') is not False):
                raise ValueError('reconciliation visibility differs; no mutation attempted')
        elif method == 'PUT' and path == f'workers/scripts/{self.names["source"]}/schedules':
            if (type(data) is not list or len(data) != len(SOURCE_CRONS)
                    or any(type(row) is not dict or set(row) != {'cron'}
                           or type(row['cron']) is not str or not 1 <= len(row['cron']) <= 128 for row in data)):
                raise ValueError('invalid reconciliation schedules')
            if sorted(row['cron'] for row in data) != SOURCE_CRONS:
                raise ValueError('invalid reconciliation schedules')
            actual = self.check_schedules()
        else:
            raise ValueError('reconciliation cannot perform provider mutations')
        self.confirmed.append({'method': method, 'path': path})
        return actual

    def check_schedules(self):
        actual = self.request(f'workers/scripts/{self.names["source"]}/schedules')
        rows = actual.get('schedules') if type(actual) is dict else None
        if (type(rows) is not list or any(type(row) is not dict or type(row.get('cron')) is not str for row in rows)
                or sorted(row['cron'] for row in rows) != SOURCE_CRONS):
            raise ValueError('reconciliation schedules differ; no mutation attempted')
        return actual

    def upload(self, *_args, **_kwargs):
        raise ValueError('reconciliation cannot upload Worker versions')

    def publish(self, *_args, **_kwargs):
        raise ValueError('reconciliation cannot publish Worker versions')


def check_runtime_inputs(commit):
    """Storefront generation reads gateway and core code from the qualified tools checkout."""
    if not isinstance(commit, str) or not re.fullmatch(r'[a-f0-9]{40}', commit):
        raise ValueError('invalid retained runtime commit')
    try:
        subprocess.run(
            ['/usr/bin/git', '-c', f'safe.directory={ROOT}', '-c', 'core.fsmonitor=false',
             '--no-replace-objects', 'diff', '--quiet', '--no-ext-diff', '--no-textconv',
             commit + '^{commit}', '--', 'src', 'modules/reviews/gateway'],
            cwd=ROOT, env={**os.environ, 'GIT_NO_LAZY_FETCH': '1', 'GIT_OPTIONAL_LOCKS': '0'},
            check=True, timeout=30, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError('retained runtime inputs differ or cannot be verified') from error


def reconcile_published_deployment(op, *, expected_release_id, expected_build_sha256, expected_versions):
    """Caller holds the installation lock, qualifies a clean tools tree and supplies retained pins.

    control_plane_gets counts only Cloudflare Worker GETs. The SDK's required Stripe
    test-account GET during deployment is independent of this guard and counter.
    """
    if (not re.fullmatch(r'[a-f0-9]{40}(?:-[a-f0-9]{64})?', expected_release_id)
            or not re.fullmatch(r'[a-f0-9]{64}', expected_build_sha256)):
        raise ValueError('invalid retained deployment identity')
    expected_versions = dict(expected_versions)
    progress = op.state.get('deployment', {})
    metadata = op.metadata_readback
    if (set(op.roles) != ROLES or set(expected_versions) != ROLES
            or type(progress.get('complete')) is not bool or op.state.get('post_purchase_provider_migration')
            or progress.get('versions') != expected_versions
            or progress.get('release_id') != expected_release_id or op.state.get('build') != expected_release_id
            or progress.get('metadata_source_publish_pending') or op.state.get('post_purchase_transition')
            or op.state.get('post_purchase_modes') != OFF
            or op.state.get('suppression_pinned') is not True
            or not op.config.get('merchant_inputs') or not op.config.get('storefront_origin')
            or metadata is None or metadata.readback_origin is None):
        raise ValueError('deployment does not have a fully known published checkpoint')
    build_path = op.directory / 'releases' / expected_release_id / 'build.json'
    if build_path.is_symlink() or build_path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError('unsafe retained build record')
    build = json.loads(build_path.read_bytes(), object_pairs_hook=unique_keys)
    proof = metadata.source_provenance.proof
    if (digest(canonical(build)) != expected_build_sha256 or not proof or build.get('release_id') != expected_release_id
            or build['suppression_key_fingerprint'] != op.state['secret_fingerprints']['recipient_hash']
            or build.get('commit') != progress.get('commit') or build.get('commit') != proof['native_source']
            or build.get('merchant_inputs_sha256') != proof['merchant_inputs_sha256']
            or build.get('merchant_inputs_sha256') != op.config.get('merchant_inputs_sha256')):
        raise ValueError('retained build differs from the independent publication proof')
    check_runtime_inputs(build['commit'])
    original_api, original_provenance_api = op.api, metadata.source_provenance.api
    guarded = ReadConfirmedAPI(op.api.account, op.api.token, {role: op.name(role) for role in ROLES})

    def verify_published():
        if metadata.live_identity() != expected_versions['source']:
            raise ValueError('published source differs from the independent identity proof')
        metadata.source_provenance.verify(expected_versions['source'], mode='disabled', successor=True)
        for role in sorted(ROLES):
            actual = guarded.version(op.name(role))
            if actual['id'] != expected_versions[role] or op.worker_visibility_errors(role):
                raise ValueError('published Worker identity or visibility changed')
            if role in OFF:
                op.check_post_purchase_version(role, 'disabled', actual, expected_versions[role])
        guarded.check_schedules()

    def before_complete():
        if (op.state['deployment'] is not progress or progress.get('complete') is not False
                or progress.get('release_id') != expected_release_id or progress.get('commit') != build['commit']
                or progress.get('versions') != expected_versions or op.state.get('post_purchase_modes') != OFF):
            raise ValueError('deployment changed before finalization')
        verify_published()

    op.api = metadata.source_provenance.api = guarded
    try:
        verify_published()
        # Completed replay skips deploy(), so qualify the retained inputs on both paths.
        op.verify_merchant_inputs()
        op.check_schema()
        op.vault(create=False)
        op.check_post_purchase_release(build)
        for role in sorted(ROLES):
            op.artifact_modules(role, build)
        op.pin_suppression(allow_create=False)
        if progress.get('complete') is True:
            op.verify_existing_review_subjects()
            result = {'commit': build['commit'], 'versions': dict(expected_versions), 'activated': False}
        else:
            result = op.deploy(verify_existing_review_subjects=True, before_complete=before_complete)
        if (op.state['deployment'].get('complete') is not True
                or op.state['deployment'].get('release_id') != expected_release_id
                or op.state['deployment'].get('versions') != expected_versions
                or op.state.get('post_purchase_modes') != OFF or result.get('activated') is not False
                or result != {'commit': build['commit'], 'versions': expected_versions, 'activated': False}):
            raise ValueError('deployment finalization did not preserve the retained checkpoint')
        return {'native': result, 'provider_mutations': 0, 'control_plane_gets': guarded.gets,
                'read_confirmed_actions': guarded.confirmed,
                'elapsed_ms': int((monotonic() - guarded.started) * 1000)}
    finally:
        op.api, metadata.source_provenance.api = original_api, original_provenance_api
