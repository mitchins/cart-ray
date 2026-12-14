"""Frozen invoice contracts, exercised without Stripe or other network access."""

import json
import sqlite3
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs

import pytest
from kinglet import TestClient
from test_invoice_policy import RecordingGateway, request_for, run
from test_invoice_policy import backend as backend
from test_stripe import FixtureSigner, RecordingTransport, invoice_contract_spec, stripe_price

from cartray.checkout import CheckoutService
from cartray.errors import CatalogueValidationError, CheckoutInProgress, CheckoutValidationError
from cartray.invoice_policy import InvoicePolicy
from cartray.stripe import (
    CheckoutMetadataSealer,
    StripeApiClient,
    StripeCheckoutGateway,
    StripePriceResolver,
    _checkout_session_form,
)

POLICY = {
    "seller_name": "Example Supplier Pty Ltd",
    "tax_id_label": "ABN",
    "tax_id_value": "12 345 678 901",
    "tax_rate_id": "txr_testGST",
    "tax_country": "AU",
    "tax_percentage": "10",
    "currency": "aud",
    "footer": "All prices include GST.",
}


def policy(**changes):
    return InvoicePolicy.from_dict(POLICY | changes)


def invoice_spec():
    return replace(invoice_contract_spec(), invoice_creation_enabled=True, invoice_policy_json=policy().to_json())


def rate(**changes):
    return {"id": POLICY["tax_rate_id"], "livemode": False, "active": True,
            "inclusive": True, "country": "AU", "percentage": 10} | changes


def price(price_id, **changes):
    return {"id": price_id, "livemode": False, "active": True,
            "unit_amount": 1000, "tax_behavior": "inclusive", "currency": "aud"} | changes


def gateway_for(responses):
    transport = RecordingTransport([(200, response) for response in responses])
    gateway = StripeCheckoutGateway(StripeApiClient("rk_test_fixture", transport),
                                    CheckoutMetadataSealer("test", "test-key-1", FixtureSigner()))
    return gateway, transport


def test_policy_roundtrip_is_strict_canonical_and_frozen():
    original = policy()
    assert original.to_dict() == POLICY
    assert all(isinstance(value, str) for value in original.to_dict().values())
    assert original.to_json() == json.dumps(POLICY, sort_keys=True, separators=(",", ":"))
    assert InvoicePolicy.from_json(original.to_json()) == original
    assert InvoicePolicy.from_json(json.dumps(dict(reversed(list(POLICY.items()))))) == original
    with pytest.raises(FrozenInstanceError):
        original.footer = "Changed"
    detached = original.to_dict()
    detached["seller_name"] = "Changed"
    assert original.seller_name == POLICY["seller_name"]


@pytest.mark.parametrize("value", [None, [], "{}", {}, POLICY | {"extra": "value"},
                                  {key: value for key, value in POLICY.items() if key != "footer"}])
def test_policy_requires_exact_dictionary_fields(value):
    with pytest.raises(CheckoutValidationError):
        InvoicePolicy.from_dict(value)


@pytest.mark.parametrize("field", list(POLICY))
@pytest.mark.parametrize("value", [None, True, 10, 10.0, [], {}])
def test_every_policy_field_must_be_a_string(field, value):
    with pytest.raises(CheckoutValidationError):
        policy(**{field: value})


@pytest.mark.parametrize(("field", "limit"), [
    ("seller_name", 140), ("tax_id_label", 30), ("tax_id_value", 140), ("footer", 500),
])
def test_text_bounds_and_control_characters(field, limit):
    assert getattr(policy(**{field: "x" * limit}), field) == "x" * limit
    for invalid in ("", " x", "x ", "x" * (limit + 1), "x\ny", "x\ty", "x\x00y", "x\x7fy"):
        with pytest.raises(CheckoutValidationError):
            policy(**{field: invalid})


@pytest.mark.parametrize(("field", "values"), [
    ("tax_rate_id", ["", "txr_", "price_123", "txr_a-b", "txr_" + "x" * 101]),
    ("tax_country", ["au", "AUS", "A1", " AU", "A\n"]),
    ("currency", ["AUD", "au", "a1d", "-aud", " aud"]),
    ("tax_percentage", ["0", "-10", "+10", "101", "NaN", "Infinity", "-Infinity", "1e1",
                        "01", ".1", "10.", "10.00001", " 10", "10\n"]),
])
def test_policy_rejects_invalid_identifiers_and_percentages(field, values):
    for value in values:
        with pytest.raises(CheckoutValidationError):
            policy(**{field: value})


@pytest.mark.parametrize("value", ["0.0001", "10.0000", "100"])
def test_percentage_valid_boundaries(value):
    assert policy(tax_percentage=value).tax_percentage == value


@pytest.mark.parametrize("value", [None, {}, b"{}", "", "{", "[]", "null", "true", "NaN",
                                  " " * 4097, json.dumps(POLICY)[:-1] + ',"footer":"duplicate"}',
                                  json.dumps(POLICY).replace('"10"', 'NaN'),
                                  json.dumps(POLICY).replace('"10"', 'Infinity'),
                                  "[" * 1500 + "0" + "]" * 1500])
def test_policy_rejects_malformed_json_and_duplicate_fields(value):
    with pytest.raises(CheckoutValidationError):
        InvoicePolicy.from_json(value)


def test_policy_verifies_rate_and_every_price_directly():
    spec = invoice_spec()
    gateway, transport = gateway_for([
        rate(percentage="10.0000"), *(price(pid) for pid, _ in spec.line_items),
    ])
    run(policy().verify_provider(gateway.client, spec.line_items))
    assert [(method, path) for method, path, _, _ in transport.requests] == [
        ("GET", "/v1/tax_rates/txr_testGST"),
        *(("GET", f"/v1/prices/{pid}") for pid, _ in spec.line_items),
    ]


def test_gateway_only_posts_frozen_invoice_without_mutable_provider_validation():
    spec = invoice_spec()
    gateway, transport = gateway_for([
        {"id": "cs_test_invoice", "url": "https://checkout.invalid/invoice"}, {"id": "cs_test_invoice"},
    ])
    run(gateway.create_checkout(spec))
    assert [(method, path) for method, path, _, _ in transport.requests] == [
        ("POST", "/v1/checkout/sessions"), ("POST", "/v1/checkout/sessions/cs_test_invoice"),
    ]
    _, _, headers, body = transport.requests[0]
    assert headers["Idempotency-Key"] == spec.idempotency_key
    prefix = "invoice_creation[invoice_data]"
    expected = _checkout_session_form(invoice_contract_spec()) | {
        "invoice_creation[enabled]": "true", "billing_address_collection": "required",
        "customer_creation": "always",
        f"{prefix}[custom_fields][0][name]": "Supplier",
        f"{prefix}[custom_fields][0][value]": POLICY["seller_name"],
        f"{prefix}[custom_fields][1][name]": "ABN",
        f"{prefix}[custom_fields][1][value]": POLICY["tax_id_value"],
        f"{prefix}[footer]": POLICY["footer"],
        f"{prefix}[rendering_options][amount_tax_display]": "include_inclusive_tax",
        "line_items[0][tax_rates][0]": "txr_testGST", "line_items[1][tax_rates][0]": "txr_testGST",
    }
    assert parse_qs(body) == {key: [value] for key, value in expected.items()}


@pytest.mark.parametrize("changes", [
    {"id": "txr_other"}, {"livemode": True}, {"livemode": 0}, {"active": False}, {"active": 1},
    {"inclusive": False}, {"inclusive": 1}, {"country": "NZ"}, {"country": None},
    {"percentage": 15}, {"percentage": -10}, {"percentage": None}, {"percentage": True},
    {"percentage": "NaN"}, {"percentage": "Infinity"}, {"percentage": "bad"},
])
def test_policy_preflight_rejects_unqualified_rate_without_post(changes):
    gateway, transport = gateway_for([rate(**changes)])
    with pytest.raises(CheckoutValidationError):
        run(policy().verify_provider(gateway.client, invoice_spec().line_items))
    assert [(method, path) for method, path, _, _ in transport.requests] == [
        ("GET", "/v1/tax_rates/txr_testGST"),
    ]


@pytest.mark.parametrize("changes", [
    {"id": "price_other"}, {"livemode": True}, {"livemode": 0}, {"currency": "usd"},
    {"currency": "AUD"}, {"currency": None}, {"currency": -1},
    {"tax_behavior": "exclusive"}, {"tax_behavior": "unspecified"}, {"tax_behavior": None},
    {"unit_amount": -1}, {"unit_amount": True}, {"unit_amount": False}, {"unit_amount": None},
    {"unit_amount": "0"}, {"unit_amount": 0.0}, {"unit_amount": 1000.0},
])
@pytest.mark.parametrize("index", [0, 1])
def test_policy_preflight_rejects_every_unqualified_price_without_post(changes, index):
    spec = invoice_spec()
    prices = [price(pid, **(changes if position == index else {}))
              for position, (pid, _) in enumerate(spec.line_items)]
    gateway, transport = gateway_for([rate(), *prices])
    with pytest.raises(CheckoutValidationError):
        run(policy().verify_provider(gateway.client, spec.line_items))
    assert all(method == "GET" for method, _, _, _ in transport.requests)
    assert transport.requests[-1][1] == f"/v1/prices/{spec.line_items[index][0]}"


@pytest.mark.parametrize("free_index", [0, 1])
def test_policy_preflight_accepts_mixed_paid_inclusive_and_free_unspecified(free_index):
    spec = invoice_spec()
    prices = [price(pid, unit_amount=0, tax_behavior="unspecified") if index == free_index else price(pid)
              for index, (pid, _) in enumerate(spec.line_items)]
    gateway, transport = gateway_for([rate(), *prices])
    run(policy().verify_provider(gateway.client, spec.line_items))
    assert [(method, path) for method, path, _, _ in transport.requests] == [
        ("GET", "/v1/tax_rates/txr_testGST"),
        *(("GET", f"/v1/prices/{pid}") for pid, _ in spec.line_items),
    ]


@pytest.mark.parametrize("changes", [{"livemode": True}, {"livemode": 0}, {"currency": "usd"}])
def test_zero_amount_still_requires_test_mode_and_policy_currency(changes):
    spec = invoice_spec()
    gateway, transport = gateway_for([
        rate(), price(spec.line_items[0][0], unit_amount=0, tax_behavior="unspecified", **changes),
    ])
    with pytest.raises(CheckoutValidationError):
        run(policy().verify_provider(gateway.client, spec.line_items))
    assert len(transport.requests) == 2
    assert all(method == "GET" for method, _, _, _ in transport.requests)


def test_policy_preflight_rejects_missing_unit_amount():
    spec = invoice_spec()
    incomplete = price(spec.line_items[0][0])
    del incomplete["unit_amount"]
    gateway, transport = gateway_for([rate(), incomplete])
    with pytest.raises(CheckoutValidationError):
        run(policy().verify_provider(gateway.client, spec.line_items))
    assert len(transport.requests) == 2


@pytest.mark.parametrize("current", [None, policy(seller_name="Changed seller", tax_rate_id="txr_changed",
                                              tax_percentage="15", currency="nzd", footer="Changed footer")])
def test_lost_response_retry_uses_full_persisted_snapshot(backend, fixture_catalogue, current):
    gateway = RecordingGateway(fail_once=True)
    preflight = AsyncMock()
    service = CheckoutService(fixture_catalogue, backend.store, gateway, invoice_policy=policy(),
                              invoice_preflight=preflight)
    request = request_for(fixture_catalogue)
    with pytest.raises(OSError, match="response was lost"):
        run(service.checkout(request))
    first = gateway.requests[0]
    preflight.assert_awaited_once_with(policy(), first.line_items)
    assert first.invoice_policy_json == policy().to_json()
    assert first.invoice_creation_enabled is True
    stored = run(backend.store.load_order(first.order_id))
    assert stored.invoice_policy_json == first.invoice_policy_json
    assert run(backend.store.find_order_by_request(request.checkout_request_id, stored.request_fingerprint)) == stored
    row = backend.conn.execute("SELECT invoice_creation_enabled, invoice_policy_json FROM orders").fetchone()
    assert tuple(row) == (1, first.invoice_policy_json)
    unavailable = AsyncMock(side_effect=CheckoutValidationError("current rate is archived"))
    changed = replace(service, invoice_policy=current, invoice_preflight=unavailable)
    backend.clock[0] = 159
    with pytest.raises(CheckoutInProgress):
        run(changed.checkout(request))
    backend.clock[0] = 160
    redirect = run(changed.checkout(request))
    assert gateway.requests == [first, first]
    assert gateway.forms[0] == gateway.forms[1]
    assert run(changed.checkout(request)) == redirect
    assert len(gateway.requests) == 2
    unavailable.assert_not_awaited()
    preflight.assert_awaited_once()
    run(replace(changed, invoice_preflight=AsyncMock()).checkout(
        replace(request, checkout_request_id="fresh-snapshot")))
    assert gateway.requests[-1].invoice_policy_json == (current.to_json() if current else None)


def test_old_off_retry_ignores_current_on_policy_with_failing_preflight(backend, fixture_catalogue):
    gateway = RecordingGateway(fail_once=True)
    service = CheckoutService(fixture_catalogue, backend.store, gateway)
    request = request_for(fixture_catalogue)
    with pytest.raises(OSError, match="response was lost"):
        run(service.checkout(request))
    first = gateway.requests[0]
    preflight = AsyncMock(side_effect=CheckoutValidationError("current rate is archived"))
    changed = replace(service, invoice_policy=policy(), invoice_preflight=preflight)
    backend.clock[0] = 160
    redirect = run(changed.checkout(request))
    assert run(changed.checkout(request)) == redirect
    preflight.assert_not_awaited()
    assert gateway.requests == [first, first]
    assert gateway.forms[0] == gateway.forms[1]
    assert first.invoice_policy_json is None
    assert first.invoice_creation_enabled is False
    before = backend.conn.total_changes
    with pytest.raises(CheckoutValidationError, match="archived"):
        run(changed.checkout(replace(request, checkout_request_id="new-invalid-policy")))
    preflight.assert_awaited_once()
    assert preflight.await_args.args[0] == policy()
    assert preflight.await_args.args[1] == first.line_items
    assert backend.conn.total_changes == before
    assert gateway.requests == [first, first]


def test_insert_race_reloads_winners_full_policy(backend, fixture_catalogue, monkeypatch):
    gateway = RecordingGateway()
    service = CheckoutService(fixture_catalogue, backend.store, gateway, invoice_policy=policy())
    request = request_for(fixture_catalogue)
    winner = service._reconstruct_order(request)
    run(backend.store.start_or_load(winner, nonce="winner-nonce", now=0))
    loser = replace(service, invoice_policy=policy(seller_name="Losing candidate", tax_rate_id="txr_loser"))
    # Simulate the store returning a concurrent winner after the service's stale read.
    monkeypatch.setattr(backend.store, "find_order_by_request", AsyncMock(return_value=None))
    original = backend.store.start_or_load
    candidates = []

    async def capture(candidate, **kwargs):
        candidates.append(candidate)
        return await original(candidate, **kwargs)

    load = AsyncMock(wraps=backend.store.load_order)
    monkeypatch.setattr(backend.store, "start_or_load", capture)
    monkeypatch.setattr(backend.store, "load_order", load)
    run(loser.checkout(request))
    assert candidates[0].order_id != winner.order_id
    assert candidates[0].invoice_policy_json != winner.invoice_policy_json
    load.assert_awaited_with(winner.order_id)
    assert gateway.requests[0].order_id == winner.order_id
    assert gateway.requests[0].invoice_policy_json == winner.invoice_policy_json
    assert gateway.requests[0].metadata["cr_nonce"] == "winner-nonce"
    assert backend.conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 1


@pytest.mark.parametrize("field", ["invoice_policy_json", "invoice_creation_enabled"])
def test_snapshot_cannot_be_mutated(backend, fixture_catalogue, field):
    service = CheckoutService(fixture_catalogue, backend.store, RecordingGateway(), invoice_policy=policy())
    run(service.checkout(request_for(fixture_catalogue)))
    replacement = policy(footer="Replacement").to_json() if field == "invoice_policy_json" else 0
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        backend.conn.execute(f"UPDATE orders SET {field}=?", (replacement,))
    loaded = run(backend.store.load_order(service.gateway.requests[0].order_id))
    assert loaded.invoice_policy_json == policy().to_json()


@pytest.mark.parametrize(("enabled", "snapshot"), [(0, policy().to_json()), (1, "{bad JSON")])
def test_database_enforces_json_and_enabled_consistency(backend, enabled, snapshot):
    with pytest.raises(sqlite3.IntegrityError):
        backend.conn.execute(
            "INSERT INTO orders (order_id,checkout_request_id,request_fingerprint,manifest_version,"
            "items_digest,currency,subtotal_minor,created_at,invoice_creation_enabled,invoice_policy_json) "
            "VALUES ('bad','bad','fp','v1','digest','aud',100,1,?,?)", (enabled, snapshot),
        )
    assert backend.conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0


def test_free_checkout_preserves_old_form_without_invoice_or_billing(backend, fixture_catalogue, monkeypatch):
    original = fixture_catalogue.product("TEST-TEMPLATE")
    free = replace(original, price=replace(original.price, amount_minor=0))
    monkeypatch.setattr(type(fixture_catalogue), "product", lambda self, key: free)
    gateway = RecordingGateway()
    preflight = AsyncMock(side_effect=AssertionError("free orders must not preflight invoice policy"))
    service = CheckoutService(fixture_catalogue, backend.store, gateway, invoice_policy=policy(),
                              invoice_preflight=preflight)
    run(service.checkout(request_for(fixture_catalogue)))
    preflight.assert_not_awaited()
    spec = gateway.requests[0]
    assert spec.invoice_creation_enabled is False
    assert spec.invoice_policy_json is None
    assert _checkout_session_form(spec) == _checkout_session_form(
        replace(spec, invoice_creation_enabled=False, invoice_policy_json=None))
    assert not any("invoice" in key or "billing" in key for key in _checkout_session_form(spec))
    assert "customer_creation" not in _checkout_session_form(spec)
    stored = run(backend.store.load_order(spec.order_id))
    assert stored.subtotal_minor == 0
    assert stored.invoice_policy_json is None


@pytest.mark.parametrize("value", [False, True, {}, POLICY, "{}"])
@pytest.mark.parametrize("stage", ["init", "checkout"])
def test_service_rejects_non_policy_objects_before_writes(backend, fixture_catalogue, value, stage):
    gateway = RecordingGateway()
    before = backend.conn.total_changes
    with pytest.raises(CheckoutValidationError, match="invoice_policy"):
        if stage == "init":
            CheckoutService(fixture_catalogue, backend.store, gateway, invoice_policy=value)
        else:
            service = CheckoutService(fixture_catalogue, backend.store, gateway)
            service.invoice_policy = value
            run(service.checkout(request_for(fixture_catalogue)))
    assert backend.conn.total_changes == before
    assert gateway.requests == []


@pytest.mark.parametrize("value", ["", "{}", "{bad", json.dumps(POLICY | {"currency": "AUD"}),
                                  "[" * 1500 + "0" + "]" * 1500])
def test_malformed_environment_policy_rejected_before_provider_or_catalogue(monkeypatch, value):
    from cartray import worker

    client = Mock(side_effect=AssertionError("provider must not be constructed"))
    catalogue = AsyncMock(side_effect=AssertionError("catalogue must not be resolved"))
    monkeypatch.setattr(worker, "_stripe_client", client)
    monkeypatch.setattr(worker, "build_runtime_catalogue", catalogue)
    with pytest.raises(RuntimeError, match="^invoice configuration unavailable$") as caught:
        run(worker.checkout_service_from_environment(SimpleNamespace(CARTRAY_INVOICE_POLICY=value)))
    assert isinstance(caught.value.__cause__, CheckoutValidationError)
    client.assert_not_called()
    catalogue.assert_not_awaited()


@pytest.mark.parametrize("changes", [
    {"livemode": True}, {"livemode": None}, {"livemode": 0},
    {"tax_behavior": "exclusive"}, {"tax_behavior": "unspecified"}, {"tax_behavior": None},
    {"currency": "usd"}, {"currency": "AUD"}, {"unit_amount": -1},
])
def test_configured_resolver_rejects_unqualified_price_in_existing_response(changes):
    payload = stripe_price() | {"tax_behavior": "inclusive"} | changes
    transport = RecordingTransport([(200, {"data": [payload]})])
    resolver = StripePriceResolver(StripeApiClient("rk_test_fixture", transport), policy())
    with pytest.raises(CatalogueValidationError):
        run(resolver.resolve("cr_test_template"))
    assert len(transport.requests) == 1
    assert transport.requests[0][0:2] == (
        "GET", "/v1/prices?active=true&lookup_keys%5B%5D=cr_test_template&limit=2",
    )


@pytest.mark.parametrize(("amount", "tax_behavior"), [(2500, "inclusive"), (0, "unspecified")])
def test_configured_resolver_accepts_paid_inclusive_and_free_unspecified_without_extra_get(amount, tax_behavior):
    payload = stripe_price() | {"unit_amount": amount, "tax_behavior": tax_behavior}
    transport = RecordingTransport([(200, {"data": [payload]})])
    resolved = run(StripePriceResolver(StripeApiClient("rk_test_fixture", transport), policy())
                   .resolve("cr_test_template"))
    assert (resolved.amount_minor, resolved.currency) == (amount, "aud")
    assert len(transport.requests) == 1


@pytest.mark.parametrize("changes", [{"livemode": True}, {"currency": "usd"}])
def test_free_price_still_requires_test_mode_and_matching_currency(changes):
    payload = stripe_price() | {"unit_amount": 0, "tax_behavior": "unspecified"} | changes
    transport = RecordingTransport([(200, {"data": [payload]})])
    with pytest.raises(CatalogueValidationError):
        run(StripePriceResolver(StripeApiClient("rk_test_fixture", transport), policy())
            .resolve("cr_test_template"))
    assert len(transport.requests) == 1


def test_default_resolver_keeps_single_argument_legacy_contract():
    transport = RecordingTransport([(200, {"data": [stripe_price()]})])
    result = run(StripePriceResolver(StripeApiClient("rk_test_fixture", transport)).resolve("cr_test_template"))
    assert result.amount_minor == 2500
    assert len(transport.requests) == 1


def factory_environment(**changes):
    return SimpleNamespace(
        CARTRAY_ENVIRONMENT="test", CARTRAY_SUCCESS_URL="https://store.invalid/success",
        CARTRAY_CANCEL_URL="https://store.invalid/cart", CARTRAY_SIGNING_PRIVATE_KEY_PKCS8_B64="fixture",
        CARTRAY_SIGNING_KEY_ID="test-key-1", DB=object(), **changes,
    )


@pytest.mark.parametrize("configured", [False, True])
def test_factory_defers_provider_preflight_until_new_order(
    monkeypatch, fixture_catalogue, backend, configured,
):
    from cartray import worker

    product = fixture_catalogue.product("TEST-TEMPLATE")
    gateway, transport = gateway_for([rate(), price(product.price.stripe_price_id)] if configured else [])
    monkeypatch.setattr(worker, "_require_locked_catalogue", Mock())
    monkeypatch.setattr(worker, "_stripe_client", lambda env: gateway.client)
    monkeypatch.setattr(worker, "WorkersEd25519Signer", lambda key: FixtureSigner())
    store_factory = Mock(return_value=backend.store)
    monkeypatch.setattr(worker, "D1OrderStore", store_factory)

    async def build(compiled, resolver):
        assert resolver.client is gateway.client
        assert resolver.invoice_policy is None
        assert transport.requests == []
        store_factory.assert_not_called()
        return fixture_catalogue

    monkeypatch.setattr(worker, "build_runtime_catalogue", build)
    env = factory_environment(**({"CARTRAY_INVOICE_POLICY": policy().to_json()} if configured else {}))
    service = run(worker.checkout_service_from_environment(env))
    assert service.invoice_policy == (policy() if configured else None)
    assert service.store is backend.store
    store_factory.assert_called_once_with(env.DB)
    assert transport.requests == []
    assert backend.conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0
    assert callable(service.invoice_preflight) if configured else service.invoice_preflight is None
    service = replace(service, gateway=RecordingGateway())
    request = request_for(fixture_catalogue)
    run(service.checkout(request))
    assert [(method, path) for method, path, _, _ in transport.requests] == (
        [("GET", "/v1/tax_rates/txr_testGST"), ("GET", f"/v1/prices/{product.price.stripe_price_id}")]
        if configured else []
    )
    first_requests = list(transport.requests)
    run(service.checkout(request))
    assert transport.requests == first_requests


@pytest.mark.parametrize("changes", [{"active": False}, {"livemode": True}, {"inclusive": False},
                                   {"percentage": 15}, {"country": "NZ"}])
def test_new_candidate_preflight_rejects_invalid_rate_before_start_or_writes(
    backend, fixture_catalogue, monkeypatch, changes,
):
    provider, transport = gateway_for([rate(**changes)])
    gateway = RecordingGateway()

    async def preflight(snapshot, line_items):
        await snapshot.verify_provider(provider.client, line_items)

    service = CheckoutService(fixture_catalogue, backend.store, gateway, invoice_policy=policy(),
                              invoice_preflight=preflight)
    start = AsyncMock(wraps=backend.store.start_or_load)
    monkeypatch.setattr(backend.store, "start_or_load", start)
    before = backend.conn.total_changes
    with pytest.raises(CheckoutValidationError):
        run(service.checkout(request_for(fixture_catalogue)))
    start.assert_not_awaited()
    assert backend.conn.total_changes == before
    assert gateway.requests == []
    assert [(method, path) for method, path, _, _ in transport.requests] == [
        ("GET", "/v1/tax_rates/txr_testGST"),
    ]


@pytest.mark.parametrize("failure", ["configuration", "provider"])
def test_worker_invoice_failures_are_unavailable_not_public_validation_errors(
    backend, fixture_catalogue, monkeypatch, failure,
):
    from cartray import worker

    provider, transport = gateway_for([rate(active=False), rate(active=False)])
    monkeypatch.setattr(worker, "_require_locked_catalogue", Mock())
    monkeypatch.setattr(worker, "_stripe_client", lambda env: provider.client)
    monkeypatch.setattr(worker, "build_runtime_catalogue", AsyncMock(return_value=fixture_catalogue))
    monkeypatch.setattr(worker, "WorkersEd25519Signer", lambda key: FixtureSigner())
    monkeypatch.setattr(worker, "D1OrderStore", lambda db: backend.store)
    env = factory_environment(CARTRAY_INVOICE_POLICY="{bad" if failure == "configuration" else policy().to_json())
    before = backend.conn.total_changes
    with pytest.raises(RuntimeError, match=f"^invoice {failure if failure == 'configuration' else 'provider policy'}"
                       " unavailable$") as caught:
        service = run(worker.checkout_service_from_environment(env))
        run(service.checkout(request_for(fixture_catalogue)))
    assert isinstance(caught.value.__cause__, CheckoutValidationError)
    assert backend.conn.total_changes == before

    origin = "https://store.invalid"
    limiter = SimpleNamespace(limit=AsyncMock(return_value={"success": True}))
    http_env = vars(env) | {
        "CARTRAY_STOREFRONT_ORIGIN": origin,
        "CHECKOUT_RATE_LIMITER": limiter, "CHECKOUT_STORE_RATE_LIMITER": limiter,
    }
    factory = AsyncMock(wraps=worker.checkout_service_from_environment)
    client = TestClient(worker.create_app(factory), env=http_env)
    payload = {
        "checkout_request_id": "unavailable-invoice", "manifest_version": fixture_catalogue.version,
        "items": [{"product_key": "TEST-TEMPLATE", "quantity": 1}],
    }
    status, _, body = client.request("POST", "/checkout", json_data=payload, headers={
        "origin": origin, "cf-connecting-ip": "192.0.2.1",
        "content-length": str(len(json.dumps(payload).encode())),
    })
    factory.assert_awaited_once()
    assert status == 503
    assert json.loads(body) == {"error": "checkout unavailable"}
    assert backend.conn.total_changes == before
    assert all(method == "GET" for method, _, _, _ in transport.requests)
    assert len(transport.requests) == (0 if failure == "configuration" else 2)
