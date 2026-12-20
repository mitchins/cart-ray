"""Non-creating recovery of an already checkpointed TEST Checkout Session."""
import json
import re
import time
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from .errors import CheckoutRecoveryRequired, SettlementInconsistency
from .invoice_policy import InvoicePolicy
from .models import CheckoutRecoveryStatus, CheckoutRedirect


def checkout_url(value, origin="https://checkout.stripe.com"):
    def parsed(raw):
        if not isinstance(raw, str) or not raw or re.search(r"[\x00-\x20\x7f\\]", raw):
            raise SettlementInconsistency("invalid checkout URL")
        try:
            url = urlsplit(raw)
            if url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None:
                raise ValueError
            key = (url.scheme, url.hostname.lower(), 443 if url.port is None else url.port)
        except ValueError as error:
            raise SettlementInconsistency("invalid checkout URL") from error
        return url, key
    configured, allowed = parsed(origin)
    if configured.path not in {"", "/"} or configured.query or configured.fragment:
        raise SettlementInconsistency("invalid checkout origin")
    candidate, actual = parsed(value)
    if actual != allowed or not candidate.path.startswith("/"):
        raise SettlementInconsistency("untrusted checkout origin")
    return value


def validate_invoice(raw, order_spec, lines):
    invoice = raw.get("invoice_creation")
    if not isinstance(invoice, dict):
        raise SettlementInconsistency("invoice flag missing")
    enabled = invoice.get("enabled")
    if type(enabled) is not bool or enabled != order_spec.invoice_creation_enabled:
        raise SettlementInconsistency("invoice flag mismatch")
    if order_spec.invoice_policy_json is None:
        return
    policy = InvoicePolicy.from_json(order_spec.invoice_policy_json)
    data = raw["invoice_creation"].get("invoice_data")
    if not isinstance(data, dict):
        raise SettlementInconsistency("invoice presentation missing")
    fields = data.get("custom_fields")
    expected = [("Supplier", policy.seller_name), (policy.tax_id_label, policy.tax_id_value)]
    if (not isinstance(fields, list) or len(fields) != 2 or any(not isinstance(x, dict) for x in fields)
            or sorted((x.get("name", ""), x.get("value", "")) for x in fields) != sorted(expected)
            or len({x.get("name") for x in fields}) != 2
            or data.get("footer") != policy.footer
            or (data.get("rendering_options") or {}).get("amount_tax_display") != "include_inclusive_tax"
            or raw.get("billing_address_collection") != "required"
            or (raw.get("customer_creation") not in (None, "if_required") if order_spec.customer_id is not None
                else raw.get("customer_creation") != "always")):
        raise SettlementInconsistency("invoice presentation mismatch")
    for line in lines:
        price = line.get("price", {})
        if (price.get("currency") != policy.currency
                or (price.get("unit_amount", 0) > 0 and price.get("tax_behavior") != "inclusive")):
            raise SettlementInconsistency("invoice price mismatch")
        # Applied taxes cannot prove an uncomputed create-time configuration.
        # The immutable trusted form/preflight is authority for that boundary.
        taxes = line.get("taxes")
        if taxes is None:
            continue
        if not isinstance(taxes, list):
            raise SettlementInconsistency("invalid applied taxes")
        for tax in taxes:
            if not isinstance(tax, dict) or not isinstance(tax.get("rate"), dict):
                raise SettlementInconsistency("invalid tax rate")
            rate = tax["rate"]
            try:
                percentage = Decimal(str(rate.get("percentage")))
            except InvalidOperation as error:
                raise SettlementInconsistency("invalid tax percentage") from error
            if (rate.get("id") != policy.tax_rate_id or rate.get("inclusive") is not True
                    or rate.get("livemode") is not False or rate.get("country") != policy.tax_country
                    or not percentage.is_finite() or percentage != Decimal(policy.tax_percentage)):
                raise SettlementInconsistency("applied tax mismatch")


class StripeRecoveryMixin:
    def prepare_customer(self, order_id, admission):
        from .attempts import customer_request
        if not self.client.secret_key.startswith(("sk_test_", "rk_test_")):
            raise ValueError("Customer preparation requires TEST credentials")
        self._require_recovery_verifier()
        checkout_url(self.checkout_origin.rstrip("/") + "/", self.checkout_origin)
        return customer_request(order_id, admission)

    async def resolve_customer(self, order, preparation, customer_id):
        expected = self.prepare_customer(order.order_id, order.email_admission_json)
        if preparation["request_json"] != expected:
            raise SettlementInconsistency("Customer preparation mismatch")
        request = json.loads(expected)
        if customer_id is None:
            age = time.time() - preparation["prepared_at"]
            if not 0 <= age < 23 * 3600:
                raise SettlementInconsistency("Customer replay window elapsed; operator reconciliation required")
            from .stripe import StripeApiError
            try:
                customer = await self.client.post("/v1/customers", request["form"],
                                                  idempotency_key=request["idempotency_key"])
            except StripeApiError as error:
                # API v1 can cache a 5xx under this key. Preserve preparation for
                # operator reconciliation, not an automatic two-second retry.
                if error.status is not None and 500 <= error.status < 600:
                    raise CheckoutRecoveryRequired("checkout_outcome_unresolved", "prepared") from error
                raise
        else:
            customer = await self.client.get(f"/v1/customers/{customer_id}", {})
        found = customer.get("id")
        if (not isinstance(found, str) or not re.fullmatch(r"cus_[A-Za-z0-9]+", found)
                or (customer_id is not None and found != customer_id)
                or customer.get("deleted") or customer.get("email") != request["form"]["email"]):
            raise SettlementInconsistency("Customer identity or admitted email changed")
        return found

    def _require_recovery_verifier(self):
        if self.projection_verifier is None:
            raise RuntimeError("checkout recovery verification is not configured")

    def prepare_create(self, spec):
        from .stripe import _checkout_session_form
        if not self.client.secret_key.startswith(("sk_test_", "rk_test_")):
            raise ValueError("recovery requires TEST credentials")
        self._require_recovery_verifier()
        # Validate configuration before the submission boundary without a request.
        checkout_url(self.checkout_origin.rstrip("/") + "/", self.checkout_origin)
        return {"spec": asdict(spec), "form": _checkout_session_form(spec)}

    async def submit_create(self, attempt, spec, before_transport, checkpoint):
        from .stripe import _STRIPE_SESSION_ID_RE
        self._require_recovery_verifier()
        form = json.loads(attempt["spec_json"])["form"]
        await before_transport()
        raw = await self.client.post("/v1/checkout/sessions", form, idempotency_key=attempt["idempotency_key"])
        session_id, pi = raw.get("id"), raw.get("payment_intent")
        if not isinstance(session_id, str) or not _STRIPE_SESSION_ID_RE.fullmatch(session_id):
            raise SettlementInconsistency("invalid provider session")
        valid_pi = isinstance(pi, str) and re.fullmatch(r"pi_[A-Za-z0-9_]+", pi)
        state = "absent" if pi is None else "present" if valid_pi else "invalid"
        try:
            await checkpoint(session_id, pi if valid_pi else None, state)
        except SettlementInconsistency:
            raise
        except Exception:
            # Only retry the identical local positive evidence, never the POST.
            await checkpoint(session_id, pi if valid_pi else None, state)
        if spec.customer_id is not None and raw.get("customer") != spec.customer_id:
            raise SettlementInconsistency("Session Customer does not match immutable binding")
        # Checkpoint identity even when the URL is absent or invalid.
        if raw.get("status") == "open":
            checkout_url(raw.get("url"), self.checkout_origin)

    async def resume_session(self, attempt, spec):
        from .stripe import StripeCheckoutSessionRetriever
        self._require_recovery_verifier()
        if attempt["response_pi_state"] == "invalid":
            raise SettlementInconsistency("invalid checkpoint PaymentIntent")
        session_id = attempt["session_id"]
        raw = await self.client.get(f"/v1/checkout/sessions/{session_id}", {})
        if (not isinstance(raw, dict) or not isinstance(raw.get("metadata"), dict)
                or (spec.customer_id is not None and raw.get("customer") != spec.customer_id)
                or raw.get("id") != session_id or raw.get("livemode") is not False or raw.get("mode") != "payment"
                or raw.get("client_reference_id") != attempt["attempt_id"]
                or raw.get("metadata", {}).get("cartray_attempt_nonce") != attempt["binding_nonce"]
                or raw.get("success_url") != spec.success_url or raw.get("cancel_url") != spec.cancel_url):
            raise SettlementInconsistency("provider binding mismatch")
        await self._existing_projection(session_id, raw["metadata"], spec)
        session = await StripeCheckoutSessionRetriever(self.client).retrieve(session_id, session_payload=raw)
        expected = sorted(spec.line_items)
        if sorted((line.price_id, line.quantity) for line in session.line_items) != expected:
            raise SettlementInconsistency("provider lines mismatch")
        recorded = json.loads(attempt["spec_json"])
        facts = recorded["order_facts"]
        if (session.currency != facts["currency"] or sorted(
                (line.price_id, line.quantity, line.unit_amount_minor, line.currency) for line in session.line_items)
                != sorted(tuple(line) for line in facts["lines"])):
            raise SettlementInconsistency("provider amounts mismatch")
        lines, cursor = [], None
        for _ in range(10):
            query = {"limit": "100", "expand[]": "data.taxes"}
            if cursor:
                query["starting_after"] = cursor
            page = await self.client.get(f"/v1/checkout/sessions/{session_id}/line_items", query)
            data = page.get("data")
            if not isinstance(data, list) or type(page.get("has_more")) is not bool:
                raise SettlementInconsistency("invalid tax pagination")
            lines.extend(data)
            if not page["has_more"]:
                break
            if not data or data[-1].get("id") == cursor:
                raise SettlementInconsistency("invalid tax cursor")
            cursor = data[-1]["id"]
        else:
            raise SettlementInconsistency("tax pages truncated")
        for line in lines:
            if not isinstance(line, dict):
                raise SettlementInconsistency("invalid tax line")
            price = line.get("price")
            if isinstance(price, str):
                retrieved = await self.client.get(f"/v1/prices/{price}", {})
                if retrieved.get("id") != price:
                    raise SettlementInconsistency("different tax line price")
                line["price"] = retrieved
            if not isinstance(line.get("price"), dict):
                raise SettlementInconsistency("tax line price missing")
            if type(line["price"].get("unit_amount")) is not int or type(line.get("quantity")) is not int:
                raise SettlementInconsistency("invalid tax line amount")
        if sorted((line["price"].get("id"), line["quantity"], line["price"]["unit_amount"],
                   line.get("currency")) for line in lines) != sorted(tuple(line) for line in facts["lines"]):
            raise SettlementInconsistency("tax line facts mismatch")
        terminal_status = None
        observed_pi = attempt["payment_intent_id"]

        def validate_snapshot(snapshot):
            nonlocal terminal_status, observed_pi
            self._binding(snapshot, attempt, spec)
            validate_invoice(snapshot, spec, lines)
            total = snapshot.get("amount_total")
            if (snapshot.get("currency") != facts["currency"] or type(total) is not int
                    or total < 0):
                raise SettlementInconsistency("provider total or currency mismatch")
            current_pi = snapshot.get("payment_intent")
            if observed_pi is not None and current_pi != observed_pi:
                raise SettlementInconsistency("observed PaymentIntent binding mismatch")
            if current_pi is not None:
                if not isinstance(current_pi, str) or not re.fullmatch(r"pi_[A-Za-z0-9_]+", current_pi):
                    raise SettlementInconsistency("invalid observed PaymentIntent")
                observed_pi = current_pi
            status = snapshot.get("status")
            if (status not in {"open", "complete", "expired"}
                    or (terminal_status in {"complete", "expired"} and status != terminal_status)):
                raise SettlementInconsistency("terminal session status changed")
            terminal_status = status

        validate_snapshot(raw)
        raw = await self.client.get(f"/v1/checkout/sessions/{session_id}", {})
        validate_snapshot(raw)
        pi = attempt["payment_intent_id"]
        if pi is not None:
            if raw.get("payment_intent") != pi:
                raise SettlementInconsistency("PaymentIntent binding mismatch")
            prior_pi = await self.client.get(f"/v1/payment_intents/{pi}", {})
            if prior_pi.get("id") != pi or prior_pi.get("livemode") is not False:
                raise SettlementInconsistency("PaymentIntent identity mismatch")
            await self._existing_projection(session_id, prior_pi.get("metadata"), spec)
        metadata = raw.get("metadata", {})
        if any(key.startswith("cr_") for key in metadata):
            if self.projection_verifier is None:
                raise SettlementInconsistency("projection verification unavailable")
            await self._verify_projection(session_id, metadata)
            if any(metadata.get(key) != value for key, value in spec.metadata.items()):
                raise SettlementInconsistency("projection mismatch")
            sealed = {key: value for key, value in metadata.items() if key.startswith("cr_")}
        else:
            sealed = await self.sealer.seal(session_id=session_id, metadata=spec.metadata)
            await self.client.post(f"/v1/checkout/sessions/{session_id}",
                {f"metadata[{key}]": value for key, value in sealed.items()})
            verified_raw = await self.client.get(f"/v1/checkout/sessions/{session_id}", {})
            validate_snapshot(verified_raw)
            if any(verified_raw.get("metadata", {}).get(key) != value for key, value in sealed.items()):
                raise SettlementInconsistency("seal readback mismatch")
            if self.projection_verifier is None:
                raise SettlementInconsistency("projection verification unavailable")
            await self._verify_projection(session_id, verified_raw["metadata"])
            raw = verified_raw
        if pi is not None:
            if raw.get("payment_intent") != pi:
                raise SettlementInconsistency("PaymentIntent binding mismatch")
            form = {f"metadata[{key}]": value for key, value in sealed.items()}
            await self.client.post(f"/v1/payment_intents/{pi}", form)
            readback = await self.client.get(f"/v1/payment_intents/{pi}", {})
            if (readback.get("id") != pi or readback.get("livemode") is not False
                    or any(readback.get("metadata", {}).get(key) != value for key, value in sealed.items())):
                raise SettlementInconsistency("PaymentIntent seal mismatch")
        latest = await self.client.get(f"/v1/checkout/sessions/{session_id}", {})
        validate_snapshot(latest)
        await self._existing_projection(session_id, latest.get("metadata"), spec)
        if any(latest.get("metadata", {}).get(key) != value for key, value in sealed.items()):
            raise SettlementInconsistency("latest projection mismatch")
        if latest.get("status") != "open":
            if latest.get("status") not in {"complete", "expired"}:
                raise SettlementInconsistency("unknown session status")
            return CheckoutRecoveryStatus("pending", session_id)
        return CheckoutRedirect(session_id, checkout_url(latest.get("url"), self.checkout_origin))

    def _binding(self, raw, attempt, spec):
        if (not isinstance(raw, dict) or raw.get("id") != attempt["session_id"]
                or (spec.customer_id is not None and raw.get("customer") != spec.customer_id)
                or raw.get("livemode") is not False or raw.get("mode") != "payment"
                or raw.get("client_reference_id") != attempt["attempt_id"]
                or not isinstance(raw.get("metadata"), dict)
                or raw["metadata"].get("cartray_attempt_nonce") != attempt["binding_nonce"]
                or raw.get("success_url") != spec.success_url or raw.get("cancel_url") != spec.cancel_url):
            raise SettlementInconsistency("latest provider binding mismatch")

    async def _existing_projection(self, session_id, metadata, spec):
        if not isinstance(metadata, dict):
            raise SettlementInconsistency("provider metadata missing")
        if any(key.startswith("cr_") for key in metadata):
            if self.projection_verifier is None:
                raise SettlementInconsistency("projection verification unavailable")
            await self._verify_projection(session_id, metadata)
            if any(metadata.get(key) != value for key, value in spec.metadata.items()):
                raise SettlementInconsistency("existing projection conflict")

    async def _verify_projection(self, session_id, metadata):
        from .stripe import ProjectionSealError
        try:
            await self.projection_verifier.verify(session_id=session_id, metadata=metadata)
        except ProjectionSealError as error:
            raise SettlementInconsistency("untrusted session projection") from error

    async def reconcile_known(self, store, order_id, session_id):
        from .reconciliation import StripeReconciliationService
        from .stripe import StripeCheckoutSessionRetriever
        service = StripeReconciliationService(
            store, StripeCheckoutSessionRetriever(self.client), self.projection_verifier)
        await service.reconcile_known(order_id, session_id)
