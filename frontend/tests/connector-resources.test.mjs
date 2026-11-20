import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { ref, reactive, computed } from 'vue';
import { canConfigureConnectorResources, connectorResourcePayload } from '../src/connectorResources.js';
import { deliveryForProductType, registrationPayload, saveRegistrationAttachments } from '../src/productRegistration.js';
const source = readFileSync(new URL('../src/ConnectorResourceSettings.vue', import.meta.url), 'utf8');
const product = () => ({ id: 'product-1', enterprise_id: 'enterprise-1', product_type: 'dataset', status: 'draft', versions: [{ id: 'version-1', version_code: 'v1', status: 'active' }, { id: 'version-2', status: 'inactive' }] });
const connectors = [{ id: 'connector-1', status: 'approved', online: false }, { id: 'connector-2', status: 'pending', online: true }];
const form = () => ({ connector_id: 'connector-1', product_version_id: 'version-1', resource_id: 'dataset:1', filename: 'dataset.zip', sha256: 'A'.repeat(64), size: '42', download_url: 'https://provider.example/download', browser_allowed: false });
function harness(resources = []) {
  const calls = [], events = [];
  const props = { product: product(), enterpriseId: 'enterprise-1', disabled: false, api: {
    get: async (...args) => { calls.push(['GET', ...args]); return { data: { items: args[0] === '/ndi/connectors' ? connectors : resources } }; },
    put: async (...args) => { calls.push(['PUT', ...args]); return {}; },
  } };
  const context = vm.createContext({ ref, reactive, computed, defineProps: () => props, defineEmits: () => (...args) => events.push(args), watch: () => {}, onUnmounted: () => {}, connectorResourcePayload });
  vm.runInContext(source.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*;$/gm, '') + '\nglobalThis.session = { load, save, selectVersion, form, approved, versions, error, success, resources };', context);
  return { ...context.session, props, calls, events };
}
test('configuration is scoped to owning enterprise provider and editable dataset states', () => {
  const p = product(), user = { id: 'provider' }, enterprise = { id: 'enterprise-1' };
  assert.equal(canConfigureConnectorResources(p, user, enterprise, true), true);
  assert.equal(canConfigureConnectorResources({ ...p, status: 'rejected' }, user, enterprise, true), true);
  for (const changed of [{ status: 'published' }, { product_type: 'api' }, { enterprise_id: 'other' }]) assert.equal(canConfigureConnectorResources({ ...p, ...changed }, user, enterprise, true), false);
  assert.equal(canConfigureConnectorResources(p, { platform_role: 'super_admin' }, enterprise, true), false);
  assert.equal(canConfigureConnectorResources(p, user, enterprise, false), false);
});
test('binding validates approved connector and persisted active version and sends explicit payload', () => {
  const payload = connectorResourcePayload(form(), product().versions, connectors);
  assert.deepEqual(payload, { product_version_id: 'version-1', resource_id: 'dataset:1', filename: 'dataset.zip', sha256: 'a'.repeat(64), size: 42, download_url: 'https://provider.example/download', browser_allowed: false });
  for (const change of [{ connector_id: 'connector-2' }, { product_version_id: 'version-2' }, { product_version_id: '' }, { sha256: 'bad' }, { size: 0 }, { size: 1.5 }, { filename: '../data.zip' }, { download_url: 'http://provider.example/file' }, { download_url: 'https://provider.example/file?token=secret' }]) assert.throws(() => connectorResourcePayload({ ...form(), ...change }, product().versions, connectors));
});
test('existing resource is loaded in enterprise scope and promotes connector delivery', async () => {
  const h = harness([{ ...form(), version_id: 'version-1' }]); await h.load();
  assert.equal(h.calls[0][1], '/ndi/connectors'); assert.equal(h.calls[0][2].params.enterprise_id, 'enterprise-1');
  assert.equal(h.calls[1][1], '/products/product-1/connector-resources');
  assert.equal(h.form.filename, 'dataset.zip'); assert.equal(h.approved.value.length, 1); assert.equal(h.versions.value.length, 1);
  assert.equal(h.events[0][0], 'bound');
});
test('file draft without uploads binds directly, updates method via event and exposes failures', async () => {
  const h = harness(); await h.load(); Object.assign(h.form, form()); await h.save();
  assert.equal(h.calls[2][0], 'PUT'); assert.equal(h.calls[2][1], '/ndi/connectors/connector-1/resources'); assert.equal(h.calls[2][2].product_version_id, 'version-1');
  assert.ok(h.events.some(event => event[0] === 'bound')); assert.match(h.success.value, /已保存/);
  h.props.api.put = async () => { throw { response: { status: 409 } }; }; await h.save(); assert.match(h.error.value, /当前产品不可绑定/);
  h.props.api.get = async () => { throw Error('secret-url'); }; await h.load(); assert.equal(h.error.value.includes('secret-url'), false); assert.match(h.error.value, /加载失败/);
});
test('bound dataset stays connector_download across mapping, persistence and attachment save', async () => {
  assert.equal(deliveryForProductType('dataset', 'connector_download'), 'connector_download');
  assert.equal(deliveryForProductType('dataset'), 'file'); assert.equal(deliveryForProductType('api', 'connector_download'), 'api');
  const f = { ...product(), delivery_method: 'connector_download', versions: [{ ...product().versions[0], fileUpload: {} }] };
  assert.equal(registrationPayload(f).delivery_method, 'connector_download');
  await saveRegistrationAttachments({ post: () => assert.fail('bound dataset must not upload product data') }, f, f.id);
  const consoleSource = readFileSync(new URL('../src/ConsoleApp.vue', import.meta.url), 'utf8');
  assert.match(consoleSource, /v-if="productForm.delivery_method === 'file'" class="version-description"/);
  assert.match(consoleSource, /@bound="productForm.delivery_method = 'connector_download'"/);
});
