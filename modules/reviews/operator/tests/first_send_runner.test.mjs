import assert from 'node:assert/strict';
import {execFileSync, spawnSync} from 'node:child_process';
import {createHash, generateKeyPairSync, sign} from 'node:crypto';
import {closeSync, fstatSync, mkdtempSync, openSync, readFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test, {after, afterEach} from 'node:test';
import {fileURLToPath} from 'node:url';
import {run} from '../first_send_runner.mjs';

if (!fstatSync(process.stdout.fd).isFIFO()) {
  test('registered first-send fixtures execute with a captured OS pipe',()=>{
    const child=spawnSync('/bin/bash',['-o','pipefail','-c','"$1" "$2" | cat','first-send-fixtures',
      process.execPath,fileURLToPath(import.meta.url)],{encoding:'utf8',timeout:30000});
    assert.equal(child.status,0,child.stdout+child.stderr);
  });
} else {
const hash = value => createHash('sha256').update(value).digest('hex');
const bundleDirectory=mkdtempSync(join(tmpdir(),'cartray-retained-handler-test-'));
const bundlePath=join(bundleDirectory,'post-purchase.mjs');
const source=fileURLToPath(new URL('../../../post-purchase/transactional-email/worker.mjs',import.meta.url));
const esbuild=process.env.ESBUILD_BINARY || fileURLToPath(new URL('../../../../node_modules/.bin/esbuild',import.meta.url));
execFileSync(esbuild,[source,'--bundle','--format=esm','--outfile='+bundlePath],{stdio:'pipe'});
const handler={path:bundlePath,sha256:hash(readFileSync(bundlePath))};
assert.notEqual(handler.sha256,hash(readFileSync(source)));
after(()=>rmSync(bundleDirectory,{recursive:true}));
const journals=[];
afterEach(()=>{for(const {fd,directory} of journals.splice(0)){closeSync(fd);rmSync(directory,{recursive:true});}});
function fixture(provider='smtp2go') {
  const envelope={type:'order_confirmation',merchant:'merchant-one',environment:'test',order_id:'cr_'+'a'.repeat(32),
    session_id:'cs_test_exact',access_url:null,items:[{product_key:'TEST-ONE',quantity:1,title:'Test item'}]};
  const env={ENVIRONMENT:'test',DELIVERY_MODE:'disabled',HANDLER_TOKEN:'synthetic-token-'.repeat(3),
    MERCHANT_ID:'merchant-one',MERCHANT_NAME:'Merchant',STOREFRONT_ORIGIN:'https://shop.example',
    APPROVED_TEST_RECIPIENT:'test@example.test',APPROVED_TEST_SENDER:'sender@example.test',
    STRIPE_ACCOUNT_ID:'acct_test',STRIPE_API_KEY:'sk_test_synthetic',SMTP2GO_API_KEY:'api-synthetic',
    EMAIL_PROVIDER:provider,CLOUDFLARE_EMAIL_ACCOUNT_ID:'a'.repeat(32),CLOUDFLARE_EMAIL_API_TOKEN:'synthetic-'.repeat(5)};
  const grant={schema:1,operation_id:'a'.repeat(32),environment:'test',merchant:envelope.merchant,order_id:envelope.order_id,
    session_id:envelope.session_id,purchaser_sha256:hash('test@example.test'),items_sha256:hash(JSON.stringify(envelope.items))};
  const calls=[];
  const directory=mkdtempSync(join(tmpdir(),'cartray-first-send-test-'));
  const path=join(directory,'operation.jsonl');
  const fd=openSync(path,'ax+',0o600);journals.push({fd,directory});
  const journal={fd,operation_id:grant.operation_id,order_id:grant.order_id};
  const fetcher=async(url,options)=>{
    calls.push({url,options});assert.equal(options.redirect,'error');
    if(url.endsWith('/account'))return Response.json({id:'acct_test'});
    if(url.includes('/checkout/sessions/'))return Response.json({id:envelope.session_id,livemode:false,mode:'payment',
      status:'complete',payment_status:'paid',amount_total:100,currency:'aud',metadata:{cr_order_id:envelope.order_id},
      customer_details:{email:'test@example.test'}});
    const message=JSON.parse(options.body);
    const last=JSON.parse(readFileSync(path,'utf8').trim().split('\n').at(-1));
    assert.equal(last.event,'provider_attempt_started');
    assert.equal(last.operation_id,grant.operation_id);
    assert.ok((message.text_body ?? message.text).includes(envelope.items[0].title+' × 1'));
    assert.equal(message.to instanceof Array?message.to[0]:message.to,'test@example.test');
    assert.ok(!JSON.stringify(message).includes('List-Unsubscribe'));
    if(provider==='cloudflare')return Response.json({success:true,errors:[],result:{message_id:'provider-fixture',
      delivered:[],queued:['test@example.test'],permanent_bounces:[],suppressed_recipients:[]}});
    return Response.json({data:{succeeded:1,failed:0,email_id:'provider-fixture'}});
  };
  return {env,envelope,grant,journal,path,handler:{...handler},calls,fetcher};
}

for(const provider of ['smtp2go','cloudflare'])test(`same registered handler: evidence then exact ${provider} receipt`,async()=>{
  const f=fixture(provider);
  assert.deepEqual(await run({phase:'evidence',...f},f.fetcher),{purchaser_sha256:f.grant.purchaser_sha256});
  assert.equal(f.calls.length,2);
  assert.deepEqual(await run({phase:'send',...f},f.fetcher),{accepted:true,provider_reference:'provider-fixture'});
  assert.equal(f.calls.length,5);assert.equal(f.env.DELIVERY_MODE,'disabled');
  assert.equal(f.calls.filter(x=>x.options.method==='POST').length,1);
  const events=readFileSync(f.path,'utf8').trim().split('\n').map(JSON.parse);
  assert.deepEqual(events.map(e=>e.event),['provider_attempt_started','provider_accepted']);
  assert.equal(events[1].provider_reference,'provider-fixture');
});

for(const mutation of ['order','purchaser','reviews','mode','policy','title'])test(`rejects ${mutation} before provider send`,async()=>{
  const f=fixture();
  if(mutation==='order')f.grant.order_id='cr_'+'b'.repeat(32);
  if(mutation==='purchaser')f.grant.purchaser_sha256=hash('someone@example.test');
  if(mutation==='reviews')f.envelope.reviews={url:'https://shop.example/reviews'};
  if(mutation==='mode')f.env.DELIVERY_MODE='test';
  if(mutation==='policy')f.env.APPROVED_TEST_RECIPIENT='outside@example.test';
  if(mutation==='title')f.envelope.items[0].title='Unapproved changed title';
  await assert.rejects(()=>run({phase:'send',...f},f.fetcher));
  assert.equal(f.calls.filter(x=>x.options.method==='POST').length,0);
});

test('provider accepted but unreadable response is not retried',async()=>{
  const f=fixture();let posts=0;
  await assert.rejects(()=>run({phase:'send',...f},async(url,options)=>{
    if(options.method==='POST'){posts++;return new Response('invalid json');}
    return f.fetcher(url,options);
  }));
  assert.equal(posts,1);
  const events=readFileSync(f.path,'utf8').trim().split('\n').map(JSON.parse);
  assert.deepEqual(events.map(e=>e.event),['provider_attempt_started']);
});

test('provider transport timeout retains an attempt without acceptance or retry',async()=>{
  const f=fixture();let posts=0;
  await assert.rejects(()=>run({phase:'send',...f},async(url,options)=>{
    if(options.method==='POST'){posts++;throw new Error('synthetic timeout before acknowledgement');}
    return f.fetcher(url,options);
  }));
  assert.equal(posts,1);
  assert.deepEqual(readFileSync(f.path,'utf8').trim().split('\n').map(JSON.parse).map(e=>e.event),
    ['provider_attempt_started']);
});

for(const provider of ['smtp2go','cloudflare'])test(`oversized ${provider} acknowledgement stays unknown after one POST`,async()=>{
  const f=fixture(provider);let posts=0;
  await assert.rejects(()=>run({phase:'send',...f},async(url,options)=>{
    if(options.method!=='POST')return f.fetcher(url,options);
    posts++;
    return Response.json(provider==='smtp2go'?{data:{succeeded:1,failed:0,email_id:'x'.repeat(257)}}:
      {success:true,errors:[],result:{message_id:'x'.repeat(257),delivered:[],queued:['test@example.test'],
        permanent_bounces:[],suppressed_recipients:[]}});
  }));
  assert.equal(posts,1);
  assert.deepEqual(readFileSync(f.path,'utf8').trim().split('\n').map(JSON.parse).map(e=>e.event),
    ['provider_attempt_started']);
});

test('stdout redirected to a regular file rejects the real runner before any side effect',()=>{
  const f=fixture();const output=join(journals.at(-1).directory,'stdout.txt');
  const fd=openSync(output,'wx',0o600);
  try {
    const input={phase:'send',...f,journal:{...f.journal,fd:3}};
    const child=spawnSync(process.execPath,[fileURLToPath(new URL('../first_send_runner.mjs',import.meta.url))],
      {input:JSON.stringify(input),encoding:'utf8',stdio:['pipe',fd,'pipe',f.journal.fd],timeout:10000});
    assert.equal(child.status,1);
    assert.equal(readFileSync(output,'utf8'),'');
    assert.equal(readFileSync(f.path,'utf8'),'');
  } finally {closeSync(fd);}
});

test('Unicode receipt titles verify through the retained registered bundle; changed title rejects',async()=>{
  const f=fixture();f.envelope.items[0].title='Équipe – Révision';
  f.grant.items_sha256=hash(JSON.stringify(f.envelope.items));
  assert.deepEqual(await run({phase:'evidence',...f},f.fetcher),{purchaser_sha256:f.grant.purchaser_sha256});
  const changed=structuredClone(f.envelope);changed.items[0].title+=' changed';
  const calls=f.calls.length;
  await assert.rejects(()=>run({phase:'evidence',...f,envelope:changed},f.fetcher));
  assert.equal(f.calls.length,calls);
  assert.equal((await run({phase:'send',...f},f.fetcher)).accepted,true);
});

test('retained bundle pin is enforced without importing current source',async()=>{
  const f=fixture();
  await assert.rejects(()=>run({phase:'evidence',...f,handler:{...handler,sha256:'0'.repeat(64)}},f.fetcher));
  assert.equal(f.calls.length,0);
});

test('native projection signature verifier adapter uses Ed25519 and rejects altered payload',async()=>{
  const {publicKey,privateKey}=generateKeyPairSync('ed25519');const payload=Buffer.from('synthetic projection');
  const input={phase:'verify',public_key:publicKey.export({format:'der',type:'spki'}).toString('base64'),
    payload:payload.toString('base64'),signature:sign(null,payload,privateKey).toString('base64')};
  assert.deepEqual(await run(input),{verified:true});
  assert.deepEqual(await run({...input,payload:Buffer.from('changed').toString('base64')}),{verified:false});
});
}
