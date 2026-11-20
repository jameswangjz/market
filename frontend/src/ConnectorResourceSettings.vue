<script setup>
import { computed, onUnmounted, reactive, ref, watch } from 'vue';
import { connectorResourcePayload } from './connectorResources.js';
const props = defineProps({ api: { type: Object, required: true }, product: { type: Object, required: true }, enterpriseId: { type: String, required: true }, disabled: Boolean });
const emit = defineEmits(['bound', 'busy']);
const connectors = ref([]), resources = ref([]), loading = ref(false), saving = ref(false), error = ref(''), success = ref('');
const form = reactive({ connector_id: '', product_version_id: '', resource_id: '', filename: '', sha256: '', size: '', download_url: '', browser_allowed: false });
const versions = computed(() => props.product.versions.filter(version => version.id && version.status === 'active'));
const approved = computed(() => connectors.value.filter(connector => connector.status === 'approved'));
let generation = 0;
function selectVersion() {
  const existing = resources.value.find(item => item.version_id === form.product_version_id);
  Object.assign(form, { connector_id: existing?.connector_id || '', resource_id: existing?.resource_id || '', filename: existing?.filename || '', sha256: existing?.sha256 || '', size: existing?.size ?? '', download_url: existing?.download_url || '', browser_allowed: existing?.browser_allowed === true });
}
async function load() {
  const request = ++generation;
  loading.value = true; error.value = ''; success.value = '';
  try {
    const [connectorResponse, resourceResponse] = await Promise.all([
      props.api.get('/ndi/connectors', { params: { enterprise_id: props.enterpriseId } }),
      props.api.get(`/products/${encodeURIComponent(props.product.id)}/connector-resources`),
    ]);
    if (request !== generation) return;
    connectors.value = connectorResponse.data.items || [];
    resources.value = resourceResponse.data.items || [];
    if (resources.value.length) emit('bound');
    form.product_version_id = versions.value.find(version => resources.value.some(item => item.version_id === version.id))?.id || versions.value[0]?.id || '';
    selectVersion();
  } catch { if (request === generation) error.value = '连接器配置加载失败，请重试'; }
  finally { if (request === generation) loading.value = false; }
}
async function save() {
  if (loading.value || saving.value || props.disabled) return;
  error.value = ''; success.value = '';
  let payload;
  try { payload = connectorResourcePayload(form, versions.value, connectors.value); }
  catch (cause) { error.value = cause.message; return; }
  saving.value = true; emit('busy', true);
  const request = generation;
  try {
    await props.api.put(`/ndi/connectors/${encodeURIComponent(form.connector_id)}/resources`, payload);
    if (request !== generation) return;
    resources.value = [...resources.value.filter(item => item.version_id !== payload.product_version_id), { ...payload, version_id: payload.product_version_id, connector_id: form.connector_id }];
    emit('bound'); success.value = '连接器资源绑定已保存，交付方式为连接器交付';
  } catch (cause) {
    if (request === generation) error.value = cause.response?.status === 409 ? '当前产品不可绑定，请检查产品状态、已有订单及已上传的数据文件' : '连接器资源绑定失败，请检查配置后重试';
  } finally { saving.value = false; emit('busy', false); }
}
watch(() => [props.product.id, props.enterpriseId], load, { immediate: true });
onUnmounted(() => { generation++; emit('busy', false); });
</script>

<template>
  <section class="product-file-status" aria-label="连接器交付配置" :aria-busy="loading || saving">
    <div class="form-section-title">连接器交付配置</div>
    <p class="muted">选择已保存的启用数据集版本，绑定连接器中的资源，无需上传版本交付文件。绑定立即保存；已有订单或数据文件的产品可能无法切换。</p>
    <button type="button" class="secondary-btn" :disabled="loading || saving || disabled" @click="load">刷新连接器与绑定</button>
    <p v-if="loading" class="muted" role="status">正在加载连接器配置</p>
    <p v-if="error" class="danger-text" role="alert">{{ error }}</p>
    <p v-if="success" class="muted" role="status">{{ success }}</p>
    <fieldset :disabled="loading || saving || disabled" class="product-fieldset">
      <p v-if="!loading && !approved.length" class="muted">暂无已认证连接器，请先完成企业连接器认证。</p>
      <p v-if="!versions.length" class="muted">暂无已保存的启用版本，请先保存产品版本后重新打开详情。</p>
      <div class="form-grid">
        <label>数据集版本<select v-model="form.product_version_id" @change="selectVersion"><option value="" disabled>请选择启用版本</option><option v-for="version in versions" :key="version.id" :value="version.id">{{ version.version_code }}</option></select></label>
        <label>已认证连接器<select v-model="form.connector_id"><option value="" disabled>请选择连接器</option><option v-for="connector in approved" :key="connector.id" :value="connector.id">{{ connector.name || connector.id }} · {{ connector.online ? '在线' : '离线' }}</option></select></label>
        <label>资源 ID<input v-model="form.resource_id" maxlength="120" /></label>
        <label>文件名<input v-model="form.filename" maxlength="255" placeholder="dataset.zip" /></label>
        <label>SHA256<input v-model="form.sha256" maxlength="64" /></label>
        <label>文件大小（字节）<input v-model="form.size" type="number" min="1" step="1" /></label>
        <label class="wide">HTTPS 下载地址<input v-model="form.download_url" type="url" maxlength="500" autocomplete="off" /><small class="muted">仅提供方配置可见，请勿填写凭据或令牌。</small></label>
        <label><input v-model="form.browser_allowed" type="checkbox" />允许购买方通过浏览器下载</label>
      </div>
      <button type="button" class="secondary-btn" :disabled="!form.product_version_id || !form.connector_id" @click="save">{{ saving ? '正在保存绑定' : '保存连接器资源绑定' }}</button>
    </fieldset>
  </section>
</template>
