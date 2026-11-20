import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { ref, reactive, computed, compile, createSSRApp } from 'vue';
import { renderToString } from '@vue/server-renderer';
import { connectorAccess, connectorStatus, connectorEnrollmentPayload, downloadConnectorCertificate } from '../src/connectorEnrollment.js';
const user = { id: 'u1', verified_status: 'verified', enterprise_memberships: [{ enterprise_id: 'e1', status: 'active', role: 'enterprise_admin' }] };
const enterprise = { id: 'e1', name: '提供方' };
const csr = '-----BEGIN CERTIFICATE REQUEST-----\nYWJjZA==\n-----END CERTIFICATE REQUEST-----';
const registration = () => ({ name: '连接器', csr_pem: csr, heartbeat_interval_seconds: 15, missed_heartbeat_limit: 3, prior_registration_cleared: true });
const source = readFileSync(new URL('../src/ConnectorEnrollment.vue', import.meta.url), 'utf8');
function harness(operator = false) {
  const calls = [], events = [];
  const props = { user: operator ? { id: 'operator', platform_role: 'platform_operator' } : structuredClone(user), enterprise, businessView: 'provider', api: {
    get: async (...args) => { calls.push(['GET', ...args]); return { data: { items: [{ id: 'c1', enterprise_id: 'e1', name: 'test', status: 'pending_review', online: false }] } }; },
    post: async (...args) => { calls.push(['POST', ...args]); return { data: {} }; },
  } };
  const context = vm.createContext({ ref, reactive, computed, defineProps: () => props, defineEmits: () => (...args) => events.push(args), watch: () => {}, onMounted: () => {}, onUnmounted: () => {}, connectorAccess, connectorStatus, connectorEnrollmentPayload, downloadConnectorCertificate });
  vm.runInContext(source.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*;$/gm, '') + '\nglobalThis.session = { load, register, review, form, items, error, success, reason, busy, readCsr, access };', context);
  return { ...context.session, calls, events, props };
}
test('entry is scoped to current provider enterprise admin or platform operators', () => {
  assert.deepEqual(connectorAccess(user, enterprise), { view: true, register: true, approve: false });
  for (const role of ['super_admin', 'enterprise_admin', 'admin']) assert.equal(connectorAccess({ ...user, enterprise_memberships: [{ enterprise_id: 'e1', status: 'active', role }] }, enterprise).register, true);
  assert.equal(connectorAccess(user, { id: 'other' }).view, false);
  assert.equal(connectorAccess(user, enterprise, 'buyer').view, false);
  for (const changed of [{ is_active: false }, { verified_status: 'pending' }, { enterprise_memberships: [] }, { enterprise_memberships: [{ enterprise_id: 'e1', status: 'disabled', role: 'super_admin' }] }]) assert.equal(connectorAccess({ ...user, ...changed }, enterprise).view, false);
  for (const platform_role of ['super_admin', 'platform_operator']) assert.deepEqual(connectorAccess({ platform_role }, null), { view: true, register: false, approve: true });
  for (const platform_role of ['delivery_monitor', 'quality_reviewer', 'product_manager']) assert.equal(connectorAccess({ platform_role }, enterprise).view, false);
});
test('registration sends explicit enterprise CSR and declaration payload with validated heartbeat settings', () => {
  assert.deepEqual(connectorEnrollmentPayload(registration(), 'e1'), { enterprise_id: 'e1', ...registration() });
  for (const change of [{ csr_pem: '-----BEGIN PRIVATE KEY-----\nsecret' }, { name: '' }, { heartbeat_interval_seconds: 4 }, { heartbeat_interval_seconds: 61 }, { missed_heartbeat_limit: 2 }, { missed_heartbeat_limit: 7 }, { prior_registration_cleared: false }]) assert.throws(() => connectorEnrollmentPayload({ ...registration(), ...change }, 'e1'));
});
test('enterprise list carries enterprise scope and registration refreshes it', async () => {
  const h = harness(); await h.load();
  assert.equal(h.calls[0][1], '/ndi/connectors'); assert.equal(h.calls[0][2].params.enterprise_id, 'e1');
  Object.assign(h.form, registration()); await h.register();
  assert.equal(h.calls[1][1], '/ndi/connectors'); assert.equal(h.calls[1][2].enterprise_id, 'e1'); assert.equal(h.calls[1][2].prior_registration_cleared, true);
  assert.equal(h.calls[2][0], 'GET'); assert.match(h.success.value, /已提交/); assert.equal(h.form.csr_pem, '');
});
test('platform list omits enterprise id and approval and reasoned rejection use explicit endpoints', async () => {
  const h = harness(true); await h.load(); assert.equal('enterprise_id' in h.calls[0][2].params, false);
  const pending = h.items.value[0]; await h.review(pending, 'approve'); assert.equal(h.calls[1][1], '/ndi/connectors/c1/approve');
  const before = h.calls.length; await h.review(pending, 'reject'); assert.equal(h.calls.length, before); assert.match(h.error.value, /驳回原因/);
  h.reason.value = ' 请重新提交 CSR '; await h.review(pending, 'reject'); assert.equal(h.calls.at(-2)[1], '/ndi/connectors/c1/reject'); assert.equal(h.calls.at(-2)[2].reason, '请重新提交 CSR');
  const provider = harness(); await provider.load(); await provider.review(provider.items.value[0], 'approve'); assert.equal(provider.calls.length, 1);
});
test('request failures are visible without exposing server payloads and duplicate submission is blocked', async () => {
  const h = harness(); Object.assign(h.form, registration());
  h.props.api.post = async () => { throw { response: { status: 422, data: 'private-key-secret' } }; };
  await h.register(); assert.match(h.error.value, /CSR/); assert.equal(h.error.value.includes('private-key-secret'), false); assert.equal(h.busy.value, false);
  h.props.api.get = async () => { throw { response: { status: 403 } }; }; await h.load(); assert.match(h.error.value, /无权/);
  h.busy.value = true; h.props.api.post = () => assert.fail('must not double submit'); await h.register();
});
test('CSR file import populates textarea and oversized file is rejected', async () => {
  const h = harness(); const target = { files: [{ size: csr.length, text: async () => csr }], value: 'file' }; await h.readCsr({ target }); assert.equal(h.form.csr_pem, csr); assert.equal(target.value, '');
  await h.readCsr({ target: { files: [{ size: 9000 }], value: 'file' } }); assert.match(h.error.value, /8KB/);
});
test('certificate downloads with authenticated axios blob and enterprise query, never bearer in URL', async () => {
  let request, clicked = false, removed = false;
  const api = { get: async (...args) => { request = args; return { data: new Blob(['certificate']) }; } };
  const link = { click: () => { clicked = true; }, remove: () => { removed = true; } };
  await downloadConnectorCertificate(api, 'connector-uuid', 'e1', { body: { appendChild: () => {} }, createElement: () => link }, { createObjectURL: () => 'blob:certificate', revokeObjectURL: () => {} });
  assert.equal(request[0], '/ndi/connectors/connector-uuid/certificate'); assert.deepEqual(request[1], { params: { enterprise_id: 'e1' }, responseType: 'blob' });
  assert.equal(link.href, 'blob:certificate'); assert.equal(link.download, 'connector-uuid.pem'); assert.equal(clicked && removed, true);
});
test('real modal renders Chinese statuses and separates provider and platform actions', async () => {
  const template = source.slice(source.indexOf('<template>') + '<template>'.length, source.lastIndexOf('</template>'));
  const render = compile(template);
  const base = { error: '', success: '', form: registration(), busy: false, loading: false, offset: 0, rejectId: '', reason: '', enterprise, connectorStatus, date: () => '-', load: () => {}, page: () => {}, keydown: () => {}, close: () => {}, readCsr: () => {}, register: () => {}, review: () => {}, certificate: () => {}, items: [{ id: 'c1', name: '<provider>', status: 'approved', online: true }] };
  const provider = await renderToString(createSSRApp({ setup: () => ({ ...base, access: { register: true, approve: false } }), render }));
  assert.match(provider, /提交注册申请/); assert.match(provider, /下载证书/); assert.match(provider, /已批准/); assert.match(provider, /&lt;provider&gt;/); assert.doesNotMatch(provider, /批准并签发证书/);
  const platform = await renderToString(createSSRApp({ setup: () => ({ ...base, access: { register: false, approve: true }, items: [{ id: 'c1', status: 'pending_review' }] }), render }));
  assert.match(platform, /批准并签发证书/); assert.match(platform, /待审核/); assert.doesNotMatch(platform, /提交注册申请|下载证书/);
  const app = readFileSync(new URL('../src/ConsoleApp.vue', import.meta.url), 'utf8'); assert.match(app, /@click="showConnectorEnrollment = true">接入连接器/);
});
