import assert from 'node:assert/strict';
import test from 'node:test';
import { createCheckoutAndStorePending, exchangeBrowserHandover, loadBrowserAttempt,
  persistCart, processCheckoutReturn } from '../storefront/app.js';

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
function response(value=result) { return {ok:true, json:async()=>value}; }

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
  const fetchImpl=async(_url,request)=>{bodies.push(request.body);if(bodies.length===1)throw Error('lost POST response');return response();};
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
      fetchImpl:async(_url,request)=>{sends++;assert.equal(JSON.parse(request.body).browser_challenge,undefined);return response({...result,browser_proof:undefined});}});
    await assert.rejects(createCheckoutAndStorePending(opts),e=>e.receiptOnlyAvailable===true);
    assert.equal(sends,0);
    await createCheckoutAndStorePending({...opts,receiptOnly:true});assert.equal(sends,1);
  }
});

test('post-POST storage failure blocks navigation and never downgrades or automatically resubmits',async()=>{
  const storage=storageFixture();const setItem=storage.setItem;
  let posts=0,fail=true;
  storage.setItem=(key,value)=>{if(key===handoverKey&&fail)throw Error('full');setItem(key,value);};
  const opts=options(storage,{fetchImpl:async()=>{posts++;return response();}});
  await assert.rejects(createCheckoutAndStorePending(opts),error=>!error.receiptOnlyAvailable);
  assert.equal(posts,1);assert.equal(storage.getItem(handoverKey),null);
  await assert.rejects(createCheckoutAndStorePending({...opts,receiptOnly:true}));assert.equal(posts,1);
  fail=false;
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
