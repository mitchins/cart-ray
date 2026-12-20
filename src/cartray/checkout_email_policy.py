"""Private admission policy; neither ownership verification nor mail delivery policy."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from hashlib import sha256

from .errors import CheckoutValidationError


def validate_admission(raw: str) -> None:
    try:
        obj = json.loads(raw)
        if (not isinstance(obj, dict) or set(obj) != {'email', 'policy'}
                or email(obj['email']) != obj['email']
                or not isinstance(obj['policy'], str) or not re.fullmatch('[0-9a-f]{64}', obj['policy'])):
            raise ValueError
    except (ValueError, TypeError, KeyError) as error:
        raise CheckoutValidationError('invalid frozen email admission') from error


def domain(value: object) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > 253:
        raise CheckoutValidationError("invalid checkout email domain")
    value = value.lower()
    labels = value.split('.')
    if len(labels) < 2 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x)
                              or x.startswith('xn--') for x in labels):
        raise CheckoutValidationError("invalid checkout email domain")
    return value


def email(value: object) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > 254 or value.count('@') != 1:
        raise CheckoutValidationError("invalid checkout email")
    local, host = value.split('@')
    if (not 1 <= len(local) <= 64 or not re.fullmatch(r"[A-Za-z0-9!#$%&'+/=?^_`{|}~.-]+", local)
            or local.startswith('.') or local.endswith('.') or '..' in local):
        raise CheckoutValidationError("invalid checkout email")
    return local.lower() + '@' + domain(host)


@dataclass(frozen=True)
class CheckoutEmailPolicy:
    mode: str
    addresses: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in ('allow', 'deny'):
            raise CheckoutValidationError("checkout email policy requires allow or deny")
        for field, normalize in (('addresses', email), ('domains', domain)):
            values = getattr(self, field)
            if not isinstance(values, (tuple, list)) or len(values) > 1000:
                raise CheckoutValidationError("invalid checkout email rules")
            object.__setattr__(self, field, tuple(sorted({normalize(v) for v in values})))
        if not self.addresses and not self.domains:
            raise CheckoutValidationError("checkout email policy requires rules")

    @classmethod
    def from_json(cls, raw: str) -> CheckoutEmailPolicy:
        def unique(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise ValueError('duplicate policy fields')
            return result
        try:
            if not isinstance(raw, str) or len(raw) > 100000:
                raise ValueError
            obj = json.loads(raw, object_pairs_hook=unique)
            if not isinstance(obj, dict) or set(obj) - {'mode', 'addresses', 'domains'}:
                raise ValueError
            return cls(**obj)
        except (ValueError, TypeError, RecursionError) as error:
            raise CheckoutValidationError("invalid checkout email policy") from error

    def admit(self, value: object) -> str:
        if not isinstance(value, str) or not value.isascii():
            raise CheckoutValidationError('invalid checkout email')
        value = email(value.strip() if isinstance(value, str) else value)
        match = value in self.addresses or value.split('@')[1] in self.domains
        if match != (self.mode == 'allow'):
            raise CheckoutValidationError("checkout email is not admitted")
        identity = sha256(json.dumps([self.mode, self.addresses, self.domains]).encode()).hexdigest()
        return json.dumps({'email': value, 'policy': identity}, sort_keys=True, separators=(',', ':'))
