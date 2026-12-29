"""Frozen pre-#126 decoder contract from 4bdeb51f4d08e2e12327ea40558432ab8086c873.

CheckoutSpec and _checkout_session_form are verbatim from models.py and stripe.py.
decode uses the three deserialization statements from CheckoutService.checkout.
Loaded under the cartray package so the original relative imports still work.
"""

import json
import re
from dataclasses import dataclass

from .errors import CheckoutValidationError
from .invoice_policy import InvoicePolicy


@dataclass(frozen=True)
class CheckoutSpec:
    order_id: str
    idempotency_key: str
    line_items: tuple[tuple[str, int], ...]
    success_url: str
    cancel_url: str
    metadata: dict[str, str]
    # Internal preparation only; activation requires a separate merchant-policy gate.
    invoice_creation_enabled: bool = False
    invoice_policy_json: str | None = None
    email_admission_json: str | None = None
    customer_id: str | None = None

    def __post_init__(self) -> None:
        if self.email_admission_json is not None:
            from .checkout_email_policy import validate_admission
            validate_admission(self.email_admission_json)
        if self.customer_id is not None and (
            self.email_admission_json is None or not isinstance(self.customer_id, str)
            or not re.fullmatch(r"cus_[A-Za-z0-9]+", self.customer_id)
        ):
            raise CheckoutValidationError("invalid bound checkout Customer")
        if type(self.invoice_creation_enabled) is not bool:
            raise CheckoutValidationError("invoice_creation_enabled must be a bool")
        if self.invoice_policy_json is not None:
            from .invoice_policy import InvoicePolicy
            InvoicePolicy.from_json(self.invoice_policy_json)
            if not self.invoice_creation_enabled:
                raise CheckoutValidationError("invoice policy requires invoice creation")


def decode(attempt):
    recorded = json.loads(attempt["spec_json"])["spec"]
    recorded["line_items"] = tuple(tuple(line) for line in recorded["line_items"])
    spec = CheckoutSpec(**{**recorded, "idempotency_key": attempt["idempotency_key"]})
    return spec


def _checkout_session_form(spec: CheckoutSpec) -> dict[str, str]:
    form = {
        "mode": "payment",
        "success_url": spec.success_url,
        "cancel_url": spec.cancel_url,
        "allow_promotion_codes": "true",
    }
    for index, (price_id, quantity) in enumerate(spec.line_items):
        form[f"line_items[{index}][price]"] = price_id
        form[f"line_items[{index}][quantity]"] = str(quantity)
    if spec.invoice_creation_enabled:
        form["invoice_creation[enabled]"] = "true"
    if spec.invoice_policy_json is not None:
        form.update(InvoicePolicy.from_json(spec.invoice_policy_json).stripe_fields(len(spec.line_items)))
    if spec.email_admission_json is not None:
        if spec.customer_id is None:
            raise CheckoutValidationError("Session preparation requires a bound Customer")
        form["customer"] = spec.customer_id
        form.pop("customer_creation", None)
        if spec.invoice_creation_enabled:
            form["customer_update[address]"] = "auto"
            form["customer_update[name]"] = "auto"
    return form
