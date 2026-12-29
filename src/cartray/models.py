from __future__ import annotations

import re
from dataclasses import dataclass

from .canonical import CanonicalItem
from .errors import CheckoutValidationError

CHECKOUT_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MANIFEST_VERSION_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
MAX_CHECKOUT_ITEMS = 100


@dataclass(frozen=True)
class CatalogSource:
    product_key: str
    title: str
    stripe_lookup_key: str
    fulfilment_type: str
    fulfilment_version: str
    max_quantity: int
    active: bool


@dataclass(frozen=True)
class PresentationSource:
    product_key: str
    short_description: str
    image_key: str
    image_alt: str = ""
    images_json: str = "[]"
    asset_hashes_json: str = "{}"


@dataclass(frozen=True)
class ResolvedPrice:
    stripe_price_id: str
    amount_minor: int
    currency: str


@dataclass(frozen=True)
class CatalogProduct:
    source: CatalogSource
    price: ResolvedPrice
    fulfilment_resources: tuple[str, ...]


REVIEW_INVITATION_WORDING_VERSION = "review-invitation-v3"
STORE_REVIEW_WORDING_VERSION = "review-invitation-v4"


@dataclass(frozen=True)
class CheckoutRequest:
    checkout_request_id: str
    manifest_version: str
    items: tuple[CanonicalItem, ...]
    review_invitation_opt_in: bool = False
    review_invitation_wording_version: str = REVIEW_INVITATION_WORDING_VERSION
    browser_challenge: str | None = None
    email: str | None = None

    def __post_init__(self):
        if self.browser_challenge is not None:
            from .order_access import canonical_browser_value

            if not canonical_browser_value(self.browser_challenge):
                raise CheckoutValidationError("invalid browser challenge")

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> CheckoutRequest:
        if not isinstance(payload, dict):
            raise CheckoutValidationError("checkout request must be a JSON object")
        allowed = {"checkout_request_id", "manifest_version", "items", "review_invitation_opt_in",
                   "review_invitation_wording_version", "browser_challenge", "email"}
        unknown = set(payload) - allowed
        if unknown:
            raise CheckoutValidationError(f"unsupported checkout fields: {sorted(unknown)!r}")
        try:
            raw_items = payload["items"]
            if not isinstance(raw_items, list):
                raise TypeError
            if not 1 <= len(raw_items) <= MAX_CHECKOUT_ITEMS:
                raise TypeError
            if not isinstance(payload["checkout_request_id"], str) or not isinstance(payload["manifest_version"], str):
                raise TypeError
            request_id = payload["checkout_request_id"]
            manifest_version = payload["manifest_version"]
            wording = payload.get('review_invitation_wording_version', 'review-invitation-v1')
            if wording not in ('review-invitation-v1', 'review-invitation-v2',
                               REVIEW_INVITATION_WORDING_VERSION, STORE_REVIEW_WORDING_VERSION):
                raise TypeError
            opt_in = payload.get("review_invitation_opt_in", False)
            if not isinstance(opt_in, bool):
                raise TypeError
            if not CHECKOUT_REQUEST_ID_RE.fullmatch(request_id) or not MANIFEST_VERSION_RE.fullmatch(manifest_version):
                raise TypeError
            if any(not isinstance(item, dict) or set(item) != {"product_key", "quantity"} for item in raw_items):
                raise TypeError
            items = tuple(CanonicalItem(item["product_key"], item["quantity"]) for item in raw_items)
            return cls(
                checkout_request_id=request_id,
                manifest_version=manifest_version,
                items=items,
                review_invitation_opt_in=opt_in, review_invitation_wording_version=wording,
                browser_challenge=payload.get("browser_challenge"),
                email=payload.get("email"),
            )
        except (KeyError, TypeError) as error:
            raise CheckoutValidationError("invalid checkout request") from error


@dataclass(frozen=True)
class OrderItem:
    product_key: str
    quantity: int
    stripe_price_id: str
    unit_amount_minor: int
    fulfilment_resources: tuple[str, ...]


@dataclass(frozen=True)
class CheckoutOrder:
    order_id: str
    checkout_request_id: str
    request_fingerprint: str
    manifest_version: str
    items: tuple[OrderItem, ...]
    items_digest: str
    currency: str
    subtotal_minor: int
    review_invitation_opt_in: bool = False
    review_invitation_policy_enabled: bool = False
    review_invitation_request_limit: int | None = None
    review_invitation_wording_version: str = REVIEW_INVITATION_WORDING_VERSION
    review_invitation_default_selected: bool = False
    invoice_creation_enabled: bool = False
    invoice_policy_json: str | None = None
    email_admission_json: str | None = None
    checkout_name_required: bool = False

    def __post_init__(self) -> None:
        if type(self.checkout_name_required) is not bool:
            raise CheckoutValidationError("checkout_name_required must be a bool")
        if self.email_admission_json is not None:
            from .checkout_email_policy import validate_admission
            validate_admission(self.email_admission_json)
        if type(self.invoice_creation_enabled) is not bool:
            raise CheckoutValidationError("invoice_creation_enabled must be a bool")
        if self.invoice_policy_json is not None:
            from .invoice_policy import InvoicePolicy
            InvoicePolicy.from_json(self.invoice_policy_json)
            if not self.invoice_creation_enabled:
                raise CheckoutValidationError("invoice policy requires invoice creation")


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
    checkout_name_required: bool = False

    def __post_init__(self) -> None:
        if type(self.checkout_name_required) is not bool:
            raise CheckoutValidationError("checkout_name_required must be a bool")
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


@dataclass(frozen=True)
class CheckoutRedirect:
    session_id: str
    url: str
    browser_proof: str | None = None


@dataclass(frozen=True)
class CheckoutRecoveryStatus:
    state: str
    session_id: str
    browser_proof: str | None = None
    receipt: dict | None = None
