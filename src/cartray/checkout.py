from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from urllib.parse import parse_qsl, urlparse, urlunparse
from uuid import uuid4

from .attempts import AttemptLedger, PreparedAttempt
from .canonical import (
    CanonicalItem,
    canonical_items,
    items_digest,
    projection_metadata,
    request_fingerprint,
)
from .catalogue import Catalogue
from .checkout_email_policy import CheckoutEmailPolicy, email, validate_admission
from .errors import (
    CheckoutEmailAdmissionError,
    CheckoutInProgress,
    CheckoutRecoveryRequired,
    CheckoutValidationError,
    IdempotencyConflict,
    SettlementInconsistency,
)
from .gateway import PaymentGateway
from .invoice_policy import InvoicePolicy
from .models import (
    REVIEW_INVITATION_WORDING_VERSION,
    STORE_REVIEW_WORDING_VERSION,
    CheckoutOrder,
    CheckoutRecoveryStatus,
    CheckoutRedirect,
    CheckoutRequest,
    CheckoutSpec,
    OrderItem,
)
from .order_access import browser_fingerprint, browser_proof
from .store import SqliteOrderStore


@dataclass
class CheckoutService:
    catalogue: Catalogue | None
    store: SqliteOrderStore
    gateway: PaymentGateway
    success_url: str = "https://store.invalid/purchase-complete/"
    cancel_url: str = "https://store.invalid/checkout-cancelled/"
    review_invitations_enabled: bool = False
    review_invitation_default_selected: bool = False
    store_review_subject: str | None = None
    browser_access_key: str | None = None
    merchant_id: str | None = None
    environment: str = "test"
    invoice_creation_enabled: bool = False
    invoice_policy: InvoicePolicy | None = None
    invoice_preflight: Callable[[InvoicePolicy, tuple[tuple[str, int], ...]], Awaitable[None]] | None = None
    catalogue_loader: Callable[[], Awaitable[Catalogue]] | None = None
    email_policy: CheckoutEmailPolicy | None = None
    checkout_name_required: bool = False

    async def _load_catalogue(self):
        if self.catalogue is None:
            if self.catalogue_loader is None:
                raise RuntimeError("checkout catalogue unavailable")
            self.catalogue = await self.catalogue_loader()
            if not isinstance(self.catalogue, Catalogue):
                self.catalogue = None
                raise RuntimeError("checkout catalogue unavailable")

    def __post_init__(self) -> None:
        self._validate_invoice_policy()

    def _validate_invoice_policy(self) -> None:
        if type(self.checkout_name_required) is not bool:
            raise CheckoutValidationError("checkout_name_required must be a bool")
        if self.email_policy is not None and not isinstance(self.email_policy, CheckoutEmailPolicy):
            raise RuntimeError("invalid checkout email policy")
        if type(self.invoice_creation_enabled) is not bool:
            raise CheckoutValidationError("invoice_creation_enabled must be a bool")
        if self.invoice_policy is not None and not isinstance(self.invoice_policy, InvoicePolicy):
            raise CheckoutValidationError("invoice_policy must be an InvoicePolicy")

    async def checkout(self, request: CheckoutRequest) -> CheckoutRedirect:
        self._validate_invoice_policy()
        # The browser may request an opt-in, but cannot enable the merchant's
        # invitation policy. Unknown or absent server configuration is off.
        if not self.review_invitations_enabled and request.review_invitation_opt_in:
            request = replace(request, review_invitation_opt_in=False)
        success_url = checkout_success_url(self.success_url)
        requested_items = canonical_items(request.items)
        fingerprint = request_fingerprint(request.manifest_version, requested_items)
        admission = await self._admit_email(request)
        if admission is not None:
            fingerprint = "sha256:" + sha256((fingerprint + "\n" + admission).encode()).hexdigest()
        if self.review_invitations_enabled:
            version = request.review_invitation_wording_version
            fingerprint = (
                "sha256:"
                + sha256(
                    (
                        fingerprint + f"\n{version}:{int(request.review_invitation_opt_in)}:"
                        f"{int(self.review_invitation_default_selected)}"
                    ).encode()
                ).hexdigest()
            )
        fingerprint = browser_fingerprint(fingerprint, request.browser_challenge)
        order = await self.store.find_order_by_request(request.checkout_request_id, fingerprint)
        nonce = uuid4().hex
        new_order = order is None
        if new_order:
            await self._load_catalogue()
            order = self._reconstruct_order(request, requested_items, fingerprint)
            order = replace(order, email_admission_json=admission)
            if order.invoice_policy_json is not None and self.invoice_preflight is not None:
                await self.invoice_preflight(InvoicePolicy.from_json(order.invoice_policy_json),
                    tuple((item.stripe_price_id, item.quantity) for item in order.items))
        spec = CheckoutSpec(
            order_id=order.order_id,
            idempotency_key=f"cartray-checkout-v1:{order.order_id}",
            line_items=tuple((item.stripe_price_id, item.quantity) for item in order.items),
            success_url=success_url,
            cancel_url=self.cancel_url,
            invoice_creation_enabled=order.invoice_creation_enabled,
            invoice_policy_json=order.invoice_policy_json,
            email_admission_json=order.email_admission_json,
            checkout_name_required=order.checkout_name_required,
            metadata=projection_metadata(
                order_id=order.order_id,
                catalogue_version=order.manifest_version,
                items=tuple(CanonicalItem(item.product_key, item.quantity) for item in order.items),
                nonce=nonce,
            ),
        )
        if new_order:
            if self.environment != "test":
                raise CheckoutValidationError("checkout recovery is TEST only")
            # All local preparation precedes the durable transport boundary.
            if admission is not None:
                marker = self.gateway.prepare_customer(order.order_id, admission)
                start = await self.store.start_or_load(order, nonce=nonce, customer_preparation=marker)
            else:
                prepared = self._prepare_session(order, spec)
                start = await self.store.start_or_load(order, nonce=nonce, prepared_attempt=prepared)
            if start.order_id != order.order_id:
                order = await self.store.load_order(start.order_id)
                new_order = False
        context = await self._context(order.order_id)
        if context["redirect_url"]:
            issued_ledger = AttemptLedger(self.store)
            issued_attempt = await issued_ledger.load(order.order_id)
            if issued_attempt is not None and issued_attempt["phase"] == "sealed":
                await issued_ledger.repair_issued(issued_attempt, now=int(time.time()))
            return await self._persisted_redirect(order.order_id, fingerprint, request.browser_challenge)
        ledger = AttemptLedger(self.store, clock=time.time)
        attempt = await ledger.load(order.order_id)
        if attempt is None and order.email_admission_json is not None:
            marker = await ledger._read("SELECT * FROM checkout_customer_preparations WHERE order_id=?", order.order_id)
            if marker is not None:
                attempt = await self._prepare_customer_session(ledger, order, spec, marker)
        if attempt is None or attempt["phase"] == "submission_unknown":
            raise CheckoutRecoveryRequired("checkout_outcome_unresolved", "submission_unknown")
        if attempt["phase"] == "not_submitted":
            raise CheckoutRecoveryRequired("checkout_outcome_unresolved", "not_submitted")
        attempt = await self._claim_attempt(ledger, attempt)
        owned = attempt
        recorded = json.loads(attempt["spec_json"])["spec"]
        recorded["line_items"] = tuple(tuple(line) for line in recorded["line_items"])
        spec = CheckoutSpec(**{**recorded, "idempotency_key": attempt["idempotency_key"]})
        if attempt["phase"] == "prepared":
            try:
                await self._load_catalogue()
                self._authorize_creation(order)
                if not new_order and order.invoice_policy_json is not None and self.invoice_preflight is not None:
                    await self.invoice_preflight(InvoicePolicy.from_json(order.invoice_policy_json), spec.line_items)
                self._authorize_creation(order)
                if order.email_admission_json is not None:
                    marker = await ledger.customer_preparation(order)
                    bound = await ledger.customer_binding(order.order_id)
                    if bound is None or bound != spec.customer_id:
                        raise SettlementInconsistency("Session lost its Customer binding")
                    await self.gateway.resolve_customer(order, marker, bound)
            except SettlementInconsistency as error:
                await self._cleanup(ledger, owned)
                raise CheckoutRecoveryRequired("checkout_binding_conflict", "prepared") from error
            except CheckoutValidationError as error:
                await self._cleanup(ledger, owned)
                raise CheckoutRecoveryRequired("checkout_authorization_blocked", "prepared") from error
            except Exception as error:
                await self._cleanup(ledger, owned)
                raise CheckoutRecoveryRequired("checkout_retryable_pre_submission", "prepared", True, 2) from error

            async def before_transport():
                nonlocal attempt
                self._authorize_creation(order)
                attempt = await ledger.transition(attempt, "submission_unknown", now=int(time.time()))
                await ledger._owned_reload(attempt, token=attempt["owner_token"],
                    generation=attempt["owner_generation"], phase="submission_unknown", now=int(time.time()))

            async def checkpoint(session_id, payment_intent_id, pi_state):
                nonlocal attempt
                attempt = await ledger.checkpoint(attempt, session_id=session_id,
                    payment_intent_id=payment_intent_id, response_pi_state=pi_state, now=int(time.time()))

            try:
                await self.gateway.submit_create(attempt, spec, before_transport, checkpoint)
            except Exception as error:
                current = await ledger.load(order.order_id)
                await self._cleanup(ledger, owned)
                if isinstance(error, SettlementInconsistency):
                    raise CheckoutRecoveryRequired("checkout_binding_conflict", current["phase"]) from error
                if isinstance(error, CheckoutValidationError):
                    raise CheckoutRecoveryRequired("checkout_authorization_blocked", "prepared") from error
                if current["phase"] == "prepared":
                    raise CheckoutRecoveryRequired("checkout_retryable_pre_submission", "prepared", True, 2) from error
                if current["phase"] == "submission_unknown":
                    raise CheckoutRecoveryRequired("checkout_outcome_unresolved", "submission_unknown") from error
                raise CheckoutRecoveryRequired("checkout_resume_pending", current["phase"], True, 5) from error
            attempt = await self._claim_attempt(ledger, attempt)
            owned = attempt
        try:
            await ledger.mirror(attempt, now=int(time.time()))
            redirect = await self.gateway.resume_session(attempt, spec)
            if attempt["phase"] == "session_known":
                attempt = await ledger.transition(attempt, "sealed", now=int(time.time()))
                await ledger.mirror(attempt, now=int(time.time()))
            if isinstance(redirect, CheckoutRecoveryStatus):
                result = await self._terminal_status(order, fingerprint, request.browser_challenge, redirect)
                await self._cleanup(ledger, owned)
                return result
            await self.store.attach_redirect(order.order_id, redirect, attempt=attempt)
            if attempt["phase"] == "sealed":
                await ledger.issue(attempt, redirect.url, now=int(time.time()))
        except SettlementInconsistency as error:
            await self._cleanup(ledger, owned)
            raise CheckoutRecoveryRequired("checkout_binding_conflict", attempt["phase"]) from error
        except Exception as error:
            await self._cleanup(ledger, owned)
            raise CheckoutRecoveryRequired("checkout_resume_pending", attempt["phase"], True, 5) from error
        return await self._persisted_redirect(order.order_id, fingerprint, request.browser_challenge)

    async def _claim_attempt(self, ledger, attempt):
        try:
            return await ledger.claim(attempt, now=int(time.time()))
        except CheckoutInProgress as error:
            current = await ledger.load(attempt["order_id"])
            phase = current["phase"] if current is not None else "submission_unknown"
            if phase == "prepared":
                raise CheckoutRecoveryRequired("checkout_busy", phase, True, 2) from error
            if phase in {"session_known", "sealed", "issued"}:
                raise CheckoutRecoveryRequired("checkout_resume_pending", phase, True, 5) from error
            raise CheckoutRecoveryRequired("checkout_outcome_unresolved", phase) from error

    async def _cleanup(self, ledger, owned):
        try:
            await ledger.release(owned, now=int(time.time()))
            return True
        except Exception:
            # Cleanup cannot borrow a successor lease or mask the primary result.
            return False

    def _authorize_creation(self, order):
        self._authorize_admission(order)
        for item in order.items:
            product = self.catalogue.product(item.product_key)
            if (item.quantity > product.source.max_quantity or item.stripe_price_id != product.price.stripe_price_id
                    or item.unit_amount_minor != product.price.amount_minor
                    or order.currency != product.price.currency):
                raise CheckoutValidationError("recorded commercial terms are no longer authorized")

    async def _admit_email(self, request):
        prior = await AttemptLedger(self.store)._read(
            "SELECT email_admission_json FROM orders WHERE checkout_request_id=?", request.checkout_request_id)
        try:
            frozen = prior["email_admission_json"] if prior else None
            if frozen is not None:
                validate_admission(frozen)
                admitted = json.loads(frozen)["email"]
                # Recovery keeps the frozen admission. Current policy is still
                # required by _authorize_creation before any new Session POST.
                if request.email is not None:
                    claimed = email(request.email.strip() if isinstance(request.email, str) else request.email)
                    if claimed != admitted:
                        raise CheckoutValidationError("checkout admitted email changed")
                return frozen
            current = self.email_policy.admit(request.email) if self.email_policy is not None else None
            if prior and current is not None:
                raise CheckoutValidationError("existing checkout has no frozen admission")
            return current
        except CheckoutValidationError as error:
            if prior is not None:
                raise IdempotencyConflict("existing checkout requires admission recovery") from error
            raise CheckoutEmailAdmissionError(str(error)) from error

    def _authorize_admission(self, order):
        if order.email_admission_json is not None:
            validate_admission(order.email_admission_json)
            if self.email_policy is not None:
                self.email_policy.admit(json.loads(order.email_admission_json)["email"])
        elif self.email_policy is not None:
            raise CheckoutValidationError("existing checkout has no frozen admission")

    def _prepare_session(self, order, spec):
        preparation = self.gateway.prepare_create(spec)
        preparation["environment"] = self.environment
        preparation["order_facts"] = {"currency": order.currency, "lines": [
            (item.stripe_price_id, item.quantity, item.unit_amount_minor, order.currency) for item in order.items]}
        return PreparedAttempt.prepare(preparation)

    async def _prepare_customer_session(self, ledger, order, spec, marker):
        try:
            await ledger.customer_preparation(order)
            winner = await ledger.load(order.order_id)
            if winner is not None:
                return winner
            shell = await ledger._read("SELECT * FROM checkout_sessions WHERE order_id=?", order.order_id)
            if (shell is None or shell["state"] != "creating" or shell["external_session_id"] is not None
                    or shell["redirect_url"] is not None or shell["settlement_state"] != "pending"):
                raise SettlementInconsistency("Customer preparation cannot adopt a historical Session")
            await self._load_catalogue()
            self._authorize_creation(order)
            lines = tuple((item.stripe_price_id, item.quantity) for item in order.items)
            if order.invoice_policy_json is not None and self.invoice_preflight is not None:
                await self.invoice_preflight(InvoicePolicy.from_json(order.invoice_policy_json), lines)
            bound = await ledger.customer_binding(order.order_id)
            self._authorize_creation(order)
            customer_id = await self.gateway.resolve_customer(order, marker, bound)
            await ledger.bind_customer(order, customer_id)
            self._authorize_creation(order)
            shell = await ledger._read("SELECT projection_nonce FROM checkout_sessions WHERE order_id=?",
                                       order.order_id)
            spec = replace(spec, order_id=order.order_id, customer_id=customer_id,
                line_items=lines, invoice_creation_enabled=order.invoice_creation_enabled,
                checkout_name_required=order.checkout_name_required,
                invoice_policy_json=order.invoice_policy_json, email_admission_json=order.email_admission_json,
                metadata=projection_metadata(
                order_id=order.order_id, catalogue_version=order.manifest_version,
                items=tuple(CanonicalItem(item.product_key, item.quantity) for item in order.items),
                nonce=shell["projection_nonce"]))
            prepared = self._prepare_session(order, spec)
            return await ledger.prepare_customer_session(order, prepared, now=int(time.time()))
        except CheckoutRecoveryRequired:
            raise
        except CheckoutValidationError as error:
            raise CheckoutRecoveryRequired("checkout_authorization_blocked", "prepared") from error
        except (SettlementInconsistency, ValueError, TypeError, KeyError) as error:
            raise CheckoutRecoveryRequired("checkout_binding_conflict", "prepared") from error
        except Exception as error:
            raise CheckoutRecoveryRequired("checkout_retryable_pre_submission", "prepared", True, 2) from error

    async def _context(self, order_id):
        return await AttemptLedger(self.store)._read(
            """SELECT o.order_id,o.request_fingerprint,o.created_at,s.external_session_id,s.redirect_url
               FROM orders o JOIN checkout_sessions s USING(order_id) WHERE o.order_id=?""", order_id)

    async def _terminal_status(self, order, fingerprint, challenge, result):
        state = await self.store.checkout_status(result.session_id)
        if state == "pending" and hasattr(self.gateway, "reconcile_known"):
            await self.gateway.reconcile_known(self.store, order.order_id, result.session_id)
            state = await self.store.checkout_status(result.session_id)
        row = await self.store.browser_handover_context(order.order_id)
        proof = self._proof(row, fingerprint, challenge)
        receipt = await self.store.checkout_receipt(result.session_id) if state == "confirmed" else None
        return CheckoutRecoveryStatus(state, result.session_id, proof, receipt)

    def _proof(self, row, fingerprint, challenge):
        if row is None or row["request_fingerprint"] != fingerprint:
            raise RuntimeError("checkout context unavailable")
        if challenge is not None and self.browser_access_key is not None:
            try:
                return browser_proof(self.browser_access_key, self.merchant_id, self.environment, row, challenge)
            except ValueError:
                pass
        return None

    async def _persisted_redirect(self, order_id, fingerprint, challenge):
        row = (await self.store.browser_handover_context(order_id) if challenge is not None
               else await self._context(order_id))
        if row is None or row["request_fingerprint"] != fingerprint or not row["redirect_url"]:
            raise RuntimeError("checkout redirect unavailable")
        proof = None
        if challenge is not None and self.browser_access_key is not None:
            try:
                proof = browser_proof(self.browser_access_key, self.merchant_id, self.environment, row, challenge)
            except ValueError:
                # Optional access configuration must not strand a persisted checkout.
                # No proof is returned; the exchange independently fails closed.
                print("Browser handover unavailable: invalid order-access configuration")
        return CheckoutRedirect(row["external_session_id"], row["redirect_url"], proof)

    def _reconstruct_order(
        self,
        request: CheckoutRequest,
        canonical: tuple[CanonicalItem, ...] | None = None,
        fingerprint: str | None = None,
    ) -> CheckoutOrder:
        if request.manifest_version != self.catalogue.version:
            raise CheckoutValidationError("catalogue refresh required")
        canonical = canonical or canonical_items(request.items)
        items: list[OrderItem] = []
        currency: str | None = None
        for requested in canonical:
            product = self.catalogue.product(requested.product_key)
            if requested.quantity > product.source.max_quantity:
                raise CheckoutValidationError(f"quantity exceeds policy: {requested.product_key}")
            if currency is None:
                currency = product.price.currency
            elif currency != product.price.currency:
                raise CheckoutValidationError("mixed checkout currencies are not supported")
            items.append(
                OrderItem(
                    product_key=requested.product_key,
                    quantity=requested.quantity,
                    stripe_price_id=product.price.stripe_price_id,
                    unit_amount_minor=product.price.amount_minor,
                    fulfilment_resources=product.fulfilment_resources,
                )
            )
        order_items = tuple(items)
        subtotal = sum(item.unit_amount_minor * item.quantity for item in order_items)
        invoice_policy = self.invoice_policy if subtotal > 0 else None
        digest_items = tuple(CanonicalItem(item.product_key, item.quantity) for item in order_items)
        wording_version = request.review_invitation_wording_version
        if wording_version == STORE_REVIEW_WORDING_VERSION and not self.store_review_subject:
            # A client cannot opt a product-only installation into shop scope.
            # Keep the original request fingerprint so pending retries retain
            # their immutable recorded scope even after configuration changes.
            wording_version = REVIEW_INVITATION_WORDING_VERSION
        return CheckoutOrder(
            order_id="cr_" + uuid4().hex,
            checkout_request_id=request.checkout_request_id,
            request_fingerprint=fingerprint or request_fingerprint(request.manifest_version, digest_items),
            manifest_version=request.manifest_version,
            items=order_items,
            items_digest=items_digest(digest_items),
            currency=currency or "",
            subtotal_minor=subtotal,
            review_invitation_opt_in=request.review_invitation_opt_in,
            review_invitation_policy_enabled=self.review_invitations_enabled,
            # Historical clients retain their original promise. General
            # permission has no customer-imposed count; the message ledgers
            # independently enforce one confirmation and at most one follow-up.
            review_invitation_request_limit={
                "review-invitation-v1": 1, "review-invitation-v2": 2
            }.get(wording_version),
            review_invitation_default_selected=self.review_invitation_default_selected,
            review_invitation_wording_version=wording_version,
            invoice_creation_enabled=self.invoice_creation_enabled or invoice_policy is not None,
            checkout_name_required=self.checkout_name_required,
            invoice_policy_json=invoice_policy.to_json() if invoice_policy else None,
        )


def checkout_success_url(configured_url: str) -> str:
    """Append Stripe's literal return-session template to CartRay's trusted success URL."""

    parsed = urlparse(configured_url)
    if any(key == "session_id" for key, _value in parse_qsl(parsed.query, keep_blank_values=True)):
        raise RuntimeError("CartRay success URL must not define session_id")
    separator = "&" if parsed.query else ""
    return urlunparse(parsed._replace(query=f"{parsed.query}{separator}session_id={{CHECKOUT_SESSION_ID}}"))

