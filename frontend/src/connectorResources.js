export function canConfigureConnectorResources(product, user, enterprise, canManage) {
  return Boolean(canManage && !user?.platform_role && enterprise?.id && product?.enterprise_id === enterprise.id &&
    product.product_type === 'dataset' && ['draft', 'rejected'].includes(product.status));
}

export function connectorResourcePayload(form, versions, connectors) {
  if (!versions.some(version => version.id === form.product_version_id && version.status === 'active')) throw new Error('请选择已保存的启用版本');
  if (!connectors.some(connector => connector.id === form.connector_id && connector.status === 'approved')) throw new Error('请选择已认证连接器');
  const resource_id = form.resource_id.trim(), filename = form.filename.trim(), sha256 = form.sha256.trim().toLowerCase();
  if (!/^[A-Za-z0-9._:-]{1,120}$/.test(resource_id)) throw new Error('资源 ID 仅支持字母、数字、点、下划线、冒号与连字符，最多120字符');
  if (!filename || filename.length > 255 || /[/\\\x00-\x1f]/.test(filename)) throw new Error('请输入不含路径的文件名（最多255字符）');
  if (!/^[a-f0-9]{64}$/.test(sha256)) throw new Error('SHA256 须为64位十六进制摘要');
  const size = Number(form.size);
  if (!Number.isSafeInteger(size) || size <= 0) throw new Error('文件大小须为有效的正整数字节数');
  const download_url = form.download_url.trim();
  let url;
  try { url = new URL(download_url); } catch { throw new Error('请输入完整 HTTPS 下载地址'); }
  if (download_url.length > 500 || url.protocol !== 'https:' || url.username || url.password || url.search || url.hash) throw new Error('下载地址须为 HTTPS，且不含凭据、查询参数或片段');
  return { product_version_id: form.product_version_id, resource_id, filename, sha256, size, download_url, browser_allowed: form.browser_allowed === true };
}
