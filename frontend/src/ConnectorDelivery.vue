<script setup>
import { onUnmounted, ref, watch } from "vue";
import { submitConnectorGrant } from "./connectorDelivery.js";
const props = defineProps({ api: { type: Object, required: true }, orderId: { type: String, required: true } });
const emit = defineEmits(["completed"]);
const delivery = ref(null);
const password = ref("");
const loading = ref(false);
const busy = ref(false);
const error = ref("");
let generation = 0;
const statuses = { awaiting_contract: "待签署合同", awaiting_payment: "待支付", awaiting_transfer: "待传输", awaiting_receipt: "待确认收货", completed: "已完成", manual_followup: "待人工跟进", unavailable: "暂不可用" };
// Do not echo arbitrary error payloads, which may contain password or grant data.
const requestError = cause => ({ 401: "登录已失效，请重新登录", 403: "无操作权限或密码验证失败", 409: "交付状态或合同已更新，请刷新后重试", 422: "提交信息无效，请检查后重试" })[cause.response?.status] || "请求失败，请刷新后重试";
async function load() {
  const request = ++generation;
  loading.value = true;
  delivery.value = null;
  error.value = "";
  try {
    const { data } = await props.api.get(`/orders/${encodeURIComponent(props.orderId)}/connector-delivery`);
    if (request === generation) delivery.value = data;
  } catch (cause) { if (request === generation) error.value = requestError(cause); }
  finally { if (request === generation) loading.value = false; }
}
async function act(action) {
  if (busy.value || loading.value || !delivery.value) return;
  const current = delivery.value;
  if (action === "sign" && (!current.can_sign || !current.contract?.sha256 || !password.value)) return;
  if (action === "grant" && !current.can_download) return;
  if (action === "confirm" && (!current.can_confirm || !current.receipt?.id)) return;
  busy.value = true;
  error.value = "";
  const request = generation;
  const base = `/orders/${encodeURIComponent(props.orderId)}`;
  const payload = action === "sign" ? { contract_sha256: current.contract.sha256, password: password.value }
    : action === "confirm" ? { receipt_id: current.receipt.id } : {};
  password.value = "";
  try {
    const { data } = await props.api.post(action === "sign" ? `${base}/connector-contract/sign` : `${base}/connector-delivery/${action}`, payload);
    if (request !== generation) return;
    if (action === "grant") submitConnectorGrant(data);
    await load();
    if (delivery.value?.status === "completed") emit("completed");
  } catch (cause) { if (request === generation) error.value = requestError(cause); }
  finally { busy.value = false; }
}
watch(() => props.orderId, () => { password.value = ""; load(); }, { immediate: true });
onUnmounted(() => { generation++; password.value = ""; });
</script>

<template>
  <section class="drawer-section" aria-label="连接器交付" :aria-busy="loading || busy">
    <div class="drawer-section-title">连接器交付
      <button type="button" class="secondary-btn" :disabled="loading || busy" @click="load">刷新交付状态</button>
    </div>
    <p v-if="error" class="danger-text" role="alert">{{ error }}</p>
    <p v-if="loading" class="muted" role="status">正在加载连接器交付信息</p>
    <template v-else-if="delivery">
      <dl class="subscription-summary">
        <div><dt>交付状态</dt><dd>{{ statuses[delivery.status] || '未知状态' }}</dd></div>
        <div><dt>交付模式</dt><dd>{{ ({ browser: '浏览器下载', connector: '连接器传输' })[delivery.mode] || '-' }}</dd></div>
      </dl>
      <template v-if="delivery.contract">
        <div class="drawer-section-title">交付合同</div>
        <pre class="connector-contract">{{ delivery.contract.text }}</pre>
        <dl class="subscription-summary">
          <div><dt>合同 SHA256</dt><dd class="connector-hash">{{ delivery.contract.sha256 }}</dd></div>
          <div><dt>购买方签署</dt><dd>{{ delivery.contract.buyer_signed ? '已签署' : '未签署' }}</dd></div>
          <div><dt>提供方签署</dt><dd>{{ delivery.contract.provider_signed ? '已签署' : '未签署' }}</dd></div>
          <div><dt>合同生效</dt><dd>{{ delivery.contract.effective ? '已生效' : '未生效' }}</dd></div>
        </dl>
        <form v-if="delivery.can_sign" @submit.prevent="act('sign')">
          <label>签署密码<input v-model="password" type="password" autocomplete="current-password" required :disabled="busy" /></label>
          <button class="secondary-btn" :disabled="busy || !password">签署合同</button>
        </form>
      </template>
      <template v-if="delivery.receipt">
        <div class="drawer-section-title">传输回执</div>
        <dl class="subscription-summary">
          <div><dt>回执 ID</dt><dd class="connector-hash">{{ delivery.receipt.id }}</dd></div>
          <div><dt>文件 SHA256</dt><dd class="connector-hash">{{ delivery.receipt.sha256 }}</dd></div>
          <div><dt>文件大小</dt><dd>{{ delivery.receipt.size }} 字节</dd></div>
          <div><dt>上报时间</dt><dd>{{ delivery.receipt.reported_at || '-' }}</dd></div>
        </dl>
      </template>
      <div class="action-list">
        <button v-if="delivery.can_download" type="button" class="secondary-btn" :disabled="busy" @click="act('grant')">授权下载（新标签页）</button>
        <button v-if="delivery.can_confirm && delivery.receipt?.id" type="button" class="secondary-btn" :disabled="busy" @click="act('confirm')">确认收货</button>
      </div>
      <p v-if="busy" class="muted" role="status">正在处理，请稍候</p>
    </template>
  </section>
</template>

<style scoped>
.connector-contract { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 320px; overflow: auto; font: inherit; }
.connector-hash { overflow-wrap: anywhere; min-width: 0; }
</style>
