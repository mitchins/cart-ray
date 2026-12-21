import assert from 'node:assert/strict';
import {mkdtemp,copyFile,writeFile,readFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {pathToFileURL} from 'node:url';
import test from 'node:test';
import vm from 'node:vm';
const dir=await mkdtemp(`${tmpdir()}/cartray-gel-test-`);
await writeFile(`${dir}/package.json`,'{"type":"module"}');
await copyFile(new URL('../examples/gel-theme-pack/src/cartray-adapter.mjs',import.meta.url),`${dir}/adapter.mjs`);
await copyFile(new URL('../storefront/app.js',import.meta.url),`${dir}/core-storefront.js`);
const {createAdapter}=await import(pathToFileURL(`${dir}/adapter.mjs`));
async function freshAdapter(){
  const reload=await mkdtemp(`${dir}/reload-`);
  await copyFile(new URL('../examples/gel-theme-pack/src/cartray-adapter.mjs',import.meta.url),`${reload}/adapter.mjs`);
  await copyFile(new URL('../storefront/app.js',import.meta.url),`${reload}/core-storefront.js`);
  return (await import(pathToFileURL(`${reload}/adapter.mjs`))).createAdapter;
}
const catalogue={version:'test-v1',products:[{product_key:'ACORN-KIT',title:'Authoritative title',amount_minor:2400,currency:'AUD',max_quantity:3}]};

test('GEL confirmed storage recovery keeps confirmation and retries access without another checkout',async()=>{
  const {storage}=setup();let adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  globalThis.fetch=async()=>({ok:true,status:201,json:async()=>({session_id:'cs_test_guidance',checkout_url:'https://checkout.stripe.com/session',browser_proof:'proof'})});
  await adapter.checkout();location.search='?checkout=complete&session_id=cs_test_guidance';
  const write=storage.setItem;let fail=true;
  storage.setItem=(key,value)=>{if(fail&&key.endsWith(':cs_test_guidance'))throw Error('blocked');write(key,value);};
  globalThis.fetch=async(url)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    if(String(url).includes('/checkout-status?'))return {ok:true,json:async()=>({state:'confirmed'})};
    if(String(url).endsWith('/checkout-access'))return {ok:true,json:async()=>({path:'/order-access#token='+'A'.repeat(43)})};
    assert.fail('must not create another checkout');
  };
  adapter=await (await freshAdapter())(presentation);
  const first=await adapter.returnState();assert.equal(first.state,'confirmed');assert.equal(first.storageRecoveryRequired,true);
  assert.match(first.message,/Restore browser storage access/);assert.match(location.search,/session_id=cs_test_guidance/);
  fail=false;const retried=await adapter.returnState();assert.equal(retried.state,'confirmed');assert.ok(retried.accessPath);
});

test('GEL different-request storage conflict asks for reload without overwriting durable state',async()=>{
  const {storage}=setup();const adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),write=storage.setItem;
  storage.setItem=(name,value)=>{if(name===key&&JSON.parse(value).recovery)throw Error('blocked');write(name,value);};
  globalThis.fetch=async()=>({ok:false,status:503,json:async()=>({})});
  await assert.rejects(adapter.checkout());
  const other=JSON.parse(storage.getItem(key));other.payload.checkout_request_id='checkout_'+'f'.repeat(32);const bytes=JSON.stringify(other);write(key,bytes);
  await assert.rejects(adapter.checkout(),error=>error.storageRecoveryRequired&&/Reload before retrying/.test(error.message));
  assert.equal(storage.getItem(key),bytes);
});

for(const failure of ['error','proof','pending'])test(`post-response ${failure} storage failure and cleared storage cannot reset the GEL attempt`,async()=>{
  const {storage,data}=setup();const adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const write=storage.setItem;let broken=true,posts=0,original;
  storage.setItem=(name,value)=>{
    const saved=name===key?JSON.parse(value):null;
    if(broken&&((failure==='error'&&saved?.recovery)||(failure==='proof'&&name===key+':cs_test_storage_guard')||(failure==='pending'&&name==='cartray.pending-checkout.v1')))throw Error('write failed');
    write(name,value);
  };
  globalThis.fetch=async(_url,request)=>{
    if(request?.method!=='POST')return {ok:true,json:async()=>({state:'confirmed'})};
    posts++;original??=request.body;assert.equal(request.body,original);
    if(failure==='error')return {ok:false,status:409,json:async()=>({code:'checkout_outcome_unresolved',attempt_state:'submission_unknown',preserve_attempt:true,retryable:false})};
    return {ok:true,status:200,json:async()=>({state:'confirmed',session_id:'cs_test_storage_guard',browser_proof:'proof'})};
  };
  await assert.rejects(adapter.checkout(),error=>error.storageRecoveryRequired===true);
  data.clear();
  // Even a successful absent read must not be treated as another tab's retirement.
  await assert.rejects(adapter.checkout(),error=>error.storageRecoveryRequired===true);
  assert.equal(posts,1);assert.equal(adapter.attemptPending,true);assert.equal(adapter.add('ACORN-KIT'),false);
  broken=false;
  await assert.rejects(adapter.checkout(),error=>error.storageRecoveryRequired===true);
  assert.equal(posts,1);assert.deepEqual(JSON.parse(storage.getItem(key)).payload,JSON.parse(original));
  if(failure==='error')await assert.rejects(adapter.checkout(),error=>error.checkoutStatus===409);
  else assert.match(await adapter.checkout(),/session_id=cs_test_storage_guard$/);
  assert.equal(posts,failure==='error'?2:1);
});

for(const recover of [false,true])test(`terminal confirmed proof write failure ${recover?'recovers proof and pending snapshot':'cannot bypass guard on retry'}`,async()=>{
  const {storage}=setup();const adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  const base='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const handover=base+':cs_test_terminal_guard',write=storage.setItem;
  let fail=true,posts=0,statuses=0;
  storage.setItem=(key,value)=>{if(key===handover&&fail)throw Error('proof write failed');write(key,value);};
  globalThis.fetch=async(url,request)=>{
    if(request?.method==='POST'){
      posts++;return {ok:true,status:200,json:async()=>({state:'confirmed',session_id:'cs_test_terminal_guard',browser_proof:'signed-proof'})};
    }
    assert.match(String(url),/checkout-status/);statuses++;
    return {ok:true,json:async()=>({state:'confirmed'})};
  };
  await assert.rejects(adapter.checkout(),error=>error.storageRecoveryRequired===true);
  const frozen=JSON.parse(storage.getItem(base));
  assert.equal(storage.getItem(handover),null);assert.equal(storage.getItem('cartray.pending-checkout.v1'),null);
  fail=!recover;
  if(!recover){
    await assert.rejects(adapter.checkout(),error=>error.storageRecoveryRequired===true);
    assert.equal(statuses,0);assert.equal(storage.getItem(handover),null);
    assert.equal(adapter.attemptPending,true);
  }else{
    await assert.rejects(adapter.checkout(),error=>error.storageRecoveryRequired===true);
    const destination=await adapter.checkout();assert.match(destination,/checkout=complete&session_id=cs_test_terminal_guard$/);
    assert.equal(JSON.parse(storage.getItem(handover)).proof,'signed-proof');
    const pending=JSON.parse(storage.getItem('cartray.pending-checkout.v1'));
    assert.deepEqual(pending.items,frozen.items);assert.equal(pending.revision,frozen.revision);
    assert.equal(pending.catalogueVersion,frozen.catalogueVersion);assert.equal(statuses,1);
  }
  assert.equal(posts,1,'known in-memory result must not be discarded or reposted');
});
const presentation={preview:false,gel:{identity:{currency:'USD'}},catalogue:{products:[{product_key:'ACORN-KIT',title:'Fake title',amount_minor:1,slug:'acorn-growing-kit'}]}};
function setup(search='',denied=false){
  const data=new Map();const storage={getItem:k=>data.get(k)||null,setItem:(k,v)=>data.set(k,v),removeItem:k=>data.delete(k)};
  globalThis.window={CARTRAY_STOREFRONT:{checkoutEnabled:true,apiBaseUrl:'https://api.test.invalid',reviewInvitationsEnabled:true,reviewInvitationDefaultChecked:false},get localStorage(){if(denied)throw Error('denied');return storage;}};
  globalThis.location={search,pathname:'/purchase-return/'};globalThis.history={replaceState(){}};
  globalThis.fetch=async url=>({ok:true,json:async()=>String(url).endsWith('/catalogue')?catalogue:{state:'confirmed'}});
  return {storage,data};
}
test('missing GEL email writes neither attempt and leaves the cart editable',async()=>{
  const {data}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  const adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  const original=[...data];let posts=0;
  globalThis.fetch=async()=>{posts++;throw Error('must not post');};
  for(const email of [undefined,'','   ']){
    await assert.rejects(adapter.checkout({email}),/Email is required/);
    assert.deepEqual([...data],original);assert.equal(adapter.attemptPending,false);
  }
  assert.equal(posts,0);assert.equal(adapter.quantity('ACORN-KIT',2),true);
});

test('GEL saved Session reconciles blank email without a POST',async()=>{
  let posts=0,reads=0,state='pending';
  const transport=async(url,init)=>{
      if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
      if(init?.method==='POST'){
        posts++;return {ok:true,status:201,json:async()=>({session_id:'cs_test_blank_email',checkout_url:'https://checkout.stripe.com/saved'})};
      }
      assert.match(String(url),/checkout-status/);reads++;
      return {ok:true,json:async()=>({state})};
  };
  await withGelBoot(async({submit,navigations})=>{
    state='confirmed';const before=reads;
    await submit('');
    assert.equal(posts,1);assert.equal(reads,before+1);
    assert.match(navigations.at(-1),/checkout=complete.*cs_test_blank_email/);
  },async()=>{
    globalThis.fetch=transport;
    const adapter=await (await freshAdapter())(presentation);
    await adapter.checkout({email:'buyer@example.test'});
  });
});

test('GEL pending saved Session reads status before blank-email refusal without replacing the attempt',async()=>{
  const {storage,data}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  let posts=0,reads=0;
  globalThis.fetch=async(url,init)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    if(init?.method==='POST'){
      posts++;
      assert.equal(posts,1,'blank-email resume must not POST');
      return {ok:true,status:201,json:async()=>({session_id:'cs_test_pending_blank_email',checkout_url:'https://checkout.stripe.com/saved'})};
    }
    assert.match(String(url),/checkout-status\?session_id=cs_test_pending_blank_email/);
    assert.equal(init?.method??'GET','GET');reads++;
    return {ok:true,json:async()=>({state:'pending'})};
  };
  let adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  await adapter.checkout({email:'buyer@example.test'});
  adapter=await (await freshAdapter())(presentation);
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const original=storage.getItem(key),before=[...data],beforeReads=reads;
  assert.equal(JSON.parse(original).checkout.sessionId,'cs_test_pending_blank_email');
  await assert.rejects(adapter.checkout({email:''}),error=>{
    assert.equal(reads,beforeReads+1,'read-only reconciliation must precede email validation');
    assert.equal(error.checkoutEmailValidation,true);assert.match(error.message,/Email is required/);return true;
  });
  assert.equal(posts,1);assert.equal(storage.getItem(key),original);assert.deepEqual([...data],before);
  assert.equal(adapter.attemptPending,true);assert.equal(adapter.checkoutLocked,false);
});

test('null-storage fresh refusal retains editable cart and permits corrected retry',async()=>{
  setup();Object.defineProperty(window,'localStorage',{value:null,configurable:true});
  window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  const adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  let posts=0;
  globalThis.fetch=async(_url,init)=>{
    assert.equal(JSON.parse(init.body).items[0].quantity,1);posts++;
    return posts===1?{ok:false,status:400,json:async()=>({code:'email_admission'})}:
      {ok:true,status:201,json:async()=>({session_id:'cs_test_null_retry',checkout_url:'https://checkout.stripe.com/retry'})};
  };
  await assert.rejects(adapter.checkout({receiptOnly:true,email:'wrong@outside.test'}),error=>{
    assert.equal(error.preserve_attempt,false);assert.equal(error.storageRecoveryRequired,undefined);return true;
  });
  assert.equal(adapter.count(),1);assert.equal(adapter.cartRecoveryPending,false);assert.equal(adapter.attemptPending,false);
  assert.equal(await adapter.checkout({receiptOnly:true,email:'right@example.test'}),'https://checkout.stripe.com/retry');
  assert.equal(posts,2);
});

for(const mode of ['throw','noop','readback'])test(`GEL legacy retirement ${mode} reports preservation and storage recovery`,async()=>{
  const {storage}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  const adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  const legacyKey='cartray.checkout-attempt.v1',remove=storage.removeItem,read=storage.getItem;
  let removed=false;
  storage.removeItem=key=>{
    if(key!==legacyKey||!read(key))return remove(key);
    if(mode==='throw')throw Error('blocked');
    if(mode==='noop')return;
    remove(key);removed=true;
  };
  storage.getItem=key=>{if(key===legacyKey&&removed)throw Error('readback blocked');return read(key);};
  globalThis.fetch=async()=>({ok:false,status:400,json:async()=>({code:'email_admission'})});
  await assert.rejects(adapter.checkout({email:'denied@outside.invalid'}),error=>{
    assert.equal(error.preserve_attempt,true);assert.equal(error.checkoutAttemptPreserved,true);
    assert.equal(error.attempt_state,'unresolved');assert.equal(error.storageRecoveryRequired,true);
    assert.match(error.message,/Restore browser storage access/);return true;
  });
  assert.equal(adapter.attemptPending,true);assert.equal(adapter.quantity('ACORN-KIT',2),false);
  if(mode!=='readback'){
    const original=read(legacyKey);assert.ok(original);
    storage.removeItem=remove;storage.getItem=read;
    globalThis.fetch=async()=>({ok:true,json:async()=>catalogue});
    const reloaded=await (await freshAdapter())(presentation);
    globalThis.fetch=async(_url,init)=>{
      assert.equal(JSON.parse(init.body).checkout_request_id,JSON.parse(original).requestId);
      return {ok:true,status:201,json:async()=>({session_id:'cs_test_retirement_retry',checkout_url:'https://checkout.stripe.com/retry'})};
    };
    assert.equal(await reloaded.checkout({email:'allowed@example.test'}),'https://checkout.stripe.com/retry');
    assert.equal(read(legacyKey),null);
  }
});

async function withGelBoot(inspect,prepare=async()=>{}){
  const {storage,data}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]}));
  await prepare(storage,data);
  const reload=await mkdtemp(`${dir}/boot-`);
  for(const [from,to] of [['examples/gel-theme-pack/src/app.mjs','app.mjs'],['examples/gel-theme-pack/src/gallery.mjs','gallery.mjs'],['examples/gel-theme-pack/src/cartray-adapter.mjs','adapter.mjs'],['storefront/app.js','core-storefront.js']])
    await copyFile(new URL(`../${from}`,import.meta.url),`${reload}/${to}`);
  window.CARTRAY_THEME={...presentation,base:'/',adapter:'./adapter.mjs',gel:{identity:{currency:'AUD',locale:'en-AU'}}};
  const elements=new Map();
  class Element{
    constructor(tag){this.tag=tag;this.children=[];this.listeners=new Map();this.classList={toggle(){}};}
    addEventListener(type,handler){this.listeners.set(type,handler);}
    append(child){this.children.push(child);}
    before(label){elements.set('email',label.children[0]);}
    after(node){elements.set('#'+node.id,node);}
    focus(){}
    reportValidity(){return Boolean(this.value?.trim());}
    set innerHTML(value){
      this.html=value;
      if(this===elements.get('#content')){
        elements.delete('#save-checkout-status');
        elements.set('#checkout',new Element('button'));
      }
    }
  }
  for(const key of ['#content','#message'])elements.set(key,new Element('div'));
  const previous=globalThis.document;
  globalThis.document={body:{dataset:{page:'cart'}},addEventListener(){},createElement:tag=>new Element(tag),
    querySelector:selector=>selector==='[data-cartray-presenter="gel"]'?{}:elements.get(selector)||null,querySelectorAll:()=>[]};
  const navigations=[];location.assign=url=>navigations.push(url);
  try{
    await import(pathToFileURL(`${reload}/app.mjs`));
    for(let i=0;i<10&&!elements.has('email');i++)await new Promise(setImmediate);
    assert.ok(elements.has('email'),'actual GEL boot mounted checkout');
    const client=await import(pathToFileURL(`${reload}/core-storefront.js`));
    await inspect({storage,data,elements,navigations,client,submit:async(email,{inputEvent=true}={})=>{
      const input=elements.get('email');input.value=email;
      if(inputEvent)input.listeners.get('input')();
      await elements.get('#checkout').listeners.get('click')();
    }});
  }finally{if(previous===undefined)delete globalThis.document;else globalThis.document=previous;}
}

test('actual GEL boot keeps original-email correction through rerender and reads the current input',async()=>{
  await withGelBoot(async({storage,data,elements,navigations,submit})=>{
    const bodies=[];globalThis.fetch=async(_url,init)=>{bodies.push(init.body);throw Error('response lost');};
    await submit('original@example.test');
    const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
    const frozen=JSON.parse(storage.getItem(key)).payload,legacy=storage.getItem('cartray.checkout-attempt.v1');
    await submit('different@example.test');
    assert.match(elements.get('#message').textContent,/Use the original email address/);
    assert.equal(bodies.length,1);assert.deepEqual(JSON.parse(storage.getItem(key)).payload,frozen);
    assert.equal(storage.getItem('cartray.checkout-attempt.v1'),legacy);
    // Autofill can update the input without dispatching an input event.
    await submit('original@example.test',{inputEvent:false});
    assert.equal(bodies.length,2);assert.equal(bodies[0],bodies[1]);assert.deepEqual(navigations,[]);
    assert.ok(!JSON.stringify([...data]).includes('original@example.test'));
  });
});

test('actual GEL boot missing email leaves both attempt records absent',async()=>{
  await withGelBoot(async({data,submit})=>{
    const original=[...data];let posts=0;
    globalThis.fetch=async()=>{posts++;throw Error('must not post');};
    await submit('');assert.equal(posts,0);assert.deepEqual([...data],original);
  });
});

test('actual GEL boot directs non-retryable Customer recovery to the store without navigation or a new attempt',async()=>{
  await withGelBoot(async({storage,elements,navigations,submit})=>{
    let posts=0;
    globalThis.fetch=async()=>{
      posts++;
      return {ok:false,status:409,json:async()=>({code:'checkout_outcome_unresolved',attempt_state:'prepared',
        preserve_attempt:true,retryable:false})};
    };
    await submit('buyer@example.test');
    const message=elements.get('#message').textContent;
    assert.match(message,/Contact the store/);
    assert.doesNotMatch(message,/resume|try again|payment (?:has )?failed|new checkout/i);
    assert.equal(elements.get('#checkout').disabled,true);
    assert.doesNotMatch(elements.get('#content').html,/Resume previous checkout|Retry to resume/);
    const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
    const saved=JSON.parse(storage.getItem(key));
    assert.equal(saved.recovery.code,'checkout_outcome_unresolved');
    assert.equal(saved.recovery.retryable,false);
    assert.ok(saved.payload.checkout_request_id);
    assert.deepEqual(navigations,[]);
    assert.equal(posts,1);
  });
});

const customerHelp = {
  code: 'checkout_outcome_unresolved', attempt_state: 'prepared', preserve_attempt: true, retryable: false,
};

function assertCustomerHelp(error) {
  assert.deepEqual(error.recovery, customerHelp);
  assert.equal(error.code, customerHelp.code);
  assert.equal(error.attempt_state, customerHelp.attempt_state);
  assert.equal(error.preserve_attempt, true);
  assert.equal(error.retryable, false);
  assert.match(error.message, /Contact the store/);
  assert.doesNotMatch(error.message, /saved|resume|try again|new checkout/i);
  return true;
}

for (const mode of ['throw', 'silent']) test(`GEL repairs ${mode} Customer assistance writes before fresh boot`, async () => {
  const bodies = [];
  let repaired;
  await withGelBoot(async ({data, elements, navigations}) => {
    assert.equal(elements.get('#checkout').disabled, true);
    assert.match(elements.get('#content').html, /Checkout needs assistance/);
    assert.doesNotMatch(elements.get('#content').html, /Resume previous checkout|Retry to resume/);
    assert.match(elements.get('#message').textContent, /Contact the store/);
    assert.deepEqual(navigations, []);
    assert.deepEqual([...data], repaired);
    assert.equal(bodies.length, 1);
  }, async (storage, data) => {
    const key = 'cartray.browser-attempt.v1:' + encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
    const adapter = await (await freshAdapter())(presentation);
    const write = storage.setItem;
    let blocked = true;
    storage.setItem = (name, value) => {
      if (blocked && name === key && JSON.parse(value).recovery) {
        if (mode === 'throw') throw new Error('storage unavailable');
        return;
      }
      write(name, value);
    };
    globalThis.fetch = async (url, request) => {
      if (String(url).endsWith('/catalogue')) return {ok: true, json: async () => catalogue};
      bodies.push(JSON.parse(request.body));
      return {ok: false, status: 409, json: async () => ({...customerHelp})};
    };
    const submit = () => adapter.checkout({email: 'buyer@example.test'});
    await assert.rejects(submit(), assertCustomerHelp);
    const original = storage.getItem(key), attempt = JSON.parse(original);
    assert.equal(attempt.recovery, undefined);
    assert.equal(attempt.payload.checkout_request_id, bodies[0].checkout_request_id);
    assert.equal(adapter.checkoutRecovery.requiresStoreHelp, true);
    const legacy = storage.getItem('cartray.checkout-attempt.v1');
    const cart = storage.getItem('cartray.cart.v1');
    // Explicit same-client calls exercise repair, not a click on the disabled UI.
    await assert.rejects(submit(), error => {
      assert.equal(error.storageRecoveryRequired, true);
      return assertCustomerHelp(error);
    });
    assert.equal(storage.getItem(key), original);
    blocked = false;
    await assert.rejects(submit(), assertCustomerHelp);
    assert.deepEqual(JSON.parse(storage.getItem(key)), {...attempt, recovery: customerHelp});
    assert.equal(storage.getItem('cartray.checkout-attempt.v1'), legacy);
    assert.equal(storage.getItem('cartray.cart.v1'), cart);
    repaired = [...data];
  });
});

for (const failure of ['getItem', 'localStorage getter']) {
  test(`GEL Save checkout status survives a failed ${failure} and restores assistance on fresh boot`,
    () => verifyGelStatusRepair(failure));
}

async function verifyGelStatusRepair(failure) {
  const bodies = [];
  let repaired;
  const transport = async (url, request) => {
    if (String(url).endsWith('/catalogue')) return {ok: true, json: async () => catalogue};
    bodies.push(JSON.parse(request.body));
    return {ok: false, status: 409, json: async () => ({...customerHelp})};
  };
  await withGelBoot(async ({storage, data, elements, navigations, client, submit}) => {
    const configuration = window.CARTRAY_STOREFRONT;
    const key = 'cartray.browser-attempt.v1:' + encodeURIComponent(configuration.apiBaseUrl);
    const read = storage.getItem, write = storage.setItem;
    const writes = [];
    let unreadable = false;
    storage.setItem = (name, value) => {
      if (unreadable) writes.push(name);
      else if (name === key && JSON.parse(value).recovery) {
        unreadable = true;
        throw Error('guidance write failed');
      }
      write(name, value);
    };
    storage.getItem = name => {
      if (failure === 'getItem' && unreadable && name === key) throw Error('attempt read failed');
      return read(name);
    };
    globalThis.fetch = transport;
    const email = 'buyer@example.test';
    await submit(email);
    assert.match(elements.get('#message').textContent, /Contact the store/);
    assert.doesNotMatch(elements.get('#content').html, /Resume previous checkout|Retry to resume/);
    assert.match(elements.get('#content').html, /Checkout needs assistance/);
    assert.equal(elements.get('#checkout').disabled, true);
    const frozen = [...data], attempt = JSON.parse(read(key));
    assert.deepEqual(bodies, [{...attempt.payload, email}]);
    async function saveStatus() {
      const button = elements.get('#save-checkout-status');
      assert.equal(button?.textContent, 'Save checkout status');
      assert.ok(!button.hidden && !button.disabled);
      const saving = button.listeners.get('click')();
      assert.equal(button.disabled, true);
      assert.equal(elements.get('#checkout').disabled, true);
      await saving;
      assert.equal(elements.get('#checkout').disabled, true);
      assert.doesNotMatch(elements.get('#content').html, /Resume previous checkout|Retry to resume/);
    }
    if (failure === 'localStorage getter') {
      const original = Object.getOwnPropertyDescriptor(window, 'localStorage');
      let denied = 0;
      Object.defineProperty(window, 'localStorage', {
        configurable: true, get() { denied++; throw Error('property access denied'); }
      });
      try {
        await saveStatus();
        assert.ok(denied > 0);
        assert.equal(elements.get('#message').textContent, 'Checkout status could not be verified. Contact the store for help.');
      } finally {
        Object.defineProperty(window, 'localStorage', original);
      }
    } else {
      assert.throws(() => client.loadBrowserAttempt(configuration, storage), error => {
        assert.equal(error.storageRecoveryRequired, true);
        return assertCustomerHelp(error);
      });
      await saveStatus();
    }
    assert.match(elements.get('#message').textContent, /Contact the store/);
    assert.doesNotMatch(elements.get('#message').textContent, /saved|resume/i);
    assert.deepEqual(writes, []);
    assert.deepEqual([...data], frozen);
    storage.getItem = read;
    if (failure === 'getItem') {
      storage.setItem = () => {}; // A silent write failure must not report a verified save.
      await saveStatus();
      assert.match(elements.get('#message').textContent, /Contact the store/);
      assert.doesNotMatch(elements.get('#message').textContent, /saved|resume/i);
      assert.deepEqual([...data], frozen);
    }
    storage.setItem = write;
    await saveStatus();
    assert.equal(elements.get('#message').textContent, 'Checkout status saved. Contact the store for help.');
    assert.equal(elements.has('#save-checkout-status'), false);
    assert.deepEqual(JSON.parse(read(key)), {...attempt, recovery: customerHelp});
    repaired = [...data];
    assert.deepEqual(repaired.filter(([name]) => name !== key), frozen.filter(([name]) => name !== key));
    assert.equal(bodies.length, 1);
    assert.deepEqual(navigations, []);
  });
  await withGelBoot(async ({elements, data, navigations}) => {
    assert.equal(elements.get('#checkout').disabled, true);
    assert.match(elements.get('#message').textContent, /Contact the store/);
    assert.doesNotMatch(elements.get('#content').html, /Resume previous checkout|Retry to resume/);
    assert.equal(elements.has('#save-checkout-status'), false);
    assert.deepEqual([...data], repaired);
    assert.deepEqual(navigations, []);
    assert.equal(bodies.length, 1);
  }, async (storage, data) => {
    data.clear();
    for (const [name, bytes] of repaired) storage.setItem(name, bytes);
    globalThis.fetch = transport;
  });
}

for (const change of ['replacement', 'known Session']) {
  test(`GEL Save checkout status cannot overwrite a ${change} attempt`, () => verifyRejectedGelRepair(change));
}

async function verifyRejectedGelRepair(change) {
  await withGelBoot(async ({storage, data, elements, navigations, submit}) => {
    const key = 'cartray.browser-attempt.v1:' + encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
    const write = storage.setItem, remove = storage.removeItem;
    const requests = [], mutations = [];
    storage.setItem = (name, value) => {
      if (name === key && JSON.parse(value).recovery) throw Error('guidance write failed');
      write(name, value);
    };
    globalThis.fetch = async (url, request) => {
      requests.push({url, request});
      return {ok: false, status: 409, json: async () => ({...customerHelp})};
    };
    await submit('buyer@example.test');
    const save = elements.get('#save-checkout-status');
    assert.equal(save?.textContent, 'Save checkout status');
    assert.ok(!save.hidden && !save.disabled);
    assert.equal(elements.get('#checkout').disabled, true);

    const record = JSON.parse(storage.getItem(key));
    assert.equal(record.payload.checkout_request_id, JSON.parse(requests[0].request.body).checkout_request_id);
    if (change === 'replacement') record.payload.checkout_request_id = 'checkout_' + 'b'.repeat(32);
    else record.checkout = {sessionId: 'cs_test_other_tab', url: 'https://checkout.stripe.test/other-tab'};
    write(key, JSON.stringify(record));
    const before = [...data];
    storage.setItem = (name, value) => { mutations.push(name); write(name, value); };
    storage.removeItem = name => { mutations.push(name); remove(name); };
    await save.listeners.get('click')();

    assert.deepEqual(mutations, []);
    assert.deepEqual([...data], before);
    assert.equal(requests.length, 1);
    assert.deepEqual(navigations, []);
    if (change === 'replacement') {
      const message = elements.get('#message').textContent;
      assert.match(message, /another checkout is saved.*earlier checkout outcome is still unknown.*contact the store before reloading or starting another checkout/i);
      assert.doesNotMatch(message, /resume|reload before retrying|status saved/i);
      assert.equal(elements.has('#save-checkout-status'), false);
      assert.match(elements.get('#content').html, /Checkout needs assistance/);
      assert.equal(elements.get('#checkout').disabled, true);
      assert.doesNotMatch(elements.get('#content').html, /Resume previous checkout|Retry to resume/);
      return;
    }
    assert.match(elements.get('#message').textContent, /state changed.*reload/i);
    assert.equal(elements.has('#save-checkout-status'), false);
    assert.doesNotMatch(elements.get('#content').html, /Checkout needs assistance/);
    assert.match(elements.get('#content').html, /id="checkout"(?![^>]*disabled)[^>]*>Resume previous checkout/);
    assert.ok(!elements.get('#checkout').disabled);
  });
}

test('GEL receipt-only boot does not offer to save a nonexistent record', async t => {
  await withGelBoot(async ({storage, elements, submit, navigations}) => {
    const key = 'cartray.browser-attempt.v1:' + encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
    const write = storage.setItem, bodies = [];
    storage.setItem = (name, value) => { if (name !== key) write(name, value); };
    const original = globalThis.confirm;
    t.after(() => { if (original === undefined) delete globalThis.confirm; else globalThis.confirm = original; });
    globalThis.confirm = () => true;
    globalThis.fetch = async (_url, request) => {
      bodies.push(JSON.parse(request.body));
      return {ok: false, status: 409, json: async () => ({...customerHelp})};
    };
    await submit('buyer@example.test');
    assert.equal(bodies.length, 1);
    assert.equal(bodies[0].browser_challenge, undefined);
    assert.equal(storage.getItem(key), null);
    assert.match(elements.get('#message').textContent, /Contact the store/);
    assert.equal(elements.has('#save-checkout-status'), false);
    assert.equal(elements.get('#checkout').disabled, true);
    assert.deepEqual(navigations, []);
  });
});

test('GEL receipt-only Customer assistance makes no saved claim with null storage', async () => {
  setup();
  Object.defineProperty(window, 'localStorage', {value: null, configurable: true});
  window.CARTRAY_STOREFRONT.checkoutEmailRequired = true;
  const adapter = await (await freshAdapter())(presentation);
  adapter.add('ACORN-KIT');
  const bodies = [];
  globalThis.fetch = async (_url, request) => {
    bodies.push(JSON.parse(request.body));
    return {ok: false, status: 409, json: async () => ({...customerHelp})};
  };
  for (let i = 0; i < 2; i++) {
    await assert.rejects(adapter.checkout({receiptOnly: true, email: 'buyer@example.test'}), assertCustomerHelp);
    assert.equal(adapter.checkoutRecovery.requiresStoreHelp, true);
    assert.equal(adapter.checkoutRecovery.guidanceSaveRequired, false);
    assert.doesNotMatch(adapter.checkoutRecovery.message, /saved/i);
    assert.equal(adapter.attemptPending, true);
  }
  assert.equal(bodies.length, 1);
  assert.equal(bodies[0].browser_challenge, undefined);
});

test('GEL empty-cart saved Customer error retains assistance without a Resume action',async()=>{
  let posts=0;
  globalThis.fetch=undefined;
  await withGelBoot(async({elements,navigations,storage})=>{
    assert.equal(elements.get('#checkout').disabled,true);
    assert.match(elements.get('#content').html,/Checkout needs assistance/);
    assert.doesNotMatch(elements.get('#content').html,/Resume|Retry|continue payment/);
    assert.match(elements.get('#message').textContent,/Contact the store/);
    assert.ok(storage.getItem('cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl)));
    assert.deepEqual(navigations,[]);assert.equal(posts,1);
  },async storage=>{
    globalThis.fetch=async(url,request)=>{
      if(!request?.method)return {ok:true,json:async()=>catalogue};
      posts++;
      return {ok:false,status:409,json:async()=>({code:'checkout_outcome_unresolved',attempt_state:'prepared',
        preserve_attempt:true,retryable:false})};
    };
    const adapter=await (await freshAdapter())(presentation);
    await assert.rejects(adapter.checkout({email:'buyer@example.test'}));
    storage.removeItem('cartray.cart.v1');
  });
});

for(const failedWrite of [false,true])test(`a stale GEL client cannot override Customer assistance${failedWrite?' after failed storage':''}`,async()=>{
  const {storage}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  const bodies=[];
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),write=storage.setItem;
  let fail=failedWrite;
  storage.setItem=(name,value)=>{
    if(fail&&name===key&&JSON.parse(value).recovery)throw Error('response guidance write failed');
    write(name,value);
  };
  const first=await (await freshAdapter())(presentation);first.add('ACORN-KIT');
  globalThis.fetch=async(_url,request)=>{bodies.push(request.body);throw Error('response lost');};
  await assert.rejects(first.checkout({email:'buyer@example.test'}));
  fail=false;
  globalThis.fetch=async(_url,request)=>{
    if(!request?.method)return {ok:true,json:async()=>catalogue};
    bodies.push(request.body);
    return {ok:false,status:409,json:async()=>({code:'checkout_outcome_unresolved',attempt_state:'prepared',
      preserve_attempt:true,retryable:false})};
  };
  const second=await (await freshAdapter())(presentation);
  await assert.rejects(second.checkout({email:'buyer@example.test'}));
  const bytes=storage.getItem(key);
  await assert.rejects(first.checkout({email:'buyer@example.test'}),error=>{
    assert.match(error.message,/Contact the store/);
    assert.equal(error.code,'checkout_outcome_unresolved');
    assert.equal(error.retryable,false);assert.equal(error.preserve_attempt,true);
    return true;
  });
  assert.equal(bodies.length,2);assert.equal(bodies[0],bodies[1]);
  assert.equal(storage.getItem(key),bytes);
  assert.equal(first.checkoutRecovery.requiresStoreHelp,true);assert.equal(first.count(),1);
});

test('cancelled GEL return retains Customer assistance instead of suggesting Resume',async()=>{
  const {storage}=setup('?checkout=cancelled');let posts=0;
  const first=await (await freshAdapter())(presentation);first.add('ACORN-KIT');
  globalThis.fetch=async(_url,request)=>{
    if(!request?.method)return {ok:true,json:async()=>catalogue};
    posts++;
    return {ok:false,status:409,json:async()=>({code:'checkout_outcome_unresolved',attempt_state:'prepared',
      preserve_attempt:true,retryable:false})};
  };
  await assert.rejects(first.checkout());
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const bytes=storage.getItem(key),second=await (await freshAdapter())(presentation);
  const returned=await second.returnState();
  assert.equal(returned.state,'cancelled');assert.match(returned.message,/Contact the store/);
  assert.doesNotMatch(returned.message,/resume|try again|payment (?:has )?failed|new checkout/i);
  assert.equal(storage.getItem(key),bytes);assert.equal(posts,1);
});

test('cancelled GEL return uses presentation-only assistance when the attempt cannot be read', async () => {
  const {storage, data} = setup('?checkout=cancelled');
  const adapter = await (await freshAdapter())(presentation);
  adapter.add('ACORN-KIT');
  const key = 'cartray.browser-attempt.v1:' + encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const write = storage.setItem;
  let posts = 0;
  storage.setItem = (name, value) => {
    if (name === key && JSON.parse(value).recovery) {
      storage.getItem = () => { throw Error('read failed'); };
      throw Error('write failed');
    }
    write(name, value);
  };
  globalThis.fetch = async () => {
    posts++;
    return {ok: false, status: 409, json: async () => ({...customerHelp})};
  };
  await assert.rejects(adapter.checkout(), assertCustomerHelp);
  const frozen = [...data];
  const returned = await adapter.returnState();
  assert.equal(returned.state, 'cancelled');
  assert.match(returned.message, /Contact the store/);
  assert.doesNotMatch(returned.message, /resume|retry|saved/i);
  assert.deepEqual([...data], frozen);
  assert.equal(posts, 1);
});

for (const failure of ['corrupt JSON', 'getItem error']) {
  test(`GEL legacy ${failure} keeps saved assistance presentation-only on cart and cancelled return`, async () => {
    let checkUnchanged;
    await withGelBoot(async ({elements, navigations}) => {
      assert.match(elements.get('#message').textContent, /Contact the store/);
      assert.match(elements.get('#content').html, /Checkout needs assistance/);
      assert.doesNotMatch(elements.get('#content').html, /resume|retry/i);
      assert.equal(elements.get('#checkout').disabled, true);
      assert.equal(elements.has('#save-checkout-status'), false);
      checkUnchanged();

      location.search = '?checkout=cancelled';
      const adapter = await (await freshAdapter())(presentation);
      const returned = await adapter.returnState();
      assert.equal(returned.state, 'cancelled');
      assert.match(returned.message, /Contact the store/);
      assert.doesNotMatch(returned.message, /resume|retry|saved/i);
      assert.equal(adapter.checkoutRecovery.requiresStoreHelp, true);
      assert.equal(adapter.checkoutRecovery.guidanceSaveRequired, false);
      assert.equal(adapter.attemptPending, true);
      assert.equal(adapter.cartRecoveryPending, true);
      assert.equal(adapter.state.permission, false, 'do not adopt the browser record permission');
      assert.equal(adapter.add('ACORN-KIT'), false);
      assert.equal(adapter.quantity('ACORN-KIT', 2), false);
      assert.deepEqual(navigations, []);
      checkUnchanged();
    }, async (storage, data) => {
      checkUnchanged = blockLegacyRead(storage, data, failure, true);
    });
  });

  test(`GEL legacy ${failure} without assistance stays unknown and rejects receipt-only fallback`, async () => {
    const {storage, data} = setup();
    storage.setItem('cartray.cart.v1', JSON.stringify({catalogueVersion: catalogue.version, revision: 1, items: [['ACORN-KIT', 1]]}));
    const checkUnchanged = blockLegacyRead(storage, data, failure, false);
    const adapter = await (await freshAdapter())(presentation);
    assert.equal(adapter.attemptPending, true);
    assert.equal(adapter.cartRecoveryPending, true);
    assert.equal(adapter.checkoutRecovery, null);
    assert.equal(adapter.add('ACORN-KIT'), false);
    await assert.rejects(adapter.checkout({receiptOnly: true}), failure === 'corrupt JSON' ? SyntaxError : /legacy read failed/);
    assert.equal(adapter.checkoutRecovery, null);
    assert.equal(adapter.cartRecoveryPending, true);
    checkUnchanged();
  });
}

function blockLegacyRead(storage, data, failure, withHelp) {
  const browserKey = 'cartray.browser-attempt.v1:' + encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const legacyKey = 'cartray.checkout-attempt.v1';
  const record = browserRecord();
  delete record.checkout;
  if (withHelp) record.recovery = customerHelp;
  storage.setItem(browserKey, JSON.stringify(record));
  storage.setItem(legacyKey, failure === 'corrupt JSON' ? '{' : 'null');
  const frozen = [...data], read = storage.getItem, operations = [];
  let legacyReads = 0;
  storage.getItem = name => {
    if (name === legacyKey) {
      legacyReads++;
      if (failure === 'getItem error') throw Error('legacy read failed');
    }
    return read(name);
  };
  storage.setItem = name => operations.push(['set', name]);
  storage.removeItem = name => operations.push(['remove', name]);
  globalThis.fetch = async (url, request) => {
    if (String(url).endsWith('/catalogue') && (request?.method ?? 'GET') === 'GET') {
      return {ok: true, json: async () => catalogue};
    }
    operations.push(['fetch', url]);
    throw Error('unexpected checkout operation');
  };
  return () => {
    assert.ok(legacyReads > 0);
    legacyReads = 0;
    assert.deepEqual(operations, []);
    assert.deepEqual([...data], frozen);
  };
}

test('actual GEL boot shows storage recovery when legacy refusal retirement silently fails',async()=>{
  await withGelBoot(async({storage,elements,navigations,submit})=>{
    const remove=storage.removeItem;storage.removeItem=key=>{if(key!=='cartray.checkout-attempt.v1')remove(key);};
    globalThis.fetch=async()=>({ok:false,status:400,json:async()=>({code:'email_admission'})});
    await submit('denied@outside.test');
    assert.match(elements.get('#message').textContent,/Restore browser storage access/);
    assert.ok(storage.getItem('cartray.checkout-attempt.v1'));assert.deepEqual(navigations,[]);
    assert.match(elements.get('#content').html,/data-quantity[^>]*disabled/);
  });
});

test('opted-in pre-upgrade legacy recovery is not retired by email denial',async()=>{
  const {storage}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  const snapshot={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]};
  const legacy={...snapshot,requestId:'checkout_'+'c'.repeat(32),permission:true,wordingVersion:'review-invitation-v2'};
  const original=JSON.stringify(legacy);
  storage.setItem('cartray.cart.v1',JSON.stringify(snapshot));storage.setItem('cartray.checkout-attempt.v1',original);
  const adapter=await (await freshAdapter())(presentation);let posts=0;
  globalThis.fetch=async(_url,init)=>{
    posts++;assert.equal(JSON.parse(init.body).checkout_request_id,legacy.requestId);
    return {ok:false,status:400,json:async()=>({code:'email_admission'})};
  };
  await assert.rejects(adapter.checkout({email:'wrong@outside.invalid'}));
  assert.equal(posts,1);assert.equal(storage.getItem('cartray.checkout-attempt.v1'),original);
  assert.equal(adapter.attemptPending,true);
});

test('same-page timeout and typed admission rejection permit corrected email without replacing the attempt',async()=>{
  const {storage,data}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  const adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  const posts=[];
  globalThis.fetch=async(_url,init)=>{
    posts.push(JSON.parse(init.body));
    if(posts.length===1)throw Error('response lost');
    if(posts.length===2)return {ok:false,status:400,json:async()=>({code:'email_admission'})};
    return {ok:true,status:201,json:async()=>({session_id:'cs_test_corrected_email',checkout_url:'https://checkout.stripe.com/corrected'})};
  };
  await assert.rejects(adapter.checkout({email:'wrong@outside.test'}));
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const original=JSON.parse(storage.getItem(key)).payload;
  await assert.rejects(adapter.checkout({email:'wrong@outside.test'}),error=>{
    assert.equal(error.code,'email_admission');assert.equal(error.preserve_attempt,true);
    assert.equal(error.checkoutAttemptPreserved,true);assert.match(error.message,/email address cannot be used/);
    assert.match(error.message,/check or correct your email address/);
    assert.doesNotMatch(error.message,/original email/);
    assert.doesNotMatch(error.message,/outcome is not yet known/);return true;
  });
  assert.deepEqual(JSON.parse(storage.getItem(key)).payload,original);
  assert.equal(adapter.attemptPending,true);
  assert.match(adapter.checkoutRecovery.message,/email address cannot be used/);
  assert.equal(await adapter.checkout({email:'right@example.test'}),'https://checkout.stripe.com/corrected');
  assert.equal(posts.length,3);
  for(const post of posts){
    assert.equal(post.checkout_request_id,original.checkout_request_id);
    assert.equal(post.browser_challenge,original.browser_challenge);
  }
  assert.equal(posts[2].email,'right@example.test');
  assert.equal(JSON.stringify([...data]).includes('wrong@outside.test'),false);
  assert.equal(JSON.stringify([...data]).includes('right@example.test'),false);
});

test('fresh GEL admission refusal retires only the rejected attempt and leaves cart editable',async()=>{
  const {storage,data}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  const adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  globalThis.fetch=async()=>({ok:false,status:400,json:async()=>({code:'email_admission'})});
  await assert.rejects(adapter.checkout({email:'denied@outside.invalid'}),error=>{
    assert.equal(error.code,'email_admission');assert.equal(error.preserve_attempt,false);
    assert.equal(error.checkoutAttemptPreserved,false);assert.equal(error.attempt_state,'not_submitted');
    assert.match(error.message,/email address cannot be used/);assert.doesNotMatch(error.message,/outcome is not yet known|original checkout is saved/);
    return true;
  });
  assert.equal(adapter.attemptPending,false);
  assert.equal(storage.getItem('cartray.checkout-attempt.v1'),null);
  assert.equal(storage.getItem('cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl)),null);
  assert.equal(adapter.quantity('ACORN-KIT',2),true);
  assert.ok(!JSON.stringify([...data]).includes('denied@outside.invalid'));
});

test('connected quantity, configured permission and runtime price authority',async()=>{
  setup();const adapter=await createAdapter(presentation);assert.equal(adapter.state.permission,false);assert.equal(adapter.currency,'AUD');
  assert.equal(adapter.products[0].amount_minor,2400);assert.equal(adapter.products[0].title,'Authoritative title');
  adapter.add('ACORN-KIT');adapter.quantity('ACORN-KIT',99);assert.equal(adapter.count(),3);
  assert.equal(adapter.quantity('ACORN-KIT',NaN),false);adapter.quantity('ACORN-KIT',0);assert.equal(adapter.count(),0);
});
test('an empty saleable catalogue still recovers a confirmed purchase without another checkout',async()=>{
  const {storage}=setup();let adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  globalThis.fetch=async()=>({ok:true,status:201,json:async()=>({session_id:'cs_test_all_held',checkout_url:'https://checkout.stripe.com/session',browser_proof:'proof'})});
  await adapter.checkout();location.search='?checkout=complete&session_id=cs_test_all_held';
  globalThis.fetch=async(url,request)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>({...catalogue,products:[]})};
    if(String(url).includes('/checkout-status?'))return {ok:true,json:async()=>({state:'confirmed'})};
    if(String(url).endsWith('/checkout-access'))return {ok:true,json:async()=>({path:'/order-access#token='+'A'.repeat(43)})};
    assert.fail(`no replacement checkout: ${request?.method}`);
  };
  adapter=await (await freshAdapter())(presentation);
  assert.deepEqual(adapter.products,[]);assert.equal(adapter.add('ACORN-KIT'),false);
  const result=await adapter.returnState();assert.equal(result.state,'confirmed');assert.ok(result.accessPath);
  assert.equal(storage.getItem('cartray.pending-checkout.v1'),null);
});
test('connected catalogue still rejects mixed purchase currencies',async()=>{
  setup();globalThis.fetch=async()=>({ok:true,json:async()=>({...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'OTHER',currency:'USD'}]})});
  await assert.rejects((await freshAdapter())(presentation),/one checkout currency/);
});
function browserRecord(requestId='checkout_'+'b'.repeat(32),quantity=2){
  return {catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',quantity]],phase:'submitted',
    payload:{checkout_request_id:requestId,manifest_version:catalogue.version,items:[{product_key:'ACORN-KIT',quantity}],review_invitation_opt_in:true,review_invitation_wording_version:'review-invitation-v2'},
    checkout:{sessionId:'cs_test_other_tab',url:'https://checkout.stripe.com/other-tab'}};
}

test('opted-in cached pending Resume must recheck server admission before navigating',async()=>{
  const {storage}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const original=JSON.stringify(browserRecord());storage.setItem(key,original);
  let posts=0;
  globalThis.fetch=async(url,init)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    if(String(url).includes('/checkout-status?'))return {ok:true,json:async()=>({state:'pending'})};
    posts++;assert.equal(JSON.parse(init.body).email,'buyer@example.com');
    return {ok:false,status:400};
  };
  const adapter=await (await freshAdapter())(presentation);
  await assert.rejects(adapter.checkout({email:'buyer@example.com'}));
  const observed=JSON.parse(storage.getItem(key));delete observed.recovery;
  assert.equal(posts,1);assert.deepEqual(observed,JSON.parse(original));assert.equal(adapter.attemptPending,true);
});

for(const status of [400,409,503,'network'])test(`opted-in reload wrong email ${status} preserves uncertain request and permits corrected email re-entry`,async()=>{
  const {storage}=setup();window.CARTRAY_STOREFRONT.checkoutEmailRequired=true;
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const record=browserRecord();delete record.checkout;
  const original=JSON.stringify(record);storage.setItem(key,original);
  const emails=[],ids=[];
  globalThis.fetch=async(url,init)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    const payload=JSON.parse(init.body);emails.push(payload.email);ids.push(payload.checkout_request_id);
    if(payload.email!=='buyer@example.com'){
      if(status==='network')throw Error('re-entry response lost');
      return {ok:false,status,json:async()=>({code:'email_admission'})};
    }
    return {ok:true,status:201,json:async()=>({session_id:'cs_test_reentered',checkout_url:'https://checkout.stripe.com/reentered'})};
  };
  const adapter=await (await freshAdapter())(presentation);
  await assert.rejects(adapter.checkout({email:'wrong@outside.invalid'}));
  assert.deepEqual(JSON.parse(storage.getItem(key)).payload,record.payload);assert.equal(adapter.attemptPending,true);
  assert.equal(await adapter.checkout({email:'buyer@example.com'}),'https://checkout.stripe.com/reentered');
  assert.deepEqual(emails,['wrong@outside.invalid','buyer@example.com']);
  assert.deepEqual(ids,[record.payload.checkout_request_id,record.payload.checkout_request_id]);
});
for(const unreadable of [false,true])test(`startup refreshes an attempt discovered while reconciliation waits${unreadable?' and freezes failed readback':''}`,async()=>{
  const {storage}=setup();const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const cartBytes=JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]});storage.setItem('cartray.cart.v1',cartBytes);
  const read=storage.getItem;let deny=false;
  storage.getItem=name=>{if(deny&&name==='cartray.checkout-attempt.v1')throw Error('readback unavailable');return read(name);};
  globalThis.fetch=async url=>{if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};deny=unreadable;return {ok:true,json:async()=>({state:'pending'})};};
  const previous=Object.getOwnPropertyDescriptor(globalThis,'navigator');
  Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>{storage.setItem(key,JSON.stringify(browserRecord()));return action();}}},configurable:true});
  try{
    const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
    assert.equal(adapter.attemptPending,true);assert.equal(adapter.count(),2);assert.equal(adapter.add('ACORN-KIT'),false);
    assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);
    if(!unreadable)assert.equal(adapter.state.permission,true);
  }finally{if(previous)Object.defineProperty(globalThis,'navigator',previous);else delete globalThis.navigator;}
});
for(const timing of ['before-click','during-reconciliation','during-core-lock'])test(`fresh Checkout does not adopt another tab's browser attempt appearing ${timing}`,async()=>{
  const {storage}=setup();const adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const otherRecord=browserRecord(undefined,timing==='during-core-lock'?1:2);
  if(timing==='during-core-lock')otherRecord.revision=1;
  const other=JSON.stringify(otherRecord);
  const cartBytes=storage.getItem('cartray.cart.v1');let posts=0;
  globalThis.fetch=async(_url,request)=>{if(request?.method==='POST'){posts++;throw Error('no replacement POST');}return {ok:true,json:async()=>({state:'pending'})};};
  const previous=Object.getOwnPropertyDescriptor(globalThis,'navigator');let locks=0;
  if(timing==='before-click')storage.setItem(key,other);
  else Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>{if(++locks===(timing==='during-reconciliation'?1:2))storage.setItem(key,other);return action();}}},configurable:true});
  try{
    await assert.rejects(adapter.checkout());
    assert.equal(posts,0);assert.equal(storage.getItem(key),other);assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);
    assert.equal(adapter.attemptPending,true);assert.equal(adapter.checkoutLocked,false);
    assert.equal(await adapter.checkout(),'https://checkout.stripe.com/other-tab','a separate explicit Resume may use the newly displayed attempt');
    assert.equal(posts,0);assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);
  }finally{if(previous)Object.defineProperty(globalThis,'navigator',previous);else delete globalThis.navigator;}
});
for(const replacement of [false,true])test(`displayed legacy retry cannot become a new request when its record is ${replacement?'replaced':'removed'}`,async()=>{
  const {storage}=setup();const requestId='checkout_'+'a'.repeat(32);
  const snapshot={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]};
  storage.setItem('cartray.cart.v1',JSON.stringify(snapshot));
  const legacy={...snapshot,requestId,permission:true,wordingVersion:'review-invitation-v2'};
  storage.setItem('cartray.checkout-attempt.v1',JSON.stringify(legacy));const adapter=await createAdapter(presentation);
  const next=replacement?JSON.stringify({...legacy,requestId:'checkout_'+'c'.repeat(32)}):null;
  if(next)storage.setItem('cartray.checkout-attempt.v1',next);else storage.removeItem('cartray.checkout-attempt.v1');
  let posts=0;globalThis.fetch=async()=>{posts++;return {ok:true,status:201,json:async()=>({session_id:'cs_test_unwanted',checkout_url:'https://checkout.stripe.com/unwanted'})};};
  await assert.rejects(adapter.checkout());assert.equal(posts,0);assert.equal(storage.getItem('cartray.checkout-attempt.v1'),next);
});
for(const migratedQuantity of [1,2])test(`displayed legacy request permits only a matching same-ID browser migration (${migratedQuantity} item units)`,async()=>{
  const {storage}=setup();const requestId='checkout_'+'a'.repeat(32);
  const snapshot={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]};
  storage.setItem('cartray.cart.v1',JSON.stringify(snapshot));
  storage.setItem('cartray.checkout-attempt.v1',JSON.stringify({...snapshot,requestId,permission:true,wordingVersion:'review-invitation-v2'}));
  const adapter=await createAdapter(presentation),record=browserRecord(requestId,migratedQuantity);record.revision=1;
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  storage.setItem(key,JSON.stringify(record));storage.removeItem('cartray.checkout-attempt.v1');
  let posts=0;globalThis.fetch=async(_url,request)=>{if(request?.method==='POST')posts++;return {ok:true,json:async()=>({state:'pending'})};};
  if(migratedQuantity===1)assert.equal(await adapter.checkout(),record.checkout.url);
  else await assert.rejects(adapter.checkout(),/previous checkout|changed/i);
  assert.equal(posts,0);assert.equal(storage.getItem('cartray.cart.v1'),JSON.stringify(snapshot));
});
test('same-ID migration cannot rewrite the original displayed legacy contract to match a newer live cart',async()=>{
  const {storage}=setup(),requestId='checkout_'+'a'.repeat(32);
  const original={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]],requestId,permission:true,wordingVersion:'review-invitation-v2'};
  const newerCart=JSON.stringify({catalogueVersion:catalogue.version,revision:2,items:[['ACORN-KIT',2]]});
  storage.setItem('cartray.cart.v1',newerCart);storage.setItem('cartray.checkout-attempt.v1',JSON.stringify(original));
  const adapter=await createAdapter(presentation),record=browserRecord(requestId,2);record.revision=2;delete record.checkout;
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),bytes=JSON.stringify(record);
  storage.setItem(key,bytes);storage.removeItem('cartray.checkout-attempt.v1');let posts=0;
  globalThis.fetch=async()=>{posts++;return {ok:true,status:201,json:async()=>({session_id:'cs_test_wrong_migration',checkout_url:'https://checkout.stripe.com/wrong-migration'})};};
  await assert.rejects(adapter.checkout(),/previous checkout|changed/i);
  assert.equal(posts,0);assert.equal(storage.getItem(key),bytes);assert.equal(storage.getItem('cartray.cart.v1'),newerCart);
});
for(const explicitVersion of [false,true])test(`legacy ${explicitVersion?'explicit':'effective fallback'} wording is frozen across same-ID browser migration`,async()=>{
  for(const migratedVersion of ['review-invitation-v2','review-invitation-v3']){
    const {storage}=setup();window.CARTRAY_STOREFRONT.reviewInvitationWordingVersion='review-invitation-v2';
    const requestId='checkout_'+'a'.repeat(32),snapshot={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]};
    storage.setItem('cartray.cart.v1',JSON.stringify(snapshot));
    storage.setItem('cartray.checkout-attempt.v1',JSON.stringify({...snapshot,requestId,permission:true,...(explicitVersion?{wordingVersion:'review-invitation-v2'}:{})}));
    const adapter=await createAdapter(presentation),record=browserRecord(requestId,1);record.revision=1;delete record.checkout;
    record.payload.review_invitation_wording_version=migratedVersion;
    const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),bytes=JSON.stringify(record);
    storage.setItem(key,bytes);storage.removeItem('cartray.checkout-attempt.v1');let sent;
    globalThis.fetch=async(_url,request)=>{sent=JSON.parse(request.body);return {ok:true,status:201,json:async()=>({session_id:'cs_test_legacy_wording',checkout_url:'https://checkout.stripe.com/legacy-wording'})};};
    if(migratedVersion==='review-invitation-v2'){
      assert.equal(await adapter.checkout(),'https://checkout.stripe.com/legacy-wording');
      assert.equal(sent.checkout_request_id,requestId);assert.equal(sent.review_invitation_wording_version,'review-invitation-v2');assert.equal(sent.browser_challenge,undefined);
    }else{
      await assert.rejects(adapter.checkout(),/previous checkout|changed/i);assert.equal(sent,undefined);assert.equal(storage.getItem(key),bytes);
    }
  }
});
test('legacy missing-version retry pins its effective wording before an asynchronous settings change',async()=>{
  const {storage}=setup();window.CARTRAY_STOREFRONT.reviewInvitationWordingVersion='review-invitation-v2';
  const requestId='checkout_'+'a'.repeat(32),snapshot={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]};
  storage.setItem('cartray.cart.v1',JSON.stringify(snapshot));storage.setItem('cartray.checkout-attempt.v1',JSON.stringify({...snapshot,requestId,permission:true}));
  const adapter=await createAdapter(presentation),previous=Object.getOwnPropertyDescriptor(globalThis,'navigator');let sent;
  Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>{window.CARTRAY_STOREFRONT.reviewInvitationWordingVersion='review-invitation-v3';return action();}}},configurable:true});
  globalThis.fetch=async(_url,request)=>{sent=JSON.parse(request.body);return {ok:true,status:201,json:async()=>({session_id:'cs_test_legacy_frozen',checkout_url:'https://checkout.stripe.com/legacy-frozen'})};};
  try{
    await adapter.checkout();assert.equal(sent.checkout_request_id,requestId);assert.equal(sent.review_invitation_wording_version,'review-invitation-v2');assert.equal(sent.browser_challenge,undefined);
  }finally{if(previous)Object.defineProperty(globalThis,'navigator',previous);else delete globalThis.navigator;}
});
for(const modernPrepared of [false,true])test(`${modernPrepared?'modern prepared':'pre-upgrade legacy'} request ${modernPrepared?'permits':'rejects'} a same-ID migration with a browser challenge`,async()=>{
  const {storage}=setup(),requestId='checkout_'+'a'.repeat(32),snapshot={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]};
  storage.setItem('cartray.cart.v1',JSON.stringify(snapshot));
  storage.setItem('cartray.checkout-attempt.v1',JSON.stringify({...snapshot,requestId,permission:true,wordingVersion:'review-invitation-v2',...(modernPrepared?{nativeHandover:true}:{})}));
  const adapter=await createAdapter(presentation),record=browserRecord(requestId,1);record.revision=1;delete record.checkout;
  const verifier=crypto.getRandomValues(new Uint8Array(32));record.verifier=Buffer.from(verifier).toString('base64url');
  record.payload.browser_challenge=Buffer.from(await crypto.subtle.digest('SHA-256',verifier)).toString('base64url');
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),bytes=JSON.stringify(record);storage.setItem(key,bytes);storage.removeItem('cartray.checkout-attempt.v1');
  let sent;globalThis.fetch=async(_url,request)=>{sent=JSON.parse(request.body);return {ok:true,status:201,json:async()=>({session_id:'cs_test_challenged_migration',checkout_url:'https://checkout.stripe.com/challenged',browser_proof:'public-proof'})};};
  if(modernPrepared){
    assert.equal(await adapter.checkout(),'https://checkout.stripe.com/challenged');assert.equal(sent.checkout_request_id,requestId);assert.equal(sent.browser_challenge,record.payload.browser_challenge);
  }else{
    await assert.rejects(adapter.checkout(),/previous checkout|changed/i);assert.equal(sent,undefined);assert.equal(storage.getItem(key),bytes);
  }
});
for(const flipFlag of [false,true])test(`outgoing legacy request retains its original receipt-only classification${flipFlag?' after a same-ID nativeHandover flag flip':''}`,async()=>{
  const {storage}=setup(),requestId='checkout_'+'a'.repeat(32),snapshot={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]};
  const legacy={...snapshot,requestId,permission:true,wordingVersion:'review-invitation-v2'};
  storage.setItem('cartray.cart.v1',JSON.stringify(snapshot));storage.setItem('cartray.checkout-attempt.v1',JSON.stringify(legacy));
  const adapter=await createAdapter(presentation);
  if(flipFlag)storage.setItem('cartray.checkout-attempt.v1',JSON.stringify({...legacy,nativeHandover:true}));
  let sent;globalThis.fetch=async(_url,request)=>{sent=JSON.parse(request.body);return {ok:true,status:201,json:async()=>({session_id:'cs_test_legacy_classification',checkout_url:'https://checkout.stripe.com/legacy-classification'})};};
  assert.equal(await adapter.checkout(),'https://checkout.stripe.com/legacy-classification');
  assert.deepEqual(sent,{checkout_request_id:requestId,review_invitation_opt_in:true,review_invitation_wording_version:'review-invitation-v2',manifest_version:catalogue.version,items:[{product_key:'ACORN-KIT',quantity:1}]});
});
for(const replacement of [false,true])test(`legacy ownership changes inside the submission lock retain the selected request and ${replacement?'preserve the replacement':'do not invent an ID'}`,async()=>{
  const {storage}=setup(),requestId='checkout_'+'a'.repeat(32);
  const snapshot={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]};
  const legacy={...snapshot,requestId,permission:true,wordingVersion:'review-invitation-v2'};
  storage.setItem('cartray.cart.v1',JSON.stringify(snapshot));storage.setItem('cartray.checkout-attempt.v1',JSON.stringify(legacy));
  const adapter=await createAdapter(presentation),next=replacement?JSON.stringify({...legacy,requestId:'checkout_'+'b'.repeat(32)}):null;
  const previous=Object.getOwnPropertyDescriptor(globalThis,'navigator');let locks=0,payload;
  Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>{
    if(++locks===2){if(next)storage.setItem('cartray.checkout-attempt.v1',next);else storage.removeItem('cartray.checkout-attempt.v1');}
    return action();
  }}},configurable:true});
  globalThis.fetch=async(_url,request)=>{payload=JSON.parse(request.body);return {ok:true,status:201,json:async()=>({session_id:'cs_test_legacy_original',checkout_url:'https://checkout.stripe.com/legacy-original'})};};
  try{
    assert.equal(await adapter.checkout(),'https://checkout.stripe.com/legacy-original');
    assert.deepEqual(payload,{checkout_request_id:requestId,review_invitation_opt_in:true,review_invitation_wording_version:'review-invitation-v2',manifest_version:catalogue.version,items:[{product_key:'ACORN-KIT',quantity:1}]});
    assert.equal(storage.getItem('cartray.checkout-attempt.v1'),next);
  }finally{if(previous)Object.defineProperty(globalThis,'navigator',previous);else delete globalThis.navigator;}
});
test('storage recovery applies editable caps and requires a new confirmation before checkout',async()=>{
  const {storage}=setup();storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
  const read=storage.getItem;let deny=true;
  storage.getItem=name=>{if(deny&&name==='cartray.checkout-attempt.v1')throw Error('storage unavailable');return read(name);};
  const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
  assert.equal(adapter.count(),2);assert.equal(adapter.attemptPending,true);deny=false;
  const payloads=[];globalThis.fetch=async(_url,request)=>{payloads.push(JSON.parse(request.body));return {ok:true,status:201,json:async()=>({session_id:'cs_test_capped',checkout_url:'https://checkout.stripe.com/capped'})};};
  await assert.rejects(adapter.checkout(),error=>error.cartReviewRequired===true);
  assert.equal(payloads.length,0);assert.equal(adapter.count(),1);assert.equal(adapter.checkoutLocked,false);assert.equal(adapter.attemptPending,false);
  assert.equal(JSON.parse(storage.getItem('cartray.cart.v1')).revision,8);
  assert.equal(await adapter.checkout(),'https://checkout.stripe.com/capped');
  assert.deepEqual(payloads[0].items,[{product_key:'ACORN-KIT',quantity:1}]);
});
for(const savedQuantity of [1,2])test(`storage recovery keeps another tab's added product and latest revision${savedQuantity===2?' when applying a cap':''}`,async()=>{
  const {storage}=setup(),withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND',title:'Other product'}]};
  storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
  const read=storage.getItem;let deny=true;
  storage.getItem=name=>{if(deny&&name==='cartray.checkout-attempt.v1')throw Error('startup attempt storage unavailable');return read(name);};
  globalThis.fetch=async url=>{assert.ok(String(url).endsWith('/catalogue'));return {ok:true,json:async()=>withOther};};
  const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
  assert.equal(adapter.count(),2);assert.equal(adapter.attemptPending,true);
  const newer=JSON.stringify({catalogueVersion:catalogue.version,revision:11,items:[['ACORN-KIT',savedQuantity],['SECOND',1]]},null,2);
  storage.setItem('cartray.cart.v1',newer);deny=false;const payloads=[];
  globalThis.fetch=async(_url,request)=>{payloads.push(JSON.parse(request.body));return {ok:true,status:201,json:async()=>({session_id:'cs_test_other_cart',checkout_url:'https://checkout.stripe.com/other-cart'})};};
  await assert.rejects(adapter.checkout(),error=>error.cartReviewRequired===true);
  assert.equal(payloads.length,0);assert.equal(adapter.checkoutLocked,false);assert.equal(adapter.attemptPending,false);
  assert.deepEqual(adapter.getCart().map(item=>[item.product_key,item.quantity]),[['ACORN-KIT',1],['SECOND',1]]);
  const expectedRevision=savedQuantity===2?12:11,saved=JSON.parse(storage.getItem('cartray.cart.v1'));
  assert.equal(saved.revision,expectedRevision);assert.deepEqual(saved.items,[['ACORN-KIT',1],['SECOND',1]]);
  if(savedQuantity===1)assert.equal(storage.getItem('cartray.cart.v1'),newer,'reloading without a cap change must preserve saved bytes');
  assert.equal(await adapter.checkout(),'https://checkout.stripe.com/other-cart');assert.equal(payloads.length,1);
  assert.deepEqual(payloads[0].items,[{product_key:'ACORN-KIT',quantity:1},{product_key:'SECOND',quantity:1}]);
  assert.equal(JSON.parse(storage.getItem('cartray.pending-checkout.v1')).revision,expectedRevision);
});
for(const failure of ['read failure','malformed JSON'])test(`latest cart ${failure} during recovery preserves displayed and saved data until a successful retry`,async()=>{
  const {storage,data}=setup(),withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND',title:'Other product'}]};
  storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
  const read=storage.getItem;let denyAttempt=true,denyCart=false;
  storage.getItem=name=>{if((denyAttempt&&name==='cartray.checkout-attempt.v1')||(denyCart&&name==='cartray.cart.v1'))throw Error('storage unavailable');return read(name);};
  globalThis.fetch=async url=>{assert.ok(String(url).endsWith('/catalogue'));return {ok:true,json:async()=>withOther};};
  const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
  const newer=JSON.stringify({catalogueVersion:catalogue.version,revision:11,items:[['ACORN-KIT',1],['SECOND',1]]},null,2);storage.setItem('cartray.cart.v1',newer);
  const unavailable=failure==='malformed JSON'?'{':newer;storage.setItem('cartray.cart.v1',unavailable);
  denyAttempt=false;denyCart=failure==='read failure';globalThis.fetch=async()=>assert.fail('unreadable or unconfirmed recovered cart must not POST');
  await assert.rejects(adapter.checkout(),error=>error.cartStateUnknown===true);
  assert.deepEqual(adapter.getCart().map(item=>[item.product_key,item.quantity]),[['ACORN-KIT',2]]);
  assert.equal(data.get('cartray.cart.v1'),unavailable);assert.equal(adapter.attemptPending,true);assert.equal(adapter.checkoutLocked,false);
  assert.equal(adapter.quantity('ACORN-KIT',1),false);
  denyCart=false;storage.setItem('cartray.cart.v1',newer);await assert.rejects(adapter.checkout(),error=>error.cartReviewRequired===true);
  assert.deepEqual(adapter.getCart().map(item=>[item.product_key,item.quantity]),[['ACORN-KIT',1],['SECOND',1]]);
  assert.equal(data.get('cartray.cart.v1'),newer);assert.equal(adapter.attemptPending,false);
});
test('storage recovery discovering a frozen Resume does not apply editable caps or overwrite another tab cart',async()=>{
  const {storage}=setup(),withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND',title:'Other product'}]};
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),record=browserRecord();
  storage.setItem(key,JSON.stringify(record));storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
  const read=storage.getItem;let deny=true;
  storage.getItem=name=>{if(deny&&name==='cartray.checkout-attempt.v1')throw Error('startup attempt storage unavailable');return read(name);};
  globalThis.fetch=async url=>{assert.ok(String(url).endsWith('/catalogue'));return {ok:true,json:async()=>withOther};};
  const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
  const newer=JSON.stringify({catalogueVersion:catalogue.version,revision:11,items:[['ACORN-KIT',1],['SECOND',1]]},null,2);storage.setItem('cartray.cart.v1',newer);deny=false;
  globalThis.fetch=async(_url,request)=>{assert.notEqual(request?.method,'POST');return {ok:true,json:async()=>({state:'pending'})};};
  await assert.rejects(adapter.checkout(),error=>error.receiptRecoveryRequired===true);assert.equal(storage.getItem('cartray.cart.v1'),newer);
  assert.equal(await adapter.checkout(),record.checkout.url);assert.equal(storage.getItem('cartray.cart.v1'),newer);
  assert.equal(JSON.parse(storage.getItem(key)).revision,7);assert.deepEqual(JSON.parse(storage.getItem(key)).items,[['ACORN-KIT',2]]);
});
for(const failedRead of [false,true])test(`cart recovery survives an ownership rejection and freezes edits until the newer cart is reviewed${failedRead?' after a failed attempt read':''}`,async()=>{
  const {storage,data}=setup(),withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND',title:'Other product'}]};
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),record=browserRecord();
  storage.setItem(key,JSON.stringify(record));storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
  const read=storage.getItem;let denyAttempt=false,denyCart=false;
  storage.getItem=name=>{if((denyAttempt&&name===key)||(denyCart&&name==='cartray.cart.v1'))throw Error('storage unavailable');return read(name);};
  globalThis.fetch=async url=>({ok:true,json:async()=>String(url).endsWith('/catalogue')?withOther:{state:'pending'}});
  const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
  if(failedRead){denyAttempt=true;await assert.rejects(adapter.checkout());denyAttempt=false;}
  const newer=JSON.stringify({catalogueVersion:catalogue.version,revision:11,items:[['ACORN-KIT',2],['SECOND',1]]},null,2);
  storage.removeItem(key);storage.setItem('cartray.cart.v1',newer);
  globalThis.fetch=async()=>assert.fail('ownership and saved-cart recovery must stop before POST');
  await assert.rejects(adapter.checkout(),error=>error.receiptRecoveryRequired===true);
  assert.equal(adapter.attemptPending,false);
  assert.equal(adapter.quantity('ACORN-KIT',1),false);assert.equal(adapter.add('SECOND'),false);
  adapter.setPermission(false);assert.equal(adapter.state.permission,true);assert.equal(storage.getItem('cartray.cart.v1'),newer);assert.equal(adapter.cartRecoveryPending,true);
  denyCart=true;await assert.rejects(adapter.checkout(),error=>error.cartStateUnknown===true);
  assert.equal(data.get('cartray.cart.v1'),newer);assert.equal(adapter.cartRecoveryPending,true);denyCart=false;
  await assert.rejects(adapter.checkout(),error=>error.cartReviewRequired===true);
  assert.equal(adapter.cartRecoveryPending,false);assert.equal(adapter.attemptPending,false);
  assert.deepEqual(adapter.getCart().map(item=>[item.product_key,item.quantity]),[['ACORN-KIT',1],['SECOND',1]]);
  const saved=JSON.parse(storage.getItem('cartray.cart.v1'));assert.equal(saved.revision,12);assert.deepEqual(saved.items,[['ACORN-KIT',1],['SECOND',1]]);
  const payloads=[];globalThis.fetch=async(_url,request)=>{payloads.push(JSON.parse(request.body));return {ok:true,status:201,json:async()=>({session_id:'cs_test_latest',checkout_url:'https://checkout.stripe.com/latest'})};};
  assert.equal(await adapter.checkout(),'https://checkout.stripe.com/latest');assert.equal(payloads.length,1);
  assert.notEqual(payloads[0].checkout_request_id,record.payload.checkout_request_id);
  assert.deepEqual(payloads[0].items,[{product_key:'ACORN-KIT',quantity:1},{product_key:'SECOND',quantity:1}]);
  assert.equal(JSON.parse(storage.getItem('cartray.pending-checkout.v1')).revision,12);
});
for(const failedRead of [false,true])test(`a frozen Resume rejected with 400 preserves saved-cart recovery and another tab cart${failedRead?' after a failed attempt read':''}`,async()=>{
  const {storage}=setup(),withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND',title:'Other product'}]};
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),record=browserRecord();delete record.checkout;
  storage.setItem(key,JSON.stringify(record));storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
  const read=storage.getItem;let deny=false;storage.getItem=name=>{if(deny&&name===key)throw Error('storage unavailable');return read(name);};
  globalThis.fetch=async url=>{assert.ok(String(url).endsWith('/catalogue'));return {ok:true,json:async()=>withOther};};
  const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
  if(failedRead){deny=true;await assert.rejects(adapter.checkout());deny=false;}
  const newer=JSON.stringify({catalogueVersion:catalogue.version,revision:11,items:[['ACORN-KIT',1],['SECOND',1]]},null,2);storage.setItem('cartray.cart.v1',newer);
  const payloads=[];globalThis.fetch=async(_url,request)=>{payloads.push(JSON.parse(request.body));return {ok:false,status:400,json:async()=>({error:'invalid cart'})};};
  await assert.rejects(adapter.checkout(),error=>error.checkoutStatus===400);
  assert.deepEqual(payloads,[record.payload]);assert.deepEqual(JSON.parse(storage.getItem(key)).payload,record.payload);assert.equal(storage.getItem('cartray.cart.v1'),newer);
  assert.equal(adapter.attemptPending,true);
  assert.equal(adapter.quantity('ACORN-KIT',1),false);assert.equal(adapter.add('SECOND'),false);
  await assert.rejects(adapter.checkout(),error=>error.checkoutStatus===400);
  assert.deepEqual(payloads,[record.payload,record.payload]);
  assert.equal(storage.getItem('cartray.cart.v1'),newer);
});
for(const stage of ['reconciliation','core submit'])test(`a one-shot attempt read failure during ${stage} retains cart recovery after catch readback succeeds`,async()=>{
  // Exercise the storage boundary directly; browser CI covers real lock scheduling.
  const previous=Object.getOwnPropertyDescriptor(globalThis,'navigator');
  Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>action()}},configurable:true});
  try{
    const {storage}=setup(),withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND',title:'Other product'}]};
    const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),record=browserRecord();if(stage==='core submit')delete record.checkout;
    storage.setItem(key,JSON.stringify(record));storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
    globalThis.fetch=async(url,request)=>{assert.notEqual(request?.method,'POST');return {ok:true,json:async()=>String(url).endsWith('/catalogue')?withOther:{state:'pending'}};};
    const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
    const newer=JSON.stringify({catalogueVersion:catalogue.version,revision:11,items:[['ACORN-KIT',1],['SECOND',1]]},null,2);storage.setItem('cartray.cart.v1',newer);
    const read=storage.getItem;let reads=0;
    storage.getItem=name=>{if(name===key&&++reads===(stage==='reconciliation'?2:4)){storage.removeItem(key);throw Error('one-shot storage failure');}return read(name);};
    await assert.rejects(adapter.checkout(),error=>error.storageRecoveryRequired===true);
    assert.equal(storage.getItem('cartray.cart.v1'),newer);assert.equal(adapter.quantity('ACORN-KIT',1),false);
    assert.equal(adapter.attemptPending,false);assert.equal(adapter.cartRecoveryPending,true);
    await assert.rejects(adapter.checkout(),error=>error.cartReviewRequired===true);
    assert.equal(storage.getItem('cartray.cart.v1'),newer);assert.equal(adapter.cartRecoveryPending,false);
    assert.deepEqual(adapter.getCart().map(item=>[item.product_key,item.quantity]),[['ACORN-KIT',1],['SECOND',1]]);
  }finally{if(previous)Object.defineProperty(globalThis,'navigator',previous);else delete globalThis.navigator;}
});
test('unreadable latest cart after 400 cannot replace the original request',async()=>{
  const {storage,data}=setup(),withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND',title:'Other product'}]};
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),record=browserRecord();delete record.checkout;
  storage.setItem(key,JSON.stringify(record));storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
  const read=storage.getItem;let denyCart=false;storage.getItem=name=>{if(denyCart&&name==='cartray.cart.v1')throw Error('cart read unavailable');return read(name);};
  globalThis.fetch=async url=>{assert.ok(String(url).endsWith('/catalogue'));return {ok:true,json:async()=>withOther};};
  const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
  const newer=JSON.stringify({catalogueVersion:catalogue.version,revision:11,items:[['ACORN-KIT',1],['SECOND',1]]},null,2);storage.setItem('cartray.cart.v1',newer);
  globalThis.fetch=async(_url,request)=>{assert.deepEqual(JSON.parse(request.body),record.payload);denyCart=true;return {ok:false,status:400};};
  await assert.rejects(adapter.checkout(),error=>error.checkoutStatus===400);
  assert.equal(data.get('cartray.cart.v1'),newer);assert.equal(adapter.checkoutLocked,false);assert.equal(adapter.quantity('ACORN-KIT',1),false);
  denyCart=false;
  await assert.rejects(adapter.checkout(),error=>error.checkoutStatus===400);
  assert.equal(data.get('cartray.cart.v1'),newer);assert.equal(adapter.attemptPending,true);
});
test('failed post-return attempt read retains cart recovery through an expired ownership rejection',async()=>{
  const {storage}=setup('?checkout=complete&session_id=cs_test_other_tab'),withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND',title:'Other product'}]};
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl),record=browserRecord();
  storage.setItem(key,JSON.stringify(record));storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
  const read=storage.getItem;let deny=false,expired=false;
  storage.getItem=name=>{if(deny&&name==='cartray.checkout-attempt.v1')throw Error('return read unavailable');return read(name);};
  globalThis.fetch=async(url,request)=>{assert.notEqual(request?.method,'POST');return {ok:true,json:async()=>String(url).endsWith('/catalogue')?withOther:{state:expired?'expired':'pending'}};};
  const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}});
  const newer=JSON.stringify({catalogueVersion:catalogue.version,revision:11,items:[['ACORN-KIT',1],['SECOND',1]]},null,2);storage.setItem('cartray.cart.v1',newer);
  expired=true;deny=true;assert.equal((await adapter.returnState()).state,'expired');
  assert.equal(adapter.attemptPending,true);assert.equal(storage.getItem('cartray.cart.v1'),newer);
  deny=false;await assert.rejects(adapter.checkout(),error=>error.receiptRecoveryRequired===true);
  assert.equal(adapter.quantity('ACORN-KIT',1),false);assert.equal(adapter.cartRecoveryPending,true);
  await assert.rejects(adapter.checkout(),error=>error.cartReviewRequired===true);
  assert.equal(storage.getItem('cartray.cart.v1'),newer);assert.equal(adapter.cartRecoveryPending,false);
  assert.deepEqual(adapter.getCart().map(item=>[item.product_key,item.quantity]),[['ACORN-KIT',1],['SECOND',1]]);
});
test('checkout freezes the clicked cart and permission before waiting for reconciliation',async()=>{
  const {storage}=setup();const adapter=await createAdapter(presentation);
  adapter.add('ACORN-KIT');adapter.setPermission(true);
  const cartBytes=storage.getItem('cartray.cart.v1');let sent;
  globalThis.fetch=async(_url,request)=>{sent=JSON.parse(request.body);return {ok:true,status:201,json:async()=>({session_id:'cs_test_locked',checkout_url:'https://checkout.stripe.com/locked'})};};
  const previous=Object.getOwnPropertyDescriptor(globalThis,'navigator');let release,entered;
  const waiting=new Promise(resolve=>{entered=resolve;}),gate=new Promise(resolve=>{release=resolve;});let calls=0;
  Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>{if(++calls===1){entered();await gate;}return action();}}},configurable:true});
  try{
    const checkout=adapter.checkout();await waiting;
    const locked=adapter.checkoutLocked,changed=adapter.quantity('ACORN-KIT',2),added=adapter.add('ACORN-KIT');
    adapter.setPermission(false);const permission=adapter.state.permission;
    release();assert.equal(await checkout,'https://checkout.stripe.com/locked');
    assert.equal(locked,true);assert.equal(changed,false);assert.equal(added,false);assert.equal(permission,true);
    assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);
    assert.deepEqual(sent.items,[{product_key:'ACORN-KIT',quantity:1}]);assert.equal(sent.review_invitation_opt_in,true);
  }finally{release();if(previous)Object.defineProperty(globalThis,'navigator',previous);else delete globalThis.navigator;}
});
test('a pre-submission coordination failure restores editing when reads prove no attempt exists',async()=>{
  setup();const adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');
  const previous=Object.getOwnPropertyDescriptor(globalThis,'navigator');
  Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async()=>{throw Error('coordination unavailable');}}},configurable:true});
  globalThis.fetch=async()=>assert.fail('coordination failure must not POST');
  try{
    await assert.rejects(adapter.checkout(),/coordination unavailable/);
    assert.equal(adapter.checkoutLocked,false);assert.equal(adapter.attemptPending,false);
    assert.equal(adapter.quantity('ACORN-KIT',2),true);adapter.setPermission(true);assert.equal(adapter.state.permission,true);
  }finally{if(previous)Object.defineProperty(globalThis,'navigator',previous);else delete globalThis.navigator;}
});
for(const failedRead of ['browser','legacy'])test(`checkout freezes edits when ${failedRead} attempt storage becomes unreadable after load`,async()=>{
  const {storage,data}=setup();const adapter=await createAdapter(presentation);
  adapter.add('ACORN-KIT');adapter.setPermission(true);
  const key=failedRead==='browser'?'cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl):'cartray.checkout-attempt.v1';
  const bytes=[...data],read=storage.getItem;let denied=true;
  storage.getItem=name=>{if(denied&&name===key)throw Error('storage temporarily unavailable');return read(name);};
  globalThis.fetch=async()=>assert.fail('unreadable state must not POST');
  await assert.rejects(adapter.checkout());
  assert.equal(adapter.checkoutLocked,false);assert.equal(adapter.attemptPending,true);
  assert.equal(adapter.quantity('ACORN-KIT',2),false);assert.equal(adapter.add('ACORN-KIT'),false);
  adapter.setPermission(false);assert.equal(adapter.state.permission,true);assert.deepEqual([...data],bytes);
  denied=false;
  globalThis.fetch=async(_url,request)=>{assert.equal(JSON.parse(request.body).review_invitation_opt_in,true);return {ok:true,status:201,json:async()=>({session_id:'cs_test_read_recovered',checkout_url:'https://checkout.stripe.com/recovered'})};};
  assert.equal(await adapter.checkout(),'https://checkout.stripe.com/recovered');
});
for(const items of [[],[['ACORN-KIT',2]]])test(`browser checkout resumes its stored snapshot while preserving a ${items.length?'changed':'empty'} live cart`,async()=>{
  const {storage}=setup();let posts=0;
  globalThis.fetch=async(url,request)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    if(String(url).includes('/checkout-status?'))return {ok:true,json:async()=>({state:'pending'})};
    posts++;assert.equal(request.method,'POST');
    return {ok:true,status:201,json:async()=>({session_id:'cs_test_original',checkout_url:'https://checkout.stripe.com/original',browser_proof:'original-proof'})};
  };
  let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');adapter.setPermission(true);await adapter.checkout();
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const original=storage.getItem(key),handover=storage.getItem(key+':cs_test_original');
  const cartBytes=JSON.stringify({catalogueVersion:catalogue.version,revision:9,items},null,2);storage.setItem('cartray.cart.v1',cartBytes);
  adapter=await (await freshAdapter())(presentation);
  assert.equal(adapter.count(),items.length?2:0);assert.equal(adapter.attemptPending,true);
  assert.equal(await adapter.checkout(),'https://checkout.stripe.com/original');
  assert.equal(posts,1);assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);
  assert.equal(storage.getItem(key),original);assert.equal(storage.getItem(key+':cs_test_original'),handover);
  const pending=JSON.parse(storage.getItem('cartray.pending-checkout.v1'));assert.equal(pending.revision,1);assert.deepEqual(pending.items,[['ACORN-KIT',1]]);
});
test('pre-upgrade legacy mismatch still refuses checkout instead of adopting the frozen snapshot',async()=>{
  const {storage}=setup();
  const legacy=JSON.stringify({requestId:'checkout_'+'d'.repeat(32),catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]],permission:true});
  const current=JSON.stringify({catalogueVersion:catalogue.version,revision:2,items:[['ACORN-KIT',2]]});
  storage.setItem('cartray.checkout-attempt.v1',legacy);storage.setItem('cartray.cart.v1',current);
  const adapter=await createAdapter(presentation);globalThis.fetch=async()=>assert.fail('legacy mismatch must not POST');
  await assert.rejects(adapter.checkout(),/previous checkout/);
  assert.equal(adapter.checkoutLocked,false);assert.equal(adapter.attemptPending,true);
  assert.equal(storage.getItem('cartray.checkout-attempt.v1'),legacy);assert.equal(storage.getItem('cartray.cart.v1'),current);
});
for(const timing of ['before-retry','during-core-lock'])for(const replacement of [false,true])test(`GEL Resume refuses an attempt ${replacement?'replaced':'retired'} ${timing}`,async()=>{
  const {storage}=setup();let posts=0;
  globalThis.fetch=async(url,request)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    if(String(url).includes('/checkout-status?'))return {ok:true,json:async()=>({state:'pending'})};
    posts++;assert.equal(request.method,'POST');
    return {ok:true,status:201,json:async()=>({session_id:'cs_test_before_change',checkout_url:'https://checkout.stripe.com/original'})};
  };
  let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');await adapter.checkout();
  adapter=await (await freshAdapter())(presentation);
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const newer=JSON.parse(storage.getItem(key));newer.payload.checkout_request_id='checkout_'+'f'.repeat(32);
  newer.checkout={sessionId:'cs_test_other',url:'https://checkout.stripe.com/other'};
  const newerBytes=JSON.stringify(newer),cartBytes=storage.getItem('cartray.cart.v1');
  const change=()=>replacement?storage.setItem(key,newerBytes):storage.removeItem(key);
  const previous=Object.getOwnPropertyDescriptor(globalThis,'navigator');let locks=0;
  if(timing==='before-retry')change();
  else Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>{if(++locks===2)change();return action();}}},configurable:true});
  try{
    await assert.rejects(adapter.checkout(),/changed|previous checkout|resum/i);
    assert.equal(posts,1);assert.equal(storage.getItem(key),replacement?newerBytes:null);
    assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);assert.equal(adapter.checkoutLocked,false);
  }finally{if(previous)Object.defineProperty(globalThis,'navigator',previous);else delete globalThis.navigator;}
});
for(const replacement of [false,true])test(`GEL binds a sessionless attempt discovered by reconciliation before it is ${replacement?'replaced':'retired'}`,async()=>{
  const {storage}=setup();let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');
  globalThis.fetch=async()=>{throw Error('original checkout response lost');};await assert.rejects(adapter.checkout());
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const discovered=storage.getItem(key);assert.equal(JSON.parse(discovered).checkout,undefined);
  const next=JSON.parse(discovered);next.payload.checkout_request_id='checkout_'+'e'.repeat(32);const nextBytes=JSON.stringify(next);
  storage.removeItem(key);storage.removeItem('cartray.checkout-attempt.v1');
  globalThis.fetch=async(url)=>{assert.ok(String(url).endsWith('/catalogue'));return {ok:true,json:async()=>catalogue};};
  adapter=await (await freshAdapter())(presentation);assert.equal(adapter.attemptPending,false);
  const cartBytes=storage.getItem('cartray.cart.v1');let posts=0;
  globalThis.fetch=async()=>{posts++;throw Error('must not submit a replacement');};
  const previous=Object.getOwnPropertyDescriptor(globalThis,'navigator');let locks=0;
  Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(_key,action)=>{
    if(++locks!==1)return action();
    storage.setItem(key,discovered);const status=await action();
    if(replacement)storage.setItem(key,nextBytes);else storage.removeItem(key);
    return status;
  }}},configurable:true});
  try{
    await assert.rejects(adapter.checkout(),/changed|previous checkout|resum/i);
    assert.equal(posts,0);assert.equal(storage.getItem(key),replacement?nextBytes:null);
    assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);assert.equal(storage.getItem('cartray.checkout-attempt.v1'),null);
  }finally{if(previous)Object.defineProperty(globalThis,'navigator',previous);else delete globalThis.navigator;}
});
for(const recoveryMessage of ['Your checkout outcome is not yet known.','This checkout cannot continue under the current purchase terms.','Your existing checkout is being recovered.'])test(`GEL presenter displays recovery guidance and cooldown without automatic POST: ${recoveryMessage}`,async()=>{
  const source=await readFile(new URL('../examples/gel-theme-pack/src/app.mjs',import.meta.url),'utf8');
  const render=source.slice(source.indexOf('function emptyCart()'),source.indexOf('function checkoutPreview()'));
  let button,now=1000,timer,posts=0;const messages=[];
  const adapter={preview:false,attemptPending:true,checkoutEnabled:true,checkoutLocked:false,getCart:()=>[],checkoutRecovery:null,
    async checkout(){posts++;this.checkoutRecovery={message:recoveryMessage,retryAt:3000};throw Error('server details must not replace recovery guidance');}};
  const content={set innerHTML(value){button=value.includes('id="checkout"')?{disabled:false,focus(){},addEventListener:(_event,fn)=>{button.click=fn;}}:null;}};
  const context=vm.createContext({adapter,busy:false,counts(){},h:String,catalogueUrl:()=>'/shop/',Date:{now:()=>now},clearTimeout(){},setTimeout:fn=>{timer=fn;return 1;},
    $:selector=>selector==='#content'?content:selector==='#checkout'?button:selector==='#message'?{focus(){}}:null,
    location:{assign:()=>assert.fail('error must not navigate')},message:text=>messages.push(text)});
  vm.runInContext(`${render};renderCart();`,context);await button.click();
  assert.equal(messages.at(-1),recoveryMessage);assert.equal(button.disabled,true);assert.equal(posts,1);
  assert.ok(timer);now=3000;timer();assert.equal(button.disabled,false);assert.equal(posts,1);
  assert.ok(messages.every(text=>!text.includes('currently unavailable')));
});

test('GEL empty-cart presenter exposes and locks the previous-checkout action while it resolves',async()=>{
  const source=await readFile(new URL('../examples/gel-theme-pack/src/app.mjs',import.meta.url),'utf8');
  const render=source.slice(source.indexOf('function emptyCart()'),source.indexOf('function checkoutPreview()'));
  let html='',button,release,calls=0;const navigations=[];
  const gate=new Promise(resolve=>{release=resolve;});
  const adapter={preview:false,attemptPending:true,checkoutEnabled:true,checkoutLocked:false,getCart:()=>[],
    async checkout(){calls++;this.checkoutLocked=true;await gate;return 'https://checkout.stripe.com/original';}};
  const content={set innerHTML(value){html=value;button=html.includes('id="checkout"')?{disabled:/id="checkout" disabled/.test(html),addEventListener:(_name,fn)=>{button.click=fn;}}:null;}};
  const context=vm.createContext({adapter,busy:false,counts(){},h:String,catalogueUrl:()=>'/shop/',
    $:selector=>selector==='#content'?content:selector==='#checkout'?button:null,
    location:{assign:url=>navigations.push(url)},message:(_text,isError)=>assert.notEqual(isError,true,'recovery should succeed')});
  vm.runInContext(`${render};renderCart();`,context);
  assert.match(html,/Your current cart is empty/);assert.match(html,/Resume previous checkout/);
  assert.doesNotMatch(html,/Subtotal/);assert.equal(button.disabled,false);
  const resolving=button.click();assert.equal(calls,1);assert.equal(button.disabled,true);
  release();await resolving;assert.deepEqual(navigations,['https://checkout.stripe.com/original']);
  adapter.attemptPending=false;adapter.checkoutLocked=false;vm.runInContext('renderCart()',context);
  assert.equal(button,null);assert.match(html,/Your cart is empty/);
});
test('GEL Resume preserves keyboard recovery focus across pending and failure renders',async()=>{
  const source=await readFile(new URL('../examples/gel-theme-pack/src/app.mjs',import.meta.url),'utf8');
  const render=source.slice(source.indexOf('function emptyCart()'),source.indexOf('function checkoutPreview()'));
  const body={},document={activeElement:body};let html='',button,release;
  const gate=new Promise(resolve=>{release=resolve;});
  const status={textContent:'',focus(){document.activeElement=this;}};
  const adapter={preview:false,attemptPending:true,checkoutEnabled:true,checkoutLocked:false,getCart:()=>[],count:()=>1,subtotal:()=>100,
    async checkout(){this.checkoutLocked=true;await gate;this.checkoutLocked=false;throw Error('temporary failure');}};
  const content={set innerHTML(value){html=value;if(document.activeElement===button)document.activeElement=body;
    button=html.includes('id="checkout"')?{disabled:/id="checkout" disabled/.test(html),focus(){document.activeElement=this;},addEventListener:(_name,fn)=>{button.click=fn;}}:null;}};
  const context=vm.createContext({adapter,document,busy:false,counts(){},h:String,catalogueUrl:()=>'/shop/',image:()=>'/item.png',productUrl:()=>'/products/item/',price:()=>'$1',amount:()=>'$1',icon:()=>'',
    $:selector=>selector==='#content'?content:selector==='#checkout'?button:selector==='#message'?status:null,
    location:{assign:()=>assert.fail('failed checkout must not navigate')},message:text=>{status.textContent=text;}});
  vm.runInContext(`${render};renderCart();`,context);button.focus();const original=button;
  const resolving=button.click(),pendingFocus=document.activeElement;release();await resolving;
  assert.notEqual(button,original);assert.equal(pendingFocus,status);assert.equal(document.activeElement,button);assert.equal(button.disabled,false);
  adapter.getCart=()=>[{product_key:'ACORN-KIT',title:'Item',quantity:1,max_quantity:3,amount_minor:100,currency:'AUD'}];
  vm.runInContext('renderCart()',context);assert.match(html,/>Resume previous checkout →/);
});
test('GEL presenter receipt-only confirmation binds the originating prepared request ID',async()=>{
  const source=await readFile(new URL('../examples/gel-theme-pack/src/app.mjs',import.meta.url),'utf8');
  const render=source.slice(source.indexOf('function emptyCart()'),source.indexOf('function checkoutPreview()'));
  const requestId='checkout_'+'a'.repeat(32),calls=[],navigations=[];let button;
  const adapter={preview:false,attemptPending:true,checkoutEnabled:true,checkoutLocked:false,getCart:()=>[],
    async checkout(options){
      calls.push(options);this.checkoutLocked=true;
      if(calls.length===1){this.checkoutLocked=false;throw Object.assign(Error('storage unavailable'),{receiptOnlyAvailable:true,attemptRequestId:requestId});}
      return 'https://checkout.stripe.com/receipt-only';
    }};
  const content={set innerHTML(value){button=value.includes('id="checkout"')?{disabled:/id="checkout" disabled/.test(value),focus(){},addEventListener:(_name,fn)=>{button.click=fn;}}:null;}};
  const context=vm.createContext({adapter,busy:false,counts(){},h:String,catalogueUrl:()=>'/shop/',confirm:()=>true,
    $:selector=>selector==='#content'?content:selector==='#checkout'?button:selector==='#message'?{focus(){}}:null,
    location:{assign:url=>navigations.push(url)},message:(_text,isError)=>assert.notEqual(isError,true)});
  vm.runInContext(`${render};renderCart();`,context);await button.click();
  assert.equal(calls.length,2);assert.equal(calls[0],undefined);
  assert.deepEqual(JSON.parse(JSON.stringify(calls[1])),{receiptOnly:true,expectedAttemptId:requestId});
  assert.deepEqual(navigations,['https://checkout.stripe.com/receipt-only']);
});
test('GEL presenter explains receipt-only storage recovery and retries the same prepared checkout after restoration',async()=>{
  const {storage}=setup(),adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const set=storage.setItem,remove=storage.removeItem;let allowWrite=false,denyCleanup=false;
  storage.setItem=(name,value)=>{if(name===key&&!allowWrite)throw Error('write unavailable');return set(name,value);};
  storage.removeItem=name=>{if(name===key&&denyCleanup)throw Error('cleanup unavailable');return remove(name);};
  const payloads=[];globalThis.fetch=async(_url,request)=>{payloads.push(JSON.parse(request.body));return {ok:true,status:201,json:async()=>({session_id:'cs_test_restored',checkout_url:'https://checkout.stripe.com/restored'})};};
  const source=await readFile(new URL('../examples/gel-theme-pack/src/app.mjs',import.meta.url),'utf8');
  const render=source.slice(source.indexOf('function emptyCart()'),source.indexOf('function checkoutPreview()'));
  const messages=[],navigations=[];let button,confirmations=0;
  const content={set innerHTML(value){button=value.includes('id="checkout"')?{disabled:/id="checkout" disabled/.test(value),focus(){},addEventListener:(_name,fn)=>{button.click=fn;}}:null;}};
  const context=vm.createContext({adapter,busy:false,counts(){},h:String,catalogueUrl:()=>'/shop/',image:()=>'/item.png',productUrl:()=>'/products/item/',price:()=>'$24',amount:()=>'$24',icon:()=>'',
    confirm:()=>{confirmations++;denyCleanup=true;return true;},
    $:selector=>selector==='#content'?content:selector==='#checkout'?button:selector==='#message'?{focus(){}}:null,
    location:{assign:url=>navigations.push(url)},message:(text,isError)=>messages.push({text,isError})});
  vm.runInContext(`${render};renderCart();`,context);await button.click();
  assert.equal(confirmations,1);assert.equal(payloads.length,0);assert.deepEqual(navigations,[]);
  assert.deepEqual(messages.at(-1),{text:'Browser checkout state could not be saved. Restore browser storage access and retry.',isError:true});
  assert.equal(adapter.attemptPending,true);assert.equal(adapter.cartRecoveryPending,true);assert.equal(button.disabled,false);
  const requestId=JSON.parse(storage.getItem('cartray.checkout-attempt.v1')).requestId;
  allowWrite=true;denyCleanup=false;await button.click();
  assert.equal(payloads.length,1);assert.equal(payloads[0].checkout_request_id,requestId);assert.equal(confirmations,1);
  assert.deepEqual(navigations,['https://checkout.stripe.com/restored']);
});
test('GEL presenter keeps an empty saved-cart recovery action distinct from Resume and freezes editable controls',async()=>{
  const source=await readFile(new URL('../examples/gel-theme-pack/src/app.mjs',import.meta.url),'utf8');
  const render=source.slice(source.indexOf('function emptyCart()'),source.indexOf('function checkoutPreview()'));
  let html='',button,calls=0;const product={product_key:'ACORN-KIT',title:'Item',quantity:1,max_quantity:3,amount_minor:100,currency:'AUD'};
  const adapter={preview:false,attemptPending:false,cartRecoveryPending:true,checkoutEnabled:true,checkoutLocked:false,permissionEnabled:true,state:{permission:false},getCart:()=>[],count:()=>1,subtotal:()=>100,
    async checkout(){calls++;this.cartRecoveryPending=false;this.getCart=()=>[product];throw Object.assign(Error('review cart'),{cartReviewRequired:true});}};
  const content={set innerHTML(value){html=value;button=value.includes('id="checkout"')?{disabled:/id="checkout" disabled/.test(value),focus(){},addEventListener:(_name,fn)=>{button.click=fn;}}:null;}};
  const context=vm.createContext({adapter,busy:false,counts(){},h:String,catalogueUrl:()=>'/shop/',image:()=>'/item.png',productUrl:()=>'/products/item/',price:()=>'$1',amount:()=>'$1',icon:()=>'',
    $:selector=>selector==='#content'?content:selector==='#checkout'?button:selector==='#message'?{focus(){}}:null,
    location:{assign:()=>assert.fail('saved-cart review must not navigate')},message(){}});
  vm.runInContext(`${render};renderCart();`,context);assert.match(html,/>Review saved cart →/);assert.doesNotMatch(html,/Resume previous checkout/);
  assert.equal(button.disabled,false);await button.click();assert.equal(calls,1);assert.match(html,/>Continue to secure payment →/);
  adapter.cartRecoveryPending=true;vm.runInContext('renderCart()',context);
  assert.match(html,/data-step="-1"[^>]* disabled/);assert.match(html,/data-step="1"[^>]* disabled/);
  assert.match(html,/data-remove="ACORN-KIT" disabled/);assert.match(html,/id="review-invitation-opt-in"[^>]* disabled/);
  assert.equal(button.disabled,false,'the recovery action remains available while cart edits are frozen');
});
test('confirmed return clears matching pending cart only; unknown remains locked',async()=>{
  const {storage}=setup('?checkout=complete&session_id=cs_test_match');
  storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:2,items:[['ACORN-KIT',1]]}));
  storage.setItem('cartray.pending-checkout.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:2,items:[['ACORN-KIT',1]],sessionId:'cs_test_match'}));
  const adapter=await createAdapter(presentation);assert.equal(adapter.quantity('ACORN-KIT',2),false);
  assert.equal((await adapter.returnState()).state,'confirmed');assert.equal(adapter.count(),0);assert.equal(adapter.checkoutLocked,false);
  setup('?checkout=complete&session_id=invalid');const unknown=await createAdapter(presentation);
  assert.equal((await unknown.returnState()).checkoutLocked,true);assert.equal(unknown.add('ACORN-KIT'),false);
});
test('confirmed mismatching cart is retained, expired and cancelled unlock',async()=>{
  const {storage}=setup('?checkout=complete&session_id=cs_test_other');
  storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:2,items:[['ACORN-KIT',2]]}));
  storage.setItem('cartray.pending-checkout.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]],sessionId:'cs_test_other'}));
  const changed=await createAdapter(presentation);await changed.returnState();assert.equal(changed.count(),2);
  setup('?checkout=complete&session_id=cs_test_expired');globalThis.fetch=async url=>({ok:true,json:async()=>String(url).endsWith('/catalogue')?catalogue:{state:'expired'}});
  const expired=await createAdapter(presentation);assert.equal((await expired.returnState()).state,'expired');assert.equal(expired.add('ACORN-KIT'),true);
  setup('?checkout=cancelled');const cancelled=await createAdapter(presentation);assert.equal((await cancelled.returnState()).state,'cancelled');assert.equal(cancelled.add('ACORN-KIT'),true);
});
test('connected return displays only durable purchased items with a changed cart or no storage',async()=>{
  for(const denied of [false,true]){
    const {storage}=setup('?checkout=complete&session_id=cs_test_receipt',denied);
    if(!denied)storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:3,items:[['ACORN-KIT',3]]}));
    const receipt={currency:'aud',items:[{product_key:'RETIRED-PURCHASE',quantity:2,unit_amount_minor:1750},
      {product_key:'ACORN-KIT',quantity:1,unit_amount_minor:1750}]};
    globalThis.fetch=async url=>({ok:true,json:async()=>String(url).endsWith('/catalogue')?catalogue:{state:'confirmed',receipt}});
    const adapter=await createAdapter(presentation);const result=await adapter.returnState();
    assert.deepEqual(result.receipt,receipt);assert.match(result.purchasedItems[0],/^Purchased item × 2 /);
    assert.equal(result.purchasedItems.length,2);assert.equal(adapter.count(),denied?0:3);
    assert.match(result.purchasedItems[1],/^Authoritative title × 1 .*17\.50/);
    assert.deepEqual(result.receipt,receipt);
  }
});
test('pending authoritative return retains cart and locks mutation',async()=>{
  const {storage}=setup('?checkout=complete&session_id=cs_test_pending');
  storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:2,items:[['ACORN-KIT',1]]}));
  globalThis.fetch=async url=>({ok:true,json:async()=>String(url).endsWith('/catalogue')?catalogue:{state:'pending'}});
  const timer=globalThis.setTimeout;globalThis.setTimeout=(fn,ms,...args)=>timer(fn,ms<30000?0:ms,...args);
  try {const adapter=await createAdapter(presentation);assert.equal((await adapter.returnState()).state,'pending');assert.equal(adapter.count(),1);assert.equal(adapter.checkoutLocked,true);assert.equal(adapter.quantity('ACORN-KIT',0),false);}
  finally {globalThis.setTimeout=timer;}
});
test('genuinely absent storage requires explicit receipt-only choice before any POST',async()=>{
  setup();Object.defineProperty(window,'localStorage',{value:null});
  const adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');
  let posts=0;globalThis.fetch=async()=>{posts++;throw Error('offline')};
  let failure;await assert.rejects(adapter.checkout(),error=>{failure=error;return error.receiptOnlyAvailable===true;});
  assert.match(failure.attemptRequestId,/^checkout_[a-f0-9]{32}$/);
  assert.equal(posts,0);assert.equal(adapter.count(),1);assert.equal(adapter.checkoutLocked,false);
  let payload;globalThis.fetch=async(_url,request)=>{payload=JSON.parse(request.body);return {ok:true,status:201,json:async()=>({session_id:'cs_test_retry',checkout_url:'https://checkout.stripe.com/test'})}};
  assert.equal(await adapter.checkout({receiptOnly:true,expectedAttemptId:failure.attemptRequestId}),'https://checkout.stripe.com/test');
  assert.equal(payload.review_invitation_opt_in,false);assert.equal(payload.browser_challenge,undefined);
});
test('receipt-only rejection with absent storage retains the in-memory attempt',async()=>{
  setup();Object.defineProperty(window,'localStorage',{value:null});
  const adapter=await (await freshAdapter())(presentation);adapter.add('ACORN-KIT');
  let failure;await assert.rejects(adapter.checkout(),error=>{failure=error;return error.receiptOnlyAvailable===true;});
  let payload;globalThis.fetch=async(_url,request)=>{payload=JSON.parse(request.body);return {ok:false,status:400};};
  await assert.rejects(adapter.checkout({receiptOnly:true,expectedAttemptId:failure.attemptRequestId}),error=>error.checkoutStatus===400);
  assert.equal(payload.checkout_request_id,failure.attemptRequestId);assert.equal(payload.browser_challenge,undefined);
  assert.equal(adapter.attemptPending,true);assert.equal(adapter.cartRecoveryPending,false);assert.equal(adapter.checkoutLocked,false);
  assert.equal(adapter.quantity('ACORN-KIT',2),false);assert.equal(adapter.count(),1);
});
test('GEL property getter failure after a lost POST cannot use receipt-only to replace the persisted attempt',async()=>{
  const {storage,data}=setup();let denied=false,original,posts=0;
  Object.defineProperty(window,'localStorage',{get(){if(denied)throw Error('property denied');return storage;}});
  let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');adapter.setPermission(true);
  globalThis.fetch=async(_url,request)=>{posts++;original=request.body;throw Error('lost POST response');};
  await assert.rejects(adapter.checkout());
  const bytes=[...data];
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const submittedBytes=storage.getItem(key),legacyBytes=storage.getItem('cartray.checkout-attempt.v1');
  denied=true;
  globalThis.fetch=async(url,request)=>{
    if(request?.method==='POST'){posts++;assert.fail('must not replace an unreadable attempt');}
    assert.ok(String(url).endsWith('/catalogue'),'must not POST when acquiring storage fails');
    return {ok:true,json:async()=>catalogue};
  };
  adapter=await (await freshAdapter())(presentation);
  assert.equal(adapter.add('ACORN-KIT'),false);
  await assert.rejects(adapter.checkout({receiptOnly:true}));assert.equal(adapter.attemptPending,true);
  assert.equal(posts,1);assert.equal(storage.getItem(key),submittedBytes);
  assert.equal(storage.getItem('cartray.checkout-attempt.v1'),legacyBytes);
  assert.deepEqual([...data],bytes);
  denied=false;
  globalThis.fetch=async(url,request)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    assert.ok(String(url).endsWith('/checkout'));posts++;assert.equal(request.body,original);
    return {ok:true,status:201,json:async()=>({session_id:'cs_test_getter_recovered',checkout_url:'https://checkout.stripe.com/original'})};
  };
  adapter=await (await freshAdapter())(presentation);
  assert.equal(await adapter.checkout({receiptOnly:true}),'https://checkout.stripe.com/original');
  assert.equal(posts,2);assert.equal(JSON.parse(storage.getItem(key)).payload.checkout_request_id,JSON.parse(original).checkout_request_id);
});
test('revisiting terminal order A preserves unrelated pre-upgrade legacy B bytes and retries B with its original ID',async()=>{
  for(const state of ['confirmed','expired']){
    const {storage}=setup();const posts=[];
    const browserKey='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
    globalThis.fetch=async(url,request)=>{
      if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
      if(String(url).includes('/checkout-status?session_id=cs_test_order_A'))return {ok:true,json:async()=>({state})};
      assert.ok(String(url).endsWith('/checkout'));posts.push(JSON.parse(request.body));
      return {ok:true,status:201,json:async()=>({session_id:posts.length===1?'cs_test_order_A':'cs_test_order_B',
        checkout_url:posts.length===1?'https://checkout.stripe.com/A':'https://checkout.stripe.com/B'})};
    };
    let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');await adapter.checkout();
    location.search='?checkout=complete&session_id=cs_test_order_A';
    adapter=await (await freshAdapter())(presentation);await adapter.returnState();
    assert.equal(storage.getItem(browserKey),null);
    const requestB='checkout_'+'b'.repeat(32);
    const cartB={catalogueVersion:catalogue.version,revision:9,items:[['ACORN-KIT',2]]};
    const cartBytes=JSON.stringify(cartB,null,2);
    const legacyBytes=JSON.stringify({...cartB,requestId:requestB,permission:true,wordingVersion:'review-invitation-v2'},null,2);
    storage.setItem('cartray.cart.v1',cartBytes);storage.setItem('cartray.checkout-attempt.v1',legacyBytes);
    adapter=await (await freshAdapter())(presentation);
    assert.equal((await adapter.returnState()).state,state);
    assert.equal(storage.getItem('cartray.checkout-attempt.v1'),legacyBytes);
    assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);
    assert.equal(adapter.attemptPending,true);assert.equal(adapter.quantity('ACORN-KIT',1),false);
    assert.equal(posts.length,1);
    location.search='';location.pathname='/cart/';adapter=await (await freshAdapter())(presentation);
    assert.equal(await adapter.checkout(),'https://checkout.stripe.com/B');assert.equal(posts.length,2);
    assert.equal(posts[1].checkout_request_id,requestB);assert.equal(posts[1].browser_challenge,undefined);
    const saved=JSON.parse(storage.getItem(browserKey));
    assert.equal(saved.payload.checkout_request_id,requestB);assert.equal(saved.checkout.sessionId,'cs_test_order_B');
    assert.equal(saved.verifier,undefined);
  }
});
test('native browser handover survives return reload, retains changed cart and unlocks completed attempt',async()=>{
  const {storage}=setup();let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');
  const accessPath='/order-access#token='+'A'.repeat(43);
  const exchanges=[];
  globalThis.fetch=async(url,request)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    if(String(url).includes('/checkout-status?'))return {ok:true,json:async()=>({state:'confirmed'})};
    if(String(url).endsWith('/checkout-access')){
      exchanges.push(JSON.parse(request.body));return {ok:true,json:async()=>({path:accessPath})};
    }
    return {ok:true,status:201,json:async()=>({session_id:'cs_test_handover',checkout_url:'https://checkout.stripe.com/test',browser_proof:'public-proof'})};
  };
  await adapter.checkout();
  storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:2,items:[['ACORN-KIT',2]]}));
  location.search='?checkout=complete&session_id=cs_test_handover';
  adapter=await createAdapter(presentation);assert.equal(adapter.attemptPending,true);
  assert.equal((await adapter.returnState()).accessPath,accessPath);
  assert.equal(adapter.count(),2);assert.equal(adapter.attemptPending,false);assert.equal(adapter.add('ACORN-KIT'),true);
  adapter=await createAdapter(presentation);
  assert.equal((await adapter.returnState()).accessPath,accessPath);assert.deepEqual(exchanges[0],exchanges[1]);
});
test('actual pre-upgrade GEL retry persists a legacy session, confirms, reloads, and permits an editable second cart',async()=>{
  const {storage}=setup();
  const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
  const requestId='checkout_'+'c'.repeat(32);
  const snapshot={catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]};
  storage.setItem('cartray.cart.v1',JSON.stringify(snapshot));
  storage.setItem('cartray.checkout-attempt.v1',JSON.stringify({...snapshot,requestId,permission:true,wordingVersion:'review-invitation-v2'}));
  const posts=[];
  globalThis.fetch=async(url,request)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    if(String(url).includes('/checkout-status?'))return {ok:true,json:async()=>({state:'confirmed',receipt:{
      currency:'aud',items:[{product_key:'ACORN-KIT',quantity:1,unit_amount_minor:2400}]}})};
    assert.ok(String(url).endsWith('/checkout'),'legacy attempt must not exchange a browser proof');
    posts.push(JSON.parse(request.body));
    return {ok:true,status:201,json:async()=>({session_id:'cs_test_legacy',checkout_url:'https://checkout.stripe.com/legacy'})};
  };
  let adapter=await createAdapter(presentation);await adapter.checkout();
  const saved=JSON.parse(storage.getItem(key));
  assert.equal(saved.phase,'submitted');assert.equal(saved.checkout.sessionId,'cs_test_legacy');
  assert.equal(saved.verifier,undefined);assert.equal(saved.checkout.proof,undefined);
  assert.equal(saved.payload.browser_challenge,undefined);assert.equal(posts[0].checkout_request_id,requestId);
  assert.equal(posts[0].review_invitation_wording_version,'review-invitation-v2');
  location.search='?checkout=complete&session_id=cs_test_legacy';
  adapter=await createAdapter(presentation);const returned=await adapter.returnState();
  assert.equal(returned.state,'confirmed');assert.equal(returned.accessPath,undefined);
  assert.equal(adapter.attemptPending,false);assert.equal(storage.getItem(key),null);
  assert.equal(storage.getItem('cartray.checkout-attempt.v1'),null);
  location.search='';location.pathname='/cart/';adapter=await createAdapter(presentation);
  assert.equal(adapter.add('ACORN-KIT'),true);assert.equal(adapter.quantity('ACORN-KIT',2),true);
  await adapter.checkout();assert.equal(posts.length,2);assert.notEqual(posts[1].checkout_request_id,requestId);
  assert.equal(posts[1].items[0].quantity,2);assert.match(posts[1].browser_challenge,/^[A-Za-z0-9_-]{43}$/);
});
test('cancelled pending or unknown checkout cannot replace a purchase; authoritative expiry unlocks on reload',async()=>{
  for(const initialState of ['pending',null]){
    const {storage}=setup();
    const key='cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl);
    let state=initialState;const posts=[];
    globalThis.fetch=async(url,request)=>{
      if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
      if(String(url).includes('/checkout-status?'))return state?{ok:true,json:async()=>({state})}:{ok:false,status:503};
      assert.ok(String(url).endsWith('/checkout'));posts.push(JSON.parse(request.body));
      return {ok:true,status:201,json:async()=>({session_id:'cs_test_cancel',checkout_url:'https://checkout.stripe.com/cancel'})};
    };
    let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');await adapter.checkout();
    const bytes=storage.getItem(key);
    location.search='?checkout=cancelled';adapter=await createAdapter(presentation);
    assert.equal((await adapter.returnState()).state,'cancelled');
    assert.equal(adapter.attemptPending,true);assert.equal(adapter.add('ACORN-KIT'),false);
    if(initialState==='pending')assert.equal(await adapter.checkout(),'https://checkout.stripe.com/cancel');
    else await assert.rejects(adapter.checkout(),/status is unknown/);
    assert.equal(posts.length,1);assert.equal(storage.getItem(key),bytes);
    // Status can change after cancellation; reload must retire the exact expired session, not reuse its URL.
    state='expired';adapter=await createAdapter(presentation);
    assert.equal((await adapter.returnState()).state,'expired');assert.equal(adapter.attemptPending,false);
    assert.equal(storage.getItem(key),null);assert.equal(adapter.quantity('ACORN-KIT',2),true);
    location.search='';location.pathname='/cart/';adapter=await createAdapter(presentation);
    assert.equal(adapter.add('ACORN-KIT'),true);assert.equal(posts.length,1);
    await adapter.checkout();assert.equal(posts.length,2);
    assert.notEqual(posts[0].checkout_request_id,posts[1].checkout_request_id);
  }
});
test('known confirmed checkout recovers a receipt instead of a cached Stripe redirect, including after cancellation',async()=>{
  const {storage}=setup();let confirmed=false,posts=0;
  globalThis.fetch=async(url,request)=>{
    if(String(url).endsWith('/catalogue'))return {ok:true,json:async()=>catalogue};
    if(String(url).includes('/checkout-status?'))return {ok:true,json:async()=>({state:confirmed?'confirmed':'pending',
      ...(confirmed?{receipt:{currency:'aud',items:[{product_key:'ACORN-KIT',quantity:1,unit_amount_minor:2400}]}}:{})})};
    posts++;assert.equal(request.method,'POST');
    return {ok:true,status:201,json:async()=>({session_id:'cs_test_confirmed_cancel',checkout_url:'https://checkout.stripe.com/old'})};
  };
  let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');await adapter.checkout();confirmed=true;
  location.pathname='/cart/';adapter=await createAdapter(presentation);
  assert.equal(await adapter.checkout(),'/cart/?checkout=complete&session_id=cs_test_confirmed_cancel');
  assert.equal(posts,1);
  location.search='?checkout=cancelled';adapter=await createAdapter(presentation);
  const recovered=await adapter.returnState();assert.equal(recovered.state,'confirmed');assert.equal(recovered.receipt.items[0].quantity,1);
  assert.equal(adapter.attemptPending,false);assert.equal(adapter.count(),0);assert.equal(posts,1);
  assert.equal(storage.getItem('cartray.browser-attempt.v1:'+encodeURIComponent(window.CARTRAY_STOREFRONT.apiBaseUrl)),null);
});
test.after(async()=>{await rm(dir,{recursive:true,force:true});delete globalThis.window;delete globalThis.fetch;delete globalThis.location;delete globalThis.history;});
test('lost response retries the original request and keeps cart and permission fixed',async()=>{
  const {storage}=setup();const adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');adapter.setPermission(true);
  const requests=[];globalThis.fetch=async(_url,request)=>{requests.push(JSON.parse(request.body));if(requests.length===1)throw Error('lost response');return {ok:true,status:201,json:async()=>({session_id:'cs_test_retry',checkout_url:'https://checkout.stripe.com/test'})};};
  await assert.rejects(adapter.checkout());assert.equal(adapter.attemptPending,true);assert.equal(adapter.quantity('ACORN-KIT',2),false);
  adapter.setPermission(false);assert.equal(adapter.state.permission,true);
  assert.equal(await adapter.checkout(),'https://checkout.stripe.com/test');assert.equal(requests[0].checkout_request_id,requests[1].checkout_request_id);
  assert.deepEqual(requests[0],requests[1]);assert.equal(storage.getItem('cartray.checkout-attempt.v1'),null);
});
test('an interrupted attempt survives reload and restores its checkout permission',async()=>{
  const {storage}=setup();let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');adapter.setPermission(true);
  let original;globalThis.fetch=async(_url,request)=>{original=JSON.parse(request.body);throw Error('lost response');};await assert.rejects(adapter.checkout());
  globalThis.fetch=async(url,request)=>String(url).endsWith('/catalogue')?{ok:true,status:201,json:async()=>catalogue}:{ok:true,status:201,json:async()=>{assert.deepEqual(JSON.parse(request.body),original);return {session_id:'cs_test_retry',checkout_url:'https://checkout.stripe.com/test'};}};
  adapter=await createAdapter(presentation);assert.equal(adapter.attemptPending,true);assert.equal(adapter.state.permission,true);assert.equal(adapter.add('ACORN-KIT'),false);assert.equal(await adapter.checkout(),'https://checkout.stripe.com/test');assert.equal(storage.getItem('cartray.checkout-attempt.v1'),null);
});
test('a checkout attempt from an old catalogue cannot lock a new cart',async()=>{
  const {storage}=setup();
  storage.setItem('cartray.checkout-attempt.v1',JSON.stringify({requestId:`checkout_${'a'.repeat(32)}`,catalogueVersion:'old',revision:1,items:[['ACORN-KIT',1]],permission:false}));
  const adapter=await createAdapter(presentation);
  assert.equal(adapter.attemptPending,false);assert.equal(adapter.add('ACORN-KIT'),true);
  assert.equal(storage.getItem('cartray.checkout-attempt.v1'),null);
});
test('rejected and in-progress checkouts both preserve the original attempt',async()=>{
  const {storage}=setup();const adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');
  globalThis.fetch=async()=>({ok:false,status:400});
  await assert.rejects(adapter.checkout());assert.equal(adapter.attemptPending,true);
  assert.equal(adapter.quantity('ACORN-KIT',2),false);assert.ok(storage.getItem('cartray.checkout-attempt.v1'));
  globalThis.fetch=async()=>({ok:false,status:409});
  await assert.rejects(adapter.checkout());assert.equal(adapter.attemptPending,true);
  assert.equal(adapter.quantity('ACORN-KIT',1),false);
});

test('retry pins disclosure version across a changed merchant setting',async()=>{
  const {storage}=setup();window.CARTRAY_STOREFRONT.reviewInvitationWordingVersion='review-invitation-v2';
  let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');adapter.setPermission(true);
  let original;globalThis.fetch=async(_url,request)=>{original=JSON.parse(request.body);throw Error('lost response');};
  await assert.rejects(adapter.checkout());
  assert.equal(JSON.parse(storage.getItem('cartray.checkout-attempt.v1')).wordingVersion,'review-invitation-v2');
  window.CARTRAY_STOREFRONT.reviewInvitationWordingVersion='review-invitation-v1';
  globalThis.fetch=async(url,request)=>String(url).endsWith('/catalogue')?{ok:true,json:async()=>catalogue}:
    {ok:true,status:201,json:async()=>{assert.deepEqual(JSON.parse(request.body),original);return {session_id:'cs_test_retry',checkout_url:'https://checkout.stripe.com/test'};}};
  adapter=await createAdapter(presentation);await adapter.checkout();
});

test('pre-upgrade attempt retains the original configured v2 request on retry',async()=>{
  const {storage}=setup();window.CARTRAY_STOREFRONT.reviewInvitationWordingVersion='review-invitation-v2';
  const requestId=`checkout_${'b'.repeat(32)}`;
  storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:1,items:[['ACORN-KIT',1]]}));
  storage.setItem('cartray.checkout-attempt.v1',JSON.stringify({requestId,catalogueVersion:catalogue.version,
    revision:1,items:[['ACORN-KIT',1]],permission:true}));
  const adapter=await createAdapter(presentation);
  globalThis.fetch=async(_url,request)=>{const sent=JSON.parse(request.body);
    assert.equal(sent.checkout_request_id,requestId);assert.equal(sent.review_invitation_wording_version,'review-invitation-v2');
    assert.equal(sent.review_invitation_opt_in,true);
    return {ok:true,status:201,json:async()=>({session_id:'cs_test_existing',checkout_url:'https://checkout.stripe.com/test'})};};
  await adapter.checkout();assert.equal(adapter.attemptPending,false);
});

const limited={...presentation,catalogue:{products:[{...presentation.catalogue.products[0],cart_quantity_limit:1}]}};
test('per-product presentation cap narrows quantity without raising server authority',async()=>{
 setup();let adapter=await createAdapter(limited);
 adapter.add('ACORN-KIT');adapter.add('ACORN-KIT');adapter.quantity('ACORN-KIT',99);
 assert.equal(adapter.count(),1);assert.equal(adapter.products[0].max_quantity,1);
 adapter=await createAdapter({...presentation,catalogue:{products:[{...limited.catalogue.products[0],cart_quantity_limit:10}]}});
 adapter.quantity('ACORN-KIT',99);assert.equal(adapter.count(),3);
 for(const cart_quantity_limit of [0,-1,1.5,true,101,null])
  await assert.rejects(createAdapter({...presentation,catalogue:{products:[{...limited.catalogue.products[0],cart_quantity_limit}]}}));
});
test('new cap reconciles editable restored cart but does not rewrite a pending snapshot',async()=>{
 const {storage}=setup();
 storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
 const pending=JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]],sessionId:'cs_test_original'});
 storage.setItem('cartray.pending-checkout.v1',pending);
 const adapter=await createAdapter(limited);assert.equal(adapter.count(),1);
 assert.equal(JSON.parse(storage.getItem('cartray.cart.v1')).revision,8);
 assert.equal(storage.getItem('cartray.pending-checkout.v1'),pending);
});
test('new display cap cannot reinterpret an uncertain request or its retry',async()=>{
 const {storage}=setup();let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');adapter.quantity('ACORN-KIT',2);
 let original;globalThis.fetch=async(_url,request)=>{original=JSON.parse(request.body);throw Error('lost response');};
 await assert.rejects(adapter.checkout());const frozen=storage.getItem('cartray.checkout-attempt.v1');
 globalThis.fetch=async(url,request)=>String(url).endsWith('/catalogue')?{ok:true,json:async()=>catalogue}:
  {ok:true,status:201,json:async()=>{assert.deepEqual(JSON.parse(request.body),original);return {session_id:'cs_test_retry',checkout_url:'https://checkout.stripe.com/test'};}};
 adapter=await createAdapter(limited);assert.equal(adapter.count(),2);assert.equal(adapter.attemptPending,true);
 assert.equal(adapter.add('ACORN-KIT'),false);assert.equal(adapter.quantity('ACORN-KIT',1),false);
 assert.equal(storage.getItem('cartray.checkout-attempt.v1'),frozen);
 await adapter.checkout();
});
test('new presentation cap leaves the original confirmed-return snapshot match intact',async()=>{
 const {storage}=setup('?checkout=complete&session_id=cs_test_match');
 storage.setItem('cartray.cart.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]}));
 storage.setItem('cartray.pending-checkout.v1',JSON.stringify({catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]],sessionId:'cs_test_match'}));
 const adapter=await createAdapter(limited);assert.equal(adapter.count(),2);
 const returned=await adapter.returnState();assert.equal(returned.state,'confirmed');
 assert.match(returned.message,/order is confirmed/);assert.equal(adapter.count(),0);
 assert.equal(storage.getItem('cartray.pending-checkout.v1'),null);
});

test('400 rejection never releases the frozen quantity or request ID',async()=>{
 setup();let adapter=await createAdapter(presentation);adapter.add('ACORN-KIT');adapter.quantity('ACORN-KIT',2);
 globalThis.fetch=async()=>{throw Error('lost response');};await assert.rejects(adapter.checkout());
 const requests=[];
 globalThis.fetch=async(url,request)=>String(url).endsWith('/catalogue')?{ok:true,json:async()=>catalogue}:
  (requests.push(JSON.parse(request.body)),requests.length===1?{ok:false,status:400}:
   {ok:true,status:201,json:async()=>({session_id:'cs_test_new',checkout_url:'https://checkout.stripe.com/test'})});
 adapter=await createAdapter(limited);await assert.rejects(adapter.checkout());
 assert.equal(requests[0].items[0].quantity,2);assert.equal(adapter.count(),2);assert.equal(adapter.attemptPending,true);
 await adapter.checkout();assert.equal(requests[1].items[0].quantity,2);
 assert.equal(requests[0].checkout_request_id,requests[1].checkout_request_id);
});

test('legacy theme preview maximum does not silently narrow connected commerce',async()=>{
 setup();const adapter=await createAdapter({...presentation,catalogue:{products:[{...presentation.catalogue.products[0],max_quantity:1}]}});
 adapter.add('ACORN-KIT');adapter.quantity('ACORN-KIT',3);assert.equal(adapter.count(),3);
});

test('return polling preserves newer tab cart until its next editable visit',async()=>{
 for(const quantity of [1,2]){
  const {storage}=setup('?checkout=complete&session_id=cs_test_match');
  const initial={catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]};
  storage.setItem('cartray.cart.v1',JSON.stringify(initial));
  storage.setItem('cartray.pending-checkout.v1',JSON.stringify({...initial,sessionId:'cs_test_match'}));
  const withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND',title:'Other product'}]};
  let newer;
  globalThis.fetch=async url=>({ok:true,json:async()=>{
   if(String(url).endsWith('/catalogue'))return withOther;
   newer=JSON.stringify({catalogueVersion:catalogue.version,revision:9,items:[['ACORN-KIT',quantity],['SECOND',1]]},null,2);
   storage.setItem('cartray.cart.v1',newer);
   return {state:'confirmed'};
  }});
  let adapter=await createAdapter(limited);await adapter.returnState();
  assert.equal(storage.getItem('cartray.cart.v1'),newer);
  globalThis.location={search:'',pathname:'/cart/'};
  adapter=await createAdapter(limited);
  assert.deepEqual(adapter.getCart().map(p=>[p.product_key,p.quantity]),[['ACORN-KIT',1],['SECOND',1]]);
  const saved=JSON.parse(storage.getItem('cartray.cart.v1'));
  assert.deepEqual(saved.items,[['ACORN-KIT',1],['SECOND',1]]);
  assert.equal(saved.revision,quantity===1?9:10);
  if(quantity===1)assert.equal(storage.getItem('cartray.cart.v1'),newer);
 }
});

test('return polling cannot rewrite another tab frozen checkout attempt',async()=>{
 const {storage}=setup('?checkout=complete&session_id=cs_test_match');
 const initial={catalogueVersion:catalogue.version,revision:7,items:[['ACORN-KIT',2]]};
 storage.setItem('cartray.cart.v1',JSON.stringify(initial));
 storage.setItem('cartray.pending-checkout.v1',JSON.stringify({...initial,sessionId:'cs_test_match'}));
 const withOther={...catalogue,products:[...catalogue.products,{...catalogue.products[0],product_key:'SECOND'}]};
 const newer={catalogueVersion:catalogue.version,revision:9,items:[['ACORN-KIT',2],['SECOND',1]]};
 const frozen=JSON.stringify({...newer,requestId:'checkout_'+ 'b'.repeat(32),permission:false,wordingVersion:'review-invitation-v3'},null,2);
 const cartBytes=JSON.stringify(newer,null,2);
 globalThis.fetch=async url=>({ok:true,json:async()=>{
  if(String(url).endsWith('/catalogue'))return withOther;
  storage.setItem('cartray.cart.v1',cartBytes);storage.setItem('cartray.checkout-attempt.v1',frozen);
  return {state:'confirmed'};
 }});
 let adapter=await createAdapter(limited);await adapter.returnState();
 assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);
 assert.equal(storage.getItem('cartray.checkout-attempt.v1'),frozen);
 globalThis.location={search:'',pathname:'/cart/'};adapter=await createAdapter(limited);
 assert.equal(adapter.attemptPending,true);assert.equal(adapter.state.permission,false);
 assert.equal(adapter.quantity('ACORN-KIT',1),false);assert.equal(adapter.add('SECOND'),false);
 assert.equal(storage.getItem('cartray.cart.v1'),cartBytes);
 assert.equal(storage.getItem('cartray.checkout-attempt.v1'),frozen);
});

