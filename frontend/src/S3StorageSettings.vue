<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue';
import { RefreshCw } from 'lucide-vue-next';
import ActionDialog from './ActionDialog.vue';

const props = defineProps({ api: { type: Object, required: true } });
const saved = ref(null);
const form = reactive({ provider: 'minio', endpoint: '', secure: true, addressing_style: 'path', verify_tls: true, region: '', bucket: '', ca_pem: '', auth_mode: 'ak_sk_v4', auto_create_bucket: true, access_key: '', secret_key: '' });
const busy = ref('');
const error = ref('');
const message = ref('');
const testDialog = ref(null);
const canKeepCredentials = computed(() => saved.value?.credentials_configured &&
  form.provider === saved.value.provider && form.endpoint.trim().toLowerCase() === saved.value.endpoint.toLowerCase() && form.secure === saved.value.secure);

watch(() => form.provider, provider => {
  if (provider !== 'h3c') {
    form.addressing_style = 'path';
    form.verify_tls = true;
    form.auto_create_bucket = true;
  } else {
    form.addressing_style = 'virtual';
    form.auto_create_bucket = false;
  }
}, { flush: 'sync' });

function reset(data) {
  const legacyPrefix = `${data.bucket}.`;
  if (data.addressing_style === 'bucket_domain' && data.endpoint.toLowerCase().startsWith(legacyPrefix)) {
    data = { ...data, endpoint: data.endpoint.slice(legacyPrefix.length), addressing_style: 'virtual' };
  }
  saved.value = data;
  Object.assign(form, {
    provider: data.provider, endpoint: data.endpoint, secure: data.secure,
    addressing_style: data.addressing_style ?? 'path', verify_tls: data.verify_tls ?? true,
    region: data.region, bucket: data.bucket, ca_pem: data.ca_pem || '',
    auth_mode: 'ak_sk_v4', auto_create_bucket: data.provider === 'minio' && data.auto_create_bucket !== false,
    access_key: '', secret_key: '',
  });
}

function errorMessage(err) {
  const detail = err.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map(item => item.msg || JSON.stringify(item)).join('，');
  return detail ? JSON.stringify(detail) : '请求失败，请稍后重试';
}

async function load() {
  busy.value = 'load';
  error.value = '';
  message.value = '';
  try {
    const { data } = await props.api.get('/admin/settings/s3-storage');
    reset(data);
  } catch (err) {
    error.value = errorMessage(err);
  } finally {
    busy.value = '';
  }
}

function payload() {
  const endpoint = form.endpoint.trim();
  if (!endpoint || /[\s/\\?#@]/.test(endpoint) || endpoint.includes('://')) throw new Error('Endpoint 请填写主机名或主机名加端口，不含协议和路径');
  if (!form.bucket.trim()) throw new Error('请填写 Bucket');
  if (form.provider === 'h3c' && !form.region.trim()) throw new Error('H3C 必须填写 Region，并使用已创建的 Bucket');
  if (!['path', 'virtual'].includes(form.addressing_style)) throw new Error('请选择有效的寻址方式');
  if (form.addressing_style === 'virtual' && endpoint.toLowerCase().startsWith(`${form.bucket.trim()}.`)) throw new Error('请填写不含桶名前缀的服务 Endpoint');
  if (form.provider !== 'h3c' && !form.verify_tls) throw new Error('仅 H3C 支持关闭 HTTPS 证书验证');
  if (Boolean(form.access_key) !== Boolean(form.secret_key)) throw new Error('Access Key 和 Secret Key 必须同时填写');
  if (!canKeepCredentials.value && (!form.access_key || !form.secret_key)) throw new Error('当前连接需要填写 Access Key 和 Secret Key');
  const result = { provider: form.provider, endpoint, secure: form.secure, addressing_style: form.addressing_style, verify_tls: form.verify_tls, region: form.region.trim(), bucket: form.bucket.trim(), ca_pem: form.secure && form.verify_tls ? form.ca_pem.trim() : '', auth_mode: 'ak_sk_v4', auto_create_bucket: form.provider === 'minio' && form.auto_create_bucket };
  if (form.access_key && form.secret_key) Object.assign(result, { access_key: form.access_key, secret_key: form.secret_key });
  return result;
}

function showTestResult(ok, message) {
  testDialog.value = {
    kind: 'notice',
    title: ok ? '连接测试成功' : '连接测试失败',
    message,
    confirmText: '确定',
  };
}

async function submit(action) {
  if (busy.value) return;
  const testing = action === 'test';
  error.value = '';
  message.value = '';
  let body;
  try {
    body = payload();
  } catch (err) {
    if (testing) showTestResult(false, err.message);
    else error.value = err.message;
    return;
  }
  busy.value = action;
  try {
    if (testing) {
      const { data } = await props.api.post('/admin/settings/s3-storage/test', body);
      showTestResult(data.ok, data.message || '已完成连接测试');
    } else {
      const { data } = await props.api.patch('/admin/settings/s3-storage', body);
      reset(data);
      message.value = 'S3 存储已保存并启用';
    }
  } catch (err) {
    const detail = errorMessage(err);
    if (testing) showTestResult(false, detail);
    else error.value = detail;
  } finally {
    busy.value = '';
  }
}

onMounted(load);
</script>

<template>
  <div class="page-heading">
    <div><div class="eyebrow">平台管理 · S3存储</div><h1>S3存储</h1><p>切换现有 Bucket 前，请先迁移数据并完成最终校验。</p></div>
    <button class="secondary-btn" type="button" :disabled="!!busy" @click="load"><RefreshCw :size="16" />刷新</button>
  </div>
  <section class="panel s3-settings">
    <div class="panel-heading"><h3>存储连接配置</h3><span v-if="saved" class="muted">配置来源 {{ saved.source === 'database' ? '数据库' : '环境变量' }}</span></div>
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>
    <p v-if="message" role="status">{{ message }}</p>
    <p v-if="busy === 'load'" class="muted" role="status">正在读取存储配置…</p>
    <form v-if="saved" @submit.prevent="submit('save')">
      <fieldset :disabled="!!busy">
        <div class="form-grid">
          <label>存储提供商<select v-model="form.provider"><option value="minio">MinIO</option><option value="h3c">新华三 H3C S3</option></select></label>
          <label>服务 Endpoint<input v-model="form.endpoint" required :placeholder="form.provider === 'h3c' ? 'tdbn.object.com:8083' : 's3.example.com:9000'" /></label>
          <label>Region<input v-model="form.region" :required="form.provider === 'h3c'" placeholder="存储服务所在区域" /></label>
          <label>{{ form.provider === "h3c" ? "华三预设私有桶" : "存储桶" }}<input v-model="form.bucket" required placeholder="存储桶名称" /></label>
        </div>
        <label>寻址方式<select v-model="form.addressing_style"><option value="path">路径式寻址</option><option value="virtual">虚拟主机式寻址</option></select></label>
        <p v-if="form.addressing_style === 'virtual'" class="muted">Endpoint 填写服务域名和端口，例如 tdbn.object.com:8083。桶名独立填写，SDK 生成实际对象域名。</p>
        <label v-if="form.provider === 'minio'" class="checkbox-line"><input v-model="form.auto_create_bucket" type="checkbox" />桶不存在时自动创建</label>
        <label class="checkbox-line"><input v-model="form.secure" type="checkbox" />使用 HTTPS</label>
        <p v-if="form.provider === 'h3c'" class="muted">H3C 需使用预先创建的 Bucket，并明确填写 Region。</p>
        <label v-if="form.provider === 'h3c'" class="checkbox-line"><input v-model="form.verify_tls" type="checkbox" :disabled="!form.secure" />验证 HTTPS 证书</label>
        <p v-if="form.provider === 'h3c' && form.secure && !form.verify_tls" class="muted">HTTPS 加密仍然开启，仅跳过服务器证书验证；CA 证书包不会提交。</p>
        <label>CA 证书包（可选 PEM）<textarea v-model="form.ca_pem" :disabled="!form.secure || !form.verify_tls" rows="5" placeholder="自签名或私有 CA 证书包" spellcheck="false" /></label>
        <p class="muted">认证方式 AK/SK S3 Signature V4</p>
        <div class="form-grid">
          <label>Access Key<input v-model="form.access_key" type="password" autocomplete="new-password" :required="!canKeepCredentials || !!form.secret_key" /></label>
          <label>Secret Key<input v-model="form.secret_key" type="password" autocomplete="new-password" :required="!canKeepCredentials || !!form.access_key" /></label>
        </div>
        <p class="muted">{{ canKeepCredentials ? '已配置凭据，AK/SK 同时留空可保留，同时填写可更新。' : '请填写完整 AK/SK，变更提供商、Endpoint 或协议后须重新填写。' }}</p>
        <div class="s3-actions">
          <button class="secondary-btn" type="button" @click="submit('test')">{{ busy === 'test' ? '正在测试…' : '测试连接' }}</button>
          <button class="primary-btn" type="submit">{{ busy === 'save' ? '正在保存…' : '保存并启用' }}</button>
        </div>
      </fieldset>
    </form>
  </section>
  <ActionDialog :dialog="testDialog" @submit="testDialog = null" @cancel="testDialog = null" />
</template>

<style scoped>
.s3-settings fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.s3-settings label:not(.checkbox-line) { display: flex; flex-direction: column; gap: 7px; margin-bottom: 15px; font-size: 12px; font-weight: 600; color: #4e5969; }
.s3-settings input:not([type="checkbox"]), .s3-settings select, .s3-settings textarea { width: 100%; min-width: 0; border: 1px solid #d9dce1; border-radius: 7px; padding: 10px 11px; background: #fff; color: #1d2129; font: inherit; }
.s3-settings textarea { resize: vertical; }
.s3-actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 18px; }
</style>
