<script setup>
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue';
import { connectorAccess, connectorStatus, connectorEnrollmentPayload, downloadConnectorCertificate } from './connectorEnrollment.js';
const props = defineProps({ api: { type: Object, required: true }, user: Object, enterprise: Object, businessView: String });
const emit = defineEmits(['close']);
const access = computed(() => connectorAccess(props.user, props.enterprise, props.businessView));
const items = ref([]), loading = ref(false), busy = ref(false), error = ref(''), success = ref(''), offset = ref(0), rejectId = ref(''), reason = ref(''), panel = ref(null);
const form = reactive({ name: '', csr_pem: '', heartbeat_interval_seconds: 15, missed_heartbeat_limit: 3, prior_registration_cleared: false });
let generation = 0, fileRead = 0, previousFocus;
const message = cause => ({ 401: '登录已失效，请重新登录', 403: '当前账号无权操作此企业连接器', 409: '连接器状态冲突或公钥已注册，请刷新后检查现有申请', 422: '提交信息无效，请检查 CSR 和表单', 503: '连接器签发服务暂不可用，请稍后重试' })[cause.response?.status] || '请求失败，请重试';
const date = value => value && Number.isFinite(new Date(value).getTime()) ? new Date(value).toLocaleString('zh-CN') : '-';
async function load() {
  const request = ++generation; loading.value = true; error.value = ''; items.value = [];
  try {
    if (!access.value.view) return;
    const params = { limit: 50, offset: offset.value };
    if (!access.value.approve) params.enterprise_id = props.enterprise.id;
    const { data } = await props.api.get('/ndi/connectors', { params });
    if (request === generation) items.value = data.items || [];
  } catch (cause) { if (request === generation) error.value = message(cause); }
  finally { if (request === generation) loading.value = false; }
}
async function register() {
  if (busy.value || loading.value || !access.value.register) return;
  let payload;
  try { payload = connectorEnrollmentPayload(form, props.enterprise.id); } catch (cause) { error.value = cause.message; return; }
  await mutate('/ndi/connectors', payload, '注册申请已提交，请等待平台审核');
}
async function review(item, action) {
  if (busy.value || loading.value || !access.value.approve || item.status !== 'pending_review') return;
  if (action === 'reject' && !reason.value.trim()) { error.value = '请填写驳回原因'; return; }
  await mutate(`/ndi/connectors/${encodeURIComponent(item.id)}/${action}`, action === 'reject' ? { reason: reason.value.trim() } : {}, action === 'approve' ? '审核通过，证书已签发' : '已驳回连接器申请');
}
async function mutate(url, payload, text) {
  busy.value = true; error.value = ''; success.value = ''; const request = generation;
  try {
    await props.api.post(url, payload);
    if (request !== generation) return;
    rejectId.value = ''; reason.value = ''; success.value = text;
    if (url === '/ndi/connectors') { form.name = ''; form.csr_pem = ''; form.prior_registration_cleared = false; offset.value = 0; }
    await load();
  } catch (cause) { if (request === generation) error.value = message(cause); }
  finally { busy.value = false; }
}
async function readCsr(event) {
  const file = event.target.files?.[0], request = ++fileRead, context = generation;
  if (!file) return;
  error.value = '';
  try {
    if (file.size > 8192) throw new Error('文件过大');
    const text = await file.text();
    if (request === fileRead && context === generation) form.csr_pem = text;
  } catch { if (request === fileRead && context === generation) error.value = 'CSR 文件读取失败，请选择不超过8KB的 PEM/CSR 文件'; }
  finally { event.target.value = ''; }
}
async function certificate(item) {
  if (busy.value || loading.value || !access.value.register || item.status !== 'approved') return;
  busy.value = true; error.value = ''; const request = generation;
  try { await downloadConnectorCertificate(props.api, item.id, props.enterprise.id); }
  catch (cause) { if (request === generation) error.value = message(cause); }
  finally { busy.value = false; }
}
function close() { if (!busy.value) emit('close'); }
function keydown(event) {
  if (event.key === 'Escape') { event.preventDefault(); close(); }
  if (event.key !== 'Tab') return;
  const controls = [...panel.value.querySelectorAll('button:not(:disabled), input:not(:disabled), textarea:not(:disabled), [tabindex="0"]')];
  const first = controls[0], last = controls.at(-1);
  if (event.shiftKey && (document.activeElement === first || document.activeElement === panel.value)) { event.preventDefault(); last?.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
}
async function page(direction) { if (busy.value || loading.value) return; offset.value = Math.max(0, offset.value + direction * 50); await load(); }
watch(() => [props.user?.id, props.enterprise?.id, props.businessView, access.value.view], () => {
  form.csr_pem = ''; form.name = ''; form.prior_registration_cleared = false; success.value = ''; rejectId.value = ''; reason.value = ''; offset.value = 0; fileRead++; load();
}, { immediate: true });
onMounted(async () => { previousFocus = document.activeElement; await nextTick(); panel.value?.focus(); });
onUnmounted(() => { generation++; fileRead++; form.csr_pem = ''; previousFocus?.focus?.(); });
</script>

<template>
  <div class="modal-scrim" @click.self="close" @keydown="keydown">
    <section ref="panel" class="modal-card connector-enrollment" role="dialog" aria-modal="true" aria-labelledby="connector-enrollment-title" tabindex="-1">
      <div class="drawer-head"><div><span class="eyebrow">数据与服务</span><h2 id="connector-enrollment-title">接入连接器</h2><p>{{ access.approve ? '平台连接器注册审核' : `当前企业：${enterprise?.name || enterprise?.id || '-'}` }}</p></div><button type="button" class="icon-btn" :disabled="busy" aria-label="关闭连接器管理" @click="close">×</button></div>
      <p v-if="error" class="danger-text" role="alert">{{ error }}</p><p v-if="success" class="muted" role="status">{{ success }}</p>
      <form v-if="access.register" @submit.prevent="register">
        <div class="form-section-title">注册企业连接器</div>
        <fieldset class="product-fieldset" :disabled="busy || loading">
          <label>连接器名称<input v-model="form.name" required maxlength="120" placeholder="例如：企业数据交付连接器" /></label>
          <label>证书签名请求（CSR PEM）<textarea v-model="form.csr_pem" required maxlength="8192" rows="5" spellcheck="false" placeholder="-----BEGIN CERTIFICATE REQUEST-----" /></label>
          <label>从 PEM / CSR 文件读取（可选）<input type="file" accept=".pem,.csr,text/plain,application/x-pem-file" @change="readCsr" /></label>
          <p class="muted">在连接器部署环境生成 CSR，将内容粘贴或导入。私钥保留在部署环境。</p>
          <div class="form-grid"><label>心跳间隔（秒）<input v-model.number="form.heartbeat_interval_seconds" type="number" min="5" max="60" step="1" required /></label><label>丢失心跳阈值（次）<input v-model.number="form.missed_heartbeat_limit" type="number" min="3" max="6" step="1" required /></label></div>
          <label class="connector-declaration"><input v-model="form.prior_registration_cleared" type="checkbox" required />确认已完成原注册地注销（如有）</label>
          <button type="submit" class="primary-btn">提交注册申请</button>
        </fieldset>
      </form>
      <div class="panel-heading"><h3>{{ access.approve ? '连接器审核列表' : '本企业连接器' }}</h3><button type="button" class="secondary-btn" :disabled="loading || busy" @click="load">刷新</button></div>
      <p v-if="loading" class="muted" role="status">正在加载连接器</p>
      <div class="table-wrap"><table class="data-table"><thead><tr><th>连接器</th><th v-if="access.approve">企业 ID</th><th>状态</th><th>在线情况</th><th>时间</th><th>操作</th></tr></thead><tbody>
        <tr v-for="item in items" :key="item.id"><td><strong>{{ item.name }}</strong><small>{{ item.id }}</small><small v-if="item.decision_reason">{{ item.status === 'rejected' ? '驳回原因' : '处理说明' }}：{{ item.decision_reason }}</small></td><td v-if="access.approve">{{ item.enterprise_id }}</td><td><span class="status-pill">{{ connectorStatus(item.status) }}</span></td><td>{{ item.online ? '在线' : '离线' }}</td><td><small>注册：{{ date(item.created_at) }}</small><small>审核：{{ date(item.decided_at) }}</small><small>最近心跳：{{ date(item.last_seen_at) }}</small><small>证书到期：{{ date(item.certificate_expires_at) }}</small></td><td>
          <div class="table-actions"><button v-if="access.register && item.status === 'approved'" type="button" class="text-btn" :disabled="busy || loading" @click="certificate(item)">下载证书</button><template v-if="access.approve && item.status === 'pending_review'"><button type="button" class="text-btn" :disabled="busy || loading" @click="review(item, 'approve')">批准并签发证书</button><button type="button" class="text-btn danger-text" :disabled="busy || loading" @click="rejectId = item.id; reason = ''">驳回</button></template></div>
          <form v-if="rejectId === item.id && access.approve" @submit.prevent="review(item, 'reject')"><label>驳回原因<textarea v-model="reason" required maxlength="1000" rows="2" :disabled="busy" /></label><button class="secondary-btn" :disabled="busy || loading">确认驳回</button><button type="button" class="text-btn" :disabled="busy" @click="rejectId = ''">取消</button></form>
        </td></tr>
      </tbody></table></div>
      <p v-if="!loading && !items.length" class="muted">暂无连接器申请</p>
      <div class="action-list"><button type="button" class="secondary-btn" :disabled="!offset || busy || loading" @click="page(-1)">上一页</button><span class="muted">第 {{ offset / 50 + 1 }} 页</span><button type="button" class="secondary-btn" :disabled="items.length < 50 || busy || loading" @click="page(1)">下一页</button></div>
    </section>
  </div>
</template>
<style scoped>
.connector-enrollment { width: min(1100px, calc(100vw - 32px)); max-height: calc(100dvh - 32px); overflow: auto; }
.connector-enrollment td { vertical-align: top; }
.connector-enrollment td:first-child { max-width: 250px; white-space: normal; overflow-wrap: anywhere; }
.connector-enrollment td small { display: block; }
.connector-enrollment textarea { width: 100%; }
.connector-declaration { display: flex; align-items: flex-start; gap: 8px; margin: 12px 0; }
.connector-declaration input { width: 16px; flex: 0 0 16px; }
@media(max-width:640px) { .connector-enrollment { width: calc(100vw - 16px); padding: 14px; } .connector-enrollment .form-grid { grid-template-columns: 1fr; } }
</style>
