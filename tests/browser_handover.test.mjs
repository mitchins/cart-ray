import assert from 'node:assert/strict';
import test from 'node:test';
import { createCheckoutAndStorePending, exchangeBrowserHandover, loadBrowserAttempt,
  persistCart, processCheckoutReturn, reconcileBrowserAttempt, finishBrowserAttempt,
  checkoutRecoveryMessage } from '../storefront/app.js';

const configuration = { checkoutEnabled: true, apiBaseUrl: 'https://native.test/cartray' };
const catalogue = { version: 'test-v1', products: [{product_key:'A', max_quantity:5}] };
const proof = 'public-signed-proof';
const path = `/order-access#token=${'A'.repeat(43)}`;
const result = { checkout_url:'https://checkout.stripe.test/session', session_id:'cs_test_native', browser_proof:proof };
const attemptKey = `cartray.browser-attempt.v1:${encodeURIComponent(configuration.apiBaseUrl)}`;
const handoverKey = `${attemptKey}:cs_test_native`;

function storageFixture() {
  const data = new Map();
  return {data, getItem:k=>data.get(k) ?? null, setItem:(k,v)=>data.set(k,v), removeItem:k=>data.delete(k)};
}
function options(storage, overrides={}) {
  return {configuration, catalogueVersion:catalogue.version, cart:new Map([['A',1]]), revision:1,
    requestId:'checkout_native', storage, reviewInvitationOptIn:true,
    reviewInvitationWordingVersion:'review-invitation-v4', ...overrides};
}
function response(value=result) { return {ok:true,status:201, json:async()=>value}; }

test('non-retryable prepared guidance preserves the attempt and directs the buyer to the store', async () => {
    const storage = storageFixture(); let posts = 0;
    await assert.rejects(createCheckoutAndStorePending(options(storage, { fetchImpl: async () => {
      posts++;
      return { ok: false, status: 409, json: async () => ({ code: 'checkout_outcome_unresolved',
        attempt_state: 'prepared', preserve_attempt: true, retryable: false }) };
    } })), error => {
      assert.equal(error.recovery.retryable, false);
      assert.match(error.message, /Contact the store/);
      assert.doesNotMatch(error.message, /resume|try again|payment (?:has )?failed|new checkout/i);
      return true;
    });
    const bytes = storage.getItem(attemptKey);
    const saved = loadBrowserAttempt(configuration, storage);
    assert.equal(saved.payload.checkout_request_id, 'checkout_native');
    assert.equal(saved.recovery.attempt_state, 'prepared');
    assert.equal(saved.recovery.retryable, false);
    const message = checkoutRecoveryMessage(saved.recovery);
    assert.doesNotMatch(message, /saved/i);
    assert.match(message, /Contact the store/);
    assert.doesNotMatch(message, /resume|try again|payment (?:has )?failed|new checkout/i);
    assert.equal(storage.getItem(attemptKey), bytes);
    assert.equal(posts, 1, 'rendering or reloading guidance must not POST another checkout');
});

const customerHelp = {
  code: 'checkout_outcome_unresolved', attempt_state: 'prepared', preserve_attempt: true, retryable: false,
};

function assertCustomerHelp(error) {
  assert.deepEqual(error.recovery, customerHelp);
  assert.equal(error.code, customerHelp.code);
  assert.equal(error.attempt_state, customerHelp.attempt_state);
  assert.match(error.message, /Contact the store/);
  assert.doesNotMatch(error.message, /saved|resume|try again|new checkout/i);
  assert.equal(error.preserve_attempt, true);
  assert.equal(error.retryable, false);
}

for (const mode of ['throw', 'silent']) for (const repeatFailure of [false, true]) {
  test(`native repairs only Customer assistance after ${mode} write failure (repeat: ${repeatFailure})`, async () => {
    const storage = storageFixture(), write = storage.setItem, bodies = [];
    const config = {...configuration, checkoutEmailRequired: true};
    let blocked = true, guidanceWrites = 0;
    storage.setItem = (key, value) => {
      if (key === attemptKey && JSON.parse(value).recovery) {
        guidanceWrites++;
        if (blocked) {
          if (mode === 'throw') throw new Error('storage unavailable');
          return;
        }
      }
      write(key, value);
    };
    const fetchImpl = async (_url, request) => {
      bodies.push(JSON.parse(request.body));
      return {ok: false, status: 409, json: async () => ({...customerHelp})};
    };
    const opts = options(storage, {configuration: config, email: 'buyer@example.test', fetchImpl});
    const expectHelp = () => assert.rejects(createCheckoutAndStorePending(opts), error => {
      assertCustomerHelp(error);
      assert.equal(error.storageRecoveryRequired, blocked ? true : undefined);
      return true;
    });
    await expectHelp();
    const submitted = JSON.parse(storage.getItem(attemptKey));
    assert.equal(submitted.phase, 'submitted');
    assert.equal(submitted.recovery, undefined);
    assert.equal(submitted.payload.checkout_request_id, opts.requestId);
    assert.deepEqual(bodies, [{...submitted.payload, email: opts.email}]);
    // A durable-only field distinguishes a guidance patch from rewriting the in-memory attempt.
    const durable = {...submitted, marker: 'retain-on-repair'};
    write(attemptKey, JSON.stringify(durable));
    if (repeatFailure) {
      await expectHelp();
      assert.equal(storage.getItem(attemptKey), JSON.stringify(durable));
    }
    blocked = false;
    await expectHelp();
    const repaired = storage.getItem(attemptKey);
    assert.deepEqual(JSON.parse(repaired), {...durable, recovery: customerHelp});
    await expectHelp();
    assert.equal(guidanceWrites, repeatFailure ? 3 : 2, 'durable guidance is not rewritten');
    await withNativeStorefront(storage, fetchImpl, async ({checkout, elements, navigations}) => {
      assert.equal(checkout.disabled, true);
      assert.equal(checkout.textContent, 'Checkout needs assistance');
      assert.match(elements.get('#status').textContent, /Contact the store/);
      assert.deepEqual(navigations, []);
    }, '', config);
    assert.equal(storage.getItem(attemptKey), repaired);
    assert.equal(bodies.length, 1);
  });
}

for (const scenario of ['clock rollback', 'newer tab']) {
  test(`unsaved Customer assistance outranks active cooldown after ${scenario}`, async t => {
    t.mock.timers.enable({apis: ['Date'], now: 1000});
    const storage = storageFixture(), write = storage.setItem, bodies = [];
    const cooldown = {code: 'checkout_retryable_pre_submission', attempt_state: 'prepared',
      preserve_attempt: true, retryable: true, retry_after_seconds: 2};
    const request = (client, recovery) => client(options(storage, {fetchImpl: async (_url, req) => {
      bodies.push(req.body);
      return {ok: false, status: recovery.retryable ? 503 : 409, json: async () => ({...recovery})};
    }}));
    if (scenario === 'clock rollback') {
      await assert.rejects(request(createCheckoutAndStorePending, cooldown), {code: cooldown.code});
      t.mock.timers.setTime(3100);
    }
    storage.setItem = (key, value) => {
      if (key === attemptKey && JSON.parse(value).recovery?.code === customerHelp.code) throw Error('blocked');
      write(key, value);
    };
    await assert.rejects(request(createCheckoutAndStorePending, customerHelp), error => {
      assertCustomerHelp(error);
      return error.storageRecoveryRequired === true;
    });
    storage.setItem = write;
    if (scenario === 'clock rollback') t.mock.timers.setTime(1500);
    else {
      const other = await import('../storefront/app.js?newer-cooldown-tab');
      await assert.rejects(request(other.createCheckoutAndStorePending, cooldown), {code: cooldown.code});
    }
    const durable = JSON.parse(storage.getItem(attemptKey));
    assert.ok(durable.recovery.retryAt > Date.now());
    assert.deepEqual(loadBrowserAttempt(configuration, storage).recovery, customerHelp);
    assert.deepEqual(JSON.parse(storage.getItem(attemptKey)), durable, 'a read alone never repairs');
    await assert.rejects(request(createCheckoutAndStorePending, cooldown), error => {
      assertCustomerHelp(error);
      return error.storageRecoveryRequired === undefined;
    });
    assert.deepEqual(JSON.parse(storage.getItem(attemptKey)), {...durable, recovery: customerHelp});
    assert.equal(bodies.length, 2);
    assert.equal(bodies[0], bodies[1]);
  });
}

async function clickSaveStatus(elements, {expectHelp = true} = {}) {
  const button = elements.get('#save-checkout-status');
  assert.equal(button?.textContent, 'Save checkout status');
  assert.ok(!button.hidden && !button.disabled);
  const saving = button.listeners.get('click')();
  assert.equal(button.disabled, true, 'cannot start a second repair while saving');
  assert.equal(elements.get('#checkout').disabled, true);
  await saving;
  assert.equal(elements.get('#checkout').disabled, expectHelp);
  if (!expectHelp) assert.equal(elements.get('#checkout').textContent, 'Resume checkout');
}

for (const failure of ['getItem', 'localStorage getter']) {
  test(`native Save checkout status survives a failed ${failure} and restores assistance on fresh boot`,
    () => verifyNativeStatusRepair(failure));
}

async function verifyNativeStatusRepair(failure) {
  const storage = storageFixture(), read = storage.getItem, write = storage.setItem;
  const bodies = [], writes = [];
  let unreadable = false;
  storage.setItem = (key, value) => {
    if (unreadable) writes.push(key);
    else if (key === attemptKey && JSON.parse(value).recovery) {
      unreadable = true;
      throw Error('guidance write failed');
    }
    write(key, value);
  };
  storage.getItem = key => {
    if (failure === 'getItem' && unreadable && key === attemptKey) throw Error('attempt read failed');
    return read(key);
  };
  const fetchImpl = async (_url, req) => {
    bodies.push(JSON.parse(req.body));
    return {ok: false, status: 409, json: async () => ({...customerHelp})};
  };
  await withNativeStorefront(storage, fetchImpl, async ({client, add, checkout, elements, navigations}) => {
    add.listeners.get('click')();
    await checkout.listeners.get('click')();
    assert.match(elements.get('#status').textContent, /Contact the store/);
    assert.equal(checkout.textContent, 'Checkout needs assistance');
    assert.equal(checkout.disabled, true);
    assert.equal(add.disabled, true);
    const frozen = read(attemptKey), submitted = JSON.parse(frozen);
    assert.deepEqual(submitted.payload, bodies[0]);
    if (failure === 'localStorage getter') {
      const original = Object.getOwnPropertyDescriptor(window, 'localStorage');
      let denied = 0;
      Object.defineProperty(window, 'localStorage', {
        configurable: true, get() { denied++; throw Error('property access denied'); }
      });
      try {
        await clickSaveStatus(elements);
        assert.ok(denied > 0);
        assert.equal(elements.get('#status').textContent, 'Checkout status could not be verified. Contact the store for help.');
      } finally {
        Object.defineProperty(window, 'localStorage', original);
      }
    } else {
      assert.throws(() => client.loadBrowserAttempt(configuration, storage), error => {
        assertCustomerHelp(error);
        return error.storageRecoveryRequired === true;
      });
      await clickSaveStatus(elements);
    }
    assert.match(elements.get('#status').textContent, /Contact the store/);
    assert.doesNotMatch(elements.get('#status').textContent, /saved|resume/i);
    assert.deepEqual(writes, []);
    assert.equal(read(attemptKey), frozen);
    unreadable = false;
    storage.setItem = write;
    await clickSaveStatus(elements);
    assert.equal(elements.get('#status').textContent, 'Checkout status saved. Contact the store for help.');
    assert.ok(elements.get('#save-checkout-status')?.hidden ?? true);
    assert.deepEqual(JSON.parse(read(attemptKey)), {...submitted, recovery: customerHelp});
    assert.equal(bodies.length, 1);
    assert.deepEqual(navigations, []);
  });
  const restored = storageFixture();
  for (const [name, bytes] of storage.data) restored.setItem(name, bytes);
  await withNativeStorefront(restored, fetchImpl, async ({checkout, elements, navigations}) => {
    assert.equal(checkout.disabled, true);
    assert.equal(checkout.textContent, 'Checkout needs assistance');
    assert.match(elements.get('#status').textContent, /Contact the store/);
    assert.ok(elements.get('#save-checkout-status')?.hidden ?? true);
    assert.deepEqual(navigations, []);
  });
  assert.deepEqual([...restored.data], [...storage.data]);
  assert.equal(bodies.length, 1);
}

for (const change of ['replacement', 'known Session', 'missing']) {
  test(`native Save checkout status cannot overwrite a ${change} attempt`, async () => {
    const storage = storageFixture(), write = storage.setItem;
    storage.setItem = (key, value) => {
      if (key === attemptKey && JSON.parse(value).recovery) return;
      write(key, value);
    };
    let requests = 0;
    await withNativeStorefront(storage, async () => {
      requests++;
      return {ok: false, status: 409, json: async () => ({...customerHelp})};
    }, async ({client, add, checkout, elements, navigations}) => {
      add.listeners.get('click')();
      await checkout.listeners.get('click')();
      const record = JSON.parse(storage.getItem(attemptKey));
      const originalId = record.payload.checkout_request_id;
      if (change === 'replacement') record.payload.checkout_request_id = 'checkout_' + 'b'.repeat(32);
      if (change === 'known Session') record.checkout = {sessionId: result.session_id, url: result.checkout_url};
      if (change === 'missing') storage.removeItem(attemptKey);
      else write(attemptKey, JSON.stringify(record));
      const before = [...storage.data], mutations = [];
      storage.setItem = (key, value) => { mutations.push(key); write(key, value); };
      await clickSaveStatus(elements, {expectHelp: change !== 'known Session'});
      assert.deepEqual(mutations, []);
      assert.deepEqual([...storage.data], before);
      assert.deepEqual(navigations, []);
      assert.equal(requests, 1);
      const message = elements.get('#status').textContent;
      assert.doesNotMatch(message, /status saved/i);
      if (change === 'known Session') {
        assert.match(message, /state changed.*reload/i);
        assert.equal(elements.get('#save-checkout-status').hidden, true);
      } else if (change === 'replacement') {
        assert.match(message, /another checkout is saved.*earlier checkout outcome is still unknown.*contact the store before reloading or starting another checkout/i);
        assert.doesNotMatch(message, /resume|reload before retrying/i);
        assert.equal(elements.get('#save-checkout-status').hidden, true);
        assert.equal(checkout.textContent, 'Checkout needs assistance');
        assert.throws(() => client.loadBrowserAttempt(configuration, storage), error => {
          assert.equal(error.message, message);
          assert.equal(error.attemptRequestId, originalId);
          assert.equal(error.assistanceSaveBlocked, true);
          assert.deepEqual(error.recovery, customerHelp);
          return error.storageRecoveryRequired === true;
        });
      } else assert.match(message, /Contact the store/);
    });
  });
}

test('native receipt-only assistance does not offer to save a nonexistent record', async () => {
  const bodies = [];
  await withNativeStorefront(null, async (_url, request) => {
    bodies.push(JSON.parse(request.body));
    return {ok: false, status: 409, json: async () => ({...customerHelp})};
  }, async ({add, checkout, elements}) => {
    window.confirm = () => true;
    add.listeners.get('click')();
    await checkout.listeners.get('click')();
    assert.equal(bodies.length, 1);
    assert.equal(bodies[0].browser_challenge, undefined);
    assert.match(elements.get('#status').textContent, /Contact the store/);
    assert.ok(elements.get('#save-checkout-status')?.hidden ?? true);
    assert.equal(checkout.disabled, true);
  });
});

test('native receipt-only Customer assistance never claims that a volatile attempt is saved', async () => {
  const client = await import('../storefront/app.js?receipt-only-customer-help');
  const bodies = [];
  const opts = options(null, {receiptOnly: true, fetchImpl: async (_url, request) => {
    bodies.push(JSON.parse(request.body));
    return {ok: false, status: 409, json: async () => ({...customerHelp})};
  }});
  for (let i = 0; i < 2; i++) {
    await assert.rejects(client.createCheckoutAndStorePending(opts), error => {
      assertCustomerHelp(error);
      return true;
    });
  }
  assert.equal(bodies.length, 1);
  assert.equal(bodies[0].browser_challenge, undefined);
  assert.deepEqual(client.loadBrowserAttempt(configuration, null).payload, bodies[0]);
});

test('browser-only lost-response uncertainty keeps same-request recovery guidance', () => {
  const message = checkoutRecoveryMessage({ code: 'checkout_outcome_unresolved', attempt_state: 'submission_unknown',
    preserve_attempt: true, retryable: false });
  assert.match(message, /resume the same request/);
  assert.doesNotMatch(message, /payment (?:has )?failed|new checkout/i);
});

test('replacement after an unsaved lost response still instructs reload before retrying', async () => {
  const storage = storageFixture(), write = storage.setItem;
  let posts = 0, failedRecovery;
  storage.setItem = (key, value) => {
    if (key === attemptKey && JSON.parse(value).recovery) {
      failedRecovery = JSON.parse(value).recovery;
      throw Error('guidance write failed');
    }
    write(key, value);
  };
  const opts = options(storage, {fetchImpl: async () => { posts++; throw Error('lost response'); }});
  await assert.rejects(createCheckoutAndStorePending(opts), {storageRecoveryRequired: true});
  assert.equal(failedRecovery.attempt_state, 'submission_unknown');
  const replacement = JSON.parse(storage.getItem(attemptKey));
  replacement.payload.checkout_request_id = 'checkout_' + 'b'.repeat(32);
  write(attemptKey, JSON.stringify(replacement));
  const before = [...storage.data], mutations = [];
  storage.setItem = key => mutations.push(key);
  storage.removeItem = key => mutations.push(key);
  await assert.rejects(createCheckoutAndStorePending(opts), error => {
    assert.match(error.message, /another checkout is saved.*reload before retrying.*original checkout has not been replaced/i);
    assert.doesNotMatch(error.message, /contact the store/i);
    assert.equal(error.recovery, undefined);
    assert.equal(error.attemptRequestId, undefined);
    assert.equal(error.assistanceSaveBlocked, undefined);
    return error.storageRecoveryRequired === true;
  });
  assert.deepEqual(mutations, []);
  assert.deepEqual([...storage.data], before);
  assert.equal(posts, 1);
});

test('retryable preparation guidance still offers only the same request after its delay', () => {
  const message = checkoutRecoveryMessage({ code: 'checkout_retryable_pre_submission', retryable: true,
    retryAt: Date.now() + 2000 });
  assert.match(message, /Try the same checkout again in 2 seconds/);
});

for(const uncertain of [false,true])test(`typed email refusal has truthful ${uncertain?'preserved':'retired'} request guidance`,async()=>{
  const storage=storageFixture(),config={...configuration,checkoutEmailRequired:true};
  const opts=options(storage,{configuration:config,email:'denied@outside.invalid'});
  if(uncertain)await assert.rejects(createCheckoutAndStorePending({...opts,fetchImpl:async()=>{throw Error('response lost');}}));
  await assert.rejects(createCheckoutAndStorePending({...opts,fetchImpl:async()=>({ok:false,status:400,json:async()=>({code:'email_admission'})})}),error=>{
    assert.equal(error.code,'email_admission');assert.equal(error.preserve_attempt,uncertain);
    assert.equal(error.checkoutAttemptPreserved,uncertain);assert.equal(error.retryable,false);
    assert.match(error.message,/email address cannot be used/);assert.doesNotMatch(error.message,/outcome is not yet known/);
    return true;
  });
  const saved=loadBrowserAttempt(config,storage);
  assert.equal(Boolean(saved),uncertain);
  if(uncertain)assert.equal(saved.recovery.code,'email_admission');
});

test('missing email is rejected before a fresh attempt is marked submitted or saved',async()=>{
  const storage=storageFixture(),config={...configuration,checkoutEmailRequired:true};
  await assert.rejects(createCheckoutAndStorePending(options(storage,{configuration:config,
    fetchImpl:async()=>assert.fail('must not POST')})),/Email is required/);
  assert.equal(loadBrowserAttempt(config,storage),null);
});

test('failed fresh-refusal retirement retains truthful storage recovery instead of releasing authority',async()=>{
  const storage=storageFixture(),config={...configuration,checkoutEmailRequired:true};
  storage.removeItem=()=>{throw Error('blocked');};
  await assert.rejects(createCheckoutAndStorePending(options(storage,{configuration:config,email:'denied@outside.invalid',
    fetchImpl:async()=>({ok:false,status:400,json:async()=>({code:'email_admission'})})})),error=>{
    assert.equal(error.preserve_attempt,true);assert.equal(error.checkoutAttemptPreserved,true);
    assert.equal(error.storageRecoveryRequired,true);assert.equal(error.code,'email_admission');return true;
  });
  assert.ok(loadBrowserAttempt(config,storage));
});

test('maximum server retry survives a one-second clock rollback and reload without an early POST',async t=>{
  t.mock.timers.enable({apis:['Date'],now:10000});
  const storage=storageFixture();let posts=0;
  const fetchImpl=async()=>{posts++;return {ok:false,status:503,json:async()=>({
    code:'checkout_busy',attempt_state:'prepared',preserve_attempt:true,retryable:true,retry_after_seconds:300,
  })};};
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  const originalBytes=storage.getItem(attemptKey),original=JSON.parse(originalBytes).payload;
  t.mock.timers.setTime(9000);
  const fresh=await import(`../storefront/app.js?maximum-retry-rollback=${crypto.randomUUID()}`);
  await assert.rejects(fresh.createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,1);
  assert.equal(storage.getItem(attemptKey),originalBytes);
  const deadline=fresh.loadBrowserAttempt(configuration,storage).recovery.retryAt;
  assert.ok(deadline>Date.now());assert.ok(deadline<=Date.now()+300000);
  t.mock.timers.tick(1000);
  assert.equal(fresh.loadBrowserAttempt(configuration,storage).recovery.retryAt,deadline);
  t.mock.timers.setTime(deadline-1);
  await assert.rejects(fresh.createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,1);
  t.mock.timers.setTime(deadline);
  await assert.rejects(fresh.createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,2);
  assert.deepEqual(JSON.parse(storage.getItem(attemptKey)).payload,original);
});

test('clock rollback after a cached read only shortens the remembered deadline, never slides it',async t=>{
  t.mock.timers.enable({apis:['Date'],now:10000});
  const storage=storageFixture();let posts=0;
  const fetchImpl=async()=>{posts++;return {ok:false,status:503,json:async()=>({
    code:'checkout_busy',attempt_state:'prepared',preserve_attempt:true,retryable:true,retry_after_seconds:2,
  })};};
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.retryAt,12000);
  const originalBytes=storage.getItem(attemptKey);
  t.mock.timers.setTime(1000);
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.retryAt,3000);
  t.mock.timers.tick(500);
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.retryAt,3000);
  assert.equal(storage.getItem(attemptKey),originalBytes);
  t.mock.timers.setTime(2999);
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,1);
  t.mock.timers.setTime(3000);
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,2);
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.retryAt,5000);
  assert.deepEqual(JSON.parse(storage.getItem(attemptKey)).payload,JSON.parse(originalBytes).payload);
});

test('expired local busy guidance yields to another tab saved authorization block',async t=>{
  t.mock.timers.enable({apis:['Date'],now:10000});
  const storage=storageFixture();
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>({ok:false,status:503,json:async()=>({
    code:'checkout_busy',attempt_state:'prepared',preserve_attempt:true,retryable:true,retry_after_seconds:2,
  })})})));
  t.mock.timers.tick(2001);
  const saved=JSON.parse(storage.getItem(attemptKey));
  saved.recovery={code:'checkout_authorization_blocked',attempt_state:'prepared',preserve_attempt:true,retryable:false};
  storage.setItem(attemptKey,JSON.stringify(saved));
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.code,'checkout_authorization_blocked');
});

for(const freshModule of [false,true])test(`year-future saved cooldown has a stable bounded wait and recovers the same HTTP request ${freshModule?'after reload':'from cache'}`,async t=>{
  t.mock.timers.enable({apis:['Date'],now:10000});
  const storage=storageFixture();
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>({ok:false,status:503,json:async()=>({})})})));
  const saved=JSON.parse(storage.getItem(attemptKey)),originalPayload=saved.payload;
  saved.recovery={code:'checkout_busy',attempt_state:'prepared',preserve_attempt:true,retryable:true,
    retry_after_seconds:2,retryAt:Date.now()+365*24*60*60*1000};
  storage.setItem(attemptKey,JSON.stringify(saved));
  const client=freshModule?await import(`../storefront/app.js?year-future=${crypto.randomUUID()}`)
    :{loadBrowserAttempt,createCheckoutAndStorePending};
  const originalBytes=storage.getItem(attemptKey);
  const loaded=client.loadBrowserAttempt(configuration,storage);
  assert.equal(loaded.recovery.code,'checkout_busy');
  assert.equal(loaded.recovery.retryAt,12000);assert.deepEqual(loaded.payload,originalPayload);
  assert.ok(storage.getItem(attemptKey));
  let posts=0;
  const fetchImpl=async(url,request)=>{
    posts++;assert.equal(url,`${configuration.apiBaseUrl}/checkout`);assert.equal(request.method,'POST');
    assert.deepEqual(JSON.parse(request.body),originalPayload);return response();
  };
  t.mock.timers.tick(1000);
  assert.equal(client.loadBrowserAttempt(configuration,storage).recovery.retryAt,12000);
  await assert.rejects(client.createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,0);
  assert.equal(storage.getItem(attemptKey),originalBytes);
  t.mock.timers.tick(1000);
  await client.createCheckoutAndStorePending(options(storage,{fetchImpl}));
  assert.equal(posts,1);assert.equal(JSON.parse(storage.getItem(attemptKey)).payload.checkout_request_id,originalPayload.checkout_request_id);
});

test('clock step-back retains the saved retry wait and frozen request without an early POST',async t=>{
  t.mock.timers.enable({apis:['Date'],now:10000});
  const storage=storageFixture();let posts=0;
  const fetchImpl=async()=>{posts++;return {ok:false,status:503,json:async()=>({
    code:'checkout_busy',attempt_state:'prepared',preserve_attempt:true,retryable:true,retry_after_seconds:2,
  })};};
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  const original=JSON.parse(storage.getItem(attemptKey)).payload;
  t.mock.timers.setTime(1000);
  const fresh=await import(`../storefront/app.js?clock-step-back=${crypto.randomUUID()}`);
  await assert.rejects(fresh.createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,1);
  assert.equal(fresh.loadBrowserAttempt(configuration,storage).recovery.retryAt,3000);
  assert.deepEqual(JSON.parse(storage.getItem(attemptKey)).payload,original);
  t.mock.timers.setTime(2999);
  await assert.rejects(fresh.createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,1);
  t.mock.timers.setTime(3000);
  await assert.rejects(fresh.createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,2);
});

for(const lockMode of ['absent','rejected'])test(`confirmed return exchanges durable proof with ${lockMode} Web Locks without cleanup`,async()=>{
  const storage=storageFixture(),cart=new Map([['A',1]]);
  persistCart(storage,catalogue.version,cart,1);
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  const before=new Map(storage.data);
  const descriptors=new Map(['window','navigator'].map(key=>[key,Object.getOwnPropertyDescriptor(globalThis,key)]));
  let exchanges=0;
  try {
    globalThis.window={};
    Object.defineProperty(globalThis,'navigator',{value:lockMode==='absent'?{}:{locks:{request:async()=>{throw Error('lock unavailable');}}},configurable:true});
    const returned=await processCheckoutReturn({configuration,sessionId:result.session_id,storage,catalogue,cart,revision:1,
      poll:async()=>({state:'confirmed'}),fetchImpl:async(url,request)=>{
        exchanges++;assert.equal(url,`${configuration.apiBaseUrl}/checkout-access`);
        assert.equal(JSON.parse(request.body).session_id,result.session_id);return response({path});
      }});
    assert.equal(returned.accessPath,path);assert.equal(returned.cleared,false);
    assert.equal(exchanges,1);assert.equal(cart.size,1);assert.deepEqual(storage.data,before);
  } finally {
    for(const [key,descriptor] of descriptors){if(descriptor)Object.defineProperty(globalThis,key,descriptor);else delete globalThis[key];}
  }
});

for(const proofState of ['missing','mismatched','unreadable'])test(`lockless return retains storage guidance for ${proofState} handover`,async()=>{
  const storage=storageFixture(),cart=new Map([['A',1]]);
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  if(proofState==='missing')storage.removeItem(handoverKey);
  if(proofState==='mismatched')storage.setItem(handoverKey,JSON.stringify({
    ...JSON.parse(storage.getItem(handoverKey)),sessionId:'cs_test_other',
  }));
  if(proofState==='unreadable')storage.getItem=()=>{throw Error('blocked');};
  const before=new Map(storage.data),previous=new Map(['window','navigator'].map(key=>[key,Object.getOwnPropertyDescriptor(globalThis,key)]));
  try {
    globalThis.window={};
    Object.defineProperty(globalThis,'navigator',{value:{},configurable:true});
    const returned=await processCheckoutReturn({configuration,sessionId:result.session_id,storage,catalogue,cart,revision:1,
      poll:async()=>({state:'confirmed'}),fetchImpl:async()=>assert.fail('unsafe proof must not exchange')});
    assert.equal(returned.accessPath,undefined);assert.equal(returned.storageRecoveryRequired,true);
    assert.equal(returned.cleared,false);assert.equal(cart.size,1);assert.deepEqual(storage.data,before);
  } finally {for(const [key,descriptor] of previous){if(descriptor)Object.defineProperty(globalThis,key,descriptor);else delete globalThis[key];}}
});

test('stale storage repair adopts another client same-request positive session without a third POST',async()=>{
  const storage=storageFixture(),write=storage.setItem;let fail=true,posts=0,gets=0;
  storage.setItem=(key,value)=>{if(fail&&key===attemptKey&&JSON.parse(value).recovery)throw Error('blocked');write(key,value);};
  const fetchImpl=async(_url,request)=>{
    if(request?.method==='POST'){posts++;return posts===1?{ok:false,status:503,json:async()=>({})}:{ok:true,status:200,json:async()=>({state:'confirmed',session_id:result.session_id,browser_proof:proof})};}
    gets++;return response({state:'confirmed'});
  };
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  fail=false;const second=await import('../storefront/app.js?positive-evidence-client');
  await second.createCheckoutAndStorePending(options(storage,{fetchImpl}));
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})),error=>error.storageRecoveryRequired);
  assert.equal(JSON.parse(storage.getItem(attemptKey)).checkout.sessionId,result.session_id);
  assert.equal((await createCheckoutAndStorePending(options(storage,{fetchImpl}))).state,'confirmed');
  assert.equal(posts,2);assert.equal(gets,1);
  const conflicting=JSON.parse(storage.getItem(attemptKey));conflicting.checkout.sessionId='cs_test_conflict';write(attemptKey,JSON.stringify(conflicting));
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})),error=>error.storageRecoveryRequired);
  assert.equal(JSON.parse(storage.getItem(attemptKey)).checkout.sessionId,'cs_test_conflict');assert.equal(posts,2);
});

test('fresh return client cannot retire confirmed proof after two failed handover writes',async()=>{
  const storage=storageFixture(),write=storage.setItem;let fail=true;
  storage.setItem=(key,value)=>{if(fail&&key===handoverKey)throw Error('blocked proof');write(key,value);};
  const opts=options(storage,{fetchImpl:async()=>({ok:true,status:200,json:async()=>({state:'confirmed',session_id:result.session_id,browser_proof:proof})})});
  await assert.rejects(createCheckoutAndStorePending(opts));await assert.rejects(createCheckoutAndStorePending(opts));
  const fresh=await import('../storefront/app.js?fresh-proof-return');
  const cart=new Map([['A',1]]);persistCart(storage,catalogue.version,cart,1);
  const returned=()=>fresh.processCheckoutReturn({configuration,sessionId:result.session_id,storage,catalogue,cart,revision:1,
    poll:async()=>({state:'confirmed'}),fetchImpl:async()=>({ok:false,status:503})});
  assert.equal((await returned()).cleared,false);assert.ok(storage.getItem(attemptKey));assert.equal(cart.size,1);
  assert.equal(await fresh.finishBrowserAttempt(configuration,storage,result.session_id),false);
  fail=false;
  assert.equal((await returned()).cleared,true);assert.equal(cart.size,0);
  assert.equal(JSON.parse(storage.getItem(handoverKey)).proof,proof);assert.equal(storage.getItem(attemptKey),null);
});

test('expired durable retry guidance cannot replace newer unresolved guidance; positive sessions remove guidance',async t=>{
  t.mock.timers.enable({apis:['Date'],now:1000});
  const storage=storageFixture(),write=storage.setItem;
  storage.setItem=(key,value)=>{if(key===attemptKey&&JSON.parse(value).recovery)throw Error('unsaved newer outcome');write(key,value);};
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>({ok:false,status:503,json:async()=>({})})})));
  storage.setItem=write;
  const saved=JSON.parse(storage.getItem(attemptKey));saved.recovery={code:'checkout_busy',attempt_state:'prepared',preserve_attempt:true,retryable:true,retry_after_seconds:2,retryAt:999};
  write(attemptKey,JSON.stringify(saved));
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.code,'checkout_outcome_unresolved');
  saved.checkout={state:'pending',sessionId:result.session_id};write(attemptKey,JSON.stringify(saved));
  assert.equal(loadBrowserAttempt(configuration,storage).recovery,undefined);
});

test('receipt-only volatile known checkout resumes when optional pending storage remains unavailable',async()=>{
  const storage=storageFixture();storage.setItem=()=>{throw Error('unavailable');};
  const opts=options(storage,{receiptOnly:true,fetchImpl:async()=>response({...result,browser_proof:undefined})});
  await createCheckoutAndStorePending(opts);
  const resumed=await createCheckoutAndStorePending({...opts,fetchImpl:async(_url,request)=>{
    assert.notEqual(request?.method,'POST');return response({state:'pending'});
  }});
  assert.equal(resumed.sessionId,result.session_id);
});

test('new volatile resume cooldown survives older durable unresolved guidance and repair',async t=>{
  t.mock.timers.enable({apis:['Date'],now:1000});
  const storage=storageFixture(),write=storage.setItem;let fail=false,posts=0;
  storage.setItem=(key,value)=>{if(fail&&key===attemptKey&&JSON.parse(value).recovery)throw Error('blocked');write(key,value);};
  const fetchImpl=async()=>{posts++;return {ok:false,status:503,json:async()=>posts===1?{}:{code:'checkout_resume_pending',attempt_state:'session_known',preserve_attempt:true,retryable:true,retry_after_seconds:5}};};
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  fail=true;await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.retryAt,6000);
  fail=false;await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,2);t.mock.timers.tick(5000);
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));assert.equal(posts,3);
});

for(const [status,body] of [[200,{state:'unknown',checkout_url:'https://invalid.test'}],[201,{state:'confirmed',checkout_url:'https://invalid.test'}],
  [200,{state:'confirmed',checkout_url:'https://invalid.test'}],[202,{checkout_url:'https://invalid.test'}],[204,{}]])test(`reject disjoint success violation ${status} ${body.state}`,async()=>{
  const storage=storageFixture();
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>({ok:true,status,json:async()=>({session_id:result.session_id,...body})})})));
  const saved=loadBrowserAttempt(configuration,storage);assert.equal(saved.checkout,undefined);
  assert.equal(saved.recovery.code,'checkout_outcome_unresolved');assert.equal(saved.phase,'submitted');
});

for (const [code, state, retryable, seconds] of [
  ['checkout_busy','creating',true,2],
  ['checkout_retryable_pre_submission','not_submitted',true,2],
  ['checkout_resume_pending','session_known',true,5],
  ['checkout_outcome_unresolved','submission_unknown',false],
  ['checkout_authorization_blocked','prepared',false],
  ['checkout_binding_conflict','session_known',false],
  ['idempotency_conflict','prepared',false],
  ['checkout_invalid_request','prepared',false],
]) test(`Phase 1 ${code} retains exact browser authority and enforces manual delay`, async () => {
  const storage=storageFixture();let posts=0,original;
  const fetchImpl=async(_url,request)=>{
    posts++;original??=request.body;assert.equal(request.body,original);
    return {ok:false,status:code==='checkout_invalid_request'?400:409,json:async()=>({
      code,attempt_state:state,preserve_attempt:true,retryable,...(seconds?{retry_after_seconds:seconds}:{})})};
  };
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})),error=>error.code===code&&error.preserve_attempt===true);
  const saved=loadBrowserAttempt(configuration,storage);
  assert.equal(saved.recovery.code,code);assert.equal(saved.phase,'submitted');assert.equal(saved.checkout,undefined);
  assert.equal(saved.verifier.length,43);
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,retryable?1:2,'no automatic POST and no early manual retry');
  assert.deepEqual(loadBrowserAttempt(configuration,storage).payload,saved.payload);
});

for (const body of [null,{}, {code:'new_code'}, {code:'checkout_busy',attempt_state:'creating',preserve_attempt:false,retryable:true},
  {code:'checkout_busy',attempt_state:'creating',preserve_attempt:true,retryable:true,retry_after_seconds:301},
  {padding:'x'.repeat(9000)}]) test(`unknown or malformed error stays unresolved: ${JSON.stringify(body).slice(0,90)}`,async()=>{
  const storage=storageFixture();
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>({ok:false,status:400,json:async()=>body})})));
  const saved=loadBrowserAttempt(configuration,storage);
  assert.equal(saved.recovery.code,'checkout_outcome_unresolved');assert.equal(saved.recovery.retryable,false);
  assert.equal(saved.phase,'submitted');assert.equal(saved.checkout,undefined);
});

for (const state of ['pending','confirmed','expired']) test(`terminal ${state} persists proof and never needs a redirect URL`,async()=>{
  const storage=storageFixture();let posts=0;
  const checkout=await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>{
    posts++;return {ok:true,status:200,json:async()=>({state,session_id:result.session_id,browser_proof:proof})};
  }}));
  assert.equal(checkout.state,state);assert.equal(checkout.url,undefined);
  assert.equal(JSON.parse(storage.getItem(handoverKey)).proof,proof);
  assert.equal(loadBrowserAttempt(configuration,storage).checkout.state,state);
  const resumed=await createCheckoutAndStorePending(options(storage,{fetchImpl:async(url,request)=>{
    assert.equal(request?.method,undefined);assert.match(url,/checkout-status/);
    return response({state});
  }}));
  assert.equal(resumed.state,state);assert.equal(resumed.sessionId,result.session_id);assert.equal(posts,1);
});

test('manual retry after the advised delay uses the exact original payload',async t=>{
  t.mock.timers.enable({apis:['Date'],now:1000});
  const storage=storageFixture();let original,posts=0;
  const fetchImpl=async(_url,request)=>{
    posts++;original??=request.body;assert.equal(request.body,original);
    if(posts===1)return {ok:false,status:409,json:async()=>({code:'checkout_resume_pending',attempt_state:'session_known',preserve_attempt:true,retryable:true,retry_after_seconds:5})};
    return response();
  };
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  t.mock.timers.tick(4999);
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  assert.equal(posts,1);
  t.mock.timers.tick(1);
  await createCheckoutAndStorePending(options(storage,{fetchImpl}));assert.equal(posts,2);
});

test('corrupt persisted recovery is advisory only and cannot lock or replace the frozen request',async()=>{
  const originalStorage=storageFixture();
  await assert.rejects(createCheckoutAndStorePending(options(originalStorage,{fetchImpl:async()=>{throw Error('lost response');}})));
  const original=JSON.parse(originalStorage.getItem(attemptKey));
  const valid={code:'checkout_busy',attempt_state:'prepared',preserve_attempt:true,retryable:true,retry_after_seconds:2,retryAt:Date.now()+2000};
  const corrupt=[null,[],{}, {...valid,code:'unknown'}, {...valid,preserve_attempt:false}, {...valid,retryable:'true'},
    {...valid,retry_after_seconds:301}, ...['9999999999999999',null,-1,1.5,Number.MAX_SAFE_INTEGER,8640000000000001].map(retryAt=>({...valid,retryAt})),
    {code:'checkout_outcome_unresolved',attempt_state:'submission_unknown',preserve_attempt:true,retryable:false,retryAt:Date.now()+1000}];
  for(const recovery of corrupt){
    const storage=storageFixture(),saved={...original,recovery};
    storage.setItem(attemptKey,JSON.stringify(saved));
    const before=storage.getItem(attemptKey);
    const loaded=loadBrowserAttempt(configuration,storage);
    assert.equal(loaded.recovery.code,'checkout_outcome_unresolved');assert.equal(loaded.recovery.retryAt,undefined);
    const {recovery:ignored,...authority}=loaded;
    const {recovery:originalRecovery,...originalAuthority}=original;
    assert.deepEqual(authority,originalAuthority);assert.equal(storage.getItem(attemptKey),before,'read never rewrites authority');
    await withNativeStorefront(storage,async(_url,request)=>{
      assert.deepEqual(JSON.parse(request.body),original.payload);return response();
    },async({add,checkout,elements})=>{
      assert.equal(checkout.disabled,false);assert.equal(add.disabled,true);
      assert.match(elements.get('#status').textContent,/outcome is not yet known/);
      await checkout.listeners.get('click')();
    });
  }
});

test('valid persisted retry guidance expires without refreshing its deadline on read',async t=>{
  t.mock.timers.enable({apis:['Date'],now:1000});
  const storage=storageFixture();
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>({ok:false,status:409,json:async()=>({
    code:'checkout_busy',attempt_state:'prepared',preserve_attempt:true,retryable:true,retry_after_seconds:2})})})));
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.retryAt,3000);
  t.mock.timers.tick(3000);
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.retryAt,3000);
});

test('another client persisted cooldown overrides a same-request sessionless cache',async t=>{
  t.mock.timers.enable({apis:['Date'],now:1000});
  const storage=storageFixture();let payload;
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async(_url,request)=>{payload=request.body;throw Error('lost response');}})));
  const second=await import('../storefront/app.js?second-cooldown-client');
  await assert.rejects(second.createCheckoutAndStorePending(options(storage,{fetchImpl:async(_url,request)=>{
    assert.equal(request.body,payload);
    return {ok:false,status:409,json:async()=>({code:'checkout_busy',attempt_state:'prepared',preserve_attempt:true,retryable:true,retry_after_seconds:2})};
  }})));
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>assert.fail('cached client must honor persisted cooldown')})));
  assert.equal(loadBrowserAttempt(configuration,storage).recovery.retryAt,3000);
  t.mock.timers.tick(2000);
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async(_url,request)=>{assert.equal(request.body,payload);return response();}}));
});

test('oversized streamed error body is cancelled and remains unresolved',async()=>{
  const storage=storageFixture();let cancelled=false;
  const body=new ReadableStream({start(controller){controller.enqueue(new Uint8Array(8193));},cancel(){cancelled=true;}});
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>new Response(body,{status:503})})));
  assert.equal(cancelled,true);assert.equal(loadBrowserAttempt(configuration,storage).recovery.retryable,false);
});

test('terminal proof write failure cannot retire or clear the frozen attempt',async()=>{
  const storage=storageFixture(),write=storage.setItem;
  storage.setItem=(key,value)=>{if(key===handoverKey)throw Error('proof storage unavailable');write(key,value);};
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>({ok:true,status:200,json:async()=>({state:'confirmed',session_id:result.session_id,browser_proof:proof})})})),error=>error.storageRecoveryRequired===true);
  assert.ok(loadBrowserAttempt(configuration,storage));
  assert.equal(storage.getItem(handoverKey),null);
});

test('native terminal response navigates to existing checkout recovery with saved proof',async()=>{
  const storage=storageFixture();
  await withNativeStorefront(storage,async()=>({ok:true,status:200,json:async()=>({state:'pending',session_id:result.session_id,browser_proof:proof})}),async({add,checkout,navigations})=>{
    await add.listeners.get('click')();await checkout.listeners.get('click')();
    assert.equal(navigations.length,1);assert.match(navigations[0],/\?checkout=complete&session_id=cs_test_native$/);
    assert.equal(JSON.parse(storage.getItem(handoverKey)).proof,proof);
  });
});

test('native Customer assistance survives reload without offering Resume or replacing the request', async () => {
  const storage = storageFixture(); let posts = 0;
  await withNativeStorefront(storage, async () => {
    posts++;
    return { ok: false, status: 409, json: async () => ({ code: 'checkout_outcome_unresolved',
      attempt_state: 'prepared', preserve_attempt: true, retryable: false }) };
  }, async ({ add, checkout, elements, navigations }) => {
    await add.listeners.get('click')(); await checkout.listeners.get('click')();
    assert.equal(checkout.disabled, true);
    assert.equal(checkout.textContent, 'Checkout needs assistance');
    assert.match(elements.get('#status').textContent, /Contact the store/);
    assert.deepEqual(navigations, []);
  });
  const frozen = storage.getItem(attemptKey);
  await withNativeStorefront(storage, async () => assert.fail('reload must not submit checkout'),
    async ({ checkout, elements }) => {
      assert.equal(checkout.disabled, true);
      assert.equal(checkout.textContent, 'Checkout needs assistance');
      assert.match(elements.get('#status').textContent, /Contact the store/);
      assert.equal(storage.getItem(attemptKey), frozen);
    });
  assert.equal(posts, 1);
});

for (const failedWrite of [false, true]) test(`a stale native tab cannot override Customer assistance${failedWrite ? ' after failed storage' : ''}`, async () => {
  const storage = storageFixture(), bodies = [];
  const write = storage.setItem; let fail = failedWrite;
  storage.setItem = (key, value) => {
    if (fail && key === attemptKey && JSON.parse(value).recovery) throw new Error('response guidance write failed');
    write(key, value);
  };
  await withNativeStorefront(storage, async (_url, request) => {
    bodies.push(request.body); throw new Error('response lost');
  }, async ({ add, checkout, elements }) => {
    await add.listeners.get('click')(); await checkout.listeners.get('click')();
    fail = false;
    assert.equal(checkout.textContent, 'Resume checkout');
    const saved = loadBrowserAttempt(configuration, storage);
    await assert.rejects(createCheckoutAndStorePending({ configuration, storage,
      catalogueVersion: saved.catalogueVersion, cart: new Map(saved.items), revision: saved.revision,
      requestId: saved.payload.checkout_request_id, fetchImpl: async (_url, request) => {
        bodies.push(request.body);
        return { ok: false, status: 409, json: async () => ({ code: 'checkout_outcome_unresolved',
          attempt_state: 'prepared', preserve_attempt: true, retryable: false }) };
      } }));
    const bytes = storage.getItem(attemptKey);
    assert.equal(checkout.disabled, false, 'stale view has not rerendered yet');
    await checkout.listeners.get('click')();
    assert.equal(bodies.length, 2, 'the locked reread prevents a third POST');
    assert.equal(bodies[0], bodies[1]);
    assert.equal(storage.getItem(attemptKey), bytes);
    assert.equal(checkout.disabled, true);
    assert.match(elements.get('#status').textContent, /Contact the store/);
  });
});

function nativeReturnDocument() {
  class Element {
    constructor(tag) {
      this.tag=tag;this.children=[];this.dataset={};this.attributes={};this.listeners=new Map();
      this.textContent='';this.hidden=false;
    }
    append(...nodes) {
      for(const node of nodes){node.parent=this;this.children.push(node);}
    }
    replaceChildren(...nodes) {
      this.children=[];this.append(...nodes);this.onReplaceChildren?.();
    }
    after(node) {
      assert.ok(this.parent,'inserted return content must be attached to the document');
      node.parent=this.parent;this.parent.children.splice(this.parent.children.indexOf(this)+1,0,node);
      if(node.id)elements.set('#'+node.id,node);
    }
    before(node) {
      node.parent=this.parent;this.parent.children.splice(this.parent.children.indexOf(this),0,node);
      if(node.id)elements.set('#'+node.id,node);
    }
    reportValidity() { return Boolean(this.value); }
    setAttribute(name,value) { this.attributes[name]=value; }
    addEventListener(name,handler) { this.listeners.set(name,handler); }
  }
  const root=new Element('main');
  const elements=new Map([
    ['#status',new Element('p')],['#products',new Element('section')],['#cart',new Element('ul')],
    ['#checkout',new Element('button')],['#continue-shopping',new Element('a')],
    ['#review-invitation-opt-in',new Element('input')],
  ]);
  root.append(...elements.values());elements.get('#continue-shopping').hidden=true;
  let finished;
  const done=new Promise(resolve=>{finished=resolve;});
  elements.get('#cart').onReplaceChildren=()=>{
    if(elements.get('#status').textContent.startsWith('Your order is confirmed.'))finished();
  };
  return {root,elements,done,document:{
    querySelector:selector=>elements.get(selector)??null,
    createElement:tag=>new Element(tag),
  }};
}

async function withNativeStorefront(storage, fetchImpl, inspect, search='',config={}) {
  const previous=new Map(['window','document','fetch','navigator'].map(key=>[key,Object.getOwnPropertyDescriptor(globalThis,key)]));
  const fixture=nativeReturnDocument(), navigations=[], historyCalls=[];
  fixture.elements.get('#checkout').textContent='Checkout';
  try {
    globalThis.window={CARTRAY_STOREFRONT:{...configuration,reviewInvitationsEnabled:true,...config},localStorage:storage,
      location:{pathname:'/shop/',search,assign:url=>navigations.push(url)},
      history:{replaceState:(...args)=>historyCalls.push(args)},confirm:()=>false};
    globalThis.document=fixture.document;
    globalThis.fetch=async(url,request)=>url===`${configuration.apiBaseUrl}/catalogue`
      ? response({...catalogue,products:[{...catalogue.products[0],max_quantity:1,title:'Item A',currency:'AUD',amount_minor:100}]})
      : fetchImpl(url,request);
    Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>action()}},configurable:true});
    const client = await import(`../storefront/app.js?native-checkout-boot=${crypto.randomUUID()}`);
    await new Promise(setImmediate);
    const add=fixture.elements.get('#products').children[0].children.find(node=>node.tag==='button');
    await inspect({...fixture,client,add,navigations,historyCalls,
      checkout:fixture.elements.get('#checkout'),permission:fixture.elements.get('#review-invitation-opt-in')});
  } finally {
    for(const [key,descriptor] of previous){
      if(descriptor)Object.defineProperty(globalThis,key,descriptor);else delete globalThis[key];
    }
  }
}

test('stale prepared native tab cannot retire a submitted checkout after compound storage failures',async()=>{
  const storage=storageFixture(), write=storage.setItem, bodies=[];
  let fault='',outcome='';
  storage.setItem=(key,value)=>{
    if(key===attemptKey){
      const record=JSON.parse(value);
      if((fault==='pre'&&record.phase==='submitted')||(fault==='unsaved'&&record.recovery))throw Error('fixture write failure');
    }
    write(key,value);
  };
  const transport=async(_url,request)=>{
    assert.equal(request?.method,'POST');bodies.push(JSON.parse(request.body));
    if(outcome==='lost')throw Error('fixture lost response');
    if(outcome==='help')return {ok:false,status:409,json:async()=>({...customerHelp})};
    assert.equal(outcome,'denied');return {ok:false,status:400,json:async()=>({code:'email_admission'})};
  };
  const tab=inspect=>withNativeStorefront(storage,transport,inspect,'',{checkoutEmailRequired:true});
  const click=async(ui,writeFault='',reply='')=>{
    fault=writeFault;outcome=reply;
    assert.equal(ui.checkout.disabled,false);
    ui.root.children.find(node=>node.tag==='label').children[0].value=
      reply==='denied'?'outside@outside.invalid':'buyer@example.test';
    try{await ui.checkout.listeners.get('click')();}finally{fault='';outcome='';}
  };
  await tab(async stale=>{
    stale.add.listeners.get('click')();await click(stale,'pre');
    const prepared=JSON.parse(storage.getItem(attemptKey));
    assert.equal(prepared.phase,'prepared');assert.equal(bodies.length,0);
    const cart=storage.getItem('cartray.cart.v1'),id=prepared.payload.checkout_request_id;
    await tab(async resume=>{
      await click(resume,'unsaved','lost');
      assert.equal(JSON.parse(storage.getItem(attemptKey)).phase,'submitted');
      await tab(async help=>{
        await click(help,'unsaved','help');
        const save=help.elements.get('#save-checkout-status');
        assert.ok(save&&!save.hidden&&!save.disabled);
        await click(stale,'','denied');
        const retained=JSON.parse(storage.getItem(attemptKey));
        assert.ok(retained,'a stale prepared tab must not retire the submitted request');
        assert.equal(retained.payload.checkout_request_id,id);
        assert.equal(retained.phase,'submitted');
        assert.equal(retained.recovery.preserve_attempt,true);
        assert.equal(retained.recovery.code,'email_admission');
        assert.equal(stale.add.disabled,true);
        assert.match(stale.elements.get('#status').textContent,/saved checkout request is retained/);
        // Saving help can patch the same submitted ID; there is no vacant slot for B.
        await save.listeners.get('click')();
        const helped=storage.getItem(attemptKey);
        assert.equal(JSON.parse(helped).payload.checkout_request_id,id);
        assert.equal(JSON.parse(helped).phase,'submitted');
        assert.deepEqual(JSON.parse(helped).recovery,customerHelp);
        assert.equal(help.checkout.disabled,true);
        assert.ok(save.hidden);
        await tab(async next=>{
          assert.equal(next.checkout.disabled,true);assert.equal(next.add.disabled,true);
          assert.match(next.elements.get('#status').textContent,/Contact the store/);
        });
        await click(resume);
        assert.equal(storage.getItem(attemptKey),helped);
        assert.equal(storage.getItem('cartray.cart.v1'),cart);
        assert.equal(resume.checkout.disabled,true);
        assert.equal(help.checkout.disabled,true);
        assert.deepEqual(bodies.map(body=>body.checkout_request_id),[id,id,id]);
        for(const ui of [stale,resume,help])assert.deepEqual(ui.navigations,[]);
      });
    });
  });
});

for(const expectedRequestId of [null,'checkout_other'])test(`identity check precedes uncertain repair for ${expectedRequestId}`,async()=>{
  const storage=storageFixture(),write=storage.setItem;
  storage.setItem=(key,value)=>{
    if(key===attemptKey&&JSON.parse(value).recovery)throw Error('fixture recovery write failure');
    write(key,value);
  };
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>{throw Error('lost response');}})),
    error=>error.storageRecoveryRequired===true);
  storage.setItem=write;
  const before=[...storage.data];
  await assert.rejects(createCheckoutAndStorePending(options(storage,{expectedRequestId,
    fetchImpl:async()=>assert.fail('identity mismatch must not submit')})),error=>error.receiptRecoveryRequired===true);
  assert.deepEqual([...storage.data],before,'a stale displayed identity must not repair or replace stored checkout state');
});

test('native boot displays original-email correction without replacing the frozen request',async()=>{
  const storage=storageFixture();let posts=0;
  await withNativeStorefront(storage,async()=>{posts++;throw Error('response lost');},async({root,add,checkout,elements,navigations})=>{
    const input=root.children.find(node=>node.tag==='label').children[0];
    input.value='original@example.test';add.listeners.get('click')();await checkout.listeners.get('click')();
    const frozen=storage.getItem(attemptKey);
    for(let i=0;i<2;i++){
      input.value='different@example.test';await checkout.listeners.get('click')();
      assert.match(elements.get('#status').textContent,/Use the original email address/);
      assert.equal(storage.getItem(attemptKey),frozen);assert.equal(posts,1);
    }
    assert.deepEqual(navigations,[]);assert.equal(add.disabled,true);
  },'',{checkoutEmailRequired:true});
});

for(const uncertain of [false,true])test(`native boot displays actionable email refusal ${uncertain?'after lost response':'on fresh checkout'}`,async()=>{
  const storage=storageFixture();let posts=0;
  await withNativeStorefront(storage,async()=>{
    posts++;if(uncertain&&posts===1)throw Error('response lost');
    return {ok:false,status:400,json:async()=>({code:'email_admission'})};
  },async({root,add,checkout,elements,navigations})=>{
    root.children.find(node=>node.tag==='label').children[0].value='denied@outside.invalid';
    add.listeners.get('click')();
    await checkout.listeners.get('click')();
    if(uncertain)await checkout.listeners.get('click')();
    assert.match(elements.get('#status').textContent,/email address cannot be used/);
    assert.doesNotMatch(elements.get('#status').textContent,/outcome is not yet known/);
    assert.deepEqual(navigations,[]);assert.equal(add.disabled,uncertain);
  },'',{checkoutEmailRequired:true});
});

for(const reload of [false,true])test(`native lost-response retry freezes edits and reuses the exact request${reload?' after reload':''}`,async()=>{
  const storage=storageFixture(), bodies=[];
  const fetchImpl=async(url,request)=>{
    assert.equal(url,`${configuration.apiBaseUrl}/checkout`);
    bodies.push(request.body);
    if(bodies.length===1)throw Error('response lost after checkout may have started');
    return response();
  };
  const retry=async({add,checkout,permission,navigations,elements})=>{
    const frozen=storage.getItem(attemptKey), savedCart=storage.getItem('cartray.cart.v1');
    assert.equal(add.disabled,true);assert.equal(permission.disabled,true);
    assert.equal(checkout.disabled,false);assert.equal(checkout.textContent,'Resume checkout');
    assert.match(elements.get('#status').textContent,/same request/);
    await add.listeners.get('click')();
    assert.equal(storage.getItem('cartray.cart.v1'),savedCart,'even a direct handler call cannot mutate the frozen cart');
    assert.equal(storage.getItem(attemptKey),frozen);
    await checkout.listeners.get('click')();
    assert.deepEqual(navigations,[result.checkout_url]);
    assert.equal(bodies.length,2);assert.equal(bodies[0],bodies[1]);
    assert.equal(JSON.parse(storage.getItem(handoverKey)).proof,proof);
  };
  await withNativeStorefront(storage,fetchImpl,async fixture=>{
    await fixture.add.listeners.get('click')();fixture.permission.checked=true;
    await fixture.checkout.listeners.get('click')();
    assert.equal(bodies.length,1);assert.deepEqual(fixture.navigations,[]);
    if(!reload)await retry(fixture);
  });
  if(reload)await withNativeStorefront(storage,fetchImpl,retry);
});

for(const state of ['pending','confirmed','expired',null])test(`native cancelled checkout reconciles ${state??'unknown'} without a replacement request`,async()=>{
  const storage=storageFixture();
  persistCart(storage,catalogue.version,new Map([['A',1]]),1);
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  // Another tab's newer cart must not prevent explicit recovery or be overwritten by it.
  persistCart(storage,catalogue.version,new Map([['A',1]]),2);
  const newerCart=storage.getItem('cartray.cart.v1'), originalAttempt=storage.getItem(attemptKey);
  const requests=[];
  await withNativeStorefront(storage,async(url,request)=>{
    requests.push({url,method:request?.method??'GET'});
    assert.equal(url,`${configuration.apiBaseUrl}/checkout-status?session_id=${result.session_id}`);
    return response({state});
  },async({add,checkout,permission,navigations,historyCalls,elements})=>{
    assert.equal(add.disabled,true);assert.equal(permission.disabled,true);
    assert.equal(checkout.disabled,false);assert.equal(checkout.textContent,'Resume checkout');
    assert.doesNotMatch(elements.get('#status').textContent,/cart is ready/i);
    assert.equal(historyCalls.length,0);
    await add.listeners.get('click')();
    await checkout.listeners.get('click')();
    assert.equal(storage.getItem('cartray.cart.v1'),newerCart);
    assert.deepEqual(requests,[{url:`${configuration.apiBaseUrl}/checkout-status?session_id=${result.session_id}`,method:'GET'}]);
    if(state==='pending')assert.deepEqual(navigations,[result.checkout_url]);
    else if(state)assert.deepEqual(navigations,[`/shop/?checkout=complete&session_id=${result.session_id}`]);
    else {
      assert.deepEqual(navigations,[]);assert.equal(add.disabled,true);assert.equal(checkout.disabled,false);
      assert.equal(storage.getItem(attemptKey),originalAttempt);
    }
    if(state==='expired')assert.equal(storage.getItem(attemptKey),null);
  },'?checkout=cancelled');
});

test('native unknown attempt storage freezes mutation and purchase until storage can be recovered',async()=>{
  const storage=storageFixture();persistCart(storage,catalogue.version,new Map([['A',1]]),1);
  const savedCart=storage.getItem('cartray.cart.v1'), read=storage.getItem;
  storage.getItem=key=>{if(key===attemptKey)throw Error('storage unavailable');return read(key);};
  await withNativeStorefront(storage,async()=>assert.fail('unknown state must not start or replace checkout'),async({add,checkout,permission,elements})=>{
    assert.equal(add.disabled,true);assert.equal(permission.disabled,true);assert.equal(checkout.disabled,true);
    assert.match(elements.get('#status').textContent,/Restore browser storage access/);
    await add.listeners.get('click')();await checkout.listeners.get('click')();
    assert.equal(storage.getItem('cartray.cart.v1'),savedCart);
  });
});

test('native checkout rejection preserves the frozen attempt and controls',async()=>{
  const storage=storageFixture();
  await withNativeStorefront(storage,async(url)=>{
    assert.equal(url,`${configuration.apiBaseUrl}/checkout`);
    return {ok:false,status:400,json:async()=>({error:'invalid cart'})};
  },async({add,checkout,permission})=>{
    await add.listeners.get('click')();await checkout.listeners.get('click')();
    assert.ok(storage.getItem(attemptKey));
    assert.equal(add.disabled,true);assert.equal(permission.disabled,true);assert.equal(checkout.disabled,false);
    assert.equal(checkout.textContent,'Resume checkout');
  });
});

test('native receipt-only retry displays its storage-recovery error and can later resume the original request',async()=>{
  const storage=storageFixture(),setItem=storage.setItem,getItem=storage.getItem,removeItem=storage.removeItem;
  let failNextRead=false,offeredPayload,posts=0;
  await withNativeStorefront(storage,async(_url,request)=>{
    posts++;assert.deepEqual(JSON.parse(request.body),offeredPayload);return response();
  },async({add,checkout,navigations,elements})=>{
    await add.listeners.get('click')();
    storage.setItem=(key,value)=>{
      if(key===attemptKey){offeredPayload??=JSON.parse(value).payload;throw Error('writes unavailable');}
      return setItem(key,value);
    };
    storage.getItem=key=>{
      if(key===attemptKey&&failNextRead){failNextRead=false;throw Error('cleanup readback unavailable');}
      return getItem(key);
    };
    storage.removeItem=key=>{removeItem(key);if(key===attemptKey)failNextRead=true;};
    window.confirm=()=>true;
    await checkout.listeners.get('click')();
    assert.equal(posts,0);assert.deepEqual(navigations,[]);
    assert.match(elements.get('#status').textContent,/Restore browser storage access and retry/);
    assert.equal(checkout.textContent,'Resume checkout');
    storage.setItem=setItem;storage.getItem=getItem;storage.removeItem=removeItem;
    await checkout.listeners.get('click')();
    assert.equal(posts,1);assert.deepEqual(navigations,[result.checkout_url]);
  });
});

test('a durable attempt retired by another tab cannot survive in the original tab cache',async()=>{
  const storage=storageFixture();
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  const handover=storage.getItem(handoverKey);
  const otherTab=await import(`../storefront/app.js?retiring-tab=${crypto.randomUUID()}`);
  assert.equal(await otherTab.finishBrowserAttempt(configuration,storage,result.session_id),true);
  assert.equal(loadBrowserAttempt(configuration,storage),null);
  assert.equal(storage.getItem(handoverKey),handover);
  await createCheckoutAndStorePending(options(storage,{requestId:'checkout_later_explicit_purchase',fetchImpl:async(_url,request)=>{
    assert.equal(JSON.parse(request.body).checkout_request_id,'checkout_later_explicit_purchase');
    return response({...result,session_id:'cs_test_later'});
  }}));
});

for(const removal of ['before click','while acquiring lock'])test(`native Resume cannot recreate an attempt retired ${removal}`,async()=>{
  const storage=storageFixture();persistCart(storage,catalogue.version,new Map([['A',1]]),1);
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  await withNativeStorefront(storage,async()=>assert.fail('retired Resume must not make any request'),async({checkout,elements,navigations})=>{
    assert.equal(checkout.textContent,'Resume checkout');
    if(removal==='before click')storage.removeItem(attemptKey);
    else navigator.locks.request=async(_key,action)=>{storage.removeItem(attemptKey);return action();};
    const setItem=storage.setItem;let writes=0;
    storage.setItem=(key,value)=>{writes++;setItem(key,value);};
    await checkout.listeners.get('click')();
    assert.equal(writes,0);assert.equal(storage.getItem(attemptKey),null);assert.deepEqual(navigations,[]);
    assert.match(elements.get('#status').textContent,/Reload to recover its receipt/);
  });
});

test('an expected attempt cannot resume a different shared checkout',async()=>{
  const storage=storageFixture();await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  const original=storage.getItem(attemptKey);
  await assert.rejects(createCheckoutAndStorePending(options(storage,{expectedRequestId:'checkout_other',
    fetchImpl:async()=>assert.fail('must reject mismatched ownership before reconciliation')})),/previous checkout changed/);
  assert.equal(storage.getItem(attemptKey),original);
});

test('a captured legacy retry cannot acquire existing browser authority even with the same request ID',async()=>{
  for(const knownSession of [false,true]){
    const storage=storageFixture();
    const prepared=createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>{
      if(!knownSession)throw Error('lost response');
      return response();
    }}));
    if(knownSession)await prepared;else await assert.rejects(prepared,/lost response/);
    const original=[...storage.data];
    await assert.rejects(createCheckoutAndStorePending(options(storage,{
      expectedRequestId:'checkout_native',legacyAttempt:true,receiptOnly:true,
      fetchImpl:async()=>assert.fail('legacy authority mismatch must stop before reconciliation or submission'),
    })),error=>error.receiptRecoveryRequired===true);
    assert.deepEqual([...storage.data],original);
  }
});

test('the captured legacy payload remains exact under the submission lock for known and sessionless attempts',async()=>{
  const changes={
    unchanged:()=>{},
    wording:saved=>{saved.payload.review_invitation_wording_version='review-invitation-v3';},
    permission:saved=>{saved.payload.review_invitation_opt_in=false;},
    items:saved=>{saved.payload.items[0].quantity=2;},
    manifest:saved=>{saved.payload.manifest_version='changed-catalogue';},
    extra:saved=>{saved.payload.invoice_creation=true;},
    revision:saved=>{saved.revision++;},
    snapshot:saved=>{saved.items=[['A',2]];},
  };
  for(const knownSession of [false,true])for(const [change,mutate] of Object.entries(changes)){
    const storage=storageFixture();
    const prepared=createCheckoutAndStorePending(options(storage,{legacyAttempt:true,fetchImpl:async()=>{
      if(!knownSession)throw Error('lost legacy response');
      return response({...result,browser_proof:undefined});
    }}));
    if(knownSession)await prepared;else await assert.rejects(prepared,/lost legacy response/);
    const saved=JSON.parse(storage.getItem(attemptKey)),originalPayload=JSON.stringify(saved.payload);
    mutate(saved);storage.setItem(attemptKey,JSON.stringify(saved));
    const bytes=[...storage.data],fresh=await import(`../storefront/app.js?legacy-lock=${crypto.randomUUID()}`);
    let calls=0;
    const resumed=fresh.createCheckoutAndStorePending(options(storage,{
      expectedRequestId:'checkout_native',legacyAttempt:true,fetchImpl:async(_url,request)=>{
        calls++;
        assert.equal(change,'unchanged','a changed legacy contract must stop before any request');
        if(knownSession){assert.notEqual(request?.method,'POST');return response({state:'pending'});}
        assert.equal(request.body,originalPayload);return response({...result,browser_proof:undefined});
      },
    }));
    if(change==='unchanged'){assert.equal((await resumed).sessionId,result.session_id);assert.equal(calls,1);}
    else{
      await assert.rejects(resumed,error=>error.receiptRecoveryRequired===true);
      assert.equal(calls,0);assert.deepEqual([...storage.data],bytes);
    }
  }
});

for(const arrival of ['before click','while acquiring lock'])test(`native fresh checkout cannot adopt another tab's order arriving ${arrival}`,async()=>{
  const otherStorage=storageFixture();
  await createCheckoutAndStorePending(options(otherStorage,{cart:new Map([['A',2]]),revision:2,
    requestId:'checkout_other_tab',fetchImpl:async()=>response()}));
  const otherAttempt=otherStorage.getItem(attemptKey),storage=storageFixture(),requests=[];
  await withNativeStorefront(storage,async(url,request)=>{
    requests.push({url,method:request?.method??'GET'});
    assert.equal(url,`${configuration.apiBaseUrl}/checkout-status?session_id=${result.session_id}`);
    return response({state:'pending'});
  },async({add,checkout,elements,navigations})=>{
    await add.listeners.get('click')();
    assert.equal(checkout.textContent,'Checkout');
    const currentCart=storage.getItem('cartray.cart.v1'),setItem=storage.setItem;
    let writes=0;
    storage.setItem=(key,value)=>{writes++;return setItem(key,value);};
    if(arrival==='before click')setItem(attemptKey,otherAttempt);
    else navigator.locks.request=async(_key,action)=>{setItem(attemptKey,otherAttempt);return action();};
    await checkout.listeners.get('click')();
    assert.equal(writes,0);assert.deepEqual(requests,[]);assert.deepEqual(navigations,[]);
    assert.equal(storage.getItem(attemptKey),otherAttempt);
    assert.equal(storage.getItem('cartray.cart.v1'),currentCart);
    assert.equal(checkout.textContent,'Resume checkout');
    assert.match(elements.get('#status').textContent,/Select Resume checkout/);
    navigator.locks.request=async(_key,action)=>action();
    await checkout.listeners.get('click')();
    assert.deepEqual(requests,[{url:`${configuration.apiBaseUrl}/checkout-status?session_id=${result.session_id}`,method:'GET'}]);
    assert.deepEqual(navigations,[result.checkout_url]);
    assert.equal(storage.getItem('cartray.cart.v1'),currentCart,'explicit resume preserves the newer cart');
  });
});

for(const stall of ['fetch','body'])test(`checkout ${stall} deadline releases the lock for an earlier receipt and retains the exact pending request`,{timeout:1000},async t=>{
  const storage=storageFixture();
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  const earlierHandover=storage.getItem(handoverKey);
  assert.equal(await finishBrowserAttempt(configuration,storage,result.session_id),true);
  const cart=new Map([['A',2]]);persistCart(storage,catalogue.version,cart,2);
  let signal,firstBody,notifyStarted;
  const postStarted=new Promise(resolve=>{notifyStarted=resolve;});
  t.mock.timers.enable({apis:['setTimeout']});
  const pendingOptions=options(storage,{cart,revision:2,requestId:'checkout_after_earlier_order',fetchImpl:async(_url,request)=>{
    signal=request.signal;firstBody=request.body;notifyStarted();
    return stall==='fetch'?new Promise(()=>{}):{ok:true,status:201,json:()=>new Promise(()=>{})};
  }});
  const timedOut=assert.rejects(createCheckoutAndStorePending(pendingOptions),/timed out.*same request/);
  await Promise.race([postStarted,timedOut.then(()=>assert.fail('checkout must reach the provider before timing out'))]);
  assert.ok(signal,'the checkout POST must start before its deadline is advanced');
  const submitted=storage.getItem(attemptKey);
  assert.equal(JSON.parse(submitted).phase,'submitted');
  const earlierReceipt=processCheckoutReturn({configuration,sessionId:result.session_id,storage,catalogue,cart,revision:2,
    poll:async()=>({state:'confirmed',receipt:{currency:'aud',items:[{product_key:'A',quantity:1,unit_amount_minor:100}]}}),
    fetchImpl:async(url,request)=>{
      assert.equal(url,`${configuration.apiBaseUrl}/checkout-access`);
      assert.equal(JSON.parse(request.body).session_id,result.session_id);
      return response({path});
    }});
  await new Promise(setImmediate);
  t.mock.timers.tick(30_000);
  const [,receipt]=await Promise.all([timedOut,earlierReceipt]);
  assert.equal(signal.aborted,true);assert.equal(receipt.state,'confirmed');assert.equal(receipt.accessPath,path);
  assert.equal(receipt.cleared,false);assert.equal(cart.get('A'),2);
  assert.equal(storage.getItem(handoverKey),earlierHandover);
  const recovered=JSON.parse(storage.getItem(attemptKey));
  assert.equal(recovered.recovery.code,'checkout_outcome_unresolved');
  delete recovered.recovery;
  assert.deepEqual(recovered,JSON.parse(submitted),'earlier receipt cleanup must not consume the newer request');
  let retries=0;
  await createCheckoutAndStorePending({...pendingOptions,fetchImpl:async(_url,request)=>{
    retries++;assert.equal(request.body,firstBody);
    return response({...result,session_id:'cs_test_after_earlier_order'});
  }});
  assert.equal(retries,1);
});

for(const stall of ['fetch','body'])test(`status ${stall} timeout releases the attempt lock without retiring the order`,{timeout:1000},async()=>{
  const storage=storageFixture();await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  let signal;
  const reconciliation=reconcileBrowserAttempt(configuration,storage,async(_url,request)=>{
    signal=request.signal;
    return stall==='fetch'?new Promise(()=>{}):{ok:true,status:201,json:()=>new Promise(()=>{})};
  },5);
  const retirement=finishBrowserAttempt(configuration,storage,result.session_id);
  const [status,retired]=await Promise.all([reconciliation,retirement]);
  assert.equal(status.state,null);assert.equal(status.sessionId,result.session_id);
  assert.equal(signal.aborted,true);assert.equal(retired,true,'only the queued explicit retirement consumes the attempt');
  assert.ok(storage.getItem(handoverKey));
});

for(const stall of ['fetch','body'])test(`native confirmed receipt survives a stalled access ${stall}`,async t=>{
  const storage=storageFixture();persistCart(storage,catalogue.version,new Map([['A',1]]),1);
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  const handover=storage.getItem(handoverKey);let signal;
  t.mock.timers.enable({apis:['setTimeout']});
  await withNativeStorefront(storage,async(url,request)=>{
    if(url.endsWith('/checkout-status?session_id='+result.session_id))return response({state:'confirmed',
      receipt:{currency:'aud',items:[{product_key:'A',quantity:1,unit_amount_minor:100}]}});
    assert.equal(url,`${configuration.apiBaseUrl}/checkout-access`);signal=request.signal;
    return stall==='fetch'?new Promise(()=>{}):{ok:true,status:201,json:()=>new Promise(()=>{})};
  },async({elements,root})=>{
    assert.ok(signal,'the exchange must have begun before advancing its deadline');
    t.mock.timers.tick(5000);await new Promise(setImmediate);
    assert.equal(signal.aborted,true);assert.equal(elements.get('#status').textContent,'Your order is confirmed.');
    assert.ok(root.children.some(node=>node.attributes['aria-label']==='Purchased items'));
    assert.equal(root.children.some(node=>node.textContent==='Access your purchase'),false);
    assert.equal(storage.getItem(handoverKey),handover);
  },`?checkout=complete&session_id=${result.session_id}`);
});

test('failed submitted-state persistence requires storage recovery without offering a broken receipt-only fallback',async()=>{
  const storage=storageFixture(), setItem=storage.setItem;let posts=0;
  storage.setItem=(key,value)=>{
    if(key===attemptKey&&JSON.parse(value).phase==='submitted')throw Error('cannot persist submitted phase');
    setItem(key,value);
  };
  const opts=options(storage,{fetchImpl:async()=>{posts++;return response();}});
  for(const receiptOnly of [false,true])await assert.rejects(createCheckoutAndStorePending({...opts,receiptOnly}),
    error=>error.storageRecoveryRequired===true&&error.receiptOnlyAvailable!==true);
  assert.equal(posts,0);assert.equal(JSON.parse(storage.getItem(attemptKey)).phase,'prepared');
  storage.setItem=setItem;
  await createCheckoutAndStorePending(opts);assert.equal(posts,1);
  assert.ok(JSON.parse(storage.getItem(attemptKey)).payload.browser_challenge,'recovery does not silently downgrade the attempt');
});

test('later write failures cannot downgrade a durable prepared attempt, including after reload',async()=>{
  const storage=storageFixture(),setItem=storage.setItem;let posts=0;
  storage.setItem=(key,value)=>{
    if(key===attemptKey&&JSON.parse(value).phase==='submitted')throw Error('submitted write unavailable');
    return setItem(key,value);
  };
  const opts=options(storage,{fetchImpl:async()=>{posts++;return response();}});
  await assert.rejects(createCheckoutAndStorePending(opts),error=>error.storageRecoveryRequired===true);
  const original=storage.getItem(attemptKey),originalPayload=JSON.parse(original).payload;
  assert.equal(JSON.parse(original).phase,'prepared');assert.ok(originalPayload.browser_challenge);
  storage.setItem=()=>{throw Error('all writes now unavailable');};
  const reloaded=await import(`../storefront/app.js?prepared-reload=${crypto.randomUUID()}`);
  for(const create of [createCheckoutAndStorePending,reloaded.createCheckoutAndStorePending]){
    for(const receiptOnly of [false,true])await assert.rejects(create({...opts,receiptOnly}),
      error=>error.storageRecoveryRequired===true&&error.receiptOnlyAvailable!==true);
  }
  assert.equal(posts,0);assert.equal(storage.getItem(attemptKey),original);
  storage.setItem=setItem;const bodies=[];
  await assert.rejects(reloaded.createCheckoutAndStorePending({...opts,fetchImpl:async(_url,request)=>{
    posts++;bodies.push(request.body);throw Error('response lost after successful submission');
  }}));
  const recovered=await import(`../storefront/app.js?prepared-recovery=${crypto.randomUUID()}`);
  await recovered.createCheckoutAndStorePending({...opts,receiptOnly:true,fetchImpl:async(_url,request)=>{
    posts++;bodies.push(request.body);return response();
  }});
  assert.equal(posts,2);assert.equal(bodies[0],bodies[1]);assert.deepEqual(JSON.parse(bodies[0]),originalPayload);
  assert.equal(JSON.parse(storage.getItem(handoverKey)).verifier,JSON.parse(original).verifier);
});

test('a prepared write that takes effect before throwing must be recovered before any receipt-only submission',async()=>{
  const storage=storageFixture(),setItem=storage.setItem;let posts=0;
  storage.setItem=(key,value)=>{setItem(key,value);throw Error('write completed but acknowledgement failed');};
  const opts=options(storage,{fetchImpl:async()=>{posts++;return response();}});
  for(const receiptOnly of [false,true])await assert.rejects(createCheckoutAndStorePending({...opts,receiptOnly}),
    error=>error.storageRecoveryRequired===true&&error.receiptOnlyAvailable!==true);
  assert.equal(posts,0);
  const prepared=JSON.parse(storage.getItem(attemptKey));assert.ok(prepared.payload.browser_challenge);
  storage.setItem=setItem;
  await createCheckoutAndStorePending({...opts,fetchImpl:async(_url,request)=>{
    posts++;assert.deepEqual(JSON.parse(request.body),prepared.payload);return response();
  }});
  assert.equal(posts,1);
});

test('exchange sends only the persisted handover wire contract as a JSON POST',async()=>{
  const storage=storageFixture();
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  const bytes=storage.getItem(handoverKey),persisted=JSON.parse(bytes);let exchanges=0;
  const access=await exchangeBrowserHandover(configuration,storage,persisted.sessionId,async(url,request)=>{
    exchanges++;
    assert.equal(url,`${configuration.apiBaseUrl}/checkout-access`);
    assert.equal(request.method,'POST');assert.equal(new Headers(request.headers).get('Content-Type'),'application/json');
    assert.equal(request.cache,'no-store');assert.equal(typeof request.body,'string');
    assert.deepEqual(JSON.parse(request.body),{
      session_id:persisted.sessionId,verifier:persisted.verifier,proof:persisted.proof,
    });
    return response({path});
  });
  assert.equal(access,path);assert.equal(exchanges,1);assert.equal(storage.getItem(handoverKey),bytes);
});

test('native confirmed storage guidance retains the return URL and recovers access on refresh',async()=>{
  const storage=storageFixture();await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  const write=storage.setItem;let fail=true;
  storage.setItem=(key,value)=>{if(fail&&key===handoverKey)throw Error('blocked');write(key,value);};
  const previous=new Map(['window','document','fetch','navigator'].map(key=>[key,Object.getOwnPropertyDescriptor(globalThis,key)]));
  try{
    Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>action()}},configurable:true});
    for(const retry of [false,true]){
      fail=!retry;const fixture=nativeReturnDocument();
      const location={pathname:'/purchase-return/',search:`?checkout=complete&session_id=${result.session_id}`,assign:()=>assert.fail('no checkout navigation')};
      globalThis.window={CARTRAY_STOREFRONT:configuration,localStorage:storage,location,history:{replaceState:()=>assert.fail('retain return URL')}};
      globalThis.document=fixture.document;
      globalThis.fetch=async(url,request)=>{
        if(url.endsWith('/catalogue'))return response({...catalogue,products:[{product_key:'A',max_quantity:5,title:'Purchased item',currency:'AUD',amount_minor:100}]});
        if(url.includes('/checkout-status?'))return response({state:'confirmed',receipt:{currency:'aud',items:[{product_key:'A',quantity:1,unit_amount_minor:100}]}});
        if(url.endsWith('/checkout-access'))return response({path});
        assert.fail(`unexpected request ${request?.method} ${url}`);
      };
      await import(`../storefront/app.js?storage-guidance=${crypto.randomUUID()}`);await fixture.done;
      assert.match(fixture.elements.get('#status').textContent,/order is confirmed/);
      if(!retry){
        assert.match(fixture.elements.get('#status').textContent,/Restore browser storage access/);
        assert.ok(storage.getItem(attemptKey));assert.ok(storage.getItem(handoverKey));
        assert.match(fixture.elements.get('#continue-shopping').href,/session_id=cs_test_native/);
      }else assert.ok(fixture.root.children.some(node=>node.textContent==='Access your purchase'));
    }
  }finally{for(const [key,value] of previous)if(value)Object.defineProperty(globalThis,key,value);else delete globalThis[key];}
});

test('actual native boot keeps the confirmed receipt after a lost exchange and adds local access on refresh without checkout POST',async()=>{
  const storage=storageFixture();
  persistCart(storage,catalogue.version,new Map([['A',1]]),1);
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  const handoverBytes=storage.getItem(handoverKey);
  const receipt={order_reference:'cr_'+'a'.repeat(32),currency:'aud',
    items:[{product_key:'A',quantity:2,unit_amount_minor:1250}]};
  const nativeCatalogue={...catalogue,products:[{...catalogue.products[0],title:'Purchased course',currency:'AUD',amount_minor:9500}]};
  const previous=new Map(['window','document','fetch'].map(key=>[key,Object.getOwnPropertyDescriptor(globalThis,key)]));
  const requests=[],exchangeBodies=[];let exchanges=0;
  try{
    for(const refreshed of [false,true]){
      const fixture=nativeReturnDocument();const historyCalls=[];
      const location={pathname:'/purchase-return/',search:`?checkout=complete&session_id=${result.session_id}`,
        assign:()=>assert.fail('a return must not navigate back to checkout')};
      globalThis.window={CARTRAY_STOREFRONT:configuration,localStorage:storage,location,
        history:{replaceState:(...args)=>historyCalls.push(args)},confirm:()=>assert.fail('return must not start a checkout')};
      globalThis.document=fixture.document;
      globalThis.fetch=async(url,request)=>{
        requests.push({url,method:request?.method??'GET'});
        if(url===`${configuration.apiBaseUrl}/catalogue`)return response(nativeCatalogue);
        if(url===`${configuration.apiBaseUrl}/checkout-status?session_id=${result.session_id}`)return response({state:'confirmed',receipt});
        if(url===`${configuration.apiBaseUrl}/checkout-access`){
          exchanges++;exchangeBodies.push(request.body);
          if(!refreshed)throw Error('lost exchange response');
          return response({path});
        }
        assert.fail(`unexpected return request: ${url}`);
      };
      let timeout;
      try{
        await Promise.race([
          (async()=>{
            await import(`../storefront/app.js?native-return-boot=${crypto.randomUUID()}`);
            await fixture.done;
          })(),
          new Promise((_,reject)=>{timeout=setTimeout(()=>reject(Error('native return boot did not finish')),2000);}),
        ]);
      }finally{clearTimeout(timeout);}
      const status=fixture.elements.get('#status');
      assert.equal(status.textContent,'Your order is confirmed.');assert.equal(status.hidden,false);
      const receipts=fixture.root.children.filter(node=>node.tag==='ul'&&node.attributes['aria-label']==='Purchased items');
      assert.equal(receipts.length,1);assert.equal(receipts[0].hidden,false);
      assert.equal(receipts[0].children.length,1);
      assert.match(receipts[0].children[0].textContent,/^Purchased course × 2 .*12\.50/);
      assert.doesNotMatch(receipts[0].children[0].textContent,/95\.00/);
      assert.ok(fixture.root.children.some(node=>node.textContent===`Order reference: ${receipt.order_reference}`));
      const accessLinks=fixture.root.children.filter(node=>node.tag==='a'&&node.textContent==='Access your purchase');
      assert.equal(accessLinks.length,refreshed?1:0);
      if(refreshed){
        assert.equal(accessLinks[0].href,path);assert.match(accessLinks[0].href,/^\/order-access#token=[A-Za-z0-9_-]{43}$/);
        assert.equal(accessLinks[0].referrerPolicy,'no-referrer');assert.equal(accessLinks[0].hidden,false);
      }
      assert.equal(fixture.elements.get('#continue-shopping').hidden,false);
      assert.equal(historyCalls.length,0,'keep the public return session available for refresh');
      assert.equal(storage.getItem(handoverKey),handoverBytes);
      assert.equal(storage.getItem('cartray.pending-checkout.v1'),null);
    }
    assert.equal(exchanges,2);assert.equal(exchangeBodies[0],exchangeBodies[1]);
    assert.equal(requests.filter(request=>request.method==='POST'&&request.url===`${configuration.apiBaseUrl}/checkout`).length,0);
    assert.deepEqual(requests.map(request=>request.method),['GET','GET','POST','GET','GET','POST']);
  }finally{
    for(const [key,descriptor] of previous){
      if(descriptor)Object.defineProperty(globalThis,key,descriptor);else delete globalThis[key];
    }
  }
});

test('32-byte verifier and exact frozen payload are persisted and read back before POST', async()=>{
  const storage=storageFixture();
  let count=0;
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async(_url,request)=>{
    count++;
    const attempt=JSON.parse(storage.getItem(attemptKey));
    assert.equal(attempt.phase,'submitted');
    assert.deepEqual(JSON.parse(request.body),attempt.payload);
    const bytes=Buffer.from(attempt.verifier,'base64url');
    assert.equal(bytes.length,32);
    assert.equal(Buffer.from(await crypto.subtle.digest('SHA-256',bytes)).toString('base64url'),attempt.payload.browser_challenge);
    return response();
  }}));
  assert.equal(count,1);
  const handover=JSON.parse(storage.getItem(handoverKey));
  assert.equal(handover.proof,proof);assert.equal(handover.sessionId,result.session_id);
  assert.equal(handover.verifier,loadBrowserAttempt(configuration,storage).verifier);
});

test('ambiguous POST, refresh, parallel retries, and changed permission keep one exact attempt',async()=>{
  const storage=storageFixture();const bodies=[];
  const fetchImpl=async(_url,request)=>{
    if(request?.method!=='POST')return response({state:'pending'});
    bodies.push(request.body);if(bodies.length===1)throw Error('lost POST response');return response();
  };
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})));
  const reloaded=await import(`../storefront/app.js?reload=${crypto.randomUUID()}`);
  const retries=await Promise.all([
    reloaded.createCheckoutAndStorePending(options(storage,{fetchImpl,requestId:'checkout_new',reviewInvitationOptIn:false})),
    createCheckoutAndStorePending(options(storage,{fetchImpl,requestId:'checkout_other'})),
  ]);
  assert.equal(bodies.length,2);assert.equal(bodies[0],bodies[1]);assert.deepEqual(retries[0],retries[1]);
  assert.equal(JSON.parse(bodies[1]).review_invitation_wording_version,'review-invitation-v4');
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl,cart:new Map([['A',2]]),revision:2})),/previous checkout/);
  assert.equal(bodies.length,2);
});

test('pre-POST storage write or readback failures offer receipt-only without sending',async()=>{
  for(const failure of ['unavailable','write','readback']){
    let sends=0;const storage=failure==='unavailable'?null:storageFixture();
    if(failure==='write')storage.setItem=()=>{throw Error('denied');};
    if(failure==='readback')storage.getItem=()=>null;
    const opts=options(storage,{configuration:{...configuration,apiBaseUrl:`https://${failure}.test`},
      fetchImpl:async(_url,request)=>{
        sends++;assert.equal(JSON.parse(request.body).browser_challenge,undefined);
        if(storage)assert.equal(storage.data.size,0,'unverified pre-POST bytes must be removed before receipt-only submission');
        return response({...result,browser_proof:undefined});
      }});
    await assert.rejects(createCheckoutAndStorePending(opts),e=>e.receiptOnlyAvailable===true);
    assert.equal(sends,0);
    await createCheckoutAndStorePending({...opts,receiptOnly:true});assert.equal(sends,1);
  }
});

test('post-POST storage failure blocks navigation and never downgrades or automatically resubmits',async()=>{
  const storage=storageFixture();const setItem=storage.setItem;
  let posts=0,fail=true;
  storage.setItem=(key,value)=>{if(key===handoverKey&&fail)throw Error('full');setItem(key,value);};
  const opts=options(storage,{fetchImpl:async(_url,request)=>{
    if(request?.method!=='POST')return response({state:'pending'});
    posts++;return response();
  }});
  await assert.rejects(createCheckoutAndStorePending(opts),error=>!error.receiptOnlyAvailable);
  assert.equal(posts,1);assert.equal(storage.getItem(handoverKey),null);
  await assert.rejects(createCheckoutAndStorePending({...opts,receiptOnly:true}));assert.equal(posts,1);
  fail=false;
  await assert.rejects(createCheckoutAndStorePending(opts),error=>error.storageRecoveryRequired===true);
  await createCheckoutAndStorePending(opts);assert.equal(posts,1);
  assert.equal(JSON.parse(storage.getItem(handoverKey)).proof,proof);
});

test('confirmation consumes cart marker but refresh and lost exchange response retain handover; changed cart survives',async()=>{
  const storage=storageFixture();
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  const cart=new Map([['A',2]]);persistCart(storage,catalogue.version,cart,2);
  let exchanges=0;const bodies=[];
  const args={configuration,sessionId:result.session_id,storage,catalogue,cart,revision:2,
    poll:async()=>({state:'confirmed',receipt:{currency:'aud',items:[{product_key:'A',quantity:1,unit_amount_minor:100}]}}),
    fetchImpl:async(url,request)=>{assert.equal(url,`${configuration.apiBaseUrl}/checkout-access`);
      assert.equal(request.cache,'no-store');bodies.push(request.body);exchanges++;
      if(exchanges===1)throw Error('lost exchange response');return response({path});}};
  const first=await processCheckoutReturn(args);assert.equal(first.accessPath,undefined);assert.equal(first.cleared,false);
  assert.equal(cart.get('A'),2);assert.equal(storage.getItem('cartray.pending-checkout.v1'),null);
  assert.ok(storage.getItem(handoverKey));
  const reloaded=await import(`../storefront/app.js?return=${crypto.randomUUID()}`);
  const second=await reloaded.processCheckoutReturn(args);assert.equal(second.accessPath,path);
  assert.deepEqual(bodies[0],bodies[1]);assert.equal(cart.get('A'),2);
  assert.ok(storage.getItem(handoverKey));
});

test('absent/corrupt state is receipt-only; expired/rejected exchange never becomes session-only grant',async()=>{
  for(const raw of [null,'{','{}',JSON.stringify({sessionId:'cs_other',verifier:'A'.repeat(43),proof})]){
    const storage=storageFixture();if(raw)storage.setItem(handoverKey,raw);
    let sends=0;
    assert.equal(await exchangeBrowserHandover(configuration,storage,result.session_id,async()=>{sends++;return response({path});}),null);
    assert.equal(sends,0);
  }
  const storage=storageFixture();
  await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  for(const reply of [{ok:false,status:404},{ok:false,status:429},response({path:'https://evil.test/#token=x'}),response({path:'/order-access?token=x'})]){
    assert.equal(await exchangeBrowserHandover(configuration,storage,result.session_id,async()=>reply),null);
  }
  assert.ok(storage.getItem(handoverKey));
});

test('corrupted or lost pre-POST verifier cannot silently create a new attempt',async()=>{
  for(const value of ['{}','{']){
    const storage=storageFixture();storage.setItem(attemptKey,value);
    await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:()=>assert.fail('must not POST')})),/receipt recovery/);
  }
  const storage=storageFixture();
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>{throw Error('lost');}})));
  const attempt=JSON.parse(storage.getItem(attemptKey));attempt.verifier='A'.repeat(43);storage.setItem(attemptKey,JSON.stringify(attempt));
  const reloaded=await import(`../storefront/app.js?corrupt=${crypto.randomUUID()}`);
  await assert.rejects(reloaded.createCheckoutAndStorePending(options(storage,{fetchImpl:()=>assert.fail('must not POST')})),/corrupt/);
});

test('fresh-module unreadable submitted attempt is not absent: no writes or POST, then same-ID recovery',async()=>{
  const storage=storageFixture();let original;
  await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl:async(_url,request)=>{
    original=request.body;throw Error('lost response');
  }})));
  const bytes=storage.getItem(attemptKey);
  const reloaded=await import(`../storefront/app.js?unreadable=${crypto.randomUUID()}`);
  const getItem=storage.getItem,setItem=storage.setItem;let failRead=true,writes=0,posts=0;
  storage.getItem=key=>{if(failRead){failRead=false;throw Error('transient read failure');}return getItem(key);};
  storage.setItem=(key,value)=>{writes++;return setItem(key,value);};
  const opts=options(storage,{requestId:'checkout_new_after_refresh',fetchImpl:async(_url,request)=>{
    posts++;assert.equal(request.body,original);return response();
  }});
  await assert.rejects(reloaded.createCheckoutAndStorePending({...opts,receiptOnly:true}),
    error=>error.storageRecoveryRequired===true&&/could not be read/.test(error.message));
  assert.equal(posts,0);assert.equal(writes,0);assert.equal(storage.getItem(attemptKey),bytes);
  await reloaded.createCheckoutAndStorePending(opts);
  assert.equal(posts,1);assert.equal(loadBrowserAttempt(configuration,storage).payload.checkout_request_id,'checkout_native');
});

test('native localStorage property getter failure stays unknown across fresh reload and receipt-only choice',async()=>{
  const storage=storageFixture();let denied=false,original,posts=0;
  const previousWindow=globalThis.window;
  globalThis.window={get localStorage(){if(denied)throw Error('property access denied');return storage;}};
  try{
    const before=await import(`../storefront/app.js?native-before=${crypto.randomUUID()}`);
    await assert.rejects(before.createCheckoutAndStorePending(options(before.browserStorage(),{fetchImpl:async(_url,request)=>{
      original=request.body;posts++;throw Error('lost POST response');
    }})));
    const bytes=storage.getItem(attemptKey);const allBytes=[...storage.data];
    denied=true;
    const reloaded=await import(`../storefront/app.js?native-denied=${crypto.randomUUID()}`);
    const unknown=reloaded.browserStorage();
    assert.notEqual(unknown,null);assert.throws(()=>unknown.getItem(attemptKey),/unknown/);
    await assert.rejects(reloaded.createCheckoutAndStorePending(options(unknown,{
      receiptOnly:true,requestId:'checkout_replacement_after_property_failure',
      fetchImpl:async()=>{posts++;assert.fail('must not POST while storage acquisition is unknown');},
    })),/could not be read/);
    assert.equal(posts,1);assert.equal(storage.getItem(attemptKey),bytes);assert.deepEqual([...storage.data],allBytes);
    denied=false;
    await reloaded.createCheckoutAndStorePending(options(reloaded.browserStorage(),{
      requestId:'checkout_should_not_replace_original',receiptOnly:true,fetchImpl:async(_url,request)=>{
        posts++;assert.equal(request.body,original);return response();
      },
    }));
    assert.equal(posts,2);assert.equal(reloaded.loadBrowserAttempt(configuration,storage).payload.checkout_request_id,'checkout_native');
  }finally{
    if(previousWindow===undefined)delete globalThis.window;else globalThis.window=previousWindow;
  }
});

test('legacy receipt-only attempt persists its submitted phase and returned session without a retroactive grant',async()=>{
  const storage=storageFixture();let posts=0;
  const fetchImpl=async(_url,request)=>{
    if(request?.method!=='POST')return response({state:'pending'});
    posts++;assert.equal(JSON.parse(request.body).browser_challenge,undefined);
    assert.equal(loadBrowserAttempt(configuration,storage).phase,'submitted');
    return response({...result,browser_proof:undefined});
  };
  await createCheckoutAndStorePending(options(storage,{legacyAttempt:true,fetchImpl}));
  const saved=JSON.parse(storage.getItem(attemptKey));
  assert.equal(saved.checkout.sessionId,result.session_id);assert.equal(saved.verifier,undefined);
  assert.equal(saved.payload.browser_challenge,undefined);assert.equal(saved.checkout.proof,undefined);
  assert.equal(storage.getItem(handoverKey),null);
  const reloaded=await import(`../storefront/app.js?legacy=${crypto.randomUUID()}`);
  await reloaded.createCheckoutAndStorePending(options(storage,{requestId:'checkout_new',fetchImpl}));
  assert.equal(posts,1);
});

test('known sessions resume only while pending; confirmed recover receipts; unknown never POSTs or retires',async()=>{
  for(const state of ['pending','confirmed',null]){
    const storage=storageFixture();await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
    const bytes=storage.getItem(attemptKey);let posts=0;
    const fetchImpl=async(url,request)=>{
      if(request?.method==='POST'){posts++;assert.fail('must not replace a known session');}
      assert.match(url,/checkout-status\?session_id=cs_test_native$/);
      return state?response({state}):{ok:false,status:503};
    };
    if(state===null){
      await assert.rejects(createCheckoutAndStorePending(options(storage,{fetchImpl})),/status is unknown/);
      assert.equal(storage.getItem(attemptKey),bytes);
    }else{
      const checkout=await createCheckoutAndStorePending(options(storage,{fetchImpl}));
      if(state==='pending')assert.equal(checkout.url,result.checkout_url);
      else{assert.equal(checkout.state,'confirmed');assert.equal(checkout.sessionId,result.session_id);assert.equal(checkout.url,undefined);}
    }
    assert.equal(posts,0);assert.ok(storage.getItem(attemptKey));
  }
});

test('only matching authoritative expiry retires a known attempt and permits a later explicit new purchase',async()=>{
  const storage=storageFixture();await createCheckoutAndStorePending(options(storage,{fetchImpl:async()=>response()}));
  let posts=0;
  const expired=await createCheckoutAndStorePending(options(storage,{fetchImpl:async(_url,request)=>{
    assert.notEqual(request?.method,'POST');return response({state:'expired'});
  }}));
  assert.equal(expired.state,'expired');assert.equal(storage.getItem(attemptKey),null);
  await createCheckoutAndStorePending(options(storage,{requestId:'checkout_second',revision:2,fetchImpl:async(_url,request)=>{
    posts++;assert.equal(JSON.parse(request.body).checkout_request_id,'checkout_second');return response();
  }}));
  assert.equal(posts,1);
  const newer=JSON.parse(storage.getItem(attemptKey));newer.checkout.sessionId='cs_test_newer';
  const newerBytes=JSON.stringify(newer);
  await reconcileBrowserAttempt(configuration,storage,async()=>{
    storage.setItem(attemptKey,newerBytes);return response({state:'expired'});
  });
  assert.equal(storage.getItem(attemptKey),newerBytes);
});

