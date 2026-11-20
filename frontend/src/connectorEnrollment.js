export function connectorAccess(user, enterprise, businessView = 'provider') {
  if (!user || user.is_active === false || (user.activation_status && user.activation_status !== 'active')) return { view: false, register: false, approve: false };
  const operator = ['super_admin', 'platform_operator'].includes(user.platform_role);
  const membership = user.enterprise_memberships?.find(item => item.enterprise_id === enterprise?.id && (item.status || item.membership_status) === 'active');
  const register = !user.platform_role && user.verified_status === 'verified' && enterprise?.id && businessView === 'provider' && ['super_admin', 'enterprise_admin', 'admin'].includes(membership?.role);
  return { view: Boolean(operator || register), register: Boolean(register), approve: operator };
}
export const connectorStatus = value => ({ pending_review: '待审核', approved: '已批准', rejected: '已驳回', revoked: '已吊销', blocked: '已停用', emergency_blocked: '紧急停用' })[value] || '未知状态';
export function connectorEnrollmentPayload(form, enterpriseId) {
  const name = form.name.trim(), csr_pem = form.csr_pem.trim();
  if (!enterpriseId || !name || name.length > 120) throw new Error('请填写连接器名称（最多120字符）');
  if (csr_pem.length > 8192 || !/^-----BEGIN (?:NEW )?CERTIFICATE REQUEST-----\s+[A-Za-z0-9+/=\s]+-----END (?:NEW )?CERTIFICATE REQUEST-----$/.test(csr_pem)) throw new Error('请提供 PEM 格式的证书签名请求（CSR），不要上传私钥');
  const heartbeat_interval_seconds = Number(form.heartbeat_interval_seconds), missed_heartbeat_limit = Number(form.missed_heartbeat_limit);
  if (!Number.isInteger(heartbeat_interval_seconds) || heartbeat_interval_seconds < 5 || heartbeat_interval_seconds > 60) throw new Error('心跳间隔须为5至60秒的整数');
  if (!Number.isInteger(missed_heartbeat_limit) || missed_heartbeat_limit < 3 || missed_heartbeat_limit > 6) throw new Error('丢失心跳阈值须为3至6次的整数');
  if (form.prior_registration_cleared !== true) throw new Error('请确认已完成原注册地注销');
  return { enterprise_id: enterpriseId, name, csr_pem, heartbeat_interval_seconds, missed_heartbeat_limit, prior_registration_cleared: true };
}
export async function downloadConnectorCertificate(api, id, enterpriseId, document = globalThis.document, urls = globalThis.URL) {
  const { data } = await api.get(`/ndi/connectors/${encodeURIComponent(id)}/certificate`, { params: { enterprise_id: enterpriseId }, responseType: 'blob' });
  const url = urls.createObjectURL(data), link = document.createElement('a');
  link.href = url; link.download = `${id}.pem`; document.body.appendChild(link);
  try { link.click(); } finally { link.remove(); setTimeout(() => urls.revokeObjectURL(url), 1000); }
}
