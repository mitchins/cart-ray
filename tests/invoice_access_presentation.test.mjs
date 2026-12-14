import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../src/cartray/order_access_presentation.py', import.meta.url), 'utf8');
const script = source.match(/<script>([\s\S]*?)<\/script>/)[1];
const css = source.match(/ORDER_ACCESS_CSS = """([\s\S]*?)"""/)[1];
const token = 'A'.repeat(43);

// Other native-page DOM fixtures are private to their test modules.
class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.dataset = {}; this.attributes = {}; this.listeners = {};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
}

function descendants(node) {
  return [node, ...node.children.flatMap(descendants)];
}

async function render(invoice, { hash = `#token=${token}`, reject = false } = {}) {
  const content = new Element('section'), requests = [];
  const data = { items: [{ title: 'Purchased guide', quantity: 1,
    resources: [{ name: 'Guide.pdf', index: '0.0', available: true }] }] };
  if (invoice !== undefined) data.invoice = invoice;
  vm.runInNewContext(script, {
    document: { getElementById: id => { assert.equal(id, 'content'); return content; },
      createElement: tag => new Element(tag) },
    location: { hash, pathname: '/order-access' }, URLSearchParams, AbortSignal,
    fetch: async (url, options) => {
      requests.push({ url, options });
      if (reject) throw new Error('provider unavailable');
      return { ok: true, json: async () => data };
    },
  });
  await new Promise(setImmediate);
  return { content, nodes: descendants(content), requests };
}

test('available invoice uses an authenticated same-origin POST form, not a PDF link', async () => {
  const { content, nodes, requests } = await render({ state: 'available', url: 'https://evil.test/ignored.pdf' });
  assert.equal(content.dataset.crState, 'ready');
  const form = nodes.find(node => node.tag === 'form' && node.children.some(child => child.value === 'invoice'));
  assert.ok(form);
  assert.equal(form.method, 'post');
  assert.equal(form.action, '/order-access');
  assert.deepEqual(form.children.filter(node => node.tag === 'input').map(node => [node.type, node.name, node.value]),
    [['hidden', 'token', token], ['hidden', 'resource', 'invoice']]);
  const button = form.children.find(node => node.tag === 'button');
  assert.equal(button.type, 'submit');
  assert.equal(button.textContent, 'Download invoice');
  assert.equal(button.dataset.crAction, 'open-invoice');
  assert.equal(button.className, 'cr-button cr-button--secondary');
  assert.ok(nodes.some(node => node.dataset.crAction === 'open-resource'));
  assert.ok(nodes.every(node => !node.href && !String(node.action ?? '').includes('evil.test')));
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, '/order-access');
  assert.equal(requests[0].options.method, 'POST');
  assert.equal(requests[0].options.credentials, 'omit');
  assert.equal(requests[0].options.cache, 'no-store');
  assert.deepEqual(JSON.parse(requests[0].options.body), { token });
});

for (const invoice of [undefined, null, { state: 'pending' }, { state: 'unavailable' }]) {
  test(`missing or pending invoice preserves purchased resources: ${JSON.stringify(invoice)}`, async () => {
    const { content, nodes } = await render(invoice);
    assert.equal(content.dataset.crState, 'ready');
    assert.equal(content.attributes['aria-busy'], 'false');
    assert.ok(nodes.some(node => node.dataset.crAction === 'open-resource'));
    assert.ok(!nodes.some(node => node.dataset.crAction === 'open-invoice'));
    assert.equal(nodes.some(node => String(node.textContent).includes('invoice is being prepared')),
      invoice?.state === 'pending');
    assert.equal(nodes.some(node => String(node.textContent).includes('invoice is temporarily unavailable')),
      invoice?.state === 'unavailable');
    if (invoice?.state === 'pending') {
      assert.ok(nodes.some(node => node.textContent === 'Your invoice is being prepared. Refresh this page shortly.'));
    }
    if (invoice?.state === 'unavailable') {
      assert.ok(nodes.some(node => node.textContent ===
        'Your invoice is temporarily unavailable. Refresh this page or contact the store.'));
    }
  });
}

test('invoice action inherits the 48px shared button target and secondary styling', () => {
  assert.match(css, /\.cr-button\{[^}]*min-height:48px/s);
  assert.match(css, /\.cr-button--secondary\{[^}]*background:white/);
});

test('malformed capability cannot fetch or render invoice controls', async () => {
  const { content, nodes, requests } = await render({ state: 'available' }, { hash: '#token=invalid' });
  assert.equal(content.dataset.crState, 'invalid');
  assert.equal(requests.length, 0);
  assert.ok(!nodes.some(node => node.tag === 'form'));
});

test('failed listing renders retry rather than an unauthenticated invoice link', async () => {
  const { content, nodes } = await render({ state: 'available' }, { reject: true });
  assert.equal(content.dataset.crState, 'unavailable');
  assert.equal(content.attributes['aria-busy'], 'false');
  assert.ok(nodes.some(node => node.textContent === 'Try again'));
  assert.ok(!nodes.some(node => node.dataset.crAction === 'open-invoice'));
});
