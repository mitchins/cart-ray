import asyncio
import sqlite3
from dataclasses import replace

import pytest

from cartray.canonical import CanonicalItem, parse_projection_items
from cartray.catalogue import Catalogue
from cartray.checkout import checkout_success_url
from cartray.errors import CheckoutRecoveryRequired, CheckoutValidationError, IdempotencyConflict
from cartray.models import CheckoutRequest
from cartray.stripe import CheckoutMetadataSealer, StripeApiClient, StripeCheckoutGateway


def valid_request(catalogue, request_id: str = "request-1"):
    return CheckoutRequest(
        checkout_request_id=request_id,
        manifest_version=catalogue.version,
        items=(
            CanonicalItem("TEST-FREE", 1),
            CanonicalItem("TEST-BUNDLE", 1),
            CanonicalItem("TEST-TEMPLATE", 1),
        ),
    )


def checkout(service, request):
    return asyncio.run(service.checkout(request))


def test_review_invitation_grant_is_optional_immutable_and_bound_to_order(checkout_service):
    service, gateway = checkout_service
    service.review_invitations_enabled = True
    request = replace(valid_request(service.catalogue), review_invitation_opt_in=True)
    checkout(service, request)
    checkout(service, request)
    order_id = gateway.requests[0].order_id
    rows = service.store.connection.execute(
        "SELECT order_id, wording_version, wording, granted_at FROM review_invitation_checkout_grants"
    ).fetchall()
    assert len(rows) == 1
    assert tuple(rows[0])[:3] == (order_id, "review-invitation-v3",
                                 "I'm happy to receive invitations to review products I purchase.")
    assert rows[0]["granted_at"] > 0
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        service.store.connection.execute("DELETE FROM review_invitation_checkout_grants WHERE order_id=?", (order_id,))
    with pytest.raises(IdempotencyConflict):
        checkout(service, replace(request, review_invitation_opt_in=False))


def test_checkout_succeeds_when_optional_permission_table_is_unavailable(checkout_service):
    service, gateway = checkout_service
    service.review_invitations_enabled = True
    service.store.connection.execute("DROP TABLE review_invitation_checkout_grants")
    request = replace(valid_request(service.catalogue), review_invitation_opt_in=True)
    redirect = checkout(service, request)
    assert checkout(service, request) == redirect
    assert len(gateway.requests) == 1
    # Restoring the optional store after redirect cannot invent a late grant.
    service.store.connection.execute(
        "CREATE TABLE review_invitation_checkout_grants "
        "(order_id TEXT PRIMARY KEY, wording_version TEXT, wording TEXT, granted_at INTEGER)"
    )
    assert checkout(service, request) == redirect
    assert service.store.connection.execute("SELECT COUNT(*) FROM review_invitation_checkout_grants").fetchone()[0] == 0


def test_checkout_without_opt_in_records_no_grant(checkout_service):
    service, _ = checkout_service
    service.review_invitations_enabled = True
    service.review_invitation_default_selected = True
    checkout(service, valid_request(service.catalogue))
    assert service.store.connection.execute("SELECT COUNT(*) FROM review_invitation_checkout_grants").fetchone()[0] == 0
    row = service.store.connection.execute(
        "SELECT selected,merchant_default_selected,wording_version,wording,recorded_at "
        "FROM review_invitation_checkout_choices"
    ).fetchone()
    assert tuple(row)[:4] == (0, 1, "review-invitation-v3",
                              "I'm happy to receive invitations to review products I purchase.")
    assert row["recorded_at"] > 0


def test_preselected_acceptance_is_distinct_from_express_opt_in(checkout_service):
    service, gateway = checkout_service
    service.review_invitations_enabled = True
    service.review_invitation_default_selected = True
    checkout(service, replace(valid_request(service.catalogue), review_invitation_opt_in=True))
    row = service.store.connection.execute(
        "SELECT order_id,merchant_default_selected,selection_basis FROM review_invitation_checkout_grants"
    ).fetchone()
    assert tuple(row) == (gateway.requests[0].order_id, 1, "preselected_acceptance")
    assert tuple(service.store.connection.execute(
        "SELECT selected,merchant_default_selected FROM review_invitation_checkout_choices"
    ).fetchone()) == (1, 1)


def test_forged_opt_in_does_not_enable_disabled_invitations(checkout_service):
    service, gateway = checkout_service
    request = replace(valid_request(service.catalogue), review_invitation_opt_in=True)
    redirect = checkout(service, request)
    assert redirect.url.startswith("https://checkout.invalid/")
    assert len(gateway.requests) == 1
    assert service.store.connection.execute("SELECT COUNT(*) FROM review_invitation_checkout_grants").fetchone()[0] == 0


def test_checkout_rejects_non_boolean_review_invitation_choice():
    payload = {"checkout_request_id": "one", "manifest_version": "sha256:" + "a" * 64,
               "items": [{"product_key": "TEST-FREE", "quantity": 1}], "review_invitation_opt_in": "true"}
    with pytest.raises(CheckoutValidationError):
        CheckoutRequest.from_payload(payload)


def test_mixed_cart_creates_immutable_order_and_trusted_gateway_spec(checkout_service):
    service, gateway = checkout_service
    redirect = checkout(service, valid_request(service.catalogue))

    assert redirect.url.startswith("https://checkout.invalid/")
    assert len(gateway.requests) == 1
    spec = gateway.requests[0]
    assert spec.line_items == (
        ("price_fixture_bundle", 1),
        ("price_fixture_free", 1),
        ("price_fixture_template", 1),
    )
    assert spec.success_url == "https://store.invalid/purchase-complete/?session_id={CHECKOUT_SESSION_ID}"
    assert parse_projection_items(spec.metadata) == (
        CanonicalItem("TEST-BUNDLE", 1),
        CanonicalItem("TEST-FREE", 1),
        CanonicalItem("TEST-TEMPLATE", 1),
    )

    order = service.store.order_row(spec.order_id)
    assert order["subtotal_minor"] == 7500
    assert len(service.store.order_items(spec.order_id)) == 3
    assert [event["event_type"] for event in service.store.outbox_events(spec.order_id)] == [
        "OrderCreated",
        "CheckoutRedirectIssued",
    ]
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        service.store.connection.execute("UPDATE orders SET currency = 'usd' WHERE order_id = ?", (spec.order_id,))


def test_checkout_success_url_appends_only_the_server_authored_stripe_template():
    assert (
        checkout_success_url("https://store.invalid/?checkout=complete")
        == "https://store.invalid/?checkout=complete&session_id={CHECKOUT_SESSION_ID}"
    )
    with pytest.raises(RuntimeError, match="must not define session_id"):
        checkout_success_url("https://store.invalid/?session_id=browser-value")
    with pytest.raises(RuntimeError, match="must not define session_id"):
        checkout_success_url("https://store.invalid/?session%5Fid=browser-value")


def test_invalid_success_url_writes_no_checkout_state(checkout_service):
    service, _gateway = checkout_service
    service.success_url = "https://store.invalid/?session%5Fid=browser-value"

    with pytest.raises(RuntimeError, match="must not define session_id"):
        checkout(service, valid_request(service.catalogue))

    for table in ("orders", "checkout_sessions", "outbox"):
        count = service.store.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        assert count == 0


def test_failed_session_metadata_update_does_not_attach_redirect(checkout_service):
    service, _gateway = checkout_service

    class FailingMetadataTransport:
        async def request(self, method, path, *, headers, body=None):
            if path == "/v1/checkout/sessions":
                return 200, {"id": "cs_test_unsealed", "url": "https://checkout.stripe.test/unsealed"}
            if path == "/v1/checkout/sessions/cs_test_unsealed":
                return 503, {"error": "temporary test failure"}
            raise AssertionError((method, path))

    class Signature:
        async def sign(self, _payload):
            return bytes(64)

        async def verify(self, _payload, signature):
            return signature == bytes(64)

    from cartray.stripe import CheckoutMetadataVerifier

    service.gateway = StripeCheckoutGateway(
        StripeApiClient("rk_test_fixture", FailingMetadataTransport()),
        CheckoutMetadataSealer("test", "test-key-1", Signature()),
        CheckoutMetadataVerifier("test", {"test-key-1": Signature()}),
    )

    with pytest.raises(CheckoutRecoveryRequired, match="checkout_resume_pending"):
        checkout(
            service,
            CheckoutRequest("unsealed-checkout", service.catalogue.version, (CanonicalItem("TEST-FREE", 1),)),
        )

    session = service.store.connection.execute(
        "SELECT state, external_session_id, redirect_url FROM checkout_sessions"
    ).fetchone()
    assert tuple(session) == ("session_created", "cs_test_unsealed", None)
    assert service.store.connection.execute(
        "SELECT COUNT(*) FROM outbox WHERE event_type = 'CheckoutRedirectIssued'"
    ).fetchone()[0] == 0


def test_maximum_quantity_is_preserved_from_checkout_through_the_immutable_order(checkout_service):
    service, gateway = checkout_service
    redirect = checkout(
        service,
        CheckoutRequest(
            "support-hours-five",
            service.catalogue.version,
            (CanonicalItem("TEST-SUPPORT-HOURS", 5),),
        ),
    )

    spec = gateway.requests[0]
    assert redirect.session_id == "cr_test_000001"
    assert spec.line_items == (("price_fixture_support_hours", 5),)
    assert parse_projection_items(spec.metadata) == (CanonicalItem("TEST-SUPPORT-HOURS", 5),)
    assert service.store.order_row(spec.order_id)["subtotal_minor"] == 50000
    assert [dict(item) for item in service.store.order_items(spec.order_id)] == [
        {
            "order_id": spec.order_id,
            "product_key": "TEST-SUPPORT-HOURS",
            "quantity": 5,
            "stripe_price_id": "price_fixture_support_hours",
            "unit_amount_minor": 10000,
            "fulfilment_resources_json": '["TEST-RESOURCE-SUPPORT-HOURS"]',
        }
    ]


def test_same_request_reuses_the_logical_checkout_and_changed_body_conflicts(checkout_service):
    service, gateway = checkout_service
    request = valid_request(service.catalogue)
    first = checkout(service, request)
    second = checkout(service, request)
    assert second == first
    assert len(gateway.requests) == 1

    changed = CheckoutRequest(
        checkout_request_id=request.checkout_request_id,
        manifest_version=service.catalogue.version,
        items=(CanonicalItem("TEST-FREE", 1),),
    )
    with pytest.raises(IdempotencyConflict):
        checkout(service, changed)


def test_expired_creation_lease_reuses_the_persisted_immutable_order(checkout_service):
    service, gateway = checkout_service
    request = valid_request(service.catalogue, "recoverable-request")
    abandoned = service._reconstruct_order(request)
    asyncio.run(service.store.start_or_load(abandoned, nonce="original-nonce", now=0))
    service.catalogue = Catalogue("sha256:changed-catalogue", {})

    with pytest.raises(CheckoutRecoveryRequired, match="checkout_outcome_unresolved"):
        checkout(service, request)
    assert gateway.requests == []
    assert asyncio.run(service.store.load_order(abandoned.order_id)) == abandoned


def test_browser_payload_cannot_carry_financial_or_fulfilment_facts(checkout_service):
    service, _ = checkout_service
    payload = {
        "checkout_request_id": "request-2",
        "manifest_version": service.catalogue.version,
        "items": [{"product_key": "TEST-TEMPLATE", "quantity": 1}],
        "amount_minor": 1,
    }
    with pytest.raises(CheckoutValidationError, match="unsupported"):
        CheckoutRequest.from_payload(payload)


def test_stale_manifest_unknown_item_duplicate_and_quantity_are_rejected(checkout_service):
    service, _ = checkout_service
    with pytest.raises(CheckoutValidationError, match="refresh"):
        checkout(service, CheckoutRequest("stale", "sha256:stale", (CanonicalItem("TEST-TEMPLATE", 1),)))
    with pytest.raises(CheckoutValidationError, match="unknown"):
        checkout(service, CheckoutRequest("unknown", service.catalogue.version, (CanonicalItem("UNKNOWN", 1),)))
    with pytest.raises(CheckoutValidationError, match="duplicate"):
        checkout(
            service,
            CheckoutRequest(
                "duplicates",
                service.catalogue.version,
                (CanonicalItem("TEST-TEMPLATE", 1), CanonicalItem("TEST-TEMPLATE", 1)),
            ),
        )
    with pytest.raises(CheckoutValidationError, match="quantity"):
        checkout(service, CheckoutRequest("quantity", service.catalogue.version, (CanonicalItem("TEST-TEMPLATE", 2),)))


def test_reopened_sqlite_preserves_old_grants_and_records_new_limits(checkout_service):
    from cartray.store import SCHEMA, SqliteOrderStore

    service,gateway = checkout_service
    checkout(service,valid_request(service.catalogue,'legacy-order'))
    db = service.store.connection
    db.execute('DROP TABLE review_invitation_checkout_grants')
    legacy_schema = SCHEMA.replace(',\n  request_limit INTEGER CHECK(request_limit IN (1,2))','')
    db.executescript(legacy_schema)
    db.execute("INSERT INTO review_invitation_checkout_grants VALUES (?,?,?,?,?,?)",
               (gateway.requests[0].order_id,'review-invitation-v1','Original disclosure',100,0,'express_opt_in'))
    db.commit()
    service.store = SqliteOrderStore(db)
    service.review_invitations_enabled = True
    request = replace(valid_request(service.catalogue,'new-order'),review_invitation_opt_in=True,
                      review_invitation_wording_version='review-invitation-v2')
    checkout(service,request)
    rows = db.execute(
        'SELECT wording,request_limit FROM review_invitation_checkout_grants ORDER BY granted_at'
    ).fetchall()
    assert [tuple(row) for row in rows] == [('Original disclosure',None),
        ('Include a review request in my order confirmation and send one review follow-up.',2)]
