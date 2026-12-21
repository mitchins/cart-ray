const CART_STORAGE_KEY = "cartray.cart.v1";
const PENDING_CHECKOUT_STORAGE_KEY = "cartray.pending-checkout.v1";
const CHECKOUT_SESSION_ID_RE = /^cs_[A-Za-z0-9_]+$/;
const RETURN_POLL_DELAYS_MS = [0, 1_000, 2_000, 4_000, 8_000, 15_000];
const BROWSER_RECOVERY_TIMEOUT_MS = 5_000;
const CHECKOUT_REQUEST_TIMEOUT_MS = 30_000;
const MAX_CHECKOUT_RETRY_SECONDS = 300;
const attemptLocks = new Map();
const volatileStores = new WeakMap();
const noStorageAttempts = new Map();
const persistedAttempts = new WeakSet();
const checkoutEmails = new Map();
const uncertainStorageAttempts = new WeakSet();
const recoveryWaits = new WeakMap();

function attemptsFor(storage) {
  if (!storage) return noStorageAttempts;
  if (!volatileStores.has(storage)) volatileStores.set(storage, new Map());
  return volatileStores.get(storage);
}

function attemptKey(configuration) {
  return `cartray.browser-attempt.v1:${encodeURIComponent(configuration.apiBaseUrl)}`;
}

function handoverKey(configuration, sessionId) {
  return `${attemptKey(configuration)}:${sessionId}`;
}

function saveReadback(storage, key, value) {
  try {
    const raw = JSON.stringify(value);
    if (!storage) throw new Error();
    storage.setItem(key, raw);
    if (storage.getItem(key) !== raw) throw new Error();
  } catch { throw storageRecoveryError(); }
}

function saveBrowserAttempt(storage, key, attempt, preserveOnFailure = false) {
  try { saveReadback(storage, key, attempt); } catch (error) {
    if (preserveOnFailure) uncertainStorageAttempts.add(attempt);
    throw error;
  }
  persistedAttempts.add(attempt);
}

function repairUncertainStorage(configuration, storage, attempt) {
  if (!uncertainStorageAttempts.has(attempt)) return;
  saveBrowserAttempt(storage, attemptKey(configuration), attempt, true);
  saveAttemptHandover(configuration, storage, attempt);
  if (attempt.checkout) saveAttemptPending(configuration, storage, attempt);
  uncertainStorageAttempts.delete(attempt);
  // Repair storage first; a separate user action may resume the frozen request.
  const error = storageRecoveryError();
  error.message = "Your saved checkout has been restored. Resume the same checkout to continue.";
  throw error;
}

function saveAssistanceGuidance(storage, key, attempt, storedAttempt) {
  if (!storedAttempt) throw storageRecoveryError();
  if (!checkoutNeedsStoreHelp(savedRecovery(storedAttempt.recovery))) {
    saveReadback(storage, key, { ...storedAttempt, recovery: attempt.recovery });
  }
  uncertainStorageAttempts.delete(attempt);
}

export async function repairCheckoutAssistance(configuration, storage, expectedRequestId) {
  return withAttemptLock(attemptKey(configuration), () => {
    let snapshot;
    try { snapshot = readBrowserAttempt(configuration, storage); } catch (error) {
      if (error.storageReadUnavailable) error.message = 'Checkout status could not be verified. Contact the store for help.';
      throw error;
    }
    const { attempt, storedAttempt } = snapshot;
    if (typeof expectedRequestId !== 'string' || attempt?.payload.checkout_request_id !== expectedRequestId ||
        attempt.checkout || !checkoutNeedsStoreHelp(attempt.recovery)) {
      throw new Error('Checkout state changed. Reload to check its status before continuing.');
    }
    try { saveAssistanceGuidance(storage, attemptKey(configuration), attempt, storedAttempt); } catch {
      const error = new Error(checkoutRecoveryMessage(attempt.recovery));
      error.storageRecoveryRequired = true;
      throw error;
    }
    return { message: 'Checkout status saved. Contact the store for help.' };
  });
}

function saveAttemptHandover(configuration, storage, attempt) {
  if (!attempt.checkout?.proof || !attempt.verifier) return;
  try {
    saveReadback(storage, handoverKey(configuration, attempt.checkout.sessionId),
      { sessionId: attempt.checkout.sessionId, verifier: attempt.verifier, proof: attempt.checkout.proof });
  } catch (error) {
    uncertainStorageAttempts.add(attempt);
    attemptsFor(storage).set(attemptKey(configuration), attempt);
    throw error;
  }
}

function saveAttemptPending(configuration, storage, attempt) {
  if (!storage) return;
  try {
    saveReadback(storage, PENDING_CHECKOUT_STORAGE_KEY, { sessionId: attempt.checkout.sessionId,
      catalogueVersion: attempt.catalogueVersion, items: attempt.items, revision: attempt.revision });
  } catch (error) {
    uncertainStorageAttempts.add(attempt);
    attemptsFor(storage).set(attemptKey(configuration), attempt);
    throw error;
  }
}

function storageRecoveryError() {
  const error = new Error("Browser checkout state could not be saved. Restore browser storage access and retry.");
  error.storageRecoveryRequired = true;
  return error;
}

function browserValue(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

async function withAttemptLock(key, action) {
  if (globalThis.navigator?.locks) return navigator.locks.request(key, async () => action());
  if (typeof window !== "undefined") throw new Error("This browser cannot safely coordinate checkout. Use a supported browser.");
  const previous = attemptLocks.get(key) || Promise.resolve();
  const next = previous.catch(() => {}).then(action);
  attemptLocks.set(key, next);
  try { return await next; } finally { if (attemptLocks.get(key) === next) attemptLocks.delete(key); }
}

export function loadBrowserAttempt(configuration, storage) {
  return readBrowserAttempt(configuration, storage).attempt;
}

function readBrowserAttempt(configuration, storage) {
  const key = attemptKey(configuration);
  let raw;
  try { raw = storage?.getItem(key); } catch {
    const error = new Error("Browser checkout state could not be read. Retry when storage is available.");
    error.storageRecoveryRequired = true;
    error.storageReadUnavailable = true;
    const cached = attemptsFor(storage).get(key);
    if (!cached?.checkout && checkoutNeedsStoreHelp(cached?.recovery)) {
      error.recovery = savedRecovery(cached.recovery);
      error.message = checkoutRecoveryMessage(error.recovery);
      error.attemptRequestId = cached.payload.checkout_request_id;
      Object.assign(error, error.recovery);
    }
    throw error;
  }
  let attempt = attemptsFor(storage).get(key);
  let storedAttempt;
  const durable = raw !== null && raw !== undefined;
  if (durable) {
    let saved;
    try { saved = JSON.parse(raw); } catch { throw new Error("A previous checkout needs receipt recovery."); }
    if (!saved?.payload?.checkout_request_id || !validSnapshot(saved.items) ||
        !Number.isSafeInteger(saved.revision) || !["prepared", "submitted"].includes(saved.phase) ||
        (saved.checkout && (!validSessionId(saved.checkout.sessionId) ||
          !(typeof saved.checkout.url === "string" || ["pending", "confirmed", "expired"].includes(saved.checkout.state))))) {
      throw new Error("A previous checkout needs receipt recovery.");
    }
    storedAttempt = saved;
    if (attempt?.payload.checkout_request_id === saved.payload.checkout_request_id) {
      if (JSON.stringify(saved.payload) !== JSON.stringify(attempt.payload) || saved.verifier !== attempt.verifier ||
          saved.catalogueVersion !== attempt.catalogueVersion || saved.revision !== attempt.revision ||
          !snapshotsEqual(saved.items, attempt.items)) throw storageRecoveryError();
      if (saved.checkout && attempt.checkout && (saved.checkout.sessionId !== attempt.checkout.sessionId ||
          (saved.checkout.proof && attempt.checkout.proof && saved.checkout.proof !== attempt.checkout.proof))) throw storageRecoveryError();
      if (saved.checkout) attempt.checkout = { ...attempt.checkout, ...saved.checkout,
        ...(attempt.checkout?.proof ? { proof: attempt.checkout.proof } : {}) };
      // A same-ID submission observed in another tab cannot become fresh again.
      if (saved.phase === 'submitted') attempt.phase = 'submitted';
      const localRecovery = savedRecovery(attempt.recovery);
      const durableRecovery = savedRecovery(saved.recovery, attempt);
      if (attempt.recovery !== undefined || saved.recovery !== undefined) {
        if (checkoutNeedsStoreHelp(durableRecovery)) attempt.recovery = durableRecovery;
        else if (uncertainStorageAttempts.has(attempt) && checkoutNeedsStoreHelp(localRecovery)) attempt.recovery = localRecovery;
        else attempt.recovery = (localRecovery.retryAt ?? 0) > Date.now() && (localRecovery.retryAt ?? 0) > (durableRecovery.retryAt ?? 0)
          ? localRecovery : (durableRecovery.retryAt ?? 0) > Date.now() ? durableRecovery
            : uncertainStorageAttempts.has(attempt) ? localRecovery : durableRecovery;
      }
    } else {
      if (attempt && uncertainStorageAttempts.has(attempt)) {
        const error = storageRecoveryError();
        if (checkoutNeedsStoreHelp(attempt.recovery)) {
          error.message = 'Another checkout is saved in this browser. The earlier checkout outcome is still unknown. Contact the store before reloading or starting another checkout.';
          error.recovery = savedRecovery(attempt.recovery);
          error.attemptRequestId = attempt.payload.checkout_request_id;
          error.assistanceSaveBlocked = true;
        } else {
          error.message = "Another checkout is saved in this browser. Reload before retrying; your original checkout has not been replaced.";
        }
        throw error;
      }
      attempt = saved;
      if (attempt.recovery !== undefined) attempt.recovery = savedRecovery(attempt.recovery, attempt);
    }
    persistedAttempts.add(attempt);
  } else if (attempt && persistedAttempts.has(attempt) && !uncertainStorageAttempts.has(attempt)) {
    // Another tab can retire shared state without touching this tab's cache.
    attemptsFor(storage).delete(key);
    attempt = null;
  }
  if (attempt?.recovery !== undefined) attempt.recovery = savedRecovery(attempt.recovery);
  if (attempt?.checkout) delete attempt.recovery;
  if (attempt) attemptsFor(storage).set(key, attempt);
  return { attempt: attempt ?? null, durable, storedAttempt };
}

function retireBrowserAttempt(configuration, storage, sessionId, requestId) {
  const key = attemptKey(configuration);
  try {
    const attempt = loadBrowserAttempt(configuration, storage);
    if (attempt && uncertainStorageAttempts.has(attempt)) return false;
    if (attempt?.checkout?.sessionId !== sessionId ||
        (requestId && attempt.payload.checkout_request_id !== requestId)) return false;
    saveAttemptHandover(configuration, storage, attempt);
    storage?.removeItem(key);
    if (storage && storage.getItem(key) !== null) return false;
    attemptsFor(storage).delete(key);
    return true;
  } catch { return false; }
}

export async function finishBrowserAttempt(configuration, storage, sessionId) {
  try {
    return await withAttemptLock(attemptKey(configuration), () => retireBrowserAttempt(configuration, storage, sessionId));
  } catch { return false; } // Receipt recovery must not depend on optional browser coordination.
}

async function reconcileKnownCheckout(configuration, storage, attempt, fetchImpl, deadlineMs = BROWSER_RECOVERY_TIMEOUT_MS) {
  const sessionId = attempt?.checkout?.sessionId;
  if (!validSessionId(sessionId)) return attempt ? { state: null, requestId: attempt.payload.checkout_request_id } : null;
  repairUncertainStorage(configuration, storage, attempt);
  saveAttemptHandover(configuration, storage, attempt);
  if (persistedAttempts.has(attempt) || attempt.verifier || attempt.checkout.proof) saveAttemptPending(configuration, storage, attempt);
  else storePendingCheckout(storage, attempt.checkout, attempt.catalogueVersion, new Map(attempt.items), attempt.revision);
  const result = await checkoutStatusBeforeDeadline(configuration, sessionId, fetchImpl, deadlineMs);
  if (result?.state === "expired") {
    retireBrowserAttempt(configuration, storage, sessionId, attempt.payload.checkout_request_id);
    consumePendingCheckout(storage, sessionId);
  }
  return { ...result, state: result?.state ?? (attempt.checkout.state === "pending" ? "pending" : null), sessionId, requestId: attempt.payload.checkout_request_id };
}

export async function reconcileBrowserAttempt(configuration, storage, fetchImpl = fetch, deadlineMs = BROWSER_RECOVERY_TIMEOUT_MS) {
  return withAttemptLock(attemptKey(configuration), () =>
    reconcileKnownCheckout(configuration, storage, loadBrowserAttempt(configuration, storage), fetchImpl, deadlineMs));
}

export function checkoutRecoveryPath(pathname, checkout) {
  const path = "/" + pathname.replace(/^\/+/, "");
  return `${path}?checkout=complete&session_id=${encodeURIComponent(checkout.sessionId)}`;
}

export async function exchangeBrowserHandover(configuration, storage, sessionId, fetchImpl = fetch, deadlineMs = BROWSER_RECOVERY_TIMEOUT_MS) {
  try {
    const record = JSON.parse(storage?.getItem(handoverKey(configuration, sessionId)) || "null");
    if (!record || record.sessionId !== sessionId || !/^[A-Za-z0-9_-]{43}$/.test(record.verifier) ||
        typeof record.proof !== "string" || record.proof.length > 2048) return null;
    return await withRequestDeadline(async signal => {
      const response = await fetchImpl(`${configuration.apiBaseUrl}/checkout-access`, {
        method: "POST", headers: { "Content-Type": "application/json" }, cache: "no-store", signal,
        body: JSON.stringify({ session_id: sessionId, verifier: record.verifier, proof: record.proof }),
      });
      if (!response.ok) return null;
      const result = await response.json();
      return typeof result.path === "string" && /^\/(?:[A-Za-z0-9_-]+\/)*order-access#token=[A-Za-z0-9_-]{43}$/.test(result.path)
        ? result.path : null;
    }, deadlineMs);
  } catch { return null; }
}

export function checkoutPayload(catalogueVersion, cart, checkoutRequestId, reviewInvitationOptIn = undefined, wordingVersion = undefined) {
  return {
    checkout_request_id: checkoutRequestId,
    ...(typeof reviewInvitationOptIn === "boolean" ? { review_invitation_opt_in: reviewInvitationOptIn } : {}),
    ...(wordingVersion ? {review_invitation_wording_version:wordingVersion} : {}),
    manifest_version: catalogueVersion,
    items: cartSnapshot(cart).map(([productKey, quantity]) => ({ product_key: productKey, quantity })),
  };
}

export function addToCart(cart, product) {
  const quantity = Math.min((cart.get(product.product_key) || 0) + 1, product.max_quantity);
  cart.set(product.product_key, quantity);
}

export function cartSnapshot(cart) {
  return [...cart.entries()].sort(([left], [right]) => left.localeCompare(right));
}

export function loadPersistedCart(storage, catalogue) {
  const fallback = { cart: new Map(), revision: 0 };
  if (!storage) return fallback;
  try {
    const saved = JSON.parse(storage.getItem(CART_STORAGE_KEY) || "null");
    if (
      !saved || typeof saved !== "object" || saved.catalogueVersion !== catalogue.version ||
      !Number.isSafeInteger(saved.revision) || saved.revision < 0 || !Array.isArray(saved.items)
    ) {
      storage.removeItem(CART_STORAGE_KEY);
      return fallback;
    }
    const products = new Map(catalogue.products.map((product) => [product.product_key, product]));
    const cart = new Map();
    for (const item of saved.items) {
      if (!Array.isArray(item) || item.length !== 2 || typeof item[0] !== "string" || !Number.isSafeInteger(item[1])) {
        storage.removeItem(CART_STORAGE_KEY);
        return fallback;
      }
      const product = products.get(item[0]);
      if (!product || item[1] < 1 || cart.has(item[0])) {
        storage.removeItem(CART_STORAGE_KEY);
        return fallback;
      }
      cart.set(item[0], Math.min(item[1], product.max_quantity));
    }
    return { cart, revision: saved.revision };
  } catch {
    try { storage.removeItem(CART_STORAGE_KEY); } catch { /* storage is optional */ }
    return fallback;
  }
}

export function persistCart(storage, catalogueVersion, cart, revision) {
  if (!storage) return;
  try {
    storage.setItem(CART_STORAGE_KEY, JSON.stringify({ catalogueVersion, items: cartSnapshot(cart), revision }));
  } catch { /* storage is optional */ }
}

export function storePendingCheckout(storage, checkout, catalogueVersion, cart, revision) {
  if (!storage || !validSessionId(checkout.sessionId)) return;
  try {
    storage.setItem(
      PENDING_CHECKOUT_STORAGE_KEY,
      JSON.stringify({ sessionId: checkout.sessionId, catalogueVersion, items: cartSnapshot(cart), revision }),
    );
  } catch { /* storage is optional */ }
}

export function loadPendingCheckout(storage) {
  if (!storage) return null;
  try {
    const pending = JSON.parse(storage.getItem(PENDING_CHECKOUT_STORAGE_KEY) || "null");
    if (
      !pending || typeof pending !== "object" || !validSessionId(pending.sessionId) ||
      typeof pending.catalogueVersion !== "string" || !Number.isSafeInteger(pending.revision) ||
      pending.revision < 0 || !validSnapshot(pending.items)
    ) return null;
    return pending;
  } catch {
    return null;
  }
}

export function matchingPendingCheckout(sessionId, pending, currentCart, currentRevision, catalogueVersion) {
  return (
    validSessionId(sessionId) && pending?.sessionId === sessionId && pending.catalogueVersion === catalogueVersion &&
    pending.revision === currentRevision && snapshotsEqual(pending.items, cartSnapshot(currentCart))
  );
}

export function consumePendingCheckout(storage, sessionId) {
  const pending = loadPendingCheckout(storage);
  if (pending?.sessionId === sessionId) {
    try { storage.removeItem(PENDING_CHECKOUT_STORAGE_KEY); } catch { /* storage is optional */ }
  }
}

export async function startCheckout(configuration, payload, fetchImpl = fetch) {
  if (!configuration.checkoutEnabled) return null;
  const result = await withRequestDeadline(
    signal => requestCheckoutRedirect(configuration, payload, fetchImpl, signal), CHECKOUT_REQUEST_TIMEOUT_MS,
  );
  if (result === null) throw new Error("Checkout response timed out. Resume the same request.");
  return result;
}

async function requestCheckoutRedirect(configuration, payload, fetchImpl, signal) {
  const response = await fetchImpl(`${configuration.apiBaseUrl}/checkout`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    signal,
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const error = new Error("Checkout could not be started.");
    error.checkoutStatus = response.status;
    error.recovery = conservativeRecovery();
    try {
      const body = await boundedErrorJSON(response);
      if (response.status === 400 && body?.code === 'email_admission') error.checkoutCode = 'email_admission';
      error.recovery = checkoutErrorRecovery(body);
    } catch { /* Unknown outcome retains authority. */ }
    if (error.checkoutCode === 'email_admission') {
      delete error.recovery;
      error.code = 'email_admission';
      error.message = checkoutRecoveryMessage({code: 'email_admission'});
    } else {
      Object.assign(error, error.recovery);
      error.message = checkoutRecoveryMessage(error.recovery);
    }
    throw error;
  }
  const result = await response.json();
  const terminal = response.status === 200 && ["pending", "confirmed", "expired"].includes(result?.state) && result.checkout_url === undefined;
  const redirect = response.status === 201 && typeof result?.checkout_url === "string" && result.state === undefined;
  if ((!terminal && !redirect) || !validSessionId(result.session_id)) {
    throw new Error("Checkout response was incomplete.");
  }
  if (result.browser_proof !== undefined && (typeof result.browser_proof !== "string" || result.browser_proof.length > 2048)) {
    throw new Error("Checkout response was incomplete.");
  }
  const receipt = terminal && result.state === "confirmed" ? verifiedReceipt(result.receipt) : null;
  return { ...(terminal ? { state: result.state, ...(receipt ? { receipt } : {}) } : { url: result.checkout_url }), sessionId: result.session_id,
    ...(result.browser_proof ? { proof: result.browser_proof } : {}) };
}

function conservativeRecovery() {
  return { code: "checkout_outcome_unresolved", attempt_state: "submission_unknown", preserve_attempt: true, retryable: false };
}

async function boundedErrorJSON(response) {
  const limit = 8192;
  if (!response.body?.getReader) {
    const result = await response.json();
    if (JSON.stringify(result).length > limit) throw new Error("Oversized error");
    return result;
  }
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > limit) throw new Error("Oversized error");
      chunks.push(value);
    }
  } finally { await reader.cancel().catch(() => {}); }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
  return JSON.parse(new TextDecoder().decode(bytes));
}

function validRecoveryFields(body) {
  const codes = ["checkout_busy", "checkout_retryable_pre_submission", "checkout_outcome_unresolved",
    "checkout_resume_pending", "checkout_authorization_blocked", "checkout_binding_conflict", "idempotency_conflict", "checkout_invalid_request", "email_admission"];
  const states = ["creating", "prepared", "not_submitted", "submission_unknown", "session_known", "session_created", "sealed", "issued", "redirect_issued", "unresolved", "blocked"];
  const retryCodes = ["checkout_busy", "checkout_retryable_pre_submission", "checkout_resume_pending"];
  if (!body || !codes.includes(body.code) || !states.includes(body.attempt_state) || body.preserve_attempt !== true ||
      typeof body.retryable !== "boolean" || body.retryable !== retryCodes.includes(body.code) ||
      (body.retry_after_seconds !== undefined && (!Number.isSafeInteger(body.retry_after_seconds) || body.retry_after_seconds < 1 || body.retry_after_seconds > MAX_CHECKOUT_RETRY_SECONDS))) return false;
  return true;
}

function savedRecovery(body, attempt) {
  if (!validRecoveryFields(body) || (body.retryable
    ? !Number.isSafeInteger(body.retry_after_seconds) || !Number.isSafeInteger(body.retryAt) || body.retryAt < 0 ||
      body.retryAt > 8640000000000000
    : body.retryAt !== undefined)) {
    if (attempt) recoveryWaits.delete(attempt);
    return conservativeRecovery();
  }
  let retryAt;
  if (body.retryable) {
    const signature = JSON.stringify([body.code, body.attempt_state, body.retry_after_seconds, body.retryAt]);
    const remembered = attempt && recoveryWaits.get(attempt);
    // Clamp once per raw record, not once per read: a clock rollback must neither
    // discard the cooldown nor turn repeated storage reads into a sliding wait.
    retryAt = Math.min(remembered?.signature === signature ? remembered.retryAt : body.retryAt,
      Date.now() + body.retry_after_seconds * 1000);
    if (attempt) recoveryWaits.set(attempt, { signature, retryAt });
  } else if (attempt) recoveryWaits.delete(attempt);
  return { code: body.code, attempt_state: body.attempt_state, preserve_attempt: true, retryable: body.retryable,
    ...(body.retryable ? { retry_after_seconds: body.retry_after_seconds, retryAt } : {}) };
}

function checkoutErrorRecovery(body) {
  if (!validRecoveryFields(body)) return conservativeRecovery();
  const seconds = body.retryable ? (body.retry_after_seconds ?? (body.code === "checkout_resume_pending" ? 5 : 2)) : undefined;
  return { code: body.code, attempt_state: body.attempt_state, preserve_attempt: true, retryable: body.retryable,
    ...(seconds ? { retry_after_seconds: seconds, retryAt: Date.now() + seconds * 1000 } : {}) };
}

export function checkoutNeedsStoreHelp(recovery) {
  return recovery?.code === 'checkout_outcome_unresolved'
    && recovery.attempt_state === 'prepared' && recovery.retryable === false;
}

export function checkoutRecoveryMessage(recovery) {
  if (checkoutNeedsStoreHelp(recovery)) {
    return "Your checkout outcome is not yet known. Contact the store for help.";
  }
  const messages = {
    email_admission: "This email address cannot be used for checkout. Check the address and try again.",
    checkout_busy: "Your checkout is being prepared.",
    checkout_retryable_pre_submission: "Checkout preparation is temporarily unavailable.",
    checkout_resume_pending: "Your existing checkout is being recovered.",
    checkout_authorization_blocked: "This checkout cannot continue under the current purchase terms. Your original checkout is saved. Contact the store for help.",
    checkout_binding_conflict: "Your checkout needs review. Your original checkout is saved. Contact the store for help.",
    idempotency_conflict: "Your saved checkout differs from this request. Contact the store for help.",
    checkout_invalid_request: "This checkout request could not be accepted. Your original checkout is saved. Contact the store for help.",
  };
  const message = messages[recovery?.code] ?? "Your checkout outcome is not yet known. Your original checkout is saved. You can resume the same request.";
  if (recovery?.code === 'email_admission' && recovery.preserve_attempt) {
    return `${message} Your saved checkout request is retained; check or correct your email address and resume the same request.`;
  }
  return recovery?.retryable ? `${message} Try the same checkout again in ${Math.max(0, Math.ceil(((recovery.retryAt ?? Date.now()) - Date.now()) / 1000))} seconds.` : message;
}

export async function createCheckoutAndStorePending({ configuration, catalogueVersion, cart, revision, requestId, storage, fetchImpl, email = undefined, reviewInvitationOptIn = undefined, reviewInvitationWordingVersion = undefined, receiptOnly = false, legacyAttempt = false, expectedRequestId = undefined }) {
  const key = attemptKey(configuration);
  const volatileAttempts = attemptsFor(storage);
  const submittedCart = new Map(cart);
  const submittedRevision = revision;
  return withAttemptLock(key, async () => {
    let { attempt, durable, storedAttempt } = readBrowserAttempt(configuration, storage);
    const uncertainAttempt = legacyAttempt || attempt?.phase === 'submitted' || Boolean(attempt?.checkout);
    // Another tab may have received assistance guidance after this tab rendered.
    if (!attempt?.checkout && checkoutNeedsStoreHelp(attempt?.recovery)) {
      const error = new Error(checkoutRecoveryMessage(attempt.recovery));
      error.attemptRequestId = attempt.payload.checkout_request_id;
      if (uncertainStorageAttempts.has(attempt) && storedAttempt) {
        try {
          // Repair guidance only, never stale checkout authority or another attempt.
          saveAssistanceGuidance(storage, key, attempt, storedAttempt);
        } catch { error.storageRecoveryRequired = true; }
      }
      error.recovery = attempt.recovery;
      Object.assign(error, attempt.recovery);
      throw error;
    }
    if (expectedRequestId === null && attempt) {
      const error = new Error("A previous checkout is available. Select Resume checkout to continue that request.");
      error.receiptRecoveryRequired = true;
      throw error;
    }
    if (expectedRequestId !== undefined && expectedRequestId !== null && attempt?.payload.checkout_request_id !== expectedRequestId) {
      const error = new Error("The previous checkout changed. Reload to recover its receipt before starting another.");
      error.receiptRecoveryRequired = true;
      throw error;
    }
    if (attempt) repairUncertainStorage(configuration, storage, attempt);
    if (legacyAttempt && attempt) {
      const expectedPayload = checkoutPayload(catalogueVersion, submittedCart, requestId, reviewInvitationOptIn,
        reviewInvitationWordingVersion ?? configuration.reviewInvitationWordingVersion);
      const samePayload = Object.keys(attempt.payload).length === Object.keys(expectedPayload).length &&
        Object.entries(expectedPayload).every(([field, value]) => JSON.stringify(attempt.payload[field]) === JSON.stringify(value));
      if (!samePayload || attempt.verifier !== undefined || attempt.catalogueVersion !== catalogueVersion ||
          attempt.revision !== submittedRevision || !snapshotsEqual(attempt.items, cartSnapshot(submittedCart))) {
        const error = new Error("The previous checkout changed. Reload to recover its receipt before starting another.");
        error.receiptRecoveryRequired = true;
        throw error;
      }
    }
    if (attempt?.checkout) {
      const status = await reconcileKnownCheckout(configuration, storage, attempt, fetchImpl);
      if (status.state === "confirmed" || status.state === "expired") return status;
      if (status.state !== "pending") throw new Error("Checkout status is unknown. Check again before resuming payment.");
      if (attempt.checkout.state) return status;
    }
    if (attempt && (attempt.catalogueVersion !== catalogueVersion || attempt.revision !== submittedRevision ||
        !snapshotsEqual(attempt.items, cartSnapshot(submittedCart)))) {
      throw new Error("A previous checkout may have started. Check its receipt before starting another.");
    }
    if (attempt?.payload?.browser_challenge) {
      try {
        const bytes = Uint8Array.from(atob(attempt.verifier.replaceAll("-", "+").replaceAll("_", "/")), c => c.charCodeAt(0));
        const challenge = browserValue(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)));
        if (bytes.length !== 32 || browserValue(bytes) !== attempt.verifier || challenge !== attempt.payload.browser_challenge) throw new Error();
      } catch { throw new Error("Browser checkout state is corrupt. Use receipt recovery."); }
    } else if (attempt?.verifier) {
      throw new Error("Browser checkout state is corrupt. Use receipt recovery.");
    }
    const emailKey = `${key}:${attempt?.payload.checkout_request_id ?? requestId}`;
    const submittedEmail = checkoutEmails.get(emailKey) ?? email;
    if (configuration.checkoutEmailRequired === true) {
      if (typeof submittedEmail !== 'string' || !submittedEmail.trim()) {
        const error = new Error('Email is required for checkout.');
        error.checkoutEmailValidation = true;
        throw error;
      }
      if (typeof email === 'string' && email.trim().toLowerCase() !== submittedEmail.trim().toLowerCase()) {
        const error = new Error('Use the original email address to resume this checkout.');
        error.checkoutEmailValidation = true;
        throw error;
      }
    }
    if (!attempt) {
      const verifierBytes = crypto.getRandomValues(new Uint8Array(32));
      const verifier = browserValue(verifierBytes);
      const challenge = browserValue(new Uint8Array(await crypto.subtle.digest("SHA-256", verifierBytes)));
      attempt = { catalogueVersion, revision: submittedRevision, items: cartSnapshot(submittedCart), verifier,
        phase: "prepared", payload: { ...checkoutPayload(catalogueVersion, submittedCart, requestId, reviewInvitationOptIn,
          reviewInvitationWordingVersion ?? configuration.reviewInvitationWordingVersion), browser_challenge: challenge } };
      if (legacyAttempt) {
        delete attempt.payload.browser_challenge;
        delete attempt.verifier;
      }
      volatileAttempts.set(key, attempt);
    }
    if (attempt.phase === "prepared") {
      try { saveBrowserAttempt(storage, key, attempt); durable = true; } catch {
        let observed;
        try { observed = storage?.getItem(key); } catch { throw storageRecoveryError(); }
        if (durable || persistedAttempts.has(attempt) || (observed !== null && observed !== undefined)) {
          throw storageRecoveryError();
        }
        if (!receiptOnly) {
          const error = new Error("Browser access cannot be saved. Continue with receipt-only checkout?");
          error.receiptOnlyAvailable = true;
          error.attemptRequestId = attempt.payload.checkout_request_id;
          throw error;
        }
        // Clear any unverified pre-POST write before changing the frozen payload.
        if (storage) {
          try {
            storage.removeItem(key);
            if (storage.getItem(key) !== null) throw storageRecoveryError();
          } catch { throw storageRecoveryError(); }
        }
        delete attempt.payload.browser_challenge;
        delete attempt.verifier;
        durable = false;
      }
      attempt.phase = "submitted";
      // A failed pre-POST write is not an ambiguous purchase. No request has been sent yet.
      if (durable || attempt.verifier) {
        try { saveBrowserAttempt(storage, key, attempt); } catch {
          attempt.phase = "prepared";
          throw storageRecoveryError();
        }
      }
    }
    let checkout = attempt.checkout;
    if (!checkout || configuration.checkoutEmailRequired === true) {
      if (attempt.recovery?.retryAt > Date.now()) {
        const error = new Error(checkoutRecoveryMessage(attempt.recovery));
        error.recovery = attempt.recovery;
        throw error;
      }
      let payload = attempt.payload;
      if (configuration.checkoutEmailRequired === true) {
        // Admission PII stays in memory, never in the persisted attempt or URL.
        payload = {...payload, email: submittedEmail};
      }
      try {
        const admitted = await startCheckout(configuration, payload, fetchImpl);
        if (configuration.checkoutEmailRequired === true) checkoutEmails.set(emailKey, submittedEmail);
        if (checkout && admitted.sessionId !== checkout.sessionId) throw new Error('Checkout identity changed. Use receipt recovery.');
        checkout = admitted;
      } catch (error) {
        const admissionRefused = error.checkoutStatus === 400 && error.checkoutCode === 'email_admission';
        if (admissionRefused) {
          error.checkoutAttemptPreserved = uncertainAttempt;
          error.code = 'email_admission';
          error.preserve_attempt = uncertainAttempt;
          error.attempt_state = uncertainAttempt ? 'unresolved' : 'not_submitted';
          error.retryable = false;
          if (uncertainAttempt) error.recovery = {code: 'email_admission', attempt_state: 'unresolved',
            preserve_attempt: true, retryable: false};
          error.message = checkoutRecoveryMessage({code: 'email_admission', preserve_attempt: uncertainAttempt});
        }
        if (admissionRefused && !attempt.checkout) checkoutEmails.delete(emailKey);
        if (admissionRefused && !uncertainAttempt) {
          try {
            storage?.removeItem(key);
            if (storage && storage.getItem(key) !== null) throw storageRecoveryError();
            volatileAttempts.delete(key);
          } catch {
            error.checkoutAttemptPreserved = error.preserve_attempt = true;
            error.attempt_state = 'unresolved';
            error.storageRecoveryRequired = true;
            error.recovery = {code: 'email_admission', attempt_state: 'unresolved', preserve_attempt: true, retryable: false};
            attempt.recovery = error.recovery;
            uncertainStorageAttempts.add(attempt);
            error.message += ' Browser state could not be cleared. Restore browser storage access and retry.';
          }
          throw error;
        }
        if (configuration.checkoutEmailRequired === true && !uncertainAttempt && !admissionRefused &&
            !(error.checkoutStatus >= 400 && error.checkoutStatus < 500)) checkoutEmails.set(emailKey, submittedEmail);
        recoveryWaits.delete(attempt);
        attempt.recovery = error.recovery ?? conservativeRecovery();
        error.recovery = attempt.recovery;
        if (checkoutNeedsStoreHelp(attempt.recovery)) error.attemptRequestId = attempt.payload.checkout_request_id;
        if (durable || attempt.verifier) {
          try { saveBrowserAttempt(storage, key, attempt, true); } catch (storageError) {
            if (!checkoutNeedsStoreHelp(attempt.recovery)) throw storageError;
            error.storageRecoveryRequired = true;
            error.message = checkoutRecoveryMessage(attempt.recovery);
          }
        }
        throw error;
      }
      delete attempt.recovery;
      attempt.checkout = checkout;
      volatileAttempts.set(key, attempt);
    }
    if (durable || attempt.verifier) saveBrowserAttempt(storage, key, attempt, true);
    saveAttemptHandover(configuration, storage, attempt);
    if (durable || attempt.verifier) saveAttemptPending(configuration, storage, attempt);
    else storePendingCheckout(storage, checkout, attempt.catalogueVersion, new Map(attempt.items), attempt.revision);
    return checkout;
  });
}

export async function checkoutStatus(configuration, sessionId, fetchImpl = fetch, signal) {
  return (await checkoutStatusDetails(configuration, sessionId, fetchImpl, signal))?.state ?? null;
}

export async function checkoutStatusDetails(configuration, sessionId, fetchImpl = fetch, signal) {
  if (!validSessionId(sessionId)) return null;
  try {
    const response = await fetchImpl(
      `${configuration.apiBaseUrl}/checkout-status?session_id=${encodeURIComponent(sessionId)}`,
      signal ? { signal } : undefined,
    );
    if (!response.ok) return null;
    const result = await response.json();
    if (!["pending", "confirmed", "expired"].includes(result?.state)) return null;
    const receipt = result.state === "confirmed" ? verifiedReceipt(result.receipt) : null;
    return { state: result.state, ...(receipt ? { receipt } : {}) };
  } catch {
    return null;
  }
}

export async function pollCheckoutStatus(
  configuration, sessionId, fetchImpl = fetch, sleep = delay, deadlineMs = 30_000, now = Date.now,
) {
  return (await pollCheckoutDetails(configuration, sessionId, fetchImpl, sleep, deadlineMs, now))?.state ?? null;
}

export async function pollCheckoutDetails(
  configuration, sessionId, fetchImpl = fetch, sleep = delay, deadlineMs = 30_000, now = Date.now,
) {
  const deadline = now() + deadlineMs;
  let lastState = null;
  for (const delayMs of RETURN_POLL_DELAYS_MS) {
    const beforeSleep = deadline - now();
    if (beforeSleep <= 0) return lastState;
    if (delayMs) await sleep(Math.min(delayMs, beforeSleep));
    const remaining = deadline - now();
    if (remaining <= 0) return lastState;
    const result = await checkoutStatusBeforeDeadline(configuration, sessionId, fetchImpl, remaining);
    if (result?.state === "confirmed" || result?.state === "expired") return result;
    if (result?.state === "pending") lastState = result;
    else return lastState;
  }
  return lastState;
}

export async function processCheckoutReturn({ configuration, sessionId, storage, catalogue, cart, revision, poll, fetchImpl }) {
  const result = await poll(configuration, sessionId);
  const state = typeof result === "string" ? result : result?.state ?? null;
  if (state !== "confirmed") {
    if (state === "expired") await finishBrowserAttempt(configuration, storage, sessionId);
    return { state, cleared: false };
  }
  let cleared = false;
  let lockEntered = false;
  try {
    cleared = await withAttemptLock(attemptKey(configuration), () => {
      lockEntered = true;
      const attempt = loadBrowserAttempt(configuration, storage);
      if (attempt?.checkout?.sessionId === sessionId) {
        saveAttemptHandover(configuration, storage, attempt);
        if (persistedAttempts.has(attempt) || attempt.verifier || attempt.checkout.proof) {
          saveAttemptPending(configuration, storage, attempt);
          saveBrowserAttempt(storage, attemptKey(configuration), attempt, true);
        } else storePendingCheckout(storage, attempt.checkout, attempt.catalogueVersion, new Map(attempt.items), attempt.revision);
        uncertainStorageAttempts.delete(attempt);
      }
      const current = loadPersistedCart(storage, catalogue);
      const pending = loadPendingCheckout(storage);
      const matched = matchingPendingCheckout(sessionId, pending, current.cart, current.revision, catalogue.version);
      if (matched) {
        cart.clear();
        try { storage?.removeItem(CART_STORAGE_KEY); } catch { /* storage is optional */ }
      }
      consumePendingCheckout(storage, sessionId);
      retireBrowserAttempt(configuration, storage, sessionId);
      return matched;
    });
  } catch {
    const receipt = verifiedReceipt(result?.receipt);
    // Durable session-matched proof can be read/exchanged without mutating shared state.
    const accessPath = await exchangeBrowserHandover(configuration, storage, sessionId, fetchImpl);
    return { state, cleared: false, ...(lockEntered || !accessPath ? { storageRecoveryRequired: true } : {}),
      ...(accessPath ? { accessPath } : {}), ...(receipt ? { receipt } : {}) };
  }
  const receipt = verifiedReceipt(result?.receipt);
  const accessPath = await exchangeBrowserHandover(configuration, storage, sessionId, fetchImpl);
  return { state, cleared, ...(receipt ? { receipt } : {}), ...(accessPath ? { accessPath } : {}) };
}

export function successReturnPath(pathname, state) {
  return state === "confirmed" || state === "expired" ? pathname : null;
}

export function confirmedCheckoutView(_cleared, receipt, products = [], storageRecoveryRequired = false) {
  const verified = verifiedReceipt(receipt);
  // Current catalogue titles are display labels, not historical receipt data.
  const titles = new Map(products.map(product => [product.product_key, product.title]));
  return {
    checkoutLocked: false,
    message: storageRecoveryRequired ? "Your order is confirmed. Purchase access could not be saved in this browser. Restore browser storage access, then refresh this page to try again. You do not need to pay again." : "Your order is confirmed.",
    actionLabel: "Continue shopping",
    ...(verified ? { receipt: verified,
    ...(verified.order_reference ? { orderReference: verified.order_reference } : {}),
    purchasedItems: verified.items.map(item => {
      const title = titles.get(item.product_key);
      const label = typeof title === "string" && title.trim() && title.trim() !== item.product_key ? title : "Purchased item";
      return `${label} × ${item.quantity} (${money(item.unit_amount_minor, verified.currency)} each)`;
    }),
    } : {}),
  };
}

export function expiredCheckoutView() {
  return {
    checkoutLocked: false,
    message: "This Checkout expired. Your cart is ready for another purchase.",
    actionLabel: "Continue shopping",
  };
}

export function unconfirmedCheckoutView(state) {
  if (state === "pending") {
    return {
      checkoutLocked: true,
      message: "Your order is still being confirmed. You can safely close this page.",
      actionLabel: "Check order status again",
    };
  }
  return {
    checkoutLocked: true,
    message: "We could not confirm this checkout. Check order status again.",
    actionLabel: "Check order status again",
  };
}

export function cancelledCheckoutView() {
  return { checkoutLocked: false, message: "Checkout cancelled. Your cart is ready when you are." };
}

export async function loadCatalogue(configuration, fetchImpl = fetch) {
  if (configuration.previewCatalogue) return configuration.previewCatalogue;
  if (!configuration.apiBaseUrl) throw new Error("Storefront configuration has no catalogue source.");
  const response = await fetchImpl(`${configuration.apiBaseUrl}/catalogue`);
  if (!response.ok) throw new Error("Catalogue could not be loaded.");
  const catalogue = await response.json();
  if (catalogue.checkout_email_required === true) configuration.checkoutEmailRequired = true;
  return catalogue;
}

function validSessionId(value) {
  return typeof value === "string" && CHECKOUT_SESSION_ID_RE.test(value);
}

// Receipts originate only in the status response, never a pending snapshot or current catalogue/cart.
function validOrderReference(value) {
  return typeof value === "string" && value.length === 35 && /^cr_[a-f0-9]{32}$/.test(value);
}

export function orderReferenceElement(value, ownerDocument) {
  if (!validOrderReference(value)) return null;
  const reference = ownerDocument.createElement("p");
  reference.className = "cr-confirmation-reference";
  reference.textContent = `Order reference: ${value}`;
  return reference;
}

function verifiedReceipt(value) {
  if (!value || !/^[A-Za-z]{3}$/.test(value.currency) || !Array.isArray(value.items) || !value.items.length) return null;
  const keys = new Set();
  const items = [];
  for (const item of value.items) {
    if (!item || typeof item.product_key !== "string" || !item.product_key.trim() || keys.has(item.product_key) ||
        !Number.isSafeInteger(item.quantity) || item.quantity < 1 ||
        !Number.isSafeInteger(item.unit_amount_minor) || item.unit_amount_minor < 0) return null;
    keys.add(item.product_key);
    items.push({ product_key: item.product_key, quantity: item.quantity, unit_amount_minor: item.unit_amount_minor });
  }
  const reference = validOrderReference(value.order_reference) ? value.order_reference : null;
  return { currency: value.currency, items, ...(reference ? { order_reference: reference } : {}) };
}

function validSnapshot(value) {
  return Array.isArray(value) && value.every((item) => Array.isArray(item) && item.length === 2 && typeof item[0] === "string" && Number.isSafeInteger(item[1]) && item[1] > 0);
}

function snapshotsEqual(left, right) {
  return JSON.stringify(left) === JSON.stringify(right);
}

function delay(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

async function checkoutStatusBeforeDeadline(configuration, sessionId, fetchImpl, millisecondsRemaining) {
  return withRequestDeadline(signal => checkoutStatusDetails(configuration, sessionId, fetchImpl, signal), millisecondsRemaining);
}

async function withRequestDeadline(action, millisecondsRemaining) {
  if (millisecondsRemaining <= 0) return null;
  const controller = new AbortController();
  let timeoutId;
  const timeout = new Promise((resolve) => {
    timeoutId = setTimeout(() => {
      controller.abort();
      resolve(null);
    }, millisecondsRemaining);
  });
  try {
    return await Promise.race([action(controller.signal), timeout]);
  } finally {
    clearTimeout(timeoutId);
  }
}

function money(amountMinor, currency) {
  return new Intl.NumberFormat(undefined, { style: "currency", currency }).format(amountMinor / 100);
}

function checkoutRequestId() {
  return `checkout_${crypto.randomUUID().replaceAll("-", "")}`;
}

function unknownStorageAccess() {
  throw new Error("Browser storage access is unknown. Restore access and reload before retrying checkout.");
}

// A denied property read cannot establish that no prior checkout exists.
const UNKNOWN_BROWSER_STORAGE = Object.freeze({
  getItem: unknownStorageAccess, setItem: unknownStorageAccess, removeItem: unknownStorageAccess,
});

export function browserStorage() {
  try { return window.localStorage; } catch { return UNKNOWN_BROWSER_STORAGE; }
}

function returnDetails(location) {
  const params = new URLSearchParams(location.search);
  return { checkout: params.get("checkout"), sessionId: params.get("session_id") };
}

async function boot() {
  const configuration = window.CARTRAY_STOREFRONT;
  const status = document.querySelector("#status");
  const productsElement = document.querySelector("#products");
  const cartElement = document.querySelector("#cart");
  const checkoutButton = document.querySelector("#checkout");
  const guidanceSaveButton = document.createElement('button');
  guidanceSaveButton.type = 'button'; guidanceSaveButton.id = 'save-checkout-status';
  guidanceSaveButton.textContent = 'Save checkout status'; guidanceSaveButton.hidden = true;
  checkoutButton.after(guidanceSaveButton);
  const continueShopping = document.querySelector("#continue-shopping");
  const reviewInvitationChoice = document.querySelector("#review-invitation-choice");
  const reviewInvitationOptIn = document.querySelector("#review-invitation-opt-in");
  const permissionWording = reviewInvitationChoice?.querySelector('[data-review-invitation-wording]');
  if (permissionWording && configuration?.reviewInvitationWording) permissionWording.textContent = configuration.reviewInvitationWording;
  if (reviewInvitationChoice) reviewInvitationChoice.hidden = !configuration?.reviewInvitationsEnabled;
  if (reviewInvitationOptIn) reviewInvitationOptIn.checked = configuration?.reviewInvitationDefaultChecked === true;
  if (!configuration) {
    status.textContent = "Storefront configuration is missing. Run the storefront build before serving this page.";
    return;
  }
  let catalogue;
  try { catalogue = await loadCatalogue(configuration); } catch {
    status.textContent = "Catalogue is currently unavailable.";
    return;
  }
  let storage = browserStorage();
  const restored = loadPersistedCart(storage, catalogue);
  let emailInput;
  if (configuration.checkoutEmailRequired === true) {
    const label = document.createElement('label');
    label.className = 'checkout-email field'; label.textContent = 'Email address';
    emailInput = document.createElement('input');
    emailInput.type = 'email'; emailInput.name = 'email'; emailInput.autocomplete = 'email';
    emailInput.required = true;
    label.append(emailInput); checkoutButton.before(label);
  }
  const cart = restored.cart;
  let revision = restored.revision;
  const returning = returnDetails(window.location);
  let checkoutLocked = returning.checkout === "complete";
  let attemptPending = false;
  let attemptReadUnknown = false;
  let pendingRequestId;
  let recovery;
  let guidanceSaveRequestId;
  let recoveryTimer;
  const checkoutLabel = checkoutButton.textContent;
  const addButtons = [];

  function refreshAttemptState() {
    try {
      const attempt = configuration.checkoutEnabled ? loadBrowserAttempt(configuration, storage) : null;
      attemptPending = Boolean(attempt);
      attemptReadUnknown = false;
      pendingRequestId = attempt?.payload.checkout_request_id;
      recovery = attempt?.recovery;
      if (attempt && reviewInvitationOptIn) reviewInvitationOptIn.checked = attempt.payload.review_invitation_opt_in === true;
    } catch (error) {
      attemptPending = true;
      attemptReadUnknown = true;
      if (checkoutNeedsStoreHelp(error.recovery)) recovery = error.recovery;
    }
  }

  function recoveryMessage() {
    if (attemptReadUnknown && !checkoutNeedsStoreHelp(recovery)) return "Browser checkout state could not be read. Restore browser storage access and reload before retrying.";
    if (recovery) return checkoutRecoveryMessage(recovery);
    return "A previous checkout may still be open. Select Resume checkout to retry the same request.";
  }

  function renderCart() {
    refreshAttemptState();
    clearTimeout(recoveryTimer);
    if (recovery?.retryAt > Date.now()) {
      recoveryTimer = setTimeout(() => { renderCart(); status.textContent = recoveryMessage(); }, recovery.retryAt - Date.now());
    }
    cartElement.replaceChildren();
    for (const product of catalogue.products) {
      const quantity = cart.get(product.product_key);
      if (!quantity) continue;
      const line = document.createElement("li");
      line.textContent = `${product.title} × ${quantity}`;
      cartElement.append(line);
    }
    const needsHelp = checkoutNeedsStoreHelp(recovery);
    guidanceSaveButton.hidden = !guidanceSaveRequestId || !needsHelp;
    guidanceSaveButton.disabled = checkoutLocked;
    checkoutButton.disabled = needsHelp || checkoutLocked || attemptReadUnknown || recovery?.retryAt > Date.now() || !configuration.checkoutEnabled || (!attemptPending && cart.size === 0);
    checkoutButton.textContent = needsHelp ? "Checkout needs assistance" : attemptReadUnknown ? "Check previous checkout" : attemptPending ? "Resume checkout" : checkoutLabel;
    for (const add of addButtons) add.disabled = checkoutLocked || attemptPending;
    if (reviewInvitationOptIn) reviewInvitationOptIn.disabled = checkoutLocked || attemptPending;
  }

  function updateCart(product) {
    refreshAttemptState();
    if (checkoutLocked || attemptPending) {
      renderCart();
      return;
    }
    addToCart(cart, product);
    revision += 1;
    persistCart(storage, catalogue.version, cart, revision);
    renderCart();
  }

  for (const product of catalogue.products) {
    if (configuration.productKey && configuration.productKey !== product.product_key) continue;
    const card = document.createElement("article");
    card.className = "product";
    card.dataset.productKey = product.product_key;
    let image;
    if (typeof product.image_url === "string") {
      image = document.createElement("img");
      image.src = product.image_url;
      image.alt = "";
      image.loading = "lazy";
    }
    const title = document.createElement("h3");
    title.textContent = product.title;
    let description;
    if (typeof product.short_description === "string") {
      description = document.createElement("p");
      description.className = "product-description";
      description.textContent = product.short_description;
    }
    const price = document.createElement("p");
    price.textContent = money(product.amount_minor, product.currency);
    const add = document.createElement("button");
    add.type = "button";
    add.textContent = "Add to cart";
    add.addEventListener("click", () => updateCart(product));
    addButtons.push(add);
    if (image) card.append(image);
    card.append(title);
    const productPath = configuration.productPaths?.[product.product_key];
    if (typeof productPath === "string" && /^\/products\/[a-z0-9-]+\/$/.test(productPath)) {
      const link = document.createElement("a");
      link.href = productPath;
      link.textContent = `View ${product.title}`;
      card.append(link);
    }
    if (description) card.append(description);
    card.append(price, add);
    productsElement.append(card);
  }
  status.textContent = configuration.checkoutEnabled ? "" : "Preview catalogue: cart interactions are enabled; checkout is disabled.";
  renderCart();
  if (attemptPending && returning.checkout !== "complete") status.textContent = recoveryMessage();

  if (configuration.checkoutEnabled) {
    guidanceSaveButton.addEventListener('click', async () => {
      if (checkoutLocked || !guidanceSaveRequestId) return;
      checkoutLocked = true; renderCart();
      try {
        const result = await repairCheckoutAssistance(configuration, browserStorage(), guidanceSaveRequestId);
        guidanceSaveRequestId = undefined;
        status.textContent = result.message;
      } catch (error) {
        if (error.assistanceSaveBlocked) guidanceSaveRequestId = undefined;
        status.textContent = error.message;
      }
      checkoutLocked = false; renderCart();
      status.tabIndex = -1; status.focus?.();
    });
    checkoutButton.addEventListener("click", async () => {
      if (checkoutLocked || checkoutButton.disabled) return;
      if (emailInput && !emailInput.reportValidity()) return;
      const resumeRequestId = pendingRequestId ?? null;
      checkoutLocked = true;
      renderCart();
      const submit = (receiptOnly, expectedRequestId = resumeRequestId) => {
        storage = browserStorage();
        const attempt = loadBrowserAttempt(configuration, storage);
        const resume = attempt && expectedRequestId === attempt.payload.checkout_request_id;
        return createCheckoutAndStorePending({
          configuration,
          // Resume the frozen request without replacing a newer cart from another tab.
          catalogueVersion: resume ? attempt.catalogueVersion : catalogue.version,
          cart: resume ? new Map(attempt.items) : cart,
          revision: resume ? attempt.revision : revision,
          requestId: expectedRequestId ?? checkoutRequestId(),
          expectedRequestId,
          reviewInvitationOptIn: configuration.reviewInvitationsEnabled ? reviewInvitationOptIn?.checked === true : undefined,
          email: emailInput?.value,
          storage,
          receiptOnly,
        });
      };
      try {
        const checkout = await submit(false);
        window.location.assign(checkout.state ? checkoutRecoveryPath(window.location.pathname, checkout) : checkout.url);
      } catch (error) {
        let checkoutError = error;
        if (error.receiptOnlyAvailable && window.confirm('Browser access cannot be saved. Continue with receipt-only checkout?')) {
          try {
            const checkout = await submit(true, error.attemptRequestId);
            window.location.assign(checkout.state ? checkoutRecoveryPath(window.location.pathname, checkout) : checkout.url);
            return;
          } catch (retryError) { checkoutError = retryError; }
        }
        checkoutLocked = false;
        if (checkoutError.assistanceSaveBlocked) guidanceSaveRequestId = undefined;
        else if (checkoutNeedsStoreHelp(checkoutError.recovery) && checkoutError.storageRecoveryRequired) {
          guidanceSaveRequestId = checkoutError.attemptRequestId;
        }
        renderCart();
        status.textContent = checkoutError.storageRecoveryRequired || checkoutError.receiptRecoveryRequired || checkoutError.checkoutEmailValidation || checkoutError.checkoutCode === 'email_admission'
          ? checkoutError.message : attemptPending ? recoveryMessage() : "Checkout is currently unavailable.";
      }
    });
  }

  if (returning.checkout === "cancelled") {
    status.textContent = attemptPending ? recoveryMessage() : cancelledCheckoutView().message;
    if (!attemptPending) window.history.replaceState(null, "", window.location.pathname);
  }
  if (returning.checkout === "complete") {
    status.textContent = "Confirming your order…";
    const result = await processCheckoutReturn({
      configuration,
      sessionId: returning.sessionId,
      storage,
      catalogue,
      cart,
      revision,
      poll: pollCheckoutDetails,
    });
    if (result.state === "confirmed") {
      if (result.cleared) revision = 0;
      const view = confirmedCheckoutView(result.cleared, result.receipt, catalogue.products, result.storageRecoveryRequired);
      checkoutLocked = view.checkoutLocked;
      // Keep the public session reference so refresh can retry a lost exchange response.
      continueShopping.href = result.storageRecoveryRequired ? window.location.pathname + window.location.search : window.location.pathname;
      continueShopping.textContent = result.storageRecoveryRequired ? "Try purchase access again" : view.actionLabel;
      continueShopping.hidden = false;
      status.textContent = view.message;
      if (result.accessPath) {
        const access = document.createElement("a");
        access.href = result.accessPath;
        access.textContent = "Access your purchase";
        access.referrerPolicy = "no-referrer";
        status.after(access);
      }
      if (view.orderReference) {
        status.after(orderReferenceElement(view.orderReference, document));
      }
      if (view.purchasedItems) {
        const receipt = document.createElement("ul");
        receipt.setAttribute("aria-label", "Purchased items");
        for (const text of view.purchasedItems) {
          const line = document.createElement("li");
          line.textContent = text;
          receipt.append(line);
        }
        status.after(receipt);
      }
    } else if (result.state === "expired") {
      const view = expiredCheckoutView();
      checkoutLocked = view.checkoutLocked;
      window.history.replaceState(null, "", successReturnPath(window.location.pathname, result.state));
      continueShopping.href = window.location.pathname;
      continueShopping.textContent = view.actionLabel;
      continueShopping.hidden = false;
      status.textContent = view.message;
    } else {
      const view = unconfirmedCheckoutView(result.state);
      checkoutLocked = view.checkoutLocked;
      continueShopping.href = window.location.href;
      continueShopping.textContent = view.actionLabel;
      continueShopping.hidden = false;
      status.textContent = view.message;
    }
    renderCart();
    return;
  }
}

if (typeof document !== "undefined" && !document.querySelector('[data-cartray-presenter="gel"]')) boot();

