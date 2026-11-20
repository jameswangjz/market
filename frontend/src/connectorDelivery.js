export const isConnectorOrder = order => (order?.delivery_method_snapshot || order?.delivery_method) === "connector_download";

// A POST body keeps the short-lived grant out of URLs and browser history.
export function submitConnectorGrant(data, document = globalThis.document) {
  const url = new URL(data.download_url);
  if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash ||
      typeof data.grant !== "string" || !data.grant) {
    throw new Error("连接器下载授权或 HTTPS 地址无效");
  }
  const form = document.createElement("form");
  form.method = "POST";
  form.action = url.href;
  form.target = "_blank";
  form.rel = "noopener noreferrer";
  form.hidden = true;
  const input = document.createElement("input");
  input.type = "hidden";
  input.name = "grant";
  input.value = data.grant;
  form.appendChild(input);
  document.body.appendChild(form);
  try { form.submit(); }
  finally { input.value = ""; form.remove(); }
}
