import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  addToCart,
  checkoutPayload,
  checkoutStatus,
  checkoutStatusDetails,
  cancelledCheckoutView,
  confirmedCheckoutView,
  consumePendingCheckout,
  createCheckoutAndStorePending,
  expiredCheckoutView,
  loadCatalogue,
  loadPendingCheckout,
  loadPersistedCart,
  matchingPendingCheckout,
  orderReferenceElement,
  persistCart,
  pollCheckoutStatus,
  pollCheckoutDetails,
  processCheckoutReturn,
  startCheckout,
  storePendingCheckout,
  successReturnPath,
  unconfirmedCheckoutView,
} from "../storefront/app.js";

function memoryStorage() {
  const values = new Map();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
}

test('runtime email admission boolean and private transient payload retry', async () => {
  const configuration = {checkoutEnabled:true, apiBaseUrl:'https://email.synthetic.invalid'};
  await loadCatalogue(configuration, async () => ({ok:true,json:async () => ({checkout_email_required:true})}));
  assert.equal(configuration.checkoutEmailRequired, true);
  const storage = memoryStorage();
  const payloads = [];
  const options = {configuration, catalogueVersion:'sha256:synthetic',cart:new Map([['TEST-FREE',1]]),
    revision:1,requestId:'email_synthetic_retry',storage,email:'buyer+tag@example.com',
    fetchImpl:async (_url, init) => {
      payloads.push(JSON.parse(init.body));
      throw new Error('ambiguous response');
    }};
  {
    await assert.rejects(createCheckoutAndStorePending(options));
    await assert.rejects(createCheckoutAndStorePending(options));
    assert.equal(payloads.length, 2);
    assert.equal(payloads[0].email, 'buyer+tag@example.com');
    assert.deepEqual(payloads[0], payloads[1]);
    await assert.rejects(createCheckoutAndStorePending({...options, email:'changed@example.com'}), /original email/);
    const saved = storage.getItem('cartray.browser-attempt.v1:https%3A%2F%2Femail.synthetic.invalid');
    assert.ok(saved);
    assert.ok(!saved.includes('buyer') && !saved.includes('email"'));
  }
});

test('native and GEL email fields are inline labelled and delegated without browser prompts', async () => {
  const native = await readFile(new URL('../storefront/app.js', import.meta.url), 'utf8');
  const gel = await readFile(new URL('../examples/gel-theme-pack/src/app.mjs', import.meta.url), 'utf8');
  const adapter = await readFile(new URL('../examples/gel-theme-pack/src/cartray-adapter.mjs', import.meta.url), 'utf8');
  for (const source of [native, gel]) {
    assert.ok(source.includes("textContent = 'Email address'") || source.includes("textContent='Email address'"));
    assert.ok(source.includes('reportValidity()'));
    assert.ok(!source.includes('prompt(') && !source.includes('prompt?.('));
  }
  assert.ok(adapter.includes('configuration:source,email,'));
});

const confirmedReceipt = { currency: "aud", items: [
  { product_key: "ORIGINAL-PURCHASE", quantity: 2, unit_amount_minor: 1250 },
  { product_key: "FREE-PURCHASE", quantity: 1, unit_amount_minor: 0 },
] };

test("receipt survives pending polling and is independent of a changed cart or absent storage", async () => {
  for (const storage of [memoryStorage(), null]) {
    const cart = new Map([["TEST-SUPPORT-HOURS", 4]]);
    if (storage) persistCart(storage, catalogue.version, cart, 9);
    const states = ["pending", "confirmed"];
    const fetchImpl = async () => ({ ok: true, json: async () => ({ state: states.shift(), receipt: confirmedReceipt }) });
    const result = await processCheckoutReturn({
      configuration: {}, sessionId: "cs_test_receipt", storage, catalogue, cart, revision: 9,
      poll: (...args) => pollCheckoutDetails(...args, fetchImpl, async () => {}),
    });
    assert.equal(result.state, "confirmed");
    assert.equal(result.cleared, false);
    assert.deepEqual(result.receipt, confirmedReceipt);
    assert.deepEqual([...cart], [["TEST-SUPPORT-HOURS", 4]]);
    const view = confirmedCheckoutView(false, result.receipt);
    assert.match(view.purchasedItems[0], /^Purchased item × 2 /);
    assert.match(view.purchasedItems[1], /^Purchased item × 1 /);
    assert.ok(view.purchasedItems.every(line => !line.includes("TEST-SUPPORT-HOURS")));
  }
});

test("status receipt is allowlisted and never exposed for non-confirmed states", async () => {
  const fetchResult = result => async () => ({ ok: true, json: async () => result });
  for (const state of ["pending", "expired"]) {
    assert.deepEqual(await checkoutStatusDetails({}, "cs_test_receipt", fetchResult({state, receipt: confirmedReceipt})), {state});
  }
  const receipt = {...confirmedReceipt, email: "private", download_token: "secret",
    items: confirmedReceipt.items.map(item => ({...item, fulfilment_resources: ["secret"]}))};
  assert.deepEqual(await checkoutStatusDetails({}, "cs_test_receipt", fetchResult({state: "confirmed", receipt})),
    {state: "confirmed", receipt: confirmedReceipt});
  for (const receipt of [undefined, {}, {...confirmedReceipt, items: []},
    {...confirmedReceipt, items: [{product_key: "BAD", quantity: -1, unit_amount_minor: 1}]}]) {
    const result = await checkoutStatusDetails({}, "cs_test_receipt", fetchResult({state: "confirmed", receipt}));
    assert.deepEqual(result, {state: "confirmed"});
    assert.equal(confirmedCheckoutView(false, result.receipt).purchasedItems, undefined);
  }
  assert.equal(await checkoutStatus({}, "cs_test_receipt", fetchResult({state: "confirmed", receipt})), "confirmed");
});

test("receipt labels resolve by durable key without exposing keys or replacing authoritative quantities and prices", () => {
  const products = [
    { product_key: "ORIGINAL-PURCHASE", title: "Friendly purchase", quantity: 99, amount_minor: 1 },
    { product_key: "UNPURCHASED", title: "Changed cart item", quantity: 4, amount_minor: 999 },
  ];
  const before = structuredClone(confirmedReceipt);
  const view = confirmedCheckoutView(false, confirmedReceipt, products);
  assert.match(view.purchasedItems[0], /^Friendly purchase × 2 .*12\.50/);
  assert.match(view.purchasedItems[1], /^Purchased item × 1 .*0\.00/);
  assert.ok(view.purchasedItems.every(line => !line.includes("Changed cart item")));
  assert.deepEqual(view.receipt, before);
  assert.ok(view.purchasedItems.every(line => !line.includes("ORIGINAL-PURCHASE") && !line.includes("FREE-PURCHASE")));
  products[0].quantity = 1; products[0].amount_minor = 50000;
  assert.deepEqual(confirmedCheckoutView(false, confirmedReceipt, products), view);
  for (const title of ["", "  ", undefined, 123, "ORIGINAL-PURCHASE"]) {
    assert.match(confirmedCheckoutView(false, confirmedReceipt, [{product_key: "ORIGINAL-PURCHASE", title}])
      .purchasedItems[0], /^Purchased item × 2 /);
  }
});

test("order reference comes only from a confirmed allowlisted receipt, never checkout input", async () => {
  const reference = "cr_" + "a".repeat(32);
  const receipt = {...confirmedReceipt, order_reference: reference, access_url: "https://private.test/file"};
  const fetchResult = state => async () => ({ok: true, json: async () => ({state, receipt})});
  for (const state of ["pending", "expired"]) {
    const result = await checkoutStatusDetails({}, "cs_test_receipt", fetchResult(state));
    assert.deepEqual(result, {state});
    assert.equal(confirmedCheckoutView(false, result.receipt).orderReference, undefined);
  }
  const result = await checkoutStatusDetails({}, "cs_test_receipt", fetchResult("confirmed"));
  assert.deepEqual(result.receipt, {...confirmedReceipt, order_reference: reference});
  assert.equal(confirmedCheckoutView(false, result.receipt).orderReference, reference);
  assert.equal(confirmedCheckoutView(false, confirmedReceipt).orderReference, undefined);
  for (const value of ["<img src=x>", "customer@example.test", reference + "\n", 42, null]) {
    assert.equal(confirmedCheckoutView(false, {...confirmedReceipt, order_reference: value}).orderReference, undefined);
  }
});

test("order reference element accepts only an actual server reference and never parses markup", () => {
  const reference = "cr_" + "b".repeat(32);
  const tags = [];
  const document = {createElement(tag) { tags.push(tag); return {}; }};
  const element = orderReferenceElement(reference, document);
  assert.deepEqual(tags, ["p"]);
  assert.equal(element.className, "cr-confirmation-reference");
  assert.equal(element.textContent, "Order reference: " + reference);
  assert.equal(element.innerHTML, undefined);
  const rejectDocument = {createElement() { throw new Error("Invalid references must not create markup"); }};
  for (const value of [undefined, null, 42, "", "<img src=x onerror=alert(1)>", reference + "\n"]) {
    assert.equal(orderReferenceElement(value, rejectDocument), null);
  }
});

const catalogue = {
  version: "sha256:catalogue",
  products: [
    { product_key: "TEST-TEMPLATE", max_quantity: 1 },
    { product_key: "TEST-SUPPORT-HOURS", max_quantity: 5 },
  ],
};

async function builtConfiguration() {
  const source = await readFile(new URL("../storefront-dist/storefront-config.js", import.meta.url), "utf8");
  return JSON.parse(source.replace("window.CARTRAY_STOREFRONT = ", "").trim().replace(/;$/, ""));
}

test("generated storefront configuration is safe for its declared build mode", async () => {
  const configuration = await builtConfiguration();
  if (process.env.CARTRAY_STOREFRONT_EXPECTED_MODE === "preview") {
    assert.equal(configuration.checkoutEnabled, false);
    assert.equal(configuration.apiBaseUrl, null);
    assert.match(configuration.previewCatalogue.version, /^sha256:[0-9a-f]{64}$/);
    assert.match(configuration.previewCatalogue.presentation_version, /^sha256:[0-9a-f]{64}$/);
    assert.deepEqual(Object.keys(configuration.previewCatalogue.products[0]).sort(), [
      "amount_minor",
      "currency",
      "image_url",
      "images",
      "max_quantity",
      "product_key",
      "short_description",
      "title",
    ]);
    assert.equal(configuration.previewCatalogue.products[0].images[0].url,
      configuration.previewCatalogue.products[0].image_url);
    await readFile(new URL("../storefront-dist/assets/products/test-template-cover-v1.webp", import.meta.url));
    return;
  }
  assert.equal(process.env.CARTRAY_STOREFRONT_EXPECTED_MODE, "production");
  assert.deepEqual(configuration, {
    checkoutEnabled: true,
    apiBaseUrl: "https://api.test.invalid",
    previewCatalogue: null,
  });
});

test("checkout payload contains only the CartRay browser contract", () => {
  const payload = checkoutPayload("sha256:catalogue", new Map([["TEST-TEMPLATE", 1]]), "checkout_1");

  assert.deepEqual(payload, {
    checkout_request_id: "checkout_1",
    manifest_version: "sha256:catalogue",
    items: [{ product_key: "TEST-TEMPLATE", quantity: 1 }],
  });
});

test("cart interaction reaches the synthetic product maximum and preserves it in the payload", () => {
  const cart = new Map();
  const product = { product_key: "TEST-SUPPORT-HOURS", max_quantity: 5 };
  for (let index = 0; index < 6; index += 1) {
    addToCart(cart, product);
  }

  assert.equal(cart.get(product.product_key), 5);
  assert.deepEqual(checkoutPayload("sha256:catalogue", cart, "checkout_support_hours"), {
    checkout_request_id: "checkout_support_hours",
    manifest_version: "sha256:catalogue",
    items: [{ product_key: "TEST-SUPPORT-HOURS", quantity: 5 }],
  });
});

test("preview configuration cannot submit checkout", async () => {
  await assert.doesNotReject(async () => {
    assert.equal(
      await startCheckout({ checkoutEnabled: false, apiBaseUrl: "https://api.test.invalid" }, {}, () => {
        throw new Error("preview must not fetch");
      }),
      null,
    );
  });
});

test("preview catalogue is loaded locally without a network request", async () => {
  const previewCatalogue = { version: "sha256:preview", products: [{ product_key: "TEST-TEMPLATE" }] };
  assert.equal(
    await loadCatalogue({ checkoutEnabled: false, apiBaseUrl: null, previewCatalogue }, () => {
      throw new Error("preview catalogue must not fetch");
    }),
    previewCatalogue,
  );
});

test("production checkout posts exactly the trusted browser payload", async () => {
  const payload = checkoutPayload("sha256:catalogue", new Map([["TEST-TEMPLATE", 1]]), "checkout_1");
  let request;
  const checkout = await startCheckout({ checkoutEnabled: true, apiBaseUrl: "https://api.test.invalid" }, payload, async (...args) => {
    request = args;
    return { ok:true,status:201, json: async () => ({ checkout_url: "https://checkout.stripe.test/session", session_id: "cs_test_1" }) };
  });

  assert.deepEqual(checkout, { url: "https://checkout.stripe.test/session", sessionId: "cs_test_1" });
  const { signal, ...wireRequest } = request[1];
  assert.ok(signal instanceof AbortSignal);
  assert.equal(signal.aborted, false);
  assert.deepEqual([request[0], wireRequest], [
    "https://api.test.invalid/checkout",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  ]);
});

test("persisted cart is catalogue-scoped, revalidated, and quantity-clamped", () => {
  const storage = memoryStorage();
  persistCart(storage, catalogue.version, new Map([["TEST-SUPPORT-HOURS", 99]]), 4);
  const restored = loadPersistedCart(storage, catalogue);
  assert.deepEqual([...restored.cart], [["TEST-SUPPORT-HOURS", 5]]);
  assert.equal(restored.revision, 4);

  persistCart(storage, "sha256:old", new Map([["TEST-TEMPLATE", 1]]), 5);
  assert.deepEqual([...loadPersistedCart(storage, catalogue).cart], []);

  storage.setItem("cartray.cart.v1", JSON.stringify({
    catalogueVersion: catalogue.version,
    items: [["UNKNOWN", 1]],
    revision: 6,
  }));
  assert.deepEqual([...loadPersistedCart(storage, catalogue).cart], []);
});

test("only the matching unchanged pending checkout may clear a cart", () => {
  const storage = memoryStorage();
  const cart = new Map([["TEST-TEMPLATE", 1]]);
  persistCart(storage, catalogue.version, cart, 7);
  storePendingCheckout(storage, { sessionId: "cs_test_matching" }, catalogue.version, cart, 7);
  const pending = loadPendingCheckout(storage);

  assert.equal(matchingPendingCheckout("cs_test_matching", pending, cart, 7, catalogue.version), true);
  assert.equal(matchingPendingCheckout("cs_test_foreign", pending, cart, 7, catalogue.version), false);
  assert.equal(matchingPendingCheckout("cs_test_matching", pending, cart, 8, catalogue.version), false);
  assert.equal(matchingPendingCheckout("cs_test_matching", pending, new Map([["TEST-SUPPORT-HOURS", 1]]), 7, catalogue.version), false);

  consumePendingCheckout(storage, "cs_test_foreign");
  assert.deepEqual(loadPendingCheckout(storage), pending);
  consumePendingCheckout(storage, "cs_test_matching");
  assert.equal(loadPendingCheckout(storage), null);
});

test("return orchestration clears only the correlated unchanged cart and enables a fresh checkout", async () => {
  const storage = memoryStorage();
  const cart = new Map([["TEST-TEMPLATE", 1]]);
  persistCart(storage, catalogue.version, cart, 7);
  storePendingCheckout(storage, { sessionId: "cs_test_return" }, catalogue.version, cart, 7);

  const pending = await processCheckoutReturn({
    configuration: {}, sessionId: "cs_test_return", storage, catalogue, cart, revision: 7, poll: async () => "pending",
  });
  assert.deepEqual(pending, { state: "pending", cleared: false });
  assert.deepEqual([...loadPersistedCart(storage, catalogue).cart], [["TEST-TEMPLATE", 1]]);
  assert.equal(successReturnPath("/", pending.state), null);

  const confirmed = await processCheckoutReturn({
    configuration: {}, sessionId: "cs_test_return", storage, catalogue, cart, revision: 7, poll: async () => "confirmed",
  });
  assert.deepEqual(confirmed, { state: "confirmed", cleared: true });
  assert.deepEqual([...cart], []);
  assert.deepEqual([...loadPersistedCart(storage, catalogue).cart], []);
  assert.equal(successReturnPath("/", confirmed.state), "/");
  assert.deepEqual(confirmedCheckoutView(confirmed.cleared), {
    checkoutLocked: false,
    message: "Your order is confirmed.",
    actionLabel: "Continue shopping",
  });
  const freshCheckout = await createCheckoutAndStorePending({
    configuration: { checkoutEnabled: true, apiBaseUrl: "https://api.test.invalid" },
    catalogueVersion: catalogue.version,
    cart: new Map([["TEST-TEMPLATE", 1]]),
    revision: 1,
    requestId: "checkout_fresh",
    storage,
    fetchImpl: async () => ({
      ok:true,status:201,
      json: async () => ({ checkout_url: "https://checkout.stripe.test/fresh", session_id: "cs_test_fresh" }),
    }),
  });
  assert.equal(freshCheckout.sessionId, "cs_test_fresh");
});

test("a cart changed during checkout creation cannot be cleared by that checkout return", async () => {
  const storage = memoryStorage();
  const cart = new Map([["TEST-TEMPLATE", 1]]);
  persistCart(storage, catalogue.version, cart, 1);
  let resolveCheckout;
  let markFetchStarted;
  const fetchStarted = new Promise(resolve => { markFetchStarted = resolve; });
  const checkoutPromise = createCheckoutAndStorePending({
    configuration: { checkoutEnabled: true, apiBaseUrl: "https://api.test.invalid" },
    catalogueVersion: catalogue.version,
    cart,
    revision: 1,
    requestId: "checkout_1",
    storage,
    fetchImpl: () => new Promise((resolve) => { resolveCheckout = resolve; markFetchStarted(); }),
  });
  addToCart(cart, catalogue.products[1]);
  persistCart(storage, catalogue.version, cart, 2);
  await Promise.race([fetchStarted, checkoutPromise]);
  resolveCheckout({ ok:true,status:201, json: async () => ({ checkout_url: "https://checkout.stripe.test/session", session_id: "cs_test_race" }) });
  await checkoutPromise;

  const result = await processCheckoutReturn({
    configuration: {}, sessionId: "cs_test_race", storage, catalogue, cart, revision: 2, poll: async () => "confirmed",
  });
  assert.deepEqual(result, { state: "confirmed", cleared: false });
  assert.deepEqual([...loadPersistedCart(storage, catalogue).cart], [["TEST-SUPPORT-HOURS", 1], ["TEST-TEMPLATE", 1]]);
  assert.deepEqual(confirmedCheckoutView(result.cleared), {
    checkoutLocked: false,
    message: "Your order is confirmed.",
    actionLabel: "Continue shopping",
  });
});

test("terminal checkout views unlock only authoritative terminal outcomes", () => {
  assert.deepEqual(cancelledCheckoutView(), {
    checkoutLocked: false,
    message: "Checkout cancelled. Your cart is ready when you are.",
  });
  assert.deepEqual(unconfirmedCheckoutView("pending"), {
    checkoutLocked: true,
    message: "Your order is still being confirmed. You can safely close this page.",
    actionLabel: "Check order status again",
  });
  assert.deepEqual(unconfirmedCheckoutView(null), {
    checkoutLocked: true,
    message: "We could not confirm this checkout. Check order status again.",
    actionLabel: "Check order status again",
  });
  assert.deepEqual(expiredCheckoutView(), {
    checkoutLocked: false,
    message: "This Checkout expired. Your cart is ready for another purchase.",
    actionLabel: "Continue shopping",
  });
  assert.equal(successReturnPath("/", "expired"), "/");
});

test("an authoritative expiry retains the cart for a fresh Checkout", async () => {
  const storage = memoryStorage();
  const cart = new Map([["TEST-TEMPLATE", 1]]);
  persistCart(storage, catalogue.version, cart, 3);
  storePendingCheckout(storage, { sessionId: "cs_test_expired" }, catalogue.version, cart, 3);

  const result = await processCheckoutReturn({
    configuration: {}, sessionId: "cs_test_expired", storage, catalogue, cart, revision: 3, poll: async () => "expired",
  });

  assert.deepEqual(result, { state: "expired", cleared: false });
  assert.deepEqual([...loadPersistedCart(storage, catalogue).cart], [["TEST-TEMPLATE", 1]]);
  const freshCheckout = await createCheckoutAndStorePending({
    configuration: { checkoutEnabled: true, apiBaseUrl: "https://api.test.invalid" },
    catalogueVersion: catalogue.version,
    cart,
    revision: 3,
    requestId: "checkout_after_expiry",
    storage,
    fetchImpl: async () => ({
      ok:true,status:201,
      json: async () => ({ checkout_url: "https://checkout.stripe.test/after-expiry", session_id: "cs_test_fresh_expiry" }),
    }),
  });
  assert.equal(freshCheckout.sessionId, "cs_test_fresh_expiry");
});

test("return polling treats status as a tiny confirmation signal", async () => {
  const responses = ["pending", "confirmed"];
  const requests = [];
  const fetchImpl = async (url) => {
    requests.push(url);
    return { ok: true, json: async () => ({ state: responses.shift() }) };
  };
  assert.equal(
    await pollCheckoutStatus({ apiBaseUrl: "https://api.test.invalid" }, "cs_test_return", fetchImpl, async () => {}),
    "confirmed",
  );
  assert.deepEqual(requests, [
    "https://api.test.invalid/checkout-status?session_id=cs_test_return",
    "https://api.test.invalid/checkout-status?session_id=cs_test_return",
  ]);
  assert.equal(await checkoutStatus({ apiBaseUrl: "https://api.test.invalid" }, "not-a-session", fetchImpl), null);

  assert.equal(
    await checkoutStatus(
      { apiBaseUrl: "https://api.test.invalid" },
      "cs_test_expired",
      async () => ({ ok: true, json: async () => ({ state: "expired" }) }),
    ),
    "expired",
  );

  assert.equal(
    await pollCheckoutStatus(
      { apiBaseUrl: "https://api.test.invalid" },
      "cs_test_timeout",
      () => new Promise(() => {}),
      async () => {},
      1,
    ),
    null,
  );

  let now = 0;
  let calls = 0;
  assert.equal(
    await pollCheckoutStatus(
      { apiBaseUrl: "https://api.test.invalid" },
      "cs_test_pending_deadline",
      async () => {
        calls += 1;
        return { ok: true, json: async () => ({ state: "pending" }) };
      },
      async (milliseconds) => { now += milliseconds; },
      5,
      () => now,
    ),
    "pending",
  );
  assert.equal(calls, 1);
});

test("confirmed view has an explicit route back to the normal storefront", async () => {
  const source = await readFile(new URL("../storefront/index.html", import.meta.url), "utf8");
  assert.match(source, /id="continue-shopping" href="\/" hidden/);
  const application = await readFile(new URL("../storefront/app.js", import.meta.url), "utf8");
  assert.match(application, /continueShopping\.hidden = false/);
});

test("review invitation permission carries the customer’s actual choice", () => {
  const cart = new Map([["TEST-TEMPLATE", 1]]);
  assert.equal(Object.hasOwn(checkoutPayload("v", cart, "id"), "review_invitation_opt_in"), false);
  assert.equal(checkoutPayload("v", cart, "id", false).review_invitation_opt_in, false);
  assert.equal(checkoutPayload("v", cart, "id", true).review_invitation_opt_in, true);
});

