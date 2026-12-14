"""Purchase-authorised invoice contract, using migrated D1 and no provider network."""

import asyncio
import hashlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from kinglet import MockD1Database, TestClient

import cartray.worker as worker
from cartray.errors import CheckoutValidationError
from cartray.invoice_access import InvoiceUnavailable, purchased_invoice
from cartray.invoice_policy import InvoicePolicy
from cartray.order_access import issue_order_access
from cartray.store import D1OrderStore

TOKEN = "A" * 43
MERCHANT = "invoice-merchant"
PDF = "https://invoice.stripe.com/i/test/invoice.pdf?s=private"
POLICY = InvoicePolicy("Example Supplier", "ABN", "12345678901", "txr_test", "AU", "10", "aud",
                       "Prices include GST.")


def run(awaitable):
    return asyncio.run(awaitable)


@pytest.fixture
def db():
    database = MockD1Database()
    for migration in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
        database.conn.executescript(migration.read_text())
    yield database
    database.conn.close()


def seed(db, *, order="order-1", token=TOKEN, merchant=MERCHANT, environment="test", revoked=None,
         confirmed=True, event="OrderConfirmed", session="cs_test_invoice1", policy=POLICY, enabled=True,
         settled_total=1100):
    conn = db.conn
    conn.execute("""INSERT INTO orders
        (order_id,checkout_request_id,request_fingerprint,manifest_version,items_digest,currency,
         subtotal_minor,created_at,invoice_creation_enabled,invoice_policy_json)
        VALUES (?,?,?,?,?,?,?,?,?,?)""", (
        order, "request-" + order, "fingerprint", "catalogue", "digest", "aud", 100, 1,
        int(enabled), policy.to_json() if isinstance(policy, InvoicePolicy) else policy,
    ))
    conn.execute("""INSERT INTO order_items
        (order_id,product_key,quantity,stripe_price_id,unit_amount_minor,fulfilment_resources_json)
        VALUES (?,?,?,?,?,?)""", (order, "A", 1, "price_test", 100, '["guide"]'))
    conn.execute("""INSERT INTO checkout_sessions
        (order_id,state,external_session_id,projection_nonce,updated_at,settlement_state,
         stripe_payment_status,stripe_amount_total_minor)
        VALUES (?,?,?,?,?,?,?,?)""", (
        order, "session_created", session, "nonce-" + order, 1,
        "confirmed" if confirmed else "pending", "paid", settled_total,
    ))
    if event:
        conn.execute("INSERT INTO outbox(order_id,event_type,payload_json,created_at) VALUES (?,?,?,?)",
                     (order, event, "{}", 2))
    conn.execute("""INSERT INTO order_access(merchant,environment,order_id,token_digest,revoked_at)
        VALUES (?,?,?,?,?)""", (merchant, environment, order, hashlib.sha256(token.encode()).hexdigest(), revoked))
    conn.commit()


@pytest.fixture
def session():
    return {
        "id": "cs_test_invoice1", "livemode": False, "mode": "payment", "status": "complete",
        "payment_status": "paid", "metadata": {"cr_order_id": "order-1"}, "customer": "cus_purchaser",
        "currency": "aud", "amount_total": 1100,
        "invoice": {
            "id": "in_test", "livemode": False, "status": "paid", "currency": "aud",
            "total": 1100, "amount_paid": 1100, "customer": "cus_purchaser", "invoice_pdf": PDF,
            "total_excluding_tax": 1000,
            "total_taxes": [{"amount": 100, "tax_behavior": "inclusive",
                             "tax_rate_details": {"tax_rate": POLICY.tax_rate_id}}],
            "custom_fields": [{"name": "Supplier", "value": POLICY.seller_name},
                              {"name": POLICY.tax_id_label, "value": POLICY.tax_id_value}],
            "footer": POLICY.footer,
        },
    }


@pytest.fixture
def stripe(session):
    return SimpleNamespace(get=AsyncMock(return_value=session))


@pytest.mark.parametrize("resolve", [False, True])
def test_only_server_resolution_exposes_validated_pdf(db, stripe, resolve):
    seed(db)
    expected = {"state": "available", **({"url": PDF} if resolve else {})}
    assert run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve)) == expected
    stripe.get.assert_awaited_once_with("/v1/checkout/sessions/cs_test_invoice1", {"expand[]": "invoice"})


@pytest.mark.parametrize("changes", [
    {"merchant": "another-merchant"}, {"environment": "live"}, {"revoked": 3},
    {"confirmed": False}, {"event": None}, {"event": "CheckoutRedirectIssued"},
    {"token": "B" * 43},
])
@pytest.mark.parametrize("resolve", [False, True])
def test_purchase_authority_gates_run_before_stripe(db, stripe, changes, resolve):
    seed(db, **changes)
    with pytest.raises(ValueError, match="access unavailable"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve))
    stripe.get.assert_not_awaited()


def test_missing_purchase_is_not_authorised_by_another_orders_confirmation(db, stripe):
    seed(db, event=None)
    seed(db, order="order-2", token="B" * 43, session="cs_test_invoice2")
    with pytest.raises(ValueError, match="access unavailable"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT))
    stripe.get.assert_not_awaited()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("resolve", [False, True])
def test_legacy_null_policy_never_calls_stripe(db, stripe, enabled, resolve):
    seed(db, policy=None, enabled=enabled)
    assert run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve)) is None
    stripe.get.assert_not_awaited()


@pytest.mark.parametrize("policy", ['{}', '[]', '"old-policy"', '{"seller_name":"Only a name"}'])
def test_incomplete_policy_fails_closed_before_provider(db, stripe, policy):
    seed(db, policy=policy)
    with pytest.raises(CheckoutValidationError, match="invoice policy"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT))
    stripe.get.assert_not_awaited()


@pytest.mark.parametrize("identifier", [None, "cs_live_invoice", "cs_test_", "cs_test_x/evil", "cs_test_x?expand=x"])
def test_only_actual_test_checkout_session_can_be_loaded(db, stripe, identifier):
    seed(db, session=identifier)
    with pytest.raises(InvoiceUnavailable, match="session unavailable"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT))
    stripe.get.assert_not_awaited()


@pytest.mark.parametrize(("field", "value"), [
    ("id", "cs_test_another"), ("id", None), ("livemode", True), ("livemode", None),
    ("mode", "subscription"), ("status", "open"), ("payment_status", "unpaid"),
    ("metadata", {"cr_order_id": "order-2"}), ("metadata", {}),
    ("amount_total", 100), ("amount_total", None), ("amount_total", 1100.0), ("amount_total", "1100"),
    ("amount_total", True), ("amount_total", False),
    ("currency", "usd"), ("currency", None), ("currency", True),
])
def test_checkout_session_mismatch_fails_closed(db, stripe, session, field, value):
    seed(db)
    session[field] = value
    with pytest.raises(ValueError, match="purchase mismatch"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=True))


@pytest.mark.parametrize(("field", "value"), [
    ("id", None), ("id", True), ("id", "in_"), ("id", "in_test/other"), ("id", "in_test\n"),
    ("id", "cs_test_invoice1"), ("id", "in_test_extra"),
    ("livemode", True), ("livemode", None), ("status", "draft"), ("status", "open"),
    ("currency", "usd"), ("currency", None), ("currency", True),
    ("total", 100), ("total", "1100"), ("total", 1100.0), ("total", True), ("total", False),
    ("amount_paid", 1099), ("amount_paid", 1100.0), ("amount_paid", "1100"),
    ("amount_paid", True), ("amount_paid", False), ("amount_paid", None),
    ("customer", "cus_another"), ("customer", None),
    ("custom_fields", []), ("custom_fields", [{"name": "Supplier", "value": "Other supplier"}]),
    ("footer", "Different terms"), ("footer", None),
])
def test_invoice_mismatch_fails_closed(db, stripe, session, field, value):
    seed(db)
    session["invoice"][field] = value
    with pytest.raises(ValueError, match="paid order"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=True))


def test_invoice_currency_must_also_match_snapshot_policy(db, stripe):
    seed(db, policy=InvoicePolicy.from_dict({**POLICY.to_dict(), "currency": "usd"}))
    with pytest.raises(ValueError, match="paid order"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT))


@pytest.mark.parametrize("customer", [None, True, False, "", 123, [], {"id": "cus_purchaser"}])
@pytest.mark.parametrize("resolve", [False, True])
def test_matching_invalid_customers_cannot_authorise_invoice(db, stripe, session, customer, resolve):
    seed(db)
    session["customer"] = deepcopy(customer)
    session["invoice"]["customer"] = deepcopy(customer)
    with pytest.raises(InvoiceUnavailable):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve))


@pytest.mark.parametrize("missing", ["session", "invoice", "both"])
@pytest.mark.parametrize("resolve", [False, True])
def test_missing_customer_identity_fails_closed(db, stripe, session, missing, resolve):
    seed(db)
    if missing in {"session", "both"}:
        del session["customer"]
    if missing in {"invoice", "both"}:
        del session["invoice"]["customer"]
    with pytest.raises(InvoiceUnavailable):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve))


@pytest.mark.parametrize(("total", "settled"), [(True, 1), (False, 0), (1.0, 1), ("1", 1)])
def test_invoice_total_type_gate_even_when_numeric_value_matches(db, stripe, session, total, settled):
    seed(db, settled_total=settled)
    session["amount_total"] = settled
    session["invoice"].update(total=total, amount_paid=settled)
    with pytest.raises(ValueError, match="paid order"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=True))


@pytest.mark.parametrize("field", ["amount_total", "amount_paid"])
@pytest.mark.parametrize(("value", "settled"), [(True, 1), (False, 0), (1.0, 1), ("1", 1)])
def test_payment_amount_type_gate_even_when_numeric_value_matches(db, stripe, session, field, value, settled):
    seed(db, settled_total=settled)
    session["amount_total"] = settled
    session["invoice"].update(total=settled, amount_paid=settled, total_excluding_tax=settled)
    session["invoice"]["total_taxes"][0]["amount"] = 0
    if field == "amount_total":
        session[field] = value
    else:
        session["invoice"][field] = value
    with pytest.raises(InvoiceUnavailable, match="purchase mismatch" if field == "amount_total" else "paid order"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=True))


@pytest.mark.parametrize("resolve", [False, True])
@pytest.mark.parametrize("taxes", [None, [], {}, "tax", [None], [False], [{}]])
def test_missing_or_malformed_tax_breakdown_fails_closed(db, stripe, session, taxes, resolve):
    seed(db)
    session["invoice"]["total_taxes"] = taxes
    with pytest.raises(InvoiceUnavailable, match="tax breakdown mismatch"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve))


@pytest.mark.parametrize("resolve", [False, True])
@pytest.mark.parametrize(("field", "value"), [
    ("amount", None), ("amount", -1), ("amount", True), ("amount", False),
    ("amount", "100"), ("amount", 100.0), ("amount", 99),
    ("tax_behavior", None), ("tax_behavior", "exclusive"),
    ("tax_rate_details", None), ("tax_rate_details", []), ("tax_rate_details", {}),
    ("tax_rate_details", {"tax_rate": "txr_other"}),
    ("tax_rate_details", {"tax_rate": {"id": POLICY.tax_rate_id}}),
])
def test_every_tax_entry_must_match_inclusive_snapshot_rate(db, stripe, session, field, value, resolve):
    seed(db)
    session["invoice"]["total_taxes"][0][field] = value
    with pytest.raises(InvoiceUnavailable, match="tax breakdown mismatch"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve))


@pytest.mark.parametrize("net", [None, True, False, "1000", 1000.0, 999, 1001])
@pytest.mark.parametrize("resolve", [False, True])
def test_net_must_be_integer_and_reconcile_with_tax_to_settled_total(db, stripe, session, net, resolve):
    seed(db)
    session["invoice"]["total_excluding_tax"] = net
    with pytest.raises(InvoiceUnavailable, match="tax breakdown mismatch"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve))


@pytest.mark.parametrize("field", ["id", "total_taxes", "total_excluding_tax", "amount_paid"])
def test_required_invoice_qualification_fields_cannot_be_omitted(db, stripe, session, field):
    seed(db)
    del session["invoice"][field]
    with pytest.raises(InvoiceUnavailable):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=True))


@pytest.mark.parametrize("bad_entry", [False, {"amount": 50, "tax_behavior": "exclusive",
                                              "tax_rate_details": {"tax_rate": POLICY.tax_rate_id}}])
def test_valid_first_tax_entry_cannot_hide_invalid_later_entry(db, stripe, session, bad_entry):
    seed(db)
    session["invoice"]["total_taxes"].append(bad_entry)
    with pytest.raises(InvoiceUnavailable, match="tax breakdown mismatch"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT))


def test_all_inclusive_tax_entries_are_summed(db, stripe, session):
    seed(db)
    tax = session["invoice"]["total_taxes"][0]
    tax["amount"] = 40
    session["invoice"]["total_taxes"].append({**deepcopy(tax), "amount": 60})
    assert run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=True)) == {"state": "available", "url": PDF}
    session["invoice"]["total_taxes"][1]["amount"] = 59
    with pytest.raises(InvoiceUnavailable, match="tax breakdown mismatch"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=True))


@pytest.mark.parametrize("field", ["name", "value"])
@pytest.mark.parametrize("index", [0, 1])
def test_each_supplier_and_tax_custom_field_is_bound_to_policy(db, stripe, session, index, field):
    seed(db)
    session["invoice"]["custom_fields"][index][field] = "Different"
    with pytest.raises(ValueError, match="paid order"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT))


@pytest.mark.parametrize("invoice", [None, "in_not_expanded"])
@pytest.mark.parametrize("resolve", [False, True])
def test_missing_or_unexpanded_invoice_is_pending(db, stripe, session, invoice, resolve):
    seed(db)
    session["invoice"] = invoice
    assert run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve)) == {"state": "pending"}


@pytest.mark.parametrize("pdf", [None, False, 123])
@pytest.mark.parametrize("resolve", [False, True])
def test_missing_pdf_is_pending(db, stripe, session, pdf, resolve):
    seed(db)
    session["invoice"]["invoice_pdf"] = pdf
    assert run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=resolve)) == {"state": "pending"}


@pytest.mark.parametrize("field", ["invoice", "invoice_pdf"])
def test_absent_invoice_or_pdf_field_is_pending(db, stripe, session, field):
    seed(db)
    if field == "invoice":
        del session[field]
    else:
        del session["invoice"][field]
    assert run(purchased_invoice(db, stripe, TOKEN, MERCHANT)) == {"state": "pending"}


@pytest.mark.parametrize("invoice", [False, [], 123])
def test_malformed_invoice_fails_closed(db, stripe, session, invoice):
    seed(db)
    session["invoice"] = invoice
    with pytest.raises(ValueError, match="paid order"):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT))


@pytest.mark.parametrize("url", [
    "http://invoice.stripe.com/i/a.pdf", "//invoice.stripe.com/i/a.pdf", "javascript:alert(1)",
    "https://evil.test/i/a.pdf", "https://invoice.stripe.com.evil.test/i/a.pdf",
    "https://evilinvoice.stripe.com/i/a.pdf", "https://stripe.com/i/a.pdf",
    "https://user@invoice.stripe.com/i/a.pdf", "https://user:secret@invoice.stripe.com/i/a.pdf",
    "https://invoice.stripe.com:444/i/a.pdf", "https://invoice.stripe.com", "",
    "https://invoice.stripe.com:invalid/i/a.pdf",
])
def test_pdf_url_rejects_untrusted_redirects(db, stripe, session, url):
    seed(db)
    session["invoice"]["invoice_pdf"] = url
    with pytest.raises(ValueError):
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=True))


@pytest.mark.parametrize("host", ["invoice.stripe.com", "pay.stripe.com", "billing.stripe.com", "files.stripe.com"])
@pytest.mark.parametrize("port", ["", ":443"])
def test_pdf_allowlist_accepts_only_https_provider_hosts(db, stripe, session, host, port):
    seed(db)
    url = f"https://{host}{port}/i/invoice.pdf?signature=private"
    session["invoice"]["invoice_pdf"] = url
    assert run(purchased_invoice(db, stripe, TOKEN, MERCHANT, resolve=True)) == {"state": "available", "url": url}


@pytest.mark.parametrize("error", [TimeoutError("provider timeout"), OSError("provider outage"),
                                 RuntimeError("provider outage")])
def test_provider_failure_is_wrapped_for_optional_caller(db, stripe, error):
    seed(db)
    stripe.get.side_effect = error
    with pytest.raises(InvoiceUnavailable, match="provider unavailable") as caught:
        run(purchased_invoice(db, stripe, TOKEN, MERCHANT))
    assert caught.value.__cause__ is error


@pytest.fixture
def http(db, stripe, monkeypatch):
    seed(db)
    db.conn.execute("INSERT INTO post_purchase_installation(singleton,merchant_id,environment) VALUES (1,?,?)",
                    (MERCHANT, "test"))
    # Use an issued capability for HTTP integration, not a hand-crafted bearer token.
    db.conn.execute("DELETE FROM order_access")
    token = run(issue_order_access(db, "s" * 32, MERCHANT, "test", "order-1"))
    monkeypatch.setattr(worker, "_stripe_client", lambda _env: stripe)
    env = {"DB": db, "CARTRAY_ORDER_ACCESS_MODE": "test", "CARTRAY_ENVIRONMENT": "test",
           "CARTRAY_MERCHANT_ID": MERCHANT, "CARTRAY_SIGNING_KEY_ID": "test-install",
           "CARTRAY_ORDER_ACCESS_KEY": "s" * 32,
           "CARTRAY_RESOURCE_CONFIG": json.dumps({"guide": {"provider": "private", "binding": "FILES",
               "key": "private/guide", "filename": "Guide.pdf", "mime_type": "application/pdf"}}),
           "FILES": SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(body=b"guide bytes"))),
           "CHECKOUT_STATUS_RATE_LIMITER": SimpleNamespace(limit=AsyncMock(return_value={"success": True}))}
    client = TestClient(worker.create_app(), env=env)

    def post(*, resource=None, bearer=token):
        payload = {"token": bearer}
        if resource is None:
            body, content_type = json.dumps(payload), "application/json"
        else:
            body, content_type = urlencode({**payload, "resource": resource}), "application/x-www-form-urlencoded"
        return client.request("POST", "/order-access", data=body, headers={
            "content-type": content_type, "content-length": str(len(body.encode())), "cf-connecting-ip": "192.0.2.1"})

    return client, post, token


def test_worker_json_hides_url_and_only_authenticated_form_redirects(http, stripe):
    client, post, token = http
    status, headers, body = post()
    assert status == 200 and json.loads(body)["invoice"] == {"state": "available"}
    assert PDF not in body and "invoice_pdf" not in body
    assert headers["Cache-Control"] == "no-store"
    status, headers, _ = post(resource="invoice")
    assert status == 302 and headers["Location"] == PDF
    assert headers["Cache-Control"] == "no-store"
    stripe.get.reset_mock()
    assert post(resource="invoice", bearer="B" * 43)[0] == 404
    assert client.request("GET", f"/order-access?token={token}&resource=invoice")[0] == 404
    stripe.get.assert_not_awaited()


def test_missing_stripe_configuration_has_retry_html_only_after_purchase_auth(http, stripe, monkeypatch):
    _, post, _ = http
    configured = []

    def missing_key(_env):
        configured.append(True)
        raise RuntimeError("missing STRIPE_SECRET_KEY")

    monkeypatch.setattr(worker, "_stripe_client", missing_key)
    status, headers, body = post(resource="invoice", bearer="B" * 43)
    assert status == 404 and "Location" not in headers
    assert configured == []
    status, headers, body = post(resource="invoice")
    assert status == 503 and headers["Content-Type"] == "text/html; charset=utf-8"
    assert headers["Cache-Control"] == "no-store" and "Location" not in headers
    assert "Back button" in body and "try again" in body
    assert "STRIPE_SECRET_KEY" not in body and PDF not in body
    assert configured == [True]
    status, _, body = post()
    assert status == 200 and json.loads(body)["items"][0]["resources"][0]["available"] is True
    assert post(resource="0.0")[0] == 200
    stripe.get.assert_not_awaited()


@pytest.mark.parametrize("failure", ["timeout", "outage", "mismatch", "tax", "url", "pending", "missing-pdf"])
def test_invoice_failures_leave_purchased_files_and_payment_receipt_available(
    db, http, stripe, session, failure, monkeypatch,
):
    _, post, _ = http
    reviews = {"url": "/purchased-reviews#token=review-capability"}
    monkeypatch.setattr(worker, "_order_access_review_links", AsyncMock(return_value=reviews))
    if failure in {"timeout", "outage"}:
        stripe.get.side_effect = TimeoutError() if failure == "timeout" else RuntimeError("outage")
    elif failure == "mismatch":
        session["invoice"]["customer"] = "cus_someone_else"
    elif failure == "tax":
        session["invoice"]["total_taxes"][0]["tax_rate_details"]["tax_rate"] = "txr_other"
    elif failure == "url":
        session["invoice"]["invoice_pdf"] = "https://evil.test/invoice.pdf"
    elif failure == "missing-pdf":
        del session["invoice"]["invoice_pdf"]
    else:
        session["invoice"] = None
    status, _, body = post()
    assert status == 200
    listing = json.loads(body)
    assert listing["reviews"] == reviews
    assert listing["items"][0]["resources"][0]["available"] is True
    assert listing["invoice"] == {"state": "pending" if failure in {"pending", "missing-pdf"} else "unavailable"}
    assert PDF not in body and "Location" not in body
    status, headers, body = post(resource="invoice")
    assert status == 503 and headers["Content-Type"] == "text/html; charset=utf-8"
    assert headers["Cache-Control"] == "no-store" and "Location" not in headers
    assert "Back button" in body and "try again" in body
    assert PDF not in body and "private/guide" not in body
    stripe.get.reset_mock()
    status, _, body = post(resource="0.0")
    assert status == 200 and "guide bytes" in body
    receipt = run(D1OrderStore(db).checkout_receipt("cs_test_invoice1"))
    assert receipt == {"currency": "aud", "items": [
        {"product_key": "A", "quantity": 1, "unit_amount_minor": 100}]}
    stripe.get.assert_not_awaited()


def test_cross_order_token_cannot_resolve_another_orders_invoice(db, stripe, session):
    seed(db)
    seed(db, order="order-2", token="B" * 43, session="cs_test_invoice2")
    stripe.get.return_value = deepcopy(session)
    with pytest.raises(ValueError, match="purchase mismatch"):
        run(purchased_invoice(db, stripe, "B" * 43, MERCHANT, resolve=True))
    stripe.get.assert_awaited_once_with("/v1/checkout/sessions/cs_test_invoice2", {"expand[]": "invoice"})
