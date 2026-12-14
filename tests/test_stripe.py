from __future__ import annotations

import asyncio
import base64
import hashlib
from dataclasses import dataclass, field, replace
from urllib.parse import parse_qs

import pytest

from cartray.canonical import CanonicalItem, projection_metadata
from cartray.errors import CatalogueValidationError, CheckoutValidationError
from cartray.models import CheckoutRequest, CheckoutSpec
from cartray.stripe import (
    STRIPE_API_VERSION,
    CheckoutMetadataSealer,
    CheckoutMetadataVerifier,
    ProjectionSealError,
    StripeApiClient,
    StripeApiError,
    StripeCheckoutGateway,
    StripeCheckoutSessionRetriever,
    StripePriceResolver,
    signature_payload,
)


@dataclass
class RecordingTransport:
    responses: list[tuple[int, dict[str, object]]]
    requests: list[tuple[str, str, dict[str, str], str | None]] = field(default_factory=list)

    async def request(self, method, path, *, headers, body=None):
        self.requests.append((method, path, dict(headers), body))
        return self.responses.pop(0)


def stripe_price(
    *,
    lookup_key: str = "cr_test_template",
    active: bool = True,
    livemode: bool = False,
    product_active: bool = True,
    product_livemode: bool = False,
) -> dict[str, object]:
    return {
        "id": "price_test_template",
        "unit_amount": 2500,
        "currency": "aud",
        "recurring": None,
        "lookup_key": lookup_key,
        "active": active,
        "livemode": livemode,
        "type": "one_time",
        "billing_scheme": "per_unit",
        "custom_unit_amount": None,
        "product": {"active": product_active, "livemode": product_livemode},
    }


@dataclass(frozen=True)
class FixtureSigner:
    async def sign(self, payload: bytes) -> bytes:
        return hashlib.sha512(payload).digest()


@dataclass(frozen=True)
class EmptySigner:
    async def sign(self, _payload: bytes) -> bytes:
        return b""


@dataclass(frozen=True)
class ExpectedVerifier:
    expected_payload: bytes

    async def verify(self, payload: bytes, signature: bytes) -> bool:
        return payload == self.expected_payload and signature == bytes(64)


def invoice_contract_spec() -> CheckoutSpec:
    return CheckoutSpec(
        order_id="cr_order_invoice_contract",
        idempotency_key="cartray-checkout-v1:cr_order_invoice_contract",
        line_items=(("price_test_support_hours", 5), ("price_test_template", 2)),
        success_url="https://store.invalid/success?session_id={CHECKOUT_SESSION_ID}",
        cancel_url="https://store.invalid/cart?cancelled=1",
        metadata=projection_metadata(
            order_id="cr_order_invoice_contract",
            catalogue_version="sha256:catalogue",
            items=(CanonicalItem("TEST-SUPPORT-HOURS", 5), CanonicalItem("TEST-TEMPLATE", 2)),
            nonce="nonce-invoice-contract",
        ),
    )


def record_invoice_contract(spec: CheckoutSpec) -> RecordingTransport:
    transport = RecordingTransport([
        (200, {"id": "cs_test_contract", "url": "https://checkout.stripe.test/contract",
               "payment_intent": "pi_contract"}),
        (200, {"id": "cs_test_contract"}),
        (200, {"id": "pi_contract"}),
    ])
    gateway = StripeCheckoutGateway(
        StripeApiClient("rk_test_fixture", transport),
        CheckoutMetadataSealer("test", "test-key-1", FixtureSigner()),
    )
    asyncio.run(gateway.create_checkout(spec))
    return transport


def test_invoice_creation_off_preserves_legacy_request_bytes():
    spec = invoice_contract_spec()
    assert spec.invoice_creation_enabled is False
    default = record_invoice_contract(spec)
    explicit_off = record_invoice_contract(replace(spec, invoice_creation_enabled=False))

    # Literal legacy body pins encoding and ordering, not just parsed form values.
    assert default.requests[0][3] == (
        "mode=payment&success_url=https%3A%2F%2Fstore.invalid%2Fsuccess"
        "%3Fsession_id%3D%7BCHECKOUT_SESSION_ID%7D"
        "&cancel_url=https%3A%2F%2Fstore.invalid%2Fcart%3Fcancelled%3D1"
        "&allow_promotion_codes=true"
        "&line_items%5B0%5D%5Bprice%5D=price_test_support_hours"
        "&line_items%5B0%5D%5Bquantity%5D=5"
        "&line_items%5B1%5D%5Bprice%5D=price_test_template"
        "&line_items%5B1%5D%5Bquantity%5D=2"
    )
    assert explicit_off.requests == default.requests


def test_invoice_creation_on_adds_only_invoice_parameter_and_preserves_sealing():
    spec = invoice_contract_spec()
    off = record_invoice_contract(spec)
    on = record_invoice_contract(replace(spec, invoice_creation_enabled=True))
    retry = record_invoice_contract(replace(spec, invoice_creation_enabled=True))
    assert retry.requests == on.requests
    assert len(on.requests) == len(off.requests) == 3
    method, path, headers, off_body = off.requests[0]
    assert (method, path) == ("POST", "/v1/checkout/sessions")
    assert headers["Idempotency-Key"] == spec.idempotency_key
    assert on.requests[0] == (
        method, path, headers, off_body + "&invoice_creation%5Benabled%5D=true",
    )
    assert parse_qs(on.requests[0][3]) == {
        **parse_qs(off_body), "invoice_creation[enabled]": ["true"],
    }
    # Both signed metadata writes, their headers and their paths remain byte-identical.
    assert on.requests[1:] == off.requests[1:]
    sealed = asyncio.run(CheckoutMetadataSealer("test", "test-key-1", FixtureSigner()).seal(
        session_id="cs_test_contract", metadata=spec.metadata,
    ))
    expected_metadata = {f"metadata[{key}]": [value] for key, value in sealed.items()}
    assert parse_qs(on.requests[1][3]) == expected_metadata
    assert parse_qs(on.requests[2][3]) == expected_metadata
    assert spec.metadata == invoice_contract_spec().metadata


@pytest.mark.parametrize("value", [None, 0, 1, -1, 0.0, 1.0, "true", "false", "", [], {}])
def test_invoice_creation_rejects_non_bool_before_transport(value):
    transport = RecordingTransport([])
    gateway = StripeCheckoutGateway(
        StripeApiClient("rk_test_fixture", transport),
        CheckoutMetadataSealer("test", "test-key-1", FixtureSigner()),
    )
    with pytest.raises(CheckoutValidationError, match="invoice_creation_enabled must be a bool"):
        asyncio.run(gateway.create_checkout(replace(invoice_contract_spec(), invoice_creation_enabled=value)))
    assert transport.requests == []


@pytest.mark.parametrize("value", [False, True])
def test_invoice_creation_is_not_public_checkout_input(value):
    with pytest.raises(CheckoutValidationError, match="unsupported checkout fields"):
        CheckoutRequest.from_payload({
            "checkout_request_id": "invoice-contract",
            "manifest_version": "sha256:" + "a" * 64,
            "items": [{"product_key": "TEST-TEMPLATE", "quantity": 2}],
            "invoice_creation_enabled": value,
        })


def test_metadata_sealing_rejects_an_upstream_failure_without_a_checkout_redirect():
    metadata = projection_metadata(
        order_id="cr_order_123",
        catalogue_version="sha256:catalogue",
        items=(CanonicalItem("TEST-TEMPLATE", 1),),
        nonce="nonce-123",
    )
    sealer = CheckoutMetadataSealer(environment="test", key_id="test-key-1", signer=EmptySigner())

    with pytest.raises(ProjectionSealError, match="64-byte"):
        asyncio.run(sealer.seal(session_id="cs_test_123", metadata=metadata))


def test_metadata_verification_rejects_unknown_cart_ray_fields():
    metadata = projection_metadata(
        order_id="cr_order_123",
        catalogue_version="sha256:catalogue",
        items=(CanonicalItem("TEST-TEMPLATE", 1),),
        nonce="nonce-123",
    )
    metadata["cr_kid"] = "fixture-key"
    payload = signature_payload(session_id="cs_test_123", environment="test", metadata=metadata)
    metadata["cr_signature"] = base64.urlsafe_b64encode(bytes(64)).rstrip(b"=").decode()
    verifier = CheckoutMetadataVerifier("test", {"fixture-key": ExpectedVerifier(payload)})

    assert asyncio.run(verifier.verify(session_id="cs_test_123", metadata=metadata)) == (
        CanonicalItem("TEST-TEMPLATE", 1),
    )
    with_unknown_field = {**metadata, "cr_unexpected": "nope"}
    with pytest.raises(ProjectionSealError, match="unknown"):
        asyncio.run(verifier.verify(session_id="cs_test_123", metadata=with_unknown_field))


def test_metadata_verification_rejects_a_signed_noncanonical_rechunking():
    metadata = projection_metadata(
        order_id="cr_order_123",
        catalogue_version="sha256:catalogue",
        items=(CanonicalItem("TEST-BUNDLE", 1), CanonicalItem("TEST-TEMPLATE", 1)),
        nonce="nonce-123",
    )
    metadata["cr_kid"] = "fixture-key"
    payload = signature_payload(session_id="cs_test_123", environment="test", metadata=metadata)
    metadata["cr_signature"] = base64.urlsafe_b64encode(bytes(64)).rstrip(b"=").decode()
    rechunked = {
        **metadata,
        "cr_chunk_count": "2",
        "cr_items_01": "TEST-BUNDLE:1",
        "cr_items_02": "TEST-TEMPLATE:1",
    }
    verifier = CheckoutMetadataVerifier("test", {"fixture-key": ExpectedVerifier(payload)})

    with pytest.raises(ProjectionSealError, match="non-canonical"):
        asyncio.run(verifier.verify(session_id="cs_test_123", metadata=rechunked))


def test_stripe_checkout_is_sealed_after_session_creation_and_before_redirect():
    transport = RecordingTransport(
        [
            (
                200,
                {
                    "id": "cs_test_123",
                    "url": "https://checkout.stripe.test/c/pay/cs_test_123",
                    "payment_intent": "pi_123",
                },
            ),
            (200, {"id": "cs_test_123"}),
            (200, {"id": "pi_123"}),
        ]
    )
    metadata = projection_metadata(
        order_id="cr_order_123",
        catalogue_version="sha256:catalogue",
        items=(CanonicalItem("TEST-SUPPORT-HOURS", 5),),
        nonce="nonce-123",
    )
    gateway = StripeCheckoutGateway(
        StripeApiClient("rk_test_fixture", transport),
        CheckoutMetadataSealer(environment="test", key_id="test-key-1", signer=FixtureSigner()),
    )
    redirect = asyncio.run(
        gateway.create_checkout(
            CheckoutSpec(
                order_id="cr_order_123",
                idempotency_key="cartray-checkout-v1:cr_order_123",
                line_items=(("price_test_support_hours", 5),),
                success_url="https://store.invalid/success",
                cancel_url="https://store.invalid/cancel",
                metadata=metadata,
            )
        )
    )

    assert redirect.session_id == "cs_test_123"
    assert [request[1] for request in transport.requests] == [
        "/v1/checkout/sessions",
        "/v1/checkout/sessions/cs_test_123",
        "/v1/payment_intents/pi_123",
    ]
    created_form = parse_qs(transport.requests[0][3] or "")
    assert created_form["success_url"] == ["https://store.invalid/success"]
    assert created_form["cancel_url"] == ["https://store.invalid/cancel"]
    assert not any(key.startswith("metadata[") for key in created_form)
    assert created_form["line_items[0][price]"] == ["price_test_support_hours"]
    assert created_form["line_items[0][quantity]"] == ["5"]
    assert created_form["allow_promotion_codes"] == ["true"]
    assert transport.requests[0][2]["Idempotency-Key"] == "cartray-checkout-v1:cr_order_123"

    session_metadata = parse_qs(transport.requests[1][3] or "")
    payment_intent_metadata = parse_qs(transport.requests[2][3] or "")
    assert session_metadata == payment_intent_metadata
    assert session_metadata["metadata[cr_items_01]"] == ["TEST-SUPPORT-HOURS:5"]
    assert session_metadata["metadata[cr_kid]"] == ["test-key-1"]
    assert session_metadata["metadata[cr_signature]"][0]


def test_stripe_checkout_keeps_session_metadata_canonical_when_no_payment_intent_exists():
    transport = RecordingTransport(
        [
            (
                200,
                {
                    "id": "cs_test_free",
                    "url": "https://checkout.stripe.test/c/pay/cs_test_free",
                    "payment_intent": None,
                },
            ),
            (200, {"id": "cs_test_free"}),
        ]
    )
    metadata = projection_metadata(
        order_id="cr_order_free",
        catalogue_version="sha256:catalogue",
        items=(CanonicalItem("TEST-FREE", 1),),
        nonce="nonce-free",
    )
    gateway = StripeCheckoutGateway(
        StripeApiClient("rk_test_fixture", transport),
        CheckoutMetadataSealer(environment="test", key_id="test-key-1", signer=FixtureSigner()),
    )

    redirect = asyncio.run(
        gateway.create_checkout(
            CheckoutSpec(
                order_id="cr_order_free",
                idempotency_key="cartray-checkout-v1:cr_order_free",
                line_items=(("price_test_free", 1),),
                success_url="https://store.invalid/success",
                cancel_url="https://store.invalid/cancel",
                metadata=metadata,
            )
        )
    )

    assert redirect.session_id == "cs_test_free"
    assert [request[1] for request in transport.requests] == [
        "/v1/checkout/sessions",
        "/v1/checkout/sessions/cs_test_free",
    ]
    assert {request[2]["Stripe-Version"] for request in transport.requests} == {STRIPE_API_VERSION}
    session_metadata = parse_qs(transport.requests[1][3] or "")
    assert session_metadata["metadata[cr_order_id]"] == ["cr_order_free"]
    assert session_metadata["metadata[cr_signature]"][0]


def test_failed_session_metadata_update_never_exposes_a_checkout_redirect():
    transport = RecordingTransport(
        [
            (200, {"id": "cs_test_unsealed", "url": "https://checkout.stripe.test/c/pay/cs_test_unsealed"}),
            (503, {"error": "temporary test failure"}),
        ]
    )
    gateway = StripeCheckoutGateway(
        StripeApiClient("rk_test_fixture", transport),
        CheckoutMetadataSealer("test", "test-key-1", FixtureSigner()),
    )
    spec = CheckoutSpec(
        order_id="cr_order_unsealed",
        idempotency_key="cartray-checkout-v1:cr_order_unsealed",
        line_items=(("price_test_free", 1),),
        success_url="https://store.invalid/success",
        cancel_url="https://store.invalid/cancel",
        metadata=projection_metadata(
            order_id="cr_order_unsealed",
            catalogue_version="sha256:catalogue",
            items=(CanonicalItem("TEST-FREE", 1),),
            nonce="nonce-unsealed",
        ),
    )

    with pytest.raises(StripeApiError, match="failed"):
        asyncio.run(gateway.create_checkout(spec))
    assert [request[1] for request in transport.requests] == [
        "/v1/checkout/sessions",
        "/v1/checkout/sessions/cs_test_unsealed",
    ]


def test_stripe_price_resolver_requires_one_active_one_off_price():
    transport = RecordingTransport([(200, {"data": [stripe_price()]})])
    resolver = StripePriceResolver(StripeApiClient("rk_test_fixture", transport))

    price = asyncio.run(resolver.resolve("cr_test_template"))

    assert price.stripe_price_id == "price_test_template"
    assert transport.requests[0][1] == "/v1/prices?active=true&lookup_keys%5B%5D=cr_test_template&limit=2"


def test_checkout_stripe_call_budget_and_idempotent_retry(fixture_catalogue):
    from dataclasses import replace
    from pathlib import Path

    from cartray.catalogue import FixturePriceResolver
    from cartray.catalogue_bundle import build_runtime_catalogue
    from cartray.checkout import CheckoutService
    from cartray.compiled_catalogue import COMPILED_CATALOGUE
    from cartray.models import CheckoutRequest
    from cartray.store import SqliteOrderStore

    prices = FixturePriceResolver.from_json(Path(__file__).parents[1] / "fixtures/price-resolutions.json").prices
    def price_responses():
        result = []
        for source in COMPILED_CATALOGUE.catalogue_sources:
            price = prices[source.stripe_lookup_key]
            value = stripe_price(lookup_key=source.stripe_lookup_key)
            value.update(id=price.stripe_price_id, unit_amount=price.amount_minor, currency=price.currency)
            result.append((200, {"data": [value]}))
        return result

    transport = RecordingTransport(price_responses() + [
        (200, {"id": "cs_test_budget", "url": "https://checkout.stripe.test/c/pay/cs_test_budget",
               "payment_intent": "pi_budget"}),
        (200, {"id": "cs_test_budget"}), (200, {"id": "pi_budget"}),
    ] + price_responses())
    client = StripeApiClient("rk_test_fixture", transport)
    locked = replace(COMPILED_CATALOGUE, expected_catalogue_version=fixture_catalogue.version)
    store = SqliteOrderStore.in_memory()
    gateway = StripeCheckoutGateway(client, CheckoutMetadataSealer("test", "test-key-1", FixtureSigner()))
    request = CheckoutRequest("budget-request", fixture_catalogue.version, (CanonicalItem("TEST-TEMPLATE", 1),))

    async def execute():
        catalogue = await build_runtime_catalogue(locked, StripePriceResolver(client))
        return await CheckoutService(catalogue, store, gateway).checkout(request)

    first = asyncio.run(execute())
    first_calls = list(transport.requests)
    assert asyncio.run(execute()) == first
    count = len(COMPILED_CATALOGUE.catalogue_sources)
    assert count == 4
    assert [call[0] for call in first_calls] == ["GET"] * count + ["POST"] * 3
    assert [call[0] for call in transport.requests[len(first_calls):]] == ["GET"] * count


def test_stripe_api_version_pin_cannot_be_overridden_by_a_request_caller():
    assert STRIPE_API_VERSION == "2025-09-30.clover"

    transport = RecordingTransport([(200, {})])
    client = StripeApiClient("rk_test_fixture", transport)

    assert asyncio.run(client._request("GET", "/v1/test", headers={"Stripe-Version": "2020-08-27"})) == {}
    assert transport.requests[0][2]["Stripe-Version"] == STRIPE_API_VERSION


@pytest.mark.parametrize(
    "prices",
    [[], [stripe_price()] * 2],
)
def test_stripe_price_resolver_rejects_missing_or_ambiguous_lookup_keys(prices):
    resolver = StripePriceResolver(StripeApiClient("rk_test_fixture", RecordingTransport([(200, {"data": prices})])))

    with pytest.raises(CatalogueValidationError, match="exactly one"):
        asyncio.run(resolver.resolve("cr_test_missing"))


def test_checkout_session_retrieval_reconciles_every_line_item_page():
    transport = RecordingTransport(
        [
            (
                200,
                {
                    "id": "cs_test_retrieve",
                    "livemode": False,
                    "mode": "payment",
                    "status": "complete",
                    "payment_status": "paid",
                    "amount_total": 7500,
                    "currency": "aud",
                    "metadata": {"cr_order_id": "cr_order_123"},
                },
            ),
            (
                200,
                {
                    "data": [
                        {
                            "id": "li_one",
                            "quantity": 1,
                            "price": {"id": "price_one", "unit_amount": 2500, "currency": "aud"},
                        }
                    ],
                    "has_more": True,
                },
            ),
            (
                200,
                {
                    "data": [
                        {
                            "id": "li_two",
                            "quantity": 5,
                            "price": {"id": "price_two", "unit_amount": 1000, "currency": "aud"},
                        }
                    ],
                    "has_more": False,
                },
            ),
        ]
    )

    session = asyncio.run(
        StripeCheckoutSessionRetriever(StripeApiClient("rk_test_fixture", transport)).retrieve("cs_test_retrieve")
    )

    assert [(item.price_id, item.quantity) for item in session.line_items] == [
        ("price_one", 1),
        ("price_two", 5),
    ]
    assert transport.requests[-1][1].endswith("line_items?limit=100&starting_after=li_one")


def test_checkout_session_retrieval_rejects_duplicate_line_ids_in_one_page():
    transport = RecordingTransport(
        [
            (
                200,
                {
                    "id": "cs_test_duplicates",
                    "livemode": False,
                    "mode": "payment",
                    "status": "complete",
                    "payment_status": "paid",
                    "amount_total": 5000,
                    "currency": "aud",
                    "metadata": {},
                },
            ),
            (
                200,
                {
                    "data": [
                        {
                            "id": "li_duplicate",
                            "quantity": 1,
                            "price": {"id": "price_one", "unit_amount": 2500, "currency": "aud"},
                        },
                        {
                            "id": "li_duplicate",
                            "quantity": 1,
                            "price": {"id": "price_two", "unit_amount": 2500, "currency": "aud"},
                        },
                    ],
                    "has_more": False,
                },
            ),
        ]
    )

    with pytest.raises(StripeApiError, match="duplicates"):
        asyncio.run(
            StripeCheckoutSessionRetriever(StripeApiClient("rk_test_fixture", transport)).retrieve("cs_test_duplicates")
        )
