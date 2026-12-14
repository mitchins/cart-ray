"""Purchase-authorised invoice access; never payment or email authority."""
import re
from urllib.parse import urlsplit

from .invoice_policy import InvoicePolicy
from .order_access import _digest
from .store import _results


class InvoiceUnavailable(ValueError):
    """An authorised order has an invoice whose provider state is unavailable."""


async def purchased_invoice(db, client, token, merchant, *, resolve=False):
    rows = _results(await db.prepare("""SELECT o.order_id,o.currency,o.invoice_policy_json,
        s.external_session_id,s.stripe_amount_total_minor
        FROM order_access a JOIN orders o USING(order_id)
        JOIN checkout_sessions s USING(order_id)
        WHERE a.token_digest=? AND a.merchant=? AND a.environment='test'
          AND a.revoked_at IS NULL AND s.settlement_state='confirmed'
          AND EXISTS(SELECT 1 FROM outbox e WHERE e.order_id=o.order_id AND e.event_type='OrderConfirmed')
        """).bind(_digest(token), merchant).all())
    if len(rows) != 1:
        raise ValueError("invoice access unavailable")
    row = rows[0]
    if row["invoice_policy_json"] is None:
        return None
    policy = InvoicePolicy.from_json(row["invoice_policy_json"])
    session_id = row["external_session_id"]
    if not isinstance(session_id, str) or not re.fullmatch(r"cs_test_[A-Za-z0-9]+", session_id):
        raise InvoiceUnavailable("invoice session unavailable")
    try:
        session = await client.get(f"/v1/checkout/sessions/{session_id}", {"expand[]": "invoice"})
    except Exception as error:
        raise InvoiceUnavailable("invoice provider unavailable") from error
    if (session.get("id") != session_id or session.get("livemode") is not False
            or session.get("mode") != "payment" or session.get("status") != "complete"
            or session.get("payment_status") != "paid"
            or not isinstance(session.get("customer"), str)
            or not re.fullmatch(r"cus_[A-Za-z0-9]+", session["customer"])
            or session.get("metadata", {}).get("cr_order_id") != row["order_id"]
            or type(session.get("amount_total")) is not int
            or session.get("amount_total") != row["stripe_amount_total_minor"]
            or session.get("currency") != row["currency"]):
        raise InvoiceUnavailable("invoice purchase mismatch")
    invoice = session.get("invoice")
    if invoice is None or isinstance(invoice, str):
        return {"state": "pending"}
    if (not isinstance(invoice, dict) or invoice.get("livemode") is not False
            or not isinstance(invoice.get("id"), str) or not re.fullmatch(r"in_[A-Za-z0-9]+", invoice["id"])
            or invoice.get("status") != "paid" or invoice.get("currency") != row["currency"]
            or invoice.get("currency") != policy.currency
            or type(invoice.get("total")) is not int
            or invoice.get("total") != row["stripe_amount_total_minor"]
            or type(invoice.get("amount_paid")) is not int or invoice.get("amount_paid") != invoice.get("total")
            or invoice.get("customer") != session.get("customer")
            or invoice.get("custom_fields") != [
                {"name": "Supplier", "value": policy.seller_name},
                {"name": policy.tax_id_label, "value": policy.tax_id_value},
            ] or invoice.get("footer") != policy.footer):
        raise InvoiceUnavailable("invoice does not match the paid order")
    taxes = invoice.get("total_taxes")
    if (not isinstance(taxes, list) or not taxes or any(
            not isinstance(tax, dict) or type(tax.get("amount")) is not int or tax["amount"] < 0
            or tax.get("tax_behavior") != "inclusive"
            or not isinstance(tax.get("tax_rate_details"), dict)
            or tax["tax_rate_details"].get("tax_rate") != policy.tax_rate_id for tax in taxes)
            or type(invoice.get("total_excluding_tax")) is not int
            or invoice["total_excluding_tax"] + sum(tax["amount"] for tax in taxes) != invoice["total"]):
        raise InvoiceUnavailable("invoice tax breakdown mismatch")
    url = invoice.get("invoice_pdf")
    if not isinstance(url, str):
        return {"state": "pending"}
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.hostname not in {
            "invoice.stripe.com", "pay.stripe.com", "billing.stripe.com", "files.stripe.com"}
            or parts.username or parts.password or parts.port not in (None, 443) or not parts.path):
        raise InvoiceUnavailable("invoice URL unavailable")
    return {"state": "available", **({"url": url} if resolve else {})}
