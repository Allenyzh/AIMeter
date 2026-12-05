const baseUrl = (process.env.BASE_URL || `http://127.0.0.1:${process.env.LITELLM_PORT || 4000}`).replace(/\/+$/, "");
const masterKey = process.env.LITELLM_MASTER_KEY;

if (!masterKey) {
  console.error("缺少 LITELLM_MASTER_KEY。请在 POC/liteLLM 目录运行 node --env-file=.env check-upstream.mjs。");
  process.exit(1);
}

async function check(model, path, headers, verify) {
  try {
    const response = await fetch(`${baseUrl}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...headers },
      body: JSON.stringify({
        model,
        messages: [{ role: "user", content: "Hello" }],
        max_tokens: 16,
        stream: false,
      }),
      redirect: "error",
      signal: AbortSignal.timeout(15_000),
    });
    if (response.status !== 200) throw new Error(`HTTP ${response.status}（预期 200）`);
    const body = await response.json().catch(() => null);
    if (!verify(body)) throw new Error("响应中的模拟回复或 token 用量与预期不符。");
    console.log(`[通过] ${model} · POST ${path} · HTTP 200 · 输入 12 / 输出 4 tokens`);
  } catch (error) {
    console.error(`[失败] ${model} · POST ${path} · ${error.cause?.code || error.message}`);
    process.exitCode = 1;
  }
}

await check("aim-poc-openai", "/v1/chat/completions", { Authorization: `Bearer ${masterKey}` }, (body) =>
  body?.choices?.[0]?.message?.content === "fake OpenAI reply" &&
  body?.usage?.prompt_tokens === 12 &&
  body?.usage?.completion_tokens === 4
);

await check("aim-poc-anthropic", "/v1/messages", { "x-api-key": masterKey, "anthropic-version": "2023-06-01" }, (body) =>
  body?.content?.[0]?.type === "text" &&
  body.content[0].text === "fake Anthropic reply" &&
  body?.usage?.input_tokens === 12 &&
  body?.usage?.output_tokens === 4
);
