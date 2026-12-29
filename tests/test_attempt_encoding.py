"""Independent pre-refactor byte fixtures and immutable validation boundaries."""

import json
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_creation_attempts import backend as backend
from test_creation_attempts import seed

from cartray.attempts import PreparedAttempt
from cartray.errors import CheckoutValidationError

FLAGS = {'absent': {}, 'false': {'checkout_name_required': False}, 'true': {'checkout_name_required': True},
         'null': {'checkout_name_required': None}, 'zero': {'checkout_name_required': 0},
         'string': {'checkout_name_required': 'false'}}


@pytest.mark.parametrize('case', FLAGS)
def test_prepare_matches_literal_pre_refactor_ascii_bytes_and_sha(monkeypatch, case):
    expected = json.loads((Path(__file__).parent / 'fixtures/attempt-encoding-pre-refactor.json').read_text())
    ids = iter((SimpleNamespace(hex='a' * 32), SimpleNamespace(hex='b' * 32)))
    monkeypatch.setattr('cartray.attempts.uuid4', lambda: next(ids))
    value = {'spec': {'metadata': {'title': 'Caf\u00e9'}, **FLAGS[case]}, 'form': {'mode': 'payment'}}
    before = deepcopy(value)
    result = PreparedAttempt.prepare(value)
    assert result.spec_json.encode('ascii') == expected['cases'][case]['spec_json'].encode('ascii')
    assert result.spec_digest == expected['cases'][case]['spec_digest']
    assert value == before


@pytest.mark.parametrize('tamper', ['noncanonical', 'digest', 'projection', 'key', 'nonce', 'null', 'zero', 'string'])
def test_validate_retains_canonical_digest_projection_key_and_type_checks(backend, fixture_catalogue, tamper):
    order, attempt = seed(backend, fixture_catalogue)
    attempt.validate_order(order, 'projection')
    raw = json.loads(attempt.spec_json)
    if tamper == 'projection':
        raw['spec']['metadata']['cr_items_digest'] = 'sha256:' + '0' * 64
    elif tamper == 'key':
        raw['spec']['idempotency_key'] = 'different-key'
    elif tamper == 'nonce':
        raw['form']['metadata[cartray_attempt_nonce]'] = 'different-nonce'
    elif tamper in FLAGS:
        raw['spec'].update(FLAGS[tamper])
    encoded = (json.dumps(raw, indent=2) if tamper == 'noncanonical' else
               json.dumps(raw, sort_keys=True, separators=(',', ':'), ensure_ascii=True))
    digest = '0' * 64 if tamper == 'digest' else sha256(encoded.encode()).hexdigest()
    modified = replace(attempt, spec_json=encoded, spec_digest=digest)
    expected_error = CheckoutValidationError if tamper in ('null', 'zero', 'string') else ValueError
    with pytest.raises(expected_error):
        modified.validate_order(order, 'projection')
