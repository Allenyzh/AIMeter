# LiteLLM PoC：计划与实现说明

状态：计划（尚未执行）　日期：2026-11-14
依据：`docs/design.md` v0.1 的 4.1–4.6、4.8；LiteLLM 文档 https://docs.litellm.ai/api-reference/ 及其 `openapi.json`（本次核对版本 **1.109.1**，design.md 写的是 1.108.2，实测前先确认目标实例版本）。
关联：`docs/litellm-poc-plan.md` 是更宽的 POC 清单（含 4.7、§8.1 等）。本文聚焦 4.1–4.6 与 4.8，给出可直接照做的步骤、请求样例与通过标准；两份的编号不互通，本文用 `V-xx`。

---

## 1. 目的与范围

**要回答的问题**：只靠 LiteLLM 管理 API（不改源码），能否实现下列设计行为？

| 设计章节 | 要验证的 LiteLLM 能力 |
|---|---|
| 4.1 开户 | `/user/new` 建用户、`/key/generate` 代建 key、角色与 `allowed_routes` 限权 |
| 4.2 余额查询 | `/v2/user/info` 的 `spend` / `max_budget` 是否足以推算余额与服务状态 |
| 4.3 月度用量 | `/user/daily/activity` 的结构、`timezone` 语义、分页 |
| 4.4 余额耗尽停服 | `spend >= max_budget` 拒绝边界、多 key、并发上限、并发超支、`/user/list` 与 `/key/list` 对账 |
| 4.5 充值 | `/user/update` 重算并下发 `max_budget`：幂等、立即生效、精度 |
| 4.6 自服务 | key 的新建/轮换/删除、归属、脱敏标识 |
| 4.8 钱包与月底结算 | `spend` 终身只增、不设 `budget_duration`、每月重算 `max_budget`、回读校验、完整月度周期模拟 |

**不在范围**：自建认证与会话、API 令牌、AIMeter 账本与提醒（4.7 及 4.8 的 AIMeter 内部算法——后者只在 V-40 里用真实 LiteLLM 做一次端到端演练，算法本身在 M1 用单元测试覆盖）；支付；前端。

**判定口径**：每项结论为 `通过` / `有条件通过` / `失败` / `受限（未能验证）`，附脱敏后的原始请求与响应。

---

## 2. 公共准备

### 2.1 前置条件

1. **LiteLLM 实例**：由使用者提供 `LITELLM_URL` 与具备管理权限的 key（`LITELLM_ADMIN_KEY`，建议 master key）。必须已配置数据库。**不自行部署、不做多实例测试。**
2. **假上游（fake upstream）**：自写 OpenAI 兼容服务，使 `spend` 精确可预测，并能制造延迟、报错、流式中断。LiteLLM 必须能访问它的地址（同内网，或临时隧道；只返回假数据，仍应加简单口令或来源 IP 限制）。
3. **能新增测试模型**：二选一——
   - 实例启用 `STORE_MODEL_IN_DB`：PoC 用管理 key 调 `POST /model/new` 增、`POST /model/delete` 删；
   - 或由部署方在 `config.yaml` 手工加三个模型（见 2.3）。
   二者都不满足时，退回"仅用实例已有真实模型"的受限方案（见 7 节）。
4. 本机：Python 3.11+、`httpx`、`pytest`、`pytest-asyncio`、`fastapi`、`uvicorn`。

### 2.2 目录

```
poc/
  .env.example          # LITELLM_URL / LITELLM_ADMIN_KEY / FAKE_UPSTREAM_URL / POC_MAX_REAL_SPEND
  fake_upstream/app.py  # 假上游
  client.py             # httpx 封装：admin() 用管理 key，user(key) 用用户 key；超时/重试/错误统一
  conftest.py           # 前置检查、用户/key 工厂、按前缀清理
  cleanup.py            # python -m poc.cleanup：按前缀清理残留
  test_onboard.py       # V-01 ~ V-09        (4.1)
  test_balance.py       # V-10 ~ V-13        (4.2)
  test_usage.py         # V-14 ~ V-19        (4.3)
  test_shutoff.py       # V-20 ~ V-29        (4.4)
  test_topup.py         # V-30 ~ V-34        (4.5)
  test_keys.py          # V-35 ~ V-38        (4.6)
  test_cycle.py         # V-39 ~ V-43        (4.8)
  report/               # 原始响应样例、openapi.json
```

`poc/.env` 加入 `.gitignore`；连接信息只走环境变量，不写入仓库、日志、报告。`client.py` 即后续 AIMeter 适配层雏形，M1 可复用。

### 2.3 假上游与测试模型

**假上游**（约 40 行 FastAPI）：`POST /v1/chat/completions`，返回固定 `usage`。通过请求头或 `metadata` 控制行为：

| 控制项 | 作用 |
|---|---|
| `x-delay-ms` | 响应前延迟（并发、记账延迟测试） |
| `x-fail: 500` / `timeout` | 上游报错 / 超时 |
| `x-stream-cut-after: N` | 流式发出 N 个 chunk 后断开 |
| `x-out-tokens: N` | 固定输出 token 数，使成本可预测 |

```python
# poc/fake_upstream/app.py（示意）
import asyncio, json, time
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()

@app.post("/v1/chat/completions")
async def chat(req: Request):
    h, body = req.headers, await req.json()
    await asyncio.sleep(int(h.get("x-delay-ms", 0)) / 1000)
    if h.get("x-fail") == "500":
        return JSONResponse({"error": {"message": "boom"}}, status_code=500)
    out = int(h.get("x-out-tokens", 50)); inp = 100
    usage = {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out}
    if body.get("stream"):
        cut = int(h.get("x-stream-cut-after", 0))
        async def gen():
            for i in range(10):
                if cut and i >= cut: return        # 中途断开
                yield f'data: {json.dumps({"choices":[{"delta":{"content":"x"}}]})}\n\n'
            yield f'data: {json.dumps({"choices":[],"usage":usage})}\n\ndata: [DONE]\n\n'
        return StreamingResponse(gen(), media_type="text/event-stream")
    return {"id": "x", "object": "chat.completion", "created": int(time.time()),
            "model": body.get("model"), "usage": usage,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok"}}]}
```

**测试模型**（名称统一 `aim-poc-` 前缀，单价由我们设定，使 `spend = 单价 × token` 可精确断言）：

| 模型名 | 用途 | 单价（示例，$/token） |
|---|---|---|
| `aim-poc-cheap` | 常规用例 | input `1e-6`，output `2e-6` |
| `aim-poc-expensive` | 超支压测，单请求成本大 | input `1e-4`，output `2e-4` |
| `aim-poc-slow` | 并发、记账延迟（配合 `x-delay-ms`） | 同 cheap |

通过 `POST /model/new` 添加（请求体 `Deployment`：`model_name`、`litellm_params`、`model_info`）：

```bash
curl -s "$LITELLM_URL/model/new" -H "Authorization: Bearer $LITELLM_ADMIN_KEY" \
  -H 'Content-Type: application/json' -d '{
    "model_name": "aim-poc-cheap",
    "litellm_params": {
      "model": "openai/fake",
      "api_base": "'"$FAKE_UPSTREAM_URL"'/v1",
      "api_key": "fake",
      "input_cost_per_token": 0.000001,
      "output_cost_per_token": 0.000002
    },
    "model_info": {"max_input_tokens": 8000, "max_output_tokens": 1000}
  }'
```

### 2.4 共享实例的安全约束

- **只动自己创建的对象**：测试用户 `user_id` 形如 `aim-poc-<运行ID>-<序号>`，key 的 `key_alias` 同前缀。**绝不读取、修改、删除不带前缀的用户/key/模型**（与 design.md"只管理自己创建的用户"一致）。
- **不改实例级配置**：不改 config、不重启、不调用 `/global/spend/reset` 等全局接口。唯一例外：新增并最终删除 `aim-poc-` 前缀测试模型。
- 测试用户的 `models` 只授权 `aim-poc-*`，避免误用真实模型。
- 真实模型仅用于极少数对照用例（V-02 币种核对、V-26 元数据对照），请求极短、`max_tokens` 很小，并以 `POC_MAX_REAL_SPEND`（默认 $0.5）封顶。
- 会话级前置检查（连通、管理 key 有效、读取版本）失败则整体中止；每个用例结束与会话结束按前缀清理（先删 key 再删用户），清理失败只记录。
- 首次运行打印将执行的操作摘要，需 `--yes` 确认。

### 2.5 步骤 0：固化接口依据

api-reference 页是客户端渲染，抓不到完整参数，**以实例自己的 `openapi.json` 与实测为准**：

```bash
curl -s "$LITELLM_URL/openapi.json" > poc/report/openapi.json
curl -s "$LITELLM_URL/health/readiness"      # 版本、数据库连接、缓存类型
```

本次从官方 `openapi.json`（1.109.1）核对到的、与 PoC 相关的事实：

| 接口 | 要点 |
|---|---|
| `POST /user/new` | 体含 `user_id`、`user_email`、`user_role`（枚举：`proxy_admin`/`proxy_admin_viewer`/`internal_user`/`internal_user_viewer`）、`max_budget`、`budget_duration`、`max_parallel_requests`、`models`、`auto_create_key`（默认 **true**，必须显式传 false）、`password`、`blocked`（见下） |
| `POST /user/update` | 同上字段子集，含 `spend`（可被手工改写，是 `spend` 回退的风险来源） |
| `GET /v2/user/info?user_id=` | 轻量，只返回用户对象；官方说明 `spend` 是**预算计数器**，预算重置会将其清零（`budget_rollover` 时置为超额部分），**不是终身累计** |
| `GET /user/list` | 参数 `page`、`page_size`、`user_ids`、`user_email`、`search`、`role` 等 |
| `POST /key/generate` | 含 `user_id`、`key_alias`、`models`、`max_budget`、`allowed_routes`、`key_type`、`max_parallel_requests`、`rpm_limit`、`tpm_limit`、`throttle_on_budget_exceeded`、`default_estimated_output_tokens` |
| `GET /key/list` | 参数 `user_id`、`key_hash`、`key_alias`、`status`、`return_full_object`、`page`、`size`（**size 最大 100**） |
| `POST /key/delete` | 体 `keys` 或 `key_aliases` |
| `POST /key/{key}/regenerate` | 存在（文档标注企业版，需实测） |
| `GET /user/daily/activity` | BETA；参数 `start_date`、`end_date`、`user_id`、`model`、`api_key`、`page`、`page_size`（最大 1000）、`timezone`（整数分钟，**文档示例"480 for PST"，符号需实测**）、`include_current_utc_day`；只增不受预算重置影响，总和可能大于 `spend` |
| `GET /model_group/info` | 参数 `model_group` |
| `GET /spend/logs/v2` | 明细对账备选 |

**与 design.md 的出入需在报告中确认**（见 8 节"设计修订线索"）：`/user/new` 现在有 `blocked` 字段；`spend` 在文档里被定义为"可被预算重置清零的计数器"，与设计"只增不重置"依赖的是同一前提——只要不设 `budget_duration` 就应成立，V-39 专门验证。

---

## 3. 优先级

- **P0（否决项）**：V-20、V-21、V-22、V-23、V-24、V-31、V-39　—— 失败则预算停服/钱包映射的核心不成立
- **P1**：带 ★ 的其余项
- **P2**：其余，可延后

---

## 4. PoC 项

> 表格列：**步骤** 描述怎么做；**通过标准**；**退路** 为失败时的设计调整。公共套路：准备状态 → 调管理接口 → 用用户自己的 key 发真实请求 → 断言并存原始响应。

### 4.1 开户

| ID | 验证内容与步骤 | 通过标准 | 退路 |
|---|---|---|---|
| V-01 ★ | **`/user/new` 字段落库**：`user_id=aim-poc-…`、`user_email`、`user_role=internal_user_viewer`、`max_budget=0`、`max_parallel_requests=2`、`auto_create_key=false`、`models=["aim-poc-cheap",…]`，不传 `budget_duration`、`password`。随后 `GET /v2/user/info` 回读 | 回读字段与传入一致；`budget_duration`/`budget_reset_at` 为空；不自动生成 key | 缺哪个字段按实际 DTO 调整 |
| V-02 | **币种与单价**：用 `aim-poc-cheap` 发 1 次已知 token 数请求；对照一个真实模型（极短请求）核对 `spend` | `spend ≈ 单价 × token`（容差 1e-9）；真实模型币种为 USD | 文档注明币种由模型单价决定 |
| V-03 ★ | **user_id 冲突**：对已存在的 `user_id` 再次 `/user/new` | 返回明确错误、不覆盖原用户 | 开户前先 `GET /v2/user/info` 判重（design 4.1 的"冲突则失败"） |
| V-04 ★ | **`internal_user_viewer` 可用性**：用该用户的 key 调 `/v1/chat/completions` 与 `/key/generate` | 模型调用成功；`/key/generate` 被拒。若文档标注该角色弃用，确认仍可创建、行为不变 | 改 `internal_user` + `allowed_routes`，见 V-05 |
| V-05 ★ | **`allowed_routes`**：`/key/generate` 传 `allowed_routes`，先试 `["llm_api_routes"]`（路由组名）再试具体路径如 `["/v1/chat/completions"]`；依次请求模型路由与 `/key/info`、`/user/info`、`/key/generate`；对比 `key_type` 取值带来的默认路由 | 找到一种取值能把 key 限定在模型调用，管理路由被拒 | 靠角色限制 + 4.4 的 key 核对告警兜底 |
| V-06 | **key 不设预算**：`/key/generate` 绑定 `user_id`、不传 `max_budget`；回读 `/key/info` | `max_budget` 为空；key 的 `user_id` 正确；返回体中能取到稳定标识（`token` 哈希或 `key_name`/`key_alias`） | 以 `key_alias` 作为 `user_keys` 标识 |
| V-07 | **用户不能登录 `/ui`**：未设密码的用户以邮箱尝试登录 UI | 无法登录 | 网络层隔离 `/ui` |
| V-08 | **开户首个基线**：开户后立即读 `spend`（应为 0，若同名用户历史有花费则非 0） | 能读到并存为 `spend_start` | — |
| V-09 | **开户中途失败补偿**：`/user/new` 成功后让 `/key/generate` 失败（如非法参数），再重试 | 重试不产生重复用户/key；用 `key_alias` 可幂等判重 | 本地状态机 + 以幂等 `key_alias` 判重 |

### 4.2 余额查询

| ID | 验证内容与步骤 | 通过标准 | 退路 |
|---|---|---|---|
| V-10 ★ | **字段清单**：保存 `/v2/user/info` 完整 JSON | 含 `spend`、`max_budget`；记录是否含 `blocked`、`user_role`、`budget_reset_at` 等 | 按实际字段落 DTO |
| V-11 ★ | **服务状态判定**：按设计 `in_service = max_budget − spend > 0`，在 `max_budget` 大于/等于/小于 `spend` 三种状态下，对照真实请求结果 | 判定与请求实际结果一致（边界依赖 V-20） | 按 V-20 结论修正判定式 |
| V-12 | **记账可见延迟**：请求完成后每 100ms 读 `/v2/user/info.spend` 直到变化，多轮取分布 | 记录 p50/p95；用于定缓存时长与 4.4 的并发窗口 | 缓存时间调小或充值后强制失效 |
| V-13 | **`user_id` 隔离**：管理 key 对 A、B 两用户分别查询 | 返回各自数据，无串号 | 后端再做一次过滤 |

### 4.3 月度用量

| ID | 验证内容与步骤 | 通过标准 | 退路 |
|---|---|---|---|
| V-14 ★ | **返回结构**：造多模型（cheap/expensive）多日数据，调 `/user/daily/activity?user_id=&start_date=&end_date=`，存响应 | 含按日 `spend`、`prompt_tokens`、`completion_tokens`、`api_requests`，且有 model/provider/api_key 拆分 | `/spend/logs/v2` 自行聚合 |
| V-15 ★ | **`timezone` 语义**：同一时间窗分别传 `-480`、`0`、`480`，用接近日界点的请求（或对照已有历史数据）看日归属如何变化 | 明确 UTC+8 应传 `-480` 还是 `480`，以及日边界按偏移计算 | 以 spend logs 按结算时区自行聚合 |
| V-16 | **`include_current_utc_day`**：在本地日界与 UTC 日界错开的时段，当日请求是否出现在 `end_date=今天` 的结果里 | 弄清当日数据是否需要该参数 | 当月最后一天用 spend logs 补齐 |
| V-17 | **分页**：造 >`page_size` 条数据，`page_size` 取 1–1000，循环取完 | 可循环取完；记录总页数字段 | 已有"月度固化"兜底 |
| V-18 | **daily 总和与 `spend` 的差异**：同一用户月内累计对比，含失败/流式中断请求 | 差异小且可解释 | 界面标注"参考口径"（已在设计中）；计费以 `billing_cycles` 为准 |
| V-19 | **是否需要企业版**：在目标实例（开源/企业版）上确认该接口可用 | 可用 | 评估替代或许可 |

### 4.4 余额耗尽停服

| ID | 验证内容与步骤 | 通过标准 | 退路 |
|---|---|---|---|
| V-20 ★P0 | **停服边界**：发 1 次请求后读 `spend=s` → `/user/update` 设 `max_budget=s`，立即请求 → 再设 `max_budget=s+1`，请求 | `max_budget == spend` 时被拒（记录状态码、错误体）；恢复后成功 | 相等仍放行：停服时设 `max_budget = spend − 0.01` 或 `0` |
| V-21 ★P0 | **多 key 共享用户预算**：同一用户 2 个 key（key 自身不设预算），把 `max_budget` 设为略高于 `spend`，两个 key 交替请求直到超限 | 两个 key 合计后都被拒 | 每用户单 key + key 级预算，或评估 Customer 模式 |
| V-22 ★P0 | **预算变更生效延迟（单实例）**：`/user/update` 后每 200ms 请求，直到状态翻转 | 记录翻转耗时分布；单实例应在秒级 | 拉大对账频率、界面提示延迟 |
| V-23 ★P0 | **并发上限**：用户 `max_parallel_requests=2`；假上游延迟 3s，同时发 4 个请求，分别用 1 个 key 和 2 个 key 对比 | 用户级总并发被限制为 2（429 数符合）；若只是 key 级，则记录 | 每用户限制 1 个 key，或网关层限流 |
| V-24 ★P0 | **并发超支幅度**：用 `aim-poc-expensive`，设已知单请求成本 C，把剩余额度设为约 1×C；并发 2、并发 N 连发；改变 `x-delay-ms` 观察记账延迟影响；多轮取最大值 | 最大超支 ≤ `safety_reserve = 2×C`（并发 2 时） | 启用 `rpm/tpm_limit`；评估 `throttle_on_budget_exceeded`、`default_estimated_output_tokens`；v2 pre-call 钩子 |
| V-25 ★ | **流式 / 失败请求的记账**：假上游制造正常流式、流式中途断开、500、超时、客户端取消；对比 `spend` 与 `/spend/logs/v2` | 各类请求的计费规则可预测，无大面积漏记 | 对账用 spend logs 校正；写入 §9 风险 |
| V-26 ★ | **`/model_group/info` 与 `safety_reserve`**：核对返回 `max_input_tokens`、`max_output_tokens`、`input/output_cost_per_token`；用公式 `max_in×in价 + max_out×out价` 算最坏成本，对照实例真实模型清单估算金额 | 字段齐全且与配置一致；金额业务可接受 | 用 `fixed` 模式或缩小开放模型 |
| V-27 ★ | **`/user/list` 对账扫描**：批量建用户（如 200 个）后分页扫描，含 `user_ids` 过滤；测耗时 | 返回 `spend`、`max_budget`；耗时可接受 | 按 `user_id` 查 `/v2/user/info` |
| V-28 ★ | **`/key/list` 核对**：`user_id` 过滤；分别通过 master key 与（若可）用户自身创建 key；用 `return_full_object=true` 看标识字段 | 能列出该用户全部 key 并含可去重标识；对"AIMeter 之外创建的 key"可发现 | 用 `/user/info` 的 keys |
| V-29 | **手动停服 / 恢复回读**：停服写 `max_budget=spend` 后立即读回；恢复后读回 | 回读与下发一致（衔接 V-33） | 重试 + 告警 |

### 4.5 充值

| ID | 验证内容与步骤 | 通过标准 | 退路 |
|---|---|---|---|
| V-30 ★ | **重算式下发幂等**：对同一用户用同一目标值 `limit − reserve` 重复 `/user/update` 3 次 | 终值相同，`spend` 不变 | — |
| V-31 ★P0 | **更新不影响 `spend`**：反复 `/user/update`（含只改 `max_budget`），穿插请求，记录 `spend` 序列 | `spend` 单调不减，`/user/update` 不将其清零 | 若会重置：放弃"终身计数"，改 `budget_duration` 方案 |
| V-32 ★ | **充值即恢复**：停服态（`max_budget=spend`）→ 充值（上调 `max_budget`）→ 请求 | 请求立即可成功 | 见 V-22 的延迟 |
| V-33 ★P0 | **浮点与舍入**：把 NUMERIC(18,8) 值（如 `12.34567891`）作为 `max_budget` 下发，回读；用边界值（`spend` 刚好等于/差 1e-8）测 `>=` 判定 | 回读值与下发值在统一舍入规则下一致；边界判定稳定 | 统一保留 6 位并容忍 1e-6，写入"舍入规则"（design §12 待办） |
| V-34 | **并发写同一用户**：两路同时 `/user/update` 不同值 | 最终值确定（后写覆盖），无损坏；验证 AIMeter 按用户串行化是必要的 | 保持设计中的用户锁 |

### 4.6 自服务（Key 管理）

| ID | 验证内容与步骤 | 通过标准 | 退路 |
|---|---|---|---|
| V-35 ★ | **新建/删除**：`/key/generate` → `/key/info`、`/key/list` 回读 → `/key/delete`（按 `keys` 与按 `key_aliases` 各一次）→ 回读 | 创建返回完整 key 与标识；删除后再请求被拒；重复删除幂等或有明确错误 | 无 |
| V-36 ★ | **轮换**：先测 `POST /key/{key}/regenerate`（可带 `grace_period`）；失败则测"新建新 key → 删旧 key" | 找到开源可行路径；记录新旧 key 并存期 | 无企业版依赖的"新建+删除" |
| V-37 | **`/key/update`**：改 `key_alias`、`allowed_routes`，回读 | 不影响预算与 `spend` | 无 |
| V-38 | **归属越权（IDOR）**：构造 A 用户 key 的标识，用 B 的会话上下文调后端删除——LiteLLM 侧验证 `key_hash`/`key_alias` 过滤 `user_id` 是否严格 | 过滤有效；归属校验由 AIMeter 的 `user_keys` 表保证（LiteLLM 不做此校验） | 后端强制按 `user_keys` 校验（设计已有） |

### 4.8 钱包与月底结算

| ID | 验证内容与步骤 | 通过标准 | 退路 |
|---|---|---|---|
| V-39 ★P0 | **`spend` 终身只增**：开户时不设 `budget_duration`；跨若干"周期"（见 V-40）观察 `spend` 序列；只读检查是否配置了 `default_internal_user_params`、`max_internal_user_budget`、`internal_user_budget_duration` 等会引发周期重置的默认参数；对照 `/v2/user/info` 中 `budget_reset_at` 是否为空 | 全程不重置；`budget_reset_at` 为空；默认参数不触发重置（重启类验证标注"待部署方确认"） | 若有周期重置：调整部署配置；仍不行则方案核心不成立 |
| V-40 ★ | **月度周期端到端模拟**（用 `client.py` 实现一个最小结算器，不依赖时间流逝）：按 design 4.8 流程，对 design 数值示例的 4 种情形各跑一轮：<br>① 周期开始：`spend_start=读 spend`，`wallet_start`，`limit=spend_start+wallet_start+topups_total`，`max_budget=limit−reserve`（停服态则 `=实时 spend`）→ 回读校验<br>② 周期内：用假上游产生用量；充值 T 则 `topups_total+=T` 重算<br>③ 周期结束：读 `spend_end`，`usage=spend_end−spend_start`，`charge=max(usage, min_fee_cycle)`，`wallet_end=max(0, …)`<br>④ 新周期：`spend_start'=spend_end`，重算 `max_budget` | 4 种情形的 `charge`/`wallet_end` 与 design 表一致（120→70、120→40、120→0、30+40→45）；下发的 `max_budget` 回读一致；"不开通"情形请求被拒、充值后立即放行 | 按偏差修订公式或舍入规则 |
| V-41 ★ | **结算边界在途请求**：结算读 `spend_end` 与写新 `max_budget` 之间插入一个慢请求（`x-delay-ms=3000`） | 在途请求的费用计入新周期（`spend_start'=spend_end`），总额不丢（design 4.8"基线说明"） | 记录偏移量，写入风险表 |
| V-42 ★ | **`spend` 回退检测**：用 `/user/update` 手工把 `spend` 改小（仅限测试用户），再触发一次重算 | 能通过 `spend < spend_start` 检测到并走"停服+告警"分支 | 对账任务以此检测，无退路需求 |
| V-43 | **回读校验与失败重试**：写 `max_budget` 后立刻回读；人为让写入失败（如无效值）观察错误形态 | 回读不一致可检出；错误体可用于重试判定 | 重试 + 告警 |

---

## 5. 如何实现（分步指引）

### 5.1 `client.py` 骨架

```python
# poc/client.py
import os, httpx

BASE = os.environ["LITELLM_URL"].rstrip("/")
ADMIN = os.environ["LITELLM_ADMIN_KEY"]

def admin() -> httpx.Client:
    return httpx.Client(base_url=BASE, headers={"Authorization": f"Bearer {ADMIN}"}, timeout=30)

def user(key: str) -> httpx.Client:
    return httpx.Client(base_url=BASE, headers={"Authorization": f"Bearer {key}"}, timeout=60)

class LiteLLM:
    def __init__(self): self.c = admin()
    def new_user(self, uid, email, **kw):
        body = dict(user_id=uid, user_email=email, user_role="internal_user_viewer",
                    max_budget=0, max_parallel_requests=2, auto_create_key=False, **kw)
        return self.c.post("/user/new", json=body)
    def new_key(self, uid, alias, **kw):
        return self.c.post("/key/generate", json=dict(user_id=uid, key_alias=alias, **kw))
    def user_info(self, uid):
        return self.c.get("/v2/user/info", params={"user_id": uid}).json()
    def set_budget(self, uid, v):
        return self.c.post("/user/update", json={"user_id": uid, "max_budget": float(v)})
    def chat(self, key, model="aim-poc-cheap", **kw):
        with user(key) as u:
            return u.post("/v1/chat/completions", json={
                "model": model, "messages": [{"role": "user", "content": "hi"}], **kw})
```

### 5.2 conftest 要点

- 会话级 fixture：读取环境变量 → `GET /health/readiness` → 用管理 key 调一次 `/v2/user/info`；任一失败 `pytest.exit`。
- `make_user()` / `make_key()` 工厂：自动加 `aim-poc-<run_id>-` 前缀并登记到清理列表。
- 清理：`yield` 之后先删 key（`/key/delete` 按 `key_aliases`）、再删用户（`/user/delete` 体 `user_ids`）；失败仅记录。
- `record(case_id, request, response)`：把脱敏（去掉 key、邮箱）后的请求/响应写入 `report/<case_id>.json`。

### 5.3 关键用例写法

**V-20 停服边界**

```python
def test_shutoff_boundary(llm, make_user, make_key):
    uid = make_user(max_budget=10)
    key = make_key(uid)
    assert llm.chat(key).status_code == 200
    s = llm.user_info(uid)["spend"]            # 先发一次请求，使 spend > 0
    llm.set_budget(uid, s)                      # max_budget == spend
    r = llm.chat(key)
    record("V-20-equal", ..., r)
    assert r.status_code in (400, 401, 429)     # 记录实际码，不预设
    llm.set_budget(uid, s + 1)
    assert llm.chat(key).status_code == 200
```

**V-23 并发上限**（假上游加 `x-delay-ms: 3000`）

```python
import asyncio, httpx
async def burst(keys, n, model="aim-poc-slow"):
    async with httpx.AsyncClient(base_url=BASE, timeout=30) as c:
        async def one(k):
            return (await c.post("/v1/chat/completions",
                headers={"Authorization": f"Bearer {k}", "x-delay-ms": "3000"},
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]})).status_code
        return await asyncio.gather(*[one(keys[i % len(keys)]) for i in range(n)])
# 1 个 key 发 4 个、2 个 key 各发 2 个；统计 429 数，判断限制是 key 级还是用户级
```

> 注意：`x-delay-ms` 需 LiteLLM 将请求头转发给上游。若不转发，改为把延迟编码在 `messages` 内容里（如 `"delay=3000"`），由假上游解析。

**V-24 并发超支**

```python
C = 100*1e-4 + 1000*2e-4           # expensive：100 输入 + 1000 输出 → 最坏单请求成本（示例）
# 1) uid.max_budget = spend + 1.0*C            （剩余约 1 个请求）
# 2) 并发 2 / 并发 8，各 20 轮；每轮后读 spend，超出 = spend − max_budget
# 3) 取所有轮的最大超出，与 safety_reserve = 2*C 比较
# 4) 每轮结束把 max_budget 重置为 spend + 1.0*C 再开始下一轮
```

**V-40 结算器**

在 `client.py` 之上写 `SettlementSim`：`open_cycle()`、`topup(T)`、`close_cycle()`，内部使用 `Decimal` 保存 NUMERIC 值，下发前统一舍入（先按 6 位），并调用 `user_info` 回读。用 design 4.8 的四行示例作为参数化用例。

### 5.4 执行顺序

1. **半天**：步骤 0（固化 openapi）、前置检查、V-01、V-02、V-10。
2. **1 天**：P0 否决项 V-20～V-24、V-31、V-33、V-39。
3. **半天**：4.1/4.6 的权限与 key：V-03～V-06、V-35～V-37。
4. **半天**：4.3 与对账：V-14～V-19、V-27、V-28。
5. **半天**：V-24 压测收尾、V-25、V-26、V-40～V-43。
6. 汇总 `docs/litellm-poc-report.md`。

### 5.5 运行

```bash
cp poc/.env.example poc/.env       # 填 LITELLM_URL / LITELLM_ADMIN_KEY / FAKE_UPSTREAM_URL
uvicorn poc.fake_upstream.app:app --host 0.0.0.0 --port 9000 &
pytest poc -k "V_20 or V_21" --yes   # 先跑 P0
python -m poc.cleanup --prefix aim-poc-    # 需要时手动清理残留
```

---

## 6. 产出与退出判据

**产出**
- `docs/litellm-poc-report.md`：每项 V-xx 结论 + 原始样例链接 + 对 design.md 的修订清单。
- `poc/report/`：脱敏的请求/响应样例与 `openapi.json`。

**退出判据**
- **P0 全部通过** → 方案可行，进入 M1。
- V-21 或 V-23 失败 → 限制每用户单 key（或改 Customer 模式），修订设计后重评。
- V-20 失败且无退路 → 预算停服不成立，需 pre-call 钩子（v2 提前）。
- V-31 或 V-39 失败 → "终身 `spend` + 每月重算上限"的钱包映射不成立，需重新设计 4.8。
- 任一依赖企业版的能力（V-19、V-36）无开源替代 → 评估许可成本后再决定。

---

## 7. 受限项（须在报告中标注）

| 受限点 | 影响项 | 处理 |
|---|---|---|
| 无法重启/改配置 | V-39 中重启后持久性、默认用户参数 | 只读检查 + 标注"待部署方确认" |
| 不做多实例 | 预算变更跨实例传播（design §9） | 不测，仅记录部署形态（单/多实例、是否有 Redis） |
| 管理 key 权限未知 | 全部 | 前置检查时探测，权限不足的项标注受限 |
| 无法使用假上游或不能新增模型 | V-02、V-23、V-24、V-25 | 退回真实模型：小请求 + 花费上限；V-23 用长输出拉长时间窗；V-25 无法制造故障的子项标注受限 |
| 假模型元数据是自己配的 | V-26 | 只验证字段齐全与计算逻辑；`safety_reserve` 金额合理性须对照实例已有真实模型 |
| 无法造日界点数据 | V-15、V-16 | 对照已有历史数据 / spend logs |

---

## 8. 设计修订线索（执行前已知，供对照）

1. `spend` 的官方定义是"预算计数器，预算重置时清零"。设计依赖"不设 `budget_duration` 即永不重置"，需 V-31、V-39 实证。
2. `/user/new`、`/user/update` 现有 `blocked` 字段；design 3/4.4 写"规范标注未实现"，需在目标版本复核后更新（本设计仍不依赖它）。
3. `internal_user_viewer` 在文档中疑似弃用，V-04 需确认；`/key/{key}/regenerate`、部分报表可能是企业版，V-19、V-36 确认。
4. `/key/list` 的 `size` 上限为 100，`/user/daily/activity` 的 `page_size` 上限为 1000，适配层需循环分页。
5. `/user/daily/activity` 的 `timezone` 文档示例为"480 for PST"，与 design 4.3 写的"UTC+8 传 −480"需 V-15 实测确认符号。
6. `/key/generate` 另有 `throttle_on_budget_exceeded`、`default_estimated_output_tokens` 等字段，可能对缩小并发超支窗口有用，V-24 顺带评估。
