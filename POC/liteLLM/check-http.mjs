const baseUrl = (process.env.BASE_URL || `http://127.0.0.1:${process.env.LITELLM_PORT || 4000}`).replace(/\/+$/, "");
const masterKey = process.env.LITELLM_MASTER_KEY;

if (!masterKey) {
  console.error("缺少 LITELLM_MASTER_KEY。请在 POC/liteLLM 目录运行 node --env-file=.env check-http.mjs。");
  process.exit(1);
}

async function check(label, path, expectedStatus, checkBody, key) {
  const request = `${label} · GET ${path}`;
  try {
    const response = await fetch(`${baseUrl}${path}`, {
      headers: key ? { Authorization: `Bearer ${key}` } : {},
      redirect: "error",
      signal: AbortSignal.timeout(10_000),
    });
    const body = await response.json().catch(() => null);
    const problem = checkBody(body);
    if (response.status !== expectedStatus || problem) {
      console.error(`[失败] ${request} · HTTP ${response.status}（预期 ${expectedStatus}）`);
      if (problem) console.error(`  ${problem}`);
      process.exitCode = 1;
      return;
    }
    console.log(`[通过] ${request} · HTTP ${response.status}`);
  } catch (error) {
    console.error(`[失败] ${request} · ${error.cause?.code || error.message}`);
    process.exitCode = 1;
  }
}

await check("网关就绪", "/health/readiness", 200, (body) => {
  if (body?.status !== "healthy" || body?.db !== "connected") {
    return '响应中应包含 status="healthy" 和 db="connected"。';
  }
});

await check("无密钥", "/v1/models", 401, (body) => {
  const message = body?.error?.message ?? body?.detail;
  if (typeof message !== "string" || !/api[ _-]?key|authentication|authorization|credentials/i.test(message)) {
    return "响应应包含缺少 API key 的鉴权错误。";
  }
});

await check("使用 master key", "/v1/models", 200, (body) => {
  if (!Array.isArray(body?.data)) return "响应中的 data 应为模型数组，允许为空。";
}, masterKey);
