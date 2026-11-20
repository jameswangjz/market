export function connectorAccess(user, enterprise, businessView = 'provider') {
  if (!user || user.is_active === false || (user.activation_status && user.activation_status !== 'active')) return { view: false, register: false, approve: false };
  const operator = ['super_admin', 'platform_operator'].includes(user.platform_role);
  const membership = user.enterprise_memberships?.find(item => item.enterprise_id === enterprise?.id && (item.status || item.membership_status) === 'active');
  const register = !user.platform_role && user.verified_status === 'verified' && enterprise?.id && businessView === 'provider' && ['super_admin', 'enterprise_admin', 'admin'].includes(membership?.role);
  return { view: Boolean(operator || register), register: Boolean(register), approve: operator };
}
export const connectorStatus = value => ({ pending_review: '待审核', approved: '已批准', rejected: '已驳回', revoked: '已吊销', blocked: '已停用', emergency_blocked: '紧急停用' })[value] || '未知状态';
export const networkJoinTypes = Object.freeze({ 1: '专线', 2: '互联网（固定公网IP）', 3: '互联网（无固定公网IP）', 4: '高速数据网', 5: '其他' });
export const networkJoinLabel = value => networkJoinTypes[value] || '未登记';
export function connectorNetworkPayload(form) {
  function https(value, max, label, optional = false) {
    const text = typeof value === 'string' ? value.trim() : '';
    if (!text && optional) return null;
    let url;
    try { url = new URL(text); } catch {}
    if (!url || url.protocol !== 'https:' || !url.hostname || url.username || url.password || /[?#]/.test(text) || /[\s\\\x00-\x1f]/.test(text) || text.length > max) throw new Error(`${label}须为完整 HTTPS 地址，最多${max}字符，不得包含凭据、查询参数或片段`);
    return text;
  }
  const api_url = https(form.api_url, 256, '接口地址');
  const network_join_type = Number(form.network_join_type);
  if (!Number.isInteger(network_join_type) || !networkJoinTypes[network_join_type]) throw new Error('请选择网络接入类型');
  return { api_url, network_join_type, server_url: https(form.server_url, 50, '服务器地址', true) };
}
export function canEditConnectorNetwork(item, enterpriseId) {
  return Boolean(enterpriseId && item?.enterprise_id === enterpriseId && (item.status === 'pending_review' || (item.status === 'approved' && !item.network_verified_at)));
}
// Classify backend challenge failures without displaying URLs, keys or raw payloads.
function networkFailureGuidance(cause) {
  const detail = cause.response?.data?.detail;
  const text = typeof detail === 'string' ? detail.toLowerCase() : '';
  if (/允许清单|白名单|allowlist|私网/.test(text)) return '接口地址访问受限，请联系部署管理员检查私网入口允许清单后重试';
  if (/签发|签名密钥/.test(text)) return '连接器证书签发失败，请联系平台管理员检查签发机构与签名密钥配置';
  if (/csr|公钥|签名|signature|challenge|挑战/.test(text)) return '接口身份核验失败，请确认接口使用注册 CSR 对应的私钥完成挑战签名后重试';
  if (/tls|ssl|证书|certificate/.test(text)) return 'HTTPS 证书核验失败，请检查接口证书有效期、域名及完整证书链后重试';
  if (/timeout|timed out|超时/.test(text)) return '接口响应超时，请检查接口运行状态、防火墙和网络连通性后重试';
  if (/dns|解析|resolve/.test(text)) return '接口域名解析失败，请检查 DNS 配置后重试';
  if (/https|地址|url|网络|连接|connect|network/.test(text) || [400, 422, 502, 504].includes(cause.response?.status)) return '接口核验失败，请检查登记的 HTTPS 地址及挑战接口是否可访问后重试';
  return '接口核验未完成，请检查 HTTPS 接口和 CSR 对应的签名配置后重试';
}
export function connectorNetworkFailure(cause) {
  const guidance = networkFailureGuidance(cause);
  const detail = cause.response?.data?.detail;
  if (cause.response?.status !== 409 || typeof detail !== 'string') return guidance;
  const sanitized = detail
    .replace(/-----BEGIN[\s\S]*?-----END[^-]*-----/g, '[已隐藏证书内容]')
    .replace(/https?:\/\/[^\s<>"']+/gi, '[接口地址]')
    .replace(/(?:token|password|secret|authorization|grant|nonce|api_key)\s*[:=]\s*[^\s,;]+/gi, '[已隐藏凭据]')
    .replace(/[a-f0-9]{64,}/gi, '[已隐藏摘要]')
    .replace(/[\x00-\x1f\x7f]/g, ' ').trim().slice(0, 300);
  return sanitized ? `${sanitized}。${guidance}` : guidance;
}
export function connectorEnrollmentPayload(form, enterpriseId) {
  const name = form.name.trim(), csr_pem = form.csr_pem.trim();
  if (!enterpriseId || !name || name.length > 120) throw new Error('请填写连接器名称（最多120字符）');
  if (csr_pem.length > 8192 || !/^-----BEGIN (?:NEW )?CERTIFICATE REQUEST-----\s+[A-Za-z0-9+/=\s]+-----END (?:NEW )?CERTIFICATE REQUEST-----$/.test(csr_pem)) throw new Error('请提供 PEM 格式的证书签名请求（CSR），不要上传私钥');
  const heartbeat_interval_seconds = Number(form.heartbeat_interval_seconds), missed_heartbeat_limit = Number(form.missed_heartbeat_limit);
  if (!Number.isInteger(heartbeat_interval_seconds) || heartbeat_interval_seconds < 5 || heartbeat_interval_seconds > 60) throw new Error('心跳间隔须为5至60秒的整数');
  if (!Number.isInteger(missed_heartbeat_limit) || missed_heartbeat_limit < 3 || missed_heartbeat_limit > 6) throw new Error('丢失心跳阈值须为3至6次的整数');
  if (form.prior_registration_cleared !== true) throw new Error('请确认已完成原注册地注销');
  return { enterprise_id: enterpriseId, name, csr_pem, heartbeat_interval_seconds, missed_heartbeat_limit, prior_registration_cleared: true, ...connectorNetworkPayload(form) };
}
export async function downloadConnectorCertificate(api, id, enterpriseId, document = globalThis.document, urls = globalThis.URL) {
  const { data } = await api.get(`/ndi/connectors/${encodeURIComponent(id)}/certificate`, { params: { enterprise_id: enterpriseId }, responseType: 'blob' });
  const url = urls.createObjectURL(data), link = document.createElement('a');
  link.href = url; link.download = `${id}.pem`; document.body.appendChild(link);
  try { link.click(); } finally { link.remove(); setTimeout(() => urls.revokeObjectURL(url), 1000); }
}
