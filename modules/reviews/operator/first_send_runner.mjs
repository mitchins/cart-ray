/** Local exact-order TEST grant only; reuse the registered handler, never provider-specific send code. */
import {createHash, createPublicKey, verify} from 'node:crypto';
import {closeSync, constants, fstatSync, fsyncSync, openSync, readFileSync, writeSync} from 'node:fs';
import {isAbsolute} from 'node:path';
import {pathToFileURL} from 'node:url';

const hash = value => createHash('sha256').update(value).digest('hex');
const requireGrant = condition => {if (!condition) throw new Error('exact-order TEST grant rejected');};

async function retainedHandler(value) {
  requireGrant(typeof value?.path === 'string' && isAbsolute(value.path) && /^[a-f0-9]{64}$/.test(value.sha256));
  const fd=openSync(value.path,constants.O_RDONLY | constants.O_NOFOLLOW);
  let bytes;
  try {
    const info=fstatSync(fd);
    requireGrant(info.isFile() && info.size > 0 && info.size <= 1048576);
    bytes=readFileSync(fd);
    requireGrant(bytes.length <= 1048576 && hash(bytes) === value.sha256);
  } finally {closeSync(fd);}
  // Import exactly the verified immutable bundle bytes, never the latest checkout's source or a re-opened path.
  const module=await import('data:text/javascript;base64,'+bytes.toString('base64'));
  requireGrant(typeof module.handle === 'function');
  return module.handle;
}

export async function run(input, fetcher = fetch) {
  if (input.phase === 'verify') {
    const key = createPublicKey({key:Buffer.from(input.public_key, 'base64'), format:'der', type:'spki'});
    requireGrant(key.asymmetricKeyType === 'ed25519');
    return {verified:verify(null, Buffer.from(input.payload, 'base64'), key, Buffer.from(input.signature, 'base64'))};
  }
  const {phase, env, grant, envelope} = input;
  requireGrant(['evidence','send'].includes(phase) && env?.ENVIRONMENT === 'test' && env.DELIVERY_MODE === 'disabled');
  requireGrant(grant?.schema === 1 && /^[a-f0-9]{32}$/.test(grant.operation_id)
    && grant.environment === 'test' && grant.merchant === env.MERCHANT_ID
    && /^cr_[a-f0-9]{32}$/.test(grant.order_id) && /^cs_test_[A-Za-z0-9_]+$/.test(grant.session_id)
    && /^[a-f0-9]{64}$/.test(grant.purchaser_sha256));
  requireGrant(envelope?.type === 'order_confirmation' && envelope.environment === 'test'
    && envelope.merchant === grant.merchant && envelope.order_id === grant.order_id && envelope.session_id === grant.session_id
    && Object.keys(envelope).sort((left,right)=>left.localeCompare(right,'en')).join(',')
      === 'access_url,environment,items,merchant,order_id,session_id,type'
    && hash(JSON.stringify(envelope.items)) === grant.items_sha256);
  let appendEvent;
  if (phase === 'send') {
    requireGrant(fstatSync(process.stdout.fd).isFIFO());
    const journal=input.journal;
    requireGrant(Number.isSafeInteger(journal?.fd) && journal.fd > 2
      && journal.operation_id === grant.operation_id && journal.order_id === grant.order_id);
    const info=fstatSync(journal.fd);
    requireGrant(info.isFile() && (info.mode & 0o777) === 0o600);
    // Inherited descriptor only: never open an arbitrary caller-supplied journal path.
    appendEvent=(event, fields={})=>{
      const raw=Buffer.from(JSON.stringify({schema:'cartray-first-send-order-v1', event,
        operation_id:grant.operation_id, environment:'test', merchant:grant.merchant,
        order_id:grant.order_id, provider:env.EMAIL_PROVIDER ?? 'smtp2go',
        observed_at:Math.floor(Date.now()/1000), delivered:false, ...fields})+'\n');
      requireGrant(writeSync(journal.fd,raw) === raw.length);
      fsyncSync(journal.fd);
    };
  }
  let sends = 0;
  const handle=await retainedHandler(input.handler);
  const guardedFetch = async (url, options = {}) => {
    const method = options.method || 'GET';
    const stripe = url === 'https://api.stripe.com/v1/account'
      || url === `https://api.stripe.com/v1/checkout/sessions/${grant.session_id}`;
    const provider = (env.EMAIL_PROVIDER ?? 'smtp2go') === 'cloudflare'
      ? `https://api.cloudflare.com/client/v4/accounts/${env.CLOUDFLARE_EMAIL_ACCOUNT_ID}/email/sending/send`
      : 'https://api.smtp2go.com/v3/email/send';
    requireGrant((stripe && method === 'GET') || (phase === 'send' && url === provider && method === 'POST' && sends++ === 0));
    if (url === provider) {
      requireGrant(fstatSync(process.stdout.fd).isFIFO());
      const message = JSON.parse(options.body);
      const recipients = Array.isArray(message.to) ? message.to : [message.to];
      requireGrant(recipients.length === 1 && typeof recipients[0] === 'string'
        && hash(recipients[0].toLowerCase()) === grant.purchaser_sha256);
      appendEvent('provider_attempt_started');
    }
    const response = await fetcher(url, {...options, redirect:'error'});
    if (stripe && url.includes('/checkout/sessions/')) {
      const session = await response.clone().json();
      requireGrant(typeof session.customer_details?.email === 'string'
        && hash(session.customer_details.email.toLowerCase()) === grant.purchaser_sha256);
    }
    return response;
  };
  const body = {...envelope, type:phase === 'evidence' ? 'recipient_evidence' : 'order_confirmation'};
  // This local scope does not alter hosted bindings or enable a global sender.
  const local = {...env, DELIVERY_MODE:phase === 'send' ? 'test' : 'disabled'};
  const response = await handle(new Request('https://first-send.internal/', {method:'POST',
    headers:{Authorization:`Bearer ${env.HANDLER_TOKEN}`}, body:JSON.stringify(body)}), local, guardedFetch);
  requireGrant(response.status === 200);
  const result = await response.json();
  if (phase === 'evidence') {
    requireGrant(typeof result.email === 'string' && hash(result.email.toLowerCase()) === grant.purchaser_sha256);
    return {purchaser_sha256:grant.purchaser_sha256};
  }
  requireGrant(sends === 1 && typeof result.provider_reference === 'string'
    && Array.from(result.provider_reference).length > 0 && Array.from(result.provider_reference).length <= 256);
  appendEvent('provider_accepted', {provider_reference:result.provider_reference});
  return {accepted:true, provider_reference:result.provider_reference};
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const chunks=[]; let length=0;
    for await (const chunk of process.stdin) {
      length += chunk.length;
      requireGrant(length <= 262144); chunks.push(chunk);
    }
    process.stdout.write(JSON.stringify(await run(JSON.parse(Buffer.concat(chunks).toString('utf8')))));
  } catch {
    process.stderr.write('Exact-order handler failed; inspect native claim; never automatically retry.\n');
    process.exitCode=1;
  }
}
