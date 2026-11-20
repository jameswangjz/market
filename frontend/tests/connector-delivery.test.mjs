import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { ref } from 'vue';
import { isConnectorOrder, submitConnectorGrant } from '../src/connectorDelivery.js';

const source = readFileSync(new URL('../src/ConnectorDelivery.vue', import.meta.url), 'utf8');
function harness(data, fail = false) {
  const calls = [], events = [];
  const props = { orderId: 'order/1', api: {
    get: async url => { calls.push(['GET', url]); if (fail) throw { response: { status: 503, data: 'secret' } }; return { data }; },
    post: async (url, body) => { calls.push(['POST', url, body]); if (fail) throw { response: { status: 403 } }; return { data: {} }; },
  } };
  const context = vm.createContext({ ref, defineProps: () => props, defineEmits: () => (...args) => events.push(args), watch: () => {}, onUnmounted: () => {}, submitConnectorGrant });
  vm.runInContext(source.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*;$/gm, '') + '\nglobalThis.session = { load, act, delivery, password, error, busy };', context);
  return { ...context.session, calls, events, props };
}
const data = () => ({ status: 'awaiting_contract', contract: { sha256: 'contract-hash' }, can_sign: true, can_download: false, can_confirm: false, receipt: null });

test('connector snapshot controls entry without misclassifying other orders', () => {
  assert.equal(isConnectorOrder({ delivery_method_snapshot: 'connector_download', delivery_method: 'file' }), true);
  assert.equal(isConnectorOrder({ delivery_method: 'connector_download' }), true);
  assert.equal(isConnectorOrder({ delivery_method_snapshot: 'file', delivery_method: 'connector_download' }), false);
  assert.equal(isConnectorOrder(null), false);
});
test('sign sends current hash and password then reloads and clears password', async () => {
  const h = harness(data()); await h.load(); h.password.value = 'private-password'; await h.act('sign');
  assert.equal(h.calls[1][1], '/orders/order%2F1/connector-contract/sign');
  assert.equal(JSON.stringify(h.calls[1][2]), JSON.stringify({ contract_sha256: 'contract-hash', password: 'private-password' }));
  assert.equal(h.calls[2][0], 'GET'); assert.equal(h.password.value, '');
});
test('confirm binds receipt and emits parent refresh when reload is completed', async () => {
  const d = { ...data(), can_confirm: true, receipt: { id: 'receipt-1' } };
  const h = harness(d); await h.load(); d.status = 'completed'; await h.act('confirm');
  assert.equal(h.calls[1][1], '/orders/order%2F1/connector-delivery/confirm');
  assert.equal(h.calls[1][2].receipt_id, 'receipt-1'); assert.equal(h.events[0][0], 'completed');
});
test('unavailable actions do not issue requests and GET failures are visible', async () => {
  const h = harness({ ...data(), can_sign: false }); await h.load(); await h.act('sign'); await h.act('grant'); await h.act('confirm'); assert.equal(h.calls.length, 1);
  const failed = harness(data(), true); await failed.load(); assert.match(failed.error.value, /请求失败/); assert.equal(failed.delivery.value, null);
});
test('POST failures are visible without echoing secrets', async () => {
  const h = harness(data()); await h.load(); h.password.value = 'secret'; h.props.api.post = async () => { throw { response: { status: 403, data: 'secret' } }; };
  await h.act('sign'); assert.match(h.error.value, /密码验证失败/); assert.equal(h.error.value.includes('secret'), false); assert.equal(h.busy.value, false);
});
function fakeDocument(throws = false) {
  const elements = [];
  return { elements, body: { appendChild: el => { el.attached = true; } }, createElement: tag => {
    const el = { tag, appendChild: child => { el.child = child; }, remove: () => { el.removed = true; }, submit: () => {
      el.submittedValue = el.child.value;
      if (throws) throw new Error('submit failed');
    } }; elements.push(el); return el;
  } };
}
test('grant uses transient HTTPS POST body, new tab, and noreferrer', () => {
  const doc = fakeDocument(); submitConnectorGrant({ download_url: 'https://connector.example/download', grant: 'private-grant' }, doc);
  const form = doc.elements[0]; assert.equal(form.method, 'POST'); assert.equal(form.target, '_blank'); assert.equal(form.rel, 'noopener noreferrer');
  assert.equal(form.action, 'https://connector.example/download'); assert.equal(form.child.name, 'grant'); assert.equal(form.submittedValue, 'private-grant'); assert.equal(form.child.value, ''); assert.equal(form.removed, true);
});
test('grant rejects unsafe URLs and cleans form even if submission fails', () => {
  for (const download_url of ['http://connector.example/download', 'javascript:alert(1)', 'https://user:pass@connector.example/download', 'https://connector.example/download?token=secret', 'https://connector.example/download#secret']) {
    assert.throws(() => submitConnectorGrant({ download_url, grant: 'secret' }, fakeDocument()));
  }
  const doc = fakeDocument(true); assert.throws(() => submitConnectorGrant({ download_url: 'https://connector.example/download', grant: 'secret' }, doc));
  assert.equal(doc.elements[0].removed, true); assert.equal(doc.elements[1].value, '');
});
