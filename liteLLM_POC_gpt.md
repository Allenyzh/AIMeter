# AIMeter × LiteLLM API PoC 计划与实现说明

PoC 待执行，覆盖设计 §4.1–4.6、§4.8。目标是在不修改 LiteLLM 源码、不直接访问 LiteLLM 数据库的前提下，验证 AIMeter 能否通过管理 API 实现预付钱包、自服务和自动停服。 [AIMeter 设计文档](docs/design.md)

首轮锁定设计指定的 **LiteLLM Proxy `v1.108.2` 开源版**。官方在线 OpenAPI 本次查阅时为 `1.109.0`，请求和响应以测试实例的 `/openapi.json`、目标版本源码及实际调用为准。交付前在计划部署的镜像、配置和许可证上重跑契约测试。以下是文档和源码核对所得的可行性判断，运行结果待记录。 [官方 API Reference](https://docs.litellm.ai/api-reference/) · [在线 OpenAPI](https://docs.litellm.ai/openapi.json) · [v1.108.2 发布记录](https://github.com/BerriAI/litellm/releases/tag/v1.108.2)

## 1. 可行性与优先级

| 设计 | `design.md` 预期的 LiteLLM API | 初步判断 | 首轮关键验收 |
| --- | --- | --- | --- |
| 4.1 开户 | `POST /user/new` 建用户，`POST /key/generate` 发 key，`GET /v2/user/info` 读取初始 `spend` | 有创建用户、分配 virtual key 的 API。角色与路由组合需实测 | 两把 key 都归属于新用户。充值前不能调用，充值后能调用，调用管理 API 被拒。冲突账号保持原状 |
| 4.2 余额 | `GET /v2/user/info?user_id=...` 读取 `spend` 和 `max_budget` | 有累计 `spend` 和预算读取。余额、预计扣费和停服原因由 AIMeter 计算 | 核实响应字段、精度以及缓存失效，区分钱包余额与可用余额 |
| 4.3 月度用量 | `GET /user/daily/activity` 按 `user_id`、起止日期和 `timezone` 分页查询，汇总为月度用量 | BETA 日报能提供分项。日期过滤、时区和请求计数口径决定是否满足要求 | 分页合计正确，用户隔离，月首/月末归属正确。测试固定偏移和生产结算时区 |
| 4.4 停服 | `POST /user/update` 改预算以停复服，`GET /user/list` 批量对账，`GET /key/list` 核对用户的 key，`GET /model_group/info` 读取模型价格与 token 上限以计算保留额。明细对账可选用 `GET /spend/logs`（设计 §6） | 付费模型可用预算作为候选拦截机制。目标版本对免费模型存在例外，用户级并发和停复服生效时间需实测 | `0 = 0` 和正数相等时，两把 key 均被拒。跨 key 的总并发最多 2。付费及零价模型均达到已选停服策略的预期 |
| 4.5 充值 | `POST /user/update` 下发由充值账本重算的 `max_budget` | 绝对预算可由 `/user/update` 投影。订单、幂等、故障恢复由 AIMeter 实现 | 重复订单只入账一次，远端写成功但响应丢失可以恢复，跨月并发归属确定 |
| 4.6 自服务 | 概览与用量复用 `GET /v2/user/info`、`GET /user/daily/activity`。Key 管理列出 `POST /key/generate`、`POST /key/update`、`POST /key/delete`。账单与充值记录由 AIMeter 提供 | 查询与账单适配可行。Key 新建、改属性、删除有接口。开源版轮换用新建再删除 | 明文只返回一次。跨用户 key 操作在 AIMeter 被拒。轮换及失败重试后 key 状态可核对 |
| 4.8 钱包与结算 | `GET /v2/user/info` 读取结算时的 `spend` 并回读新预算，`POST /user/update` 下发下一周期的 `max_budget`。用量展示复用 `GET /user/daily/activity` | AIMeter 能基于累计 `spend` 自行结算。可行性取决于 `spend` 单调、预算确实拦截及账本同步 | 保底、折算、滚存、迟到费用、超支和结算重跑符合账本预期 |

先跑 **P0** 的开户默认停服与权限、双 key 用户预算与并发、`spend` 单调及正成本、用量日期和用户隔离。再跑 **P1** 的充值、月结、轮换和异常恢复。每项记录 `PASS`、`FAIL` 或 `BLOCKED`，附镜像 digest、版本、许可证、配置、脱敏响应和耗时。

## 2. 准备环境与数据

- 优先用独立 Docker Compose 环境运行一个 LiteLLM Proxy。LiteLLM 与 AIMeter PoC 共用 PostgreSQL 服务时创建两个数据库、两个应用账号。LiteLLM 配置 `DATABASE_URL` 和 `LITELLM_MASTER_KEY`，只绑定本机测试端口。应用测试只通过 HTTP 获取 LiteLLM 数据。 [官方 Compose 快速入门](https://docs.litellm.ai/docs/proxy/docker_quick_start) · [虚拟密钥配置](https://docs.litellm.ai/docs/proxy/virtual_keys)
- 配两种 OpenAI 兼容假模型 `poc-paid-a`、`poc-paid-b`，再加一条明确配置输入和输出单价都为 `0` 的 `poc-free`。固定假上游返回 `prompt_tokens=10`、`completion_tokens=5`。A 的输入/输出单价分别设为 `$0.001/$0.002` 每 token，单次预期 `$0.020`。B 改单价以验证按模型汇总。假上游用独立请求计数和并发峰值验证请求是否过了 Proxy；准备可控延迟、流式结束或取消及固定 5xx 模式。模型或部署要能区分，避免共享同一个定价键。 [自定义价格](https://docs.litellm.ai/docs/proxy/custom_pricing) · [价格单位与计算规则](https://docs.litellm.ai/docs/proxy/model_cost_map)
- 每次运行创建用户 A（两把 key）、用户 B（单独的 key 和用量）与不属于 AIMeter 的对照用户。ID 和 `key_alias` 带本次运行前缀。只有创建清单中、经过归属校验的对象可写或清理。用假邮箱、固定提示词。运行日志仅记路径、状态码、错误类型、脱敏的对象标识和计时。
- 使用现成实例时，沿用已有获准的测试模型和账号范围。需要重启、改全局配置或布置可控上游的用例，在独立环境补跑。

### 2.1 最小启动配置

准备 Docker Compose v2、`curl`、`jq` 和 `openssl`，把以下示例保存到隔离的临时目录。用 `compose.yaml` 启动 LiteLLM、测试数据库和假上游，另给 AIMeter DB 配独立连接串。`LITELLM_LOCAL_MODEL_COST_MAP=True` 固定镜像内置价格表，运行报告记录实际模型与单价。 [官方 Compose 快速入门](https://docs.litellm.ai/docs/proxy/docker_quick_start) · [版本镜像](https://github.com/BerriAI/litellm/releases/tag/v1.108.2) · [模型价格表](https://docs.litellm.ai/docs/proxy/model_cost_map)

```yaml
services:
  db:
    image: postgres:16
    environment:
      POSTGRES_USER: litellm
      POSTGRES_PASSWORD: poc-local-only
      POSTGRES_DB: litellm
    healthcheck:
      test: ["CMD", "pg_isready", "-U", "litellm", "-d", "litellm"]
      interval: 2s
      timeout: 2s
      retries: 20
  upstream:
    image: python:3.12-slim
    working_dir: /app
    volumes: ["./upstream.py:/app/upstream.py:ro"]
    command: ["sh", "-c", "pip install --no-cache-dir fastapi uvicorn && uvicorn upstream:app --host 0.0.0.0 --port 8000"]
  litellm:
    image: ghcr.io/berriai/litellm:v1.108.2
    environment:
      DATABASE_URL: postgresql://litellm:poc-local-only@db:5432/litellm
      LITELLM_MASTER_KEY: ${LITELLM_MASTER_KEY:?set LITELLM_MASTER_KEY}
      LITELLM_LOCAL_MODEL_COST_MAP: "True"
    ports: ["127.0.0.1:4000:4000"]
    volumes: ["./config.yaml:/app/config.yaml:ro"]
    command: ["--config", "/app/config.yaml", "--port", "4000"]
    depends_on:
      db:
        condition: service_healthy
      upstream:
        condition: service_started
```

`config.yaml` 先配置 A。跑 B 与零价对照时复制一项，同时修改 `model_name`、`litellm_params.model` 和价格。零价对照把两个单价显式设为 `0`，并用 `/model_group/info` 回读确认。

```yaml
model_list:
  - model_name: poc-paid-a
    litellm_params:
      model: openai/poc-paid-a
      api_base: http://upstream:8000/v1
      api_key: sk-poc-fixture
    model_info:
      mode: chat
      max_input_tokens: 100
      max_output_tokens: 20
      input_cost_per_token: 0.001
      output_cost_per_token: 0.002
```

把以下 handler 保存为 `upstream.py`。先跑通单次计费，再从 fixture 加入阻塞和释放信号、失败响应、SSE 流式 `usage` 和请求计数。在并发测试里，阻塞到所有客户端请求均发出后再释放，以观察真正重叠的请求。

```python
import time
import uuid

from fastapi import FastAPI

app = FastAPI()


@app.post("/v1/chat/completions")
async def complete(body: dict):
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": body["model"],
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }
```

```bash
export LITELLM_MASTER_KEY="sk-$(openssl rand -hex 32)"
docker compose up -d
docker compose logs --tail=30 litellm upstream
```

等 Proxy 完成数据库初始化且假上游启动后再发测试请求。重启持久性用例重启 `litellm` 服务并保留原 `db`，结算恢复用例另建 AIMeter 的数据库和账号。

### 2.2 先固化 API 契约

```bash
export LITELLM_URL=http://127.0.0.1:4000
# LITELLM_MASTER_KEY 由本地测试环境注入。关闭 shell xtrace。
umask 077
POC_DIR=$(mktemp -d)
curl -fsS "$LITELLM_URL/openapi.json" -o "$POC_DIR/openapi.json"
jq -r '.info.version' "$POC_DIR/openapi.json"
jq -r '.paths | keys[] | select(test("^/(v2/user|user|key|model_group|spend)/"))' \
  "$POC_DIR/openapi.json"
```

在同一 shell 中定义下面的 helper。管理 API 用后端凭据，模型请求用本次创建的 virtual key。故意失败的步骤保留状态码与脱敏错误体。管理写请求可能超时并在服务端完成，创建和删除的重试策略见后续章节。

```bash
admin() {
  curl -sS --max-time 15 --fail-with-body \
    -H "Authorization: Bearer ${LITELLM_MASTER_KEY:?missing}" "$@"
}
chat() {
  curl -sS --max-time 20 --fail-with-body \
    -H "Authorization: Bearer $1" -H 'Content-Type: application/json' \
    -d '{"model":"poc-paid-a","messages":[{"role":"user","content":"ping"}],"max_tokens":5}' \
    "$LITELLM_URL/v1/chat/completions"
}
```

## 3. 逐项实现与验收

### 4.1 开户与权限 · P0

先在 AIMeter 保存带操作 ID 的开户记录。用 `POST /user/new` 创建 `internal_user_viewer`，传 `auto_create_key:false`、`max_budget:0`、`max_parallel_requests:2`、`teams:[]`，省略 `password` 与 `budget_duration`。检查 `default_internal_user_params` 和 `default_key_generate_params` 是否注入周期或改写额度。创建后以 `GET /v2/user/info` 读初始 `spend`，记录首个未开通周期，再用 `POST /key/generate` 创建无 key 级预算、绑定 `user_id` 的 key。核对 key 的 `team_id` 为空，避免走团队预算路径。指定 `allowed_routes` 时省略 `key_type`，`key_type:"llm_api"` 会改用预设路由组。邀请链接由 AIMeter 自行生成。 [用户创建 API 与冲突处理](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/internal_user_endpoints.py#L191-L283) · [发 key 源码](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/key_management_endpoints.py#L844-L859) · [预算适用对象](https://docs.litellm.ai/docs/proxy/users)

```bash
POC_USER="aim-poc-$(openssl rand -hex 6)"
admin -H 'Content-Type: application/json' \
  -d "$(jq -nc --arg id "$POC_USER" '{user_id:$id,user_email:($id+"@example.test"),user_role:"internal_user_viewer",max_budget:0,max_parallel_requests:2,auto_create_key:false,teams:[],metadata:{aimeter_poc_operation:$id}}')" \
  "$LITELLM_URL/user/new"

admin --get --data-urlencode "user_id=$POC_USER" "$LITELLM_URL/v2/user/info"
gen_key() {
  admin -H 'Content-Type: application/json' \
    -d "$(jq -nc --arg id "$POC_USER" --arg alias "$POC_USER-$1" '{user_id:$id,key_alias:$alias,models:["poc-paid-a"],allowed_routes:["/v1/chat/completions"]}')" \
    "$LITELLM_URL/key/generate"
}
gen_key a > "$POC_DIR/key-a.json"
gen_key b > "$POC_DIR/key-b.json"
KEY_A=$(jq -er .key "$POC_DIR/key-a.json")
KEY_B=$(jq -er .key "$POC_DIR/key-b.json")
```

1. 先用两把 key 请求付费模型，验证未充值时没有流量到上游。再用小额正预算放开同样的请求，证明 key、角色、模型授权和路由均有效。用同一把已放开的 key 请求 `/key/generate`、`/key/update`、`/key/delete`、`/v2/user/info`、`/user/daily/activity`，发送语法有效的测试数据以确认是权限拒绝。再核实未列入 `allowed_routes` 的模型路由别名（如 `/chat/completions`）。无密码、无 LiteLLM 邀请且无 SSO 的开户用户无法完成 LiteLLM 本地登录，访问 `/ui` 即使显示登录页也不等于登录成功。公开入口按设计只转发已选数据面路由。`llm_api_routes` 包含的路径比单一推理端点更多，PoC 从字面路径开始。 [v1.108.2 路由校验](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/auth/route_checks.py#L82-L142) · [Admin UI](https://docs.litellm.ai/docs/proxy/ui)
2. 重复同一 `user_id`，以及新 ID 配大小写变体的同一邮箱。预期冲突，验证先前用户的角色、预算和 key 保持原状。`/user/new` 响应丢失或 `/key/generate` 中途失败时，用本次操作的用户 ID、操作标记和 alias 回查。只续作能确认由同一操作创建的对象。已创建但明文丢失的 key 应先撤销再生成替代 key。 [v1.108.2 用户创建源码](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/internal_user_endpoints.py)
3. 官方 RBAC 文档已把 `internal_user_viewer` 标为弃用。部署版如需换角色，用同一套授权矩阵验证候选角色。若要试用受限管理 key，以绑定专用 `proxy_admin` 用户的 key 加明确的 `allowed_routes` 开始，逐个验证本计划的管理调用和白名单之外的拒绝。路径白名单无法限定请求参数里的用户归属，写入前仍按 AIMeter 的已关联用户校验。用 master key 时在后端持有并限制管理面网络入口。 [LiteLLM RBAC](https://docs.litellm.ai/docs/proxy/access_control)

### 4.2 余额查询 · P0

适配器调用 `GET /v2/user/info?user_id=...`。预期使用顶层 `spend`、`max_budget`，按实例 OpenAPI 和实际响应固化 DTO，读取 `spend`、预算及可能为空的字段。用 Python `Decimal` 从 JSON 数值解析金额，钱包、账单按分处理，原始 `spend` 记录精度与响应保持一致。PoC 对有小数的预算单独跑回读、相等和只差最小精度的边界用例。正常预算采用不向上多发额度的舍入，停服按目标版本验证过的表示下发。 [官方 OpenAPI](https://docs.litellm.ai/openapi.json)

```text
limit           = spend_start + wallet_start + topups_total
balance         = max(limit - spend, 0)
available       = max(balance - safety_reserve, 0)
usage_to_date   = spend - spend_start
estimated_fee   = max(usage_to_date, min_fee_cycle) if activated else 0
budget_has_room = max_budget is not null and max_budget > spend
```

假定周期起始 `spend=4.00`、钱包 `$20`、已充值 `$10`、`reserve=$1`、当前 `spend=9.00`、保底 `$8`。应显示钱包 `$25`、可用 `$24`、本月用量 `$5`、预计扣费 `$8`。手动停服后钱包余额仍是 `$25`，服务状态结合本地周期、余额、`manual_hold` 和实际预算投影给出。回读异常、`spend` 回退或预算待同步时，显示对应状态。缓存 10–30 秒，仅按服务端用户 ID 分键，充值、月结和停复服时失效。验收同时检查实际模型调用状态及用户 B 的数据不随 A 变动。

### 4.3 月度用量 · P0

先以 UTC 实现。`GET /user/daily/activity` 在目标版本为 BETA，传准确的 `user_id`、`start_date` 和 `end_date`（首尾日期都包含）、`timezone=0`、`page`、`page_size`。实例开源配置实测权限和状态码。下面的单页命令用于保存契约样例，执行时把日期换成已产生用量的月份首尾。 [v1.108.2 日用量接口](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/internal_user_endpoints.py#L2593-L2714)

```bash
admin --get "$LITELLM_URL/user/daily/activity" \
  --data-urlencode "user_id=$POC_USER" \
  --data-urlencode "start_date=2026-11-01" \
  --data-urlencode "end_date=2026-11-30" \
  --data-urlencode 'timezone=0' \
  --data-urlencode 'page=1' \
  --data-urlencode 'page_size=1'
```

- 合并各页 `results[].metrics` 中的 `spend`、`prompt_tokens`、`completion_tokens`（以及 `total_tokens`）、`api_requests`。用 `results[].breakdown.models` 的分组指标生成按模型明细，若界面展示的是 Proxy 模型组别名，则使用 `model_groups`，两套维度分别核对。按 `metadata.has_more` 翻到最后一页。同一天、同一模型可能跨页出现，按日和维度累加。`metadata.total_*` 是该页合计。不可把总计和各维度重复相加。 [v1.108.2 分页与聚合源码](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/common_daily_activity.py#L822-L905)
- A 用两把 key 调两个付费模型，B 另发一条。等待日报可见后用 `page_size=1` 迫使翻页，再用大页重跑，期望金额、tokens、请求数和模型拆分一致，A 不含 B。用流式完成、失败、预算拒绝各发一次，记录哪些请求进入 `api_requests` 及其费用，前端按已验证的统计口径展示。月度数据在可见延迟窗口后固化到 `monthly_usage`，从月结的 `spend` 差值读取正式账单。 [LiteLLM 用量口径说明](https://docs.litellm.ai/docs/proxy/endpoint_activity)
- **非 UTC 月份需要调整设计。** 参数按 JavaScript offset 约定传分钟（UTC+8 为 `-480`），但 `v1.108.2` 默认不调整起止日期。`include_current_utc_day=true` 只可能延长当前查询到当天的 UTC 桶，历史区间不受影响。报表已按 UTC 日期聚合，在夏令时切换点分段查仍无法拆分各 UTC 日内的用量。在 `Asia/Shanghai` 当地 3 月 1 日 00:00（例如 `2027-02-28T16:00:00Z`）两侧各发一条测试请求。同一 UTC 日的两条记录在本地分别属于 2 月、3 月。用 `timezone=0` 和 `-480` 查询同一历史范围，比对日桶。可任选固定偏移的当地边界做快速预检，精确月边界用例应定时发请求或使用已产生的测试数据。 [v1.108.2 日期查询源码](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/repositories/daily_activity_sql.py#L39-L68)
- 若产品要求精确的非 UTC 统计，PoC 再验证 `GET /spend/logs/v2` 能否按已知用户或 key 精确过滤，保留期能否覆盖快照生成窗口。传 UTC `start_date`/`end_date`，用日志 `startTime` 转为 `billing_timezone` 后按本地日期分组。在 AIMeter 以 `[start, end)` 二次过滤并跨页按 `request_id` 去重，覆盖夏令时的 23/25 小时日。遇到 `total_is_capped` 时缩小时间片或继续取页确认完整性。若以日志结果替换日报的部分或全部统计，需要明确修改 4.3 的展示口径。 [分页日志 API](https://docs.litellm.ai/docs/proxy/cost_tracking#paginated-spend-logs---spendlogsv2) · [v1.108.2 日志查询参数](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/spend_tracking/spend_management_endpoints.py#L2547-L2605)

### 4.4 余额耗尽、手动停服与恢复 · P0

`POST /user/update` 只写 `user_id` 和绝对 `max_budget`。目标版本在参与个人预算检查的付费路径上，用共享的用户计数，在 `spend >= max_budget` 时拒绝，包含 `0 = 0`。用 4.1 创建的两把 key 检查零额、预算相等、耗尽和恢复。分别记录管理请求响应与数据面的实际准入，二者可能不同步。下面的命令打开预算、等待 `$0.020` 入账后再以回读的 `spend` 触发停服。 [v1.108.2 个人预算检查](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/auth/auth_checks.py#L1360-L1395) · [v1.108.2 用户信息与更新](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/internal_user_endpoints.py)

```bash
set_budget() {
  admin -H 'Content-Type: application/json' \
    -d "$(jq -nc --arg id "$POC_USER" --argjson cap "$1" '{user_id:$id,max_budget:$cap}')" \
    "$LITELLM_URL/user/update"
}
user_info() {
  admin --get --data-urlencode "user_id=$POC_USER" "$LITELLM_URL/v2/user/info"
}
set_budget 1
chat "$KEY_A"
# 等待 user_info 的 spend 相比基线增加 0.020，再执行下面三行。
SPEND=$(user_info | jq -er '.spend | numbers')
set_budget "$SPEND"
user_info | jq '{user_id,spend,max_budget,budget_duration,budget_reset_at}'
# 两把 key 都应拒绝，记录状态码和错误体。再 set_budget 1 并重试。
chat "$KEY_A"
chat "$KEY_B"
```

| 用例 | 操作与验收 |
| --- | --- |
| 预算判定与双 key 共用 | 测 `spend=max_budget=0`、正数相等、略高于 `spend` 和超过 `max_budget`。另设小额阈值，用 A、B 交替消耗，证明任一 key 的消费会减少另一把 key 的剩余额度。用已知可消费的正额作对照，避免把权限拒绝当作预算拒绝。拒绝要有预算错误且请求未到假上游。 |
| 人工停复服和免费模型 | 测 `manual_hold` 写入等于 `spend` 后禁止付费模型，充值、对账和月结仍维持停服，`unhold` 时从当前账本重算。独立 key 授权 `poc-free`，用明确零价和同一归属验证例外。要求停掉全部模型时，PoC 选择仅开放付费路径，或额外验证 `/key/block`、`/key/unblock` 覆盖所有有效 key 及停服期间的新建和轮换。 |
| 用户级并发 | 预算设得充足，以 A、B 同时发 4 个阻塞请求，比对单 key 4 个请求、有和无 key 级 `max_parallel_requests=2` 的对照。以假上游的**该用户总并发峰值 ≤ 2**为通过标准。验证限流错误及完成、取消后能释放计数。 |
| 记账与预算生效 | 分别记录上游响应结束到 `spend` 可见、日报可见和因余额耗尽拒绝请求的时间。主动降额和恢复后，用已预热的付费模型请求测量预算生效时间。记录消费批写间隔及实测延迟。 |
| 残余超支 | 将剩余额度设在约一个请求成本附近，测两条及更多同时请求、短请求连续波次、SSE 结束/断开和上游失败。分清调用前的预算预留与调用后的实际费用。记录到达上游的数量、费用写入时间、`max(spend − max_budget, 0)` 及超出钱包部分。出现残余超支时，钱包归零，差额记 `overdraft` 并告警。 |
| 单调累计 | 不设周期重置，检查 `budget_duration` 和 `budget_reset_at` 未被默认配置填充。更新预算、充值、月结、重启测试实例后确认 `spend` 保持原有累计值，后续付费请求继续增加。 |

源码明确允许已耗尽预算的用户调用零价格模型，并包含默认的请求前预算预留。设计中的停服范围与事后记账假设需要按上述用例修订。目标版本的旧限流器给用户层用了无实际限制的值，v3 实现将 `max_parallel_requests` 用在 key 层。若双 key 实测超出总并发 2，可评估单 key 加 key 级并发限制并重测，或在推理入口加按用户计数的准入控制。单 key 方案还需验证轮换过渡期间的总并发。 [v1.108.2 零价和预算预留](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/auth/user_api_key_auth.py#L3690-L3752) · [旧版限流器](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/hooks/parallel_request_limiter.py#L391-L414) · [v3 限流器](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/hooks/parallel_request_limiter_v3.py#L3067-L3119)

`safety_reserve` 用 `GET /model_group/info` 的 `data[]` 读取模型组额度和价格。对于常规定价的 token 模型，按 `max_input_tokens × input_cost_per_token + max_output_tokens × output_cost_per_token` 取最坏单次成本，再乘实际验收通过的用户级并发上限。A 的 fixture 单次最坏 `$0.140`，并发 2 的保留额 `$0.280`。核对 `/model/info` 或部署配置里的实际可达模型、不同部署、回退路径和非 token 定价。缺少字段、自动路由、缓存/分级价格等情况需配置可验证的固定保留额，或缩减开放模型范围。只有价格、并发和实际超支观测都支持时，才能用这个数值作为业务缓冲。 [v1.108.2 模型组接口](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/proxy_server.py#L15959-L16013) · [模型价格表](https://docs.litellm.ai/docs/proxy/model_cost_map)

对账从 AIMeter 已确认的本地用户 ID 出发，以 `GET /v2/user/info?user_id=...` 精确查询。设计中的 `/user/list` 在 `v1.108.2` 用单个 `user_ids` 时是子串匹配，可能读到对照用户的费用。按本地 ID 调 `/key/list` 分页，用返回的 token 与 `user_keys` 匹配。对同一未知 key 连续跑两轮只写一条告警，由管理员处理。测试人工调大/调小预算、`spend` 回退、用户 A 的 ID 与对照用户有相同前缀。只对已关联用户执行额度更正、停服或恢复。 [v1.108.2 用户列表过滤](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/internal_user_endpoints.py#L2115-L2127)

### 4.5 手动充值 · P1

LiteLLM 侧只需 `POST /user/update` 写绝对额度、`GET /v2/user/info` 回读。最小 AIMeter 实现可用 PostgreSQL 的 `topups(order_id UNIQUE, user_id, amount, status, cycle_month)`、`billing_cycles` 和一条每用户待同步记录。通过服务端 CLI 或测试函数发起充值即可验证 4.5。采用每用户锁串行处理充值、结算、停复服与对账写入；PoC 可用独立数据库连接持有会话级 advisory lock，覆盖多个短事务和 HTTP 调用，退出时释放连接及锁。

1. 提交 `pending` 订单。同 `order_id`、同用户和金额返回既有结果，不同内容返回冲突。用户锁内确定要应用的周期，写入 `cycle_month`。计算预期投影时把该笔 `pending` 金额算入一次，首页和账本仍仅显示已提交的 `applied` 金额及同步状态。
2. 将本次计算所用的周期以及待投影状态先持久化，然后写入绝对 `max_budget = spend_start + wallet_start + applied_topups + this_pending_topup − safety_reserve`。同一套开通、手动停服、余额不足和异常回退规则统一决定是否投影为停服预算。回读成功后，在一个事务中将订单置 `applied`、更新周期汇总、清掉待同步标记并失效余额缓存。
3. 远端更新超时或本地提交前崩溃，执行恢复任务。先读取已持久化的订单、归属周期、远端状态，必要时重算并重试同一绝对额度。处理完不确定的旧投影后再执行后续充值或跨月操作。若正在处理手动停服，按当前停服规则决定下一次投影，过期的重试不能直接写历史金额。若请求超时后仍可能迟到并覆盖较新的预算，暂停该用户的后续额度写入并验证读回收敛，超过窗口写告警。PoC 要注入延迟返回与迟到写入，两者分别验证。

| 故障用例 | 通过条件 |
| --- | --- |
| 同一 `order_id` 并发发两次，第三次改金额 | 只加款一次。第三次冲突。`topups_total` 和预算增量一致 |
| 远端收到前失败、已写成功却丢响应、回读成功但本地崩溃 | 恢复后只存在一条 `applied`，远端与当前账本一致。记录已写远端而未提交本地期间是否发生了消费 |
| 充值与月结/手工停服同时执行 | 归属一个周期，停服不会被重试解除，旧投影不会覆盖新周期预算 |
| 未开通与已开通过但额度耗尽 | 前者分别充到门槛前和门槛处检查状态，后者只要可用额度重新为正，且无手动停服，即可恢复 |

### 4.6 用户自服务与 Key 轮换 · P1

用最小 FastAPI 测试路由验证数据契约。用测试会话注入当前用户，确认 `/api/me/*` 的用户 ID 取自会话。概览组装 4.2 的余额、保底、预计收费及停服原因；用量由 4.3 提供；账单、充值和提醒直接查 AIMeter 的周期及账本。对概览、月度用量、已结算账单和充值记录分别保存一份脱敏响应，与 fixture 的账本逐项比对。

Key 写操作用服务端管理员凭据。先查本地 `user_keys` 的内部 ID 和归属，再取 LiteLLM ref 调远端。新建响应 `key` 是明文，仅本次向用户展示；持久化 `token_id`、后四位、alias 和归属。以目标实例验证 `token_id` 和 `/key/list` 完整对象的 `token` 一致，并可用作更新和删除的哈希标识。 [v1.108.2 创建 Key 响应](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/key_management_endpoints.py#L1548-L1574) · [v1.108.2 Key 删除源码](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/key_management_endpoints.py#L4054-L4134)

```bash
admin --get "$LITELLM_URL/key/list" \
  --data-urlencode "user_id=$POC_USER" \
  --data-urlencode 'return_full_object=true' \
  --data-urlencode 'substring_matching=false' \
  --data-urlencode 'page=1' \
  --data-urlencode 'size=1' | jq '{total_count,current_page,total_pages}'

# 在测完 KEY_A 后运行。生产实现先验证用户归属，再选择该 ref。
KEY_A_REF=$(jq -er .token_id "$POC_DIR/key-a.json")
admin -H 'Content-Type: application/json' \
  -d "$(jq -nc --arg ref "$KEY_A_REF" '{keys:[$ref]}')" \
  "$LITELLM_URL/key/delete"
```

- `/key/list` 用 `page` 和 `size`，依 `total_pages` 翻页，并核对每条完整记录的 `user_id`。用对照用户与 A 的近似 ID 验证精确匹配。`/key/update` 用 `{key:<ref>,key_alias:<new alias>}` 修改属性，旧明文仍应可用。`/key/delete` 后用原 key 实际调用确认吊销，并确认同用户另一把 key 不受影响。 [v1.108.2 Key 列表](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/key_management_endpoints.py#L6342-L6410) · [官方 OpenAPI](https://docs.litellm.ai/openapi.json)
- 目标版本 `/key/regenerate` 有 Enterprise 校验。开源 PoC 用 `/key/generate` 创建同归属、同模型与路由权限的新 key，核对后吊销旧 ref。测试轮换后新 key 可用、旧 key 被拒。用操作 ID 记录两把 key 的过渡状态，覆盖生成后丢响应、旧 key 吊销失败、数据库提交失败时的补偿。若选用单活 key 的并发方案，PoC 应用先撤旧再启用新的带短暂中断方案，或验证两把 key 在轮换期间仍受同一个用户级并发限制。 [v1.108.2 原生轮换许可](https://github.com/BerriAI/litellm/blob/v1.108.2/litellm/proxy/management_endpoints/key_management_endpoints.py#L5733-L5749)
- 以 A 的会话请求更新和删除 B 的本地 key ID，确认没有管理调用发出。以 A 的 virtual key 从数据面直调同一管理操作，确认也被拒。验证查列表、看账单、重跑轮换操作时均不会重新显示历史明文。停服期间新发 key 仍执行同一停服规则。

### 4.8 预付钱包、结算与提醒 · P1

PoC 用可注入的应用时钟推进月份，仍由真实测试请求产生 LiteLLM 的累计 `spend`。这样可在同一天测试多个账本周期，真实用量的日期分桶仍按 4.3 独立验证。用 `Decimal`，在账本落款时明确按分四舍五入的时点，检查月中折算和非常小的 `spend` 差值。

```text
limit        = spend_start + wallet_start + topups_total
balance      = max(limit - spend, 0)
available    = max(limit - spend - safety_reserve, 0)
open_cycle   = balance >= min_fee_cycle and balance > safety_reserve
target_cap   = limit - safety_reserve if activated and may_serve else live_spend

usage        = spend_end - spend_start
charge       = round_cent(max(usage, min_fee_cycle) if activated else usage)
wallet_end   = max(wallet_start + topups_total - charge, 0)
overdraft    = max(charge - wallet_start - topups_total, 0)
next.start   = spend_end
next.wallet  = wallet_end
```

`may_serve` 同时要求无 `manual_hold`、无消费回退且 `available>0`。月初用完整最低月费。月中只在充值时重判首次开通，折算用当地日期和当月天数，含充值日。已开通周期保持当时的保底快照，后续充值恢复时只需重新有可用额度。PoC 以 `balance = max(limit − spend, 0)` 检查开通门槛。在有迟到消费的未开通月，这与设计伪代码直接使用 `wallet_start + topups_total` 的结果可能不同，测试需覆盖并确认最终口径。

1. 月末在用户锁内先处理旧周期中状态不确定的充值。读取一次 `spend_end`，校验未发生回退，保存关账快照、新周期初值及待同步标记，再写新周期的绝对预算。`(user_id, month)` 唯一键保证重复执行复用首次基线。回读成功后标记已同步。若费用在读完 `spend_end` 后才可见，差额自动落入下一周期。任务晚运行，读取前已可见的新增费用归旧周期。记录计划关账时间和实际采样时间。
2. 发现 `spend < spend_start` 时暂停开通及结算更新，记录告警并按验证过的停服机制执行。可额外记录最近一次确认的累计 `spend`，对疑似回退重读同一权威端点后告警。PoC 可通过适配器替身注入回退值，避免触碰真实用户的消费数据。
3. 在距月末 7/1 天用预计月末钱包和下一周期保底生成站内提醒。以用户、周期、提醒种类和距月末天数作为去重键，复算充值后已满足条件的情况。对 `projected_wallet_end >= min_fee` 但 `<= safety_reserve` 的情况单测，确认是否也提示所需充值额，避免提示与服务实际开通条件矛盾。

下表用 `$50` 完整最低月费与 `$1` 保留额。高额消费案例可用调整单位价格的假上游批量产生，算法边界也可分别用注入的 Decimal `spend` 测试。

| 场景 | 账本及数据面验收 |
| --- | --- |
| 月初 `$120`，用 `$20` | 扣 `$50`，余 `$70`，下月开通。新预算以本次 `spend_end` 为起点 |
| 月初 `$120`，用 `$80` | 扣 `$80`，余 `$40`，下月停服。下月第 1 天充 `$10` 至 `$50`，达完整门槛并恢复 |
| 30 天月第 16 天首次充值后余额 `$70`，当月用 `$10` | 当月保底 `$25`，扣 `$25`，滚存 `$45`，下月停服 |
| 整月未开通 | 零用量时零扣费。若有上一周期迟到的 `$0.02`，只扣 `$0.02`，下次重跑仍只扣一次 |
| `$120` 钱包实际用 `$121.20` | 钱包归零，`overdraft=$1.20`，只产生一条告警 |
| 月结后预算同步前崩溃，或旧月请求在快照后才入账 | 重跑复用同一 `spend_end`，下月 `spend_start` 不变。迟到费用只进新周期，手动停服继续有效 |
| 任务延迟、提醒重跑、折算额随日期变低 | 记录旧预算继续生效的窗口及实际关闭时刻。相同提醒去重。无充值的未开通周期不会因日期推进自动开通 |

## 4. 执行顺序与交付证据

建议用 `pytest + pytest-asyncio + httpx` 实现两组测试。一组直接向真实 LiteLLM 发 HTTP 请求，保存脱敏契约、原始计时和假上游计数；另一组跑 AIMeter 的充值、结算、会话归属与故障注入，并在关键动作后用真实 virtual key 验证停复服。应用层用真实 PostgreSQL，仅由测试适配器注入网络断连、丢响应和时钟，便于重复运行。

1. **第 1 轮**跑启动、4.1、4.2、4.4 付费/零价和并发。先用已知单次 `$0.020` 请求校验计费，确定预算方案和用户级并发能否进入下一轮。
2. **第 2 轮**跑 4.3、4.6 和 4.4 对账，确认日期时区策略、管理角色和开源轮换路径。
3. **第 3 轮**跑 4.5、4.8 的并发、结算和故障恢复。保存每个用例的初始钱包、`spend` 序列、目标/实际预算、HTTP 结果、上游计数及最终账本。结束时先吊销本次创建的 key，再清理本次成功开户的用户及专用测试环境。清除 `POC_DIR` 下保存的明文 key 文件。

进入 M1 前，需确定**允许的数据面模型和路由、每用户总并发上限的实现、月度展示的时区和统计口径**。如果 4.4 的共享预算无法可靠拦截，或者严格非 UTC 统计没有满足要求的接口，先修订相应设计并用同一验收用例重跑。充值和月结的通过条件同时包括账本只扣一次、预算回读一致和用户 key 的实际准入符合预期。
