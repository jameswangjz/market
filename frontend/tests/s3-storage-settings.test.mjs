import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { reactive, ref, computed, watch, nextTick } from 'vue';
const source = readFileSync(new URL('../src/S3StorageSettings.vue', import.meta.url), 'utf8');
const legacy = { provider: 'minio', endpoint: 'storage.example.com:9000', secure: true, region: '', bucket: 'files', ca_pem: 'PRIVATE CA', credentials_configured: true };
function harness(data = legacy) {
  const calls = [];
  const api = { post: async (path, body) => { calls.push([path, body]); return { data: { ok: true } }; }, patch: async (path, body) => { calls.push([path, body]); return { data: { ...data, ...body } }; } };
  const script = source.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*;\n/gm, '');
  const h = new Function('reactive', 'ref', 'computed', 'watch', 'defineProps', 'onMounted', `${script}; return {form, reset, payload, submit, error, testDialog};`)(reactive, ref, computed, watch, () => ({ api }), () => {});
  h.reset(data);
  return { ...h, calls };
}
test('legacy defaults preserve CA and stored credentials', () => {
  const h = harness(), body = h.payload();
  assert.equal(body.addressing_style, 'path');
  assert.equal(body.verify_tls, true);
  assert.equal(body.ca_pem, 'PRIVATE CA');
  assert.equal('access_key' in body, false);
});
test('H3C test and save normalize a legacy bucket domain to a service endpoint', async () => {
  const h = harness({ ...legacy, provider: 'h3c', region: 'r', endpoint: 'gzlsjj.tdbn.object.com:8083', bucket: 'gzlsjj', addressing_style: 'bucket_domain', verify_tls: false });
  await h.submit('test');
  await h.submit('save');
  assert.equal(h.calls.length, 2);
  assert.deepEqual(h.calls.map(c => c[0]), ['/admin/settings/s3-storage/test', '/admin/settings/s3-storage']);
  for (const [, body] of h.calls) {
    assert.equal(body.secure, true);
    assert.equal(body.verify_tls, false);
    assert.equal(body.addressing_style, 'virtual');
    assert.equal(body.endpoint, 'tdbn.object.com:8083');
    assert.equal(body.bucket, 'gzlsjj');
    assert.equal(body.ca_pem, '');
    assert.equal(body.auto_create_bucket, false);
    assert.equal('access_key' in body, false);
  }
  assert.match(source, /:disabled="!form.secure \|\| !form.verify_tls"/);
});
test('switching provider resets H3C-only options', async () => {
  const h = harness({ ...legacy, provider: 'h3c', region: 'r', addressing_style: 'bucket_domain', verify_tls: false });
  h.form.provider = 'minio';
  await nextTick();
  assert.equal(h.form.addressing_style, 'path');
  assert.equal(h.form.verify_tls, true);
  assert.throws(() => h.payload(), /Access Key/);
});
test('external MinIO retains the pre-created bucket policy', () => {
  const h = harness({ ...legacy, auto_create_bucket: false });
  assert.equal(h.payload().auto_create_bucket, false);
});
test('test and save retain cross-field validation and reject unsupported combinations', async () => {
  for (const change of [{ addressing_style: 'bucket_domain' }, { verify_tls: false }, { addressing_style: 'invalid' }, { endpoint: 'https://host' }, { bucket: '' }, { access_key: 'only' }, { provider: 'h3c', region: '' }, { endpoint: 'changed.example.com' }]) {
    for (const action of ['test', 'save']) {
      const h = harness();
      Object.assign(h.form, change);
      await h.submit(action);
      assert.equal(h.calls.length, 0);
      assert.ok(action === 'test' ? h.testDialog.value : h.error.value);
    }
  }
});
