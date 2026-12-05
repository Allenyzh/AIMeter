# LiteLLM 可行性 POC 计划

状态：计划（尚未执行）　依据：`docs/design.md` v0.1、LiteLLM 文档（https://docs.litellm.ai/api-reference/ 及 proxy 文档页）

目的：逐项验证"仅用 LiteLLM 管理 API，能否实现 design.md 的功能"。每项给出验证内容、方法、通过标准、不通过时的退路。本文只是计划，不含执行结果。

## 0. 公共准备

- **使用用户提供的现成 LiteLLM 实例**：由用户提供 API URL 和 master key（或具备管理权限的 key），**不自行部署、不做多实例测试**。运行前先确认版本（design.md 写的是 1.108.2）与开源/企业版许可。
- 连接信息通过环境变量传入（`LITELLM_URL`、`LITELLM_ADMIN_KEY`），不写入仓库、不进日志、不进报告；`poc/.env` 加入 `.gitignore`。
- **模型：以 fake-upstream 为主**。自写一个 OpenAI 兼容的假上游服务（`poc/fake_upstream/`，FastAPI，约 30 行），在 LiteLLM 实例上新增指向它的测试模型（模型名带 `aim-poc-` 前缀）：
  - `aim-poc-cheap`：普通单价；`aim-poc-expensive`：高单价（超支测试）；`aim-poc-long`：长输出、可配置延迟。
  - 单价由我们在模型配置中设定，`spend` 可精确预测；上游可按请求参数控制**延迟、报错、流式中途断开**。
  - 真实模型仅用于少量"对照"用例（P-02 币种/单价核对、P-27 对照实例原有模型的元数据），设花费上限。
- **前置条件（需你配合）**：
  1. **网络可达**：LiteLLM 实例必须能访问 fake-upstream 的地址。若 LiteLLM 在远端，fake-upstream 需部署在其可访问处（同内网主机，或临时隧道）；该服务只返回假数据，但仍应限制来源 IP 或加简单口令。
  2. **允许新增模型**：二选一——a) 实例启用了 `STORE_MODEL_IN_DB`，由 POC 用管理 key 调 `POST /model/new`、测完 `POST /model/delete` 增删测试模型（只动 `aim-poc-` 前缀的模型）；b) 你在 LiteLLM 配置里手工加这三个模型。请告知实例属于哪种。
  3. 若以上任一条件不满足，退回"仅用实例已有真实模型"的受限方案（见 3.5 表）。
- 测试脚本放 `poc/`，用 httpx + pytest，每项一个用例，输出"通过/失败/现象记录"。
- 先拉取并保存 `openapi.json`（api-reference 页是客户端渲染，文档页抓不到完整参数，**以 openapi.json 与实测为准**）。
- 已知需要警惕（来自文档阅读）：`internal_user_viewer` 文档标注已弃用；`/key/{key}/regenerate`、`model_max_budget`、自动轮换、团队成员权限、`/global/spend/report` 标注为企业版；`/user/daily/activity` 为 BETA。

## 1. 优先级

- **P0（否决项，失败则方案需重大调整）**：P-04、P-05、P-06、P-07、P-08、P-10、P-11
- **P1（影响细节设计）**：其余带 ★ 的项
- **P2（可延后）**：其余

## 2. POC 项（按 design.md 章节）

### A. 目标 1–3 与核心映射（§1、§3）

| ID | 设计项 | 验证内容 | 方法 | 通过标准 | 退路 |
|---|---|---|---|---|---|
| P-01 | §3 用户映射：`/user/new` 以自定义 `user_id` 建用户 | 自定义 `user_id`、`max_budget=0`、`budget_duration` 留空、`auto_create_key=false`、不传 password | 调用后 `GET /v2/user/info` 回读 | 字段按传入值落库；`user_id` 冲突时返回明确错误（支撑"冲突则开户失败"） | 开户前先 `GET /user/info` 判重 |
| P-02 | §3 币种 | `spend` 是否为 USD、与模型单价一致 | 打一次已知 token 数的请求，对比 `spend` 与 单价×token | 误差在浮点范围内 | 文档注明币种由模型单价决定 |
| P-03 | §4.1 `/v2/user/info` 响应结构 | 返回哪些字段（`spend`、`max_budget`、keys 列表等），是否含 `blocked` | 记录实际 JSON，生成 DTO | 含 `spend`、`max_budget`；确认无 `blocked` | 对照实际字段调整 DTO |

### B. 额度与停服（§3、§4.4、§4.8）——核心

| ID | 设计项 | 验证内容 | 方法 | 通过标准 | 退路 |
|---|---|---|---|---|---|
| P-04 ★P0 | 用户级 `max_budget` 对**该用户所有 key** 生效 | 同一用户 2 个 key（key 自身不设预算） | 把用户 `max_budget` 设为略高于当前 spend，两个 key 轮流请求直至超限 | 两个 key 合计超限后都被拒；返回码/错误信息可识别 | 若不生效：改"每用户单 key"+key 级预算，或评估 customer 模式 |
| P-05 ★P0 | 停服 = `max_budget` 设为当前 `spend` | 边界判定 `>=` 还是 `>`；不用 `blocked` | 设 `max_budget == spend` 后立即请求；再设 `spend + 1` 恢复 | 相等时被拒；恢复后请求成功 | 若相等仍放行：停服时设 `max_budget = spend − ε`（如 −0.01）或设为 0 |
| P-06 ★P0 | 预算变更生效延迟（单实例） | `/user/update` 后多久生效（含缓存） | 更新后每 200ms 请求直到状态改变，记录延迟 | 单实例 ≤ 数秒；记录分布 | 延迟大则调整对账频率、界面提示 |
| P-07 ★P0 | `spend` 只增不减，`max_budget` 更新不影响 `spend` | 不设 `budget_duration`，反复 `/user/update`，跨 `/user/update` 与重启 | 记录 spend 序列；检查是否有任何默认参数（`max_internal_user_budget`、`default_internal_user_params`）使其重置 | 全程单调不减，不被清零 | 若有周期重置：调整配置；仍不行则放弃"终身计数"方案 |
| P-08 ★P0 | 并发上限 `max_parallel_requests=2` 对用户所有 key 生效 | 用户级设置在多 key 下是否共享 | 2 个 key 同时发 4 个慢请求（mock 延迟）观察 429 数 | 用户级总并发 ≤2；否则判定为 key 级 | 限制每用户 1 个 key，或网关层限流 |
| P-09 ★ | 记账延迟与并发超支幅度 | 请求完成到 `spend` 更新的延迟；并发 2 时实际最大超支 | 高单价模型 + 大输出，预算设到剩余约 1 个请求，连发；统计超出量 | 超支 ≤ `safety_reserve`（2×最坏单请求成本） | 启用 `rpm/tpm_limit`；v2 pre-call 钩子 |
| P-10 ★ | 流式请求/失败请求的记账 | 流式中断、上游报错、客户端取消时是否计费、是否漏记 | 构造几类请求，对比 `spend` 与 `spend/logs` | 记账规则可预测，无大面积漏记 | 对账用 spend logs 校正；加入 §9 风险 |
| P-11 ★ | 浮点与舍入 | `max_budget`/`spend` 为浮点：下发 `limit − reserve` 后回读，比较 `spend >= max_budget` 的稳定性 | 用 NUMERIC(18,8) 值下发，回读比对；测边界值 | 回读值可与下发值在已定舍入规则下一致 | 统一保留 6 位并容忍 1e-6，写入"舍入规则" |
| P-12 | 回读校验 | `/user/update` 后回读 `/v2/user/info` 的 `max_budget` 是否一致 | 同 P-11 | 一致 | 重试逻辑已在设计中 |

### C. 开户与权限（§4.1、§4.7）

| ID | 设计项 | 验证内容 | 方法 | 通过标准 | 退路 |
|---|---|---|---|---|---|
| P-13 ★ | `internal_user_viewer` 角色 | 角色仍可用（文档标注弃用）；其 key 可调用模型；`/key/generate` 被拒 | 用该用户的 key 调 `/v1/chat/completions` 与 `/key/generate` | 模型调用成功、管理调用被拒 | 改用 `internal_user` + `allowed_routes` 限制，或团队权限方案 |
| P-14 ★ | key 的 `allowed_routes` | 取值格式（路由名/路由组）；限制后管理路由被拒、模型路由可用 | 生成带 `allowed_routes` 的 key，逐路由测试 | 能把 key 限制在模型调用 | 依赖角色限制 + 对账发现异常 key |
| P-15 | 用户无法登录 `/ui` | 未设密码的用户不能登录 UI | 尝试用邮箱登录 `/ui` | 无法登录 | 关闭 UI 或网络层隔离 `/ui` |
| P-16 | `POST /key/generate` 绑定 `user_id` | master key 代建的 key 是否归属用户、返回的 key 标识（哈希/token id）可用于后续 update/delete/info | 生成后调 `/key/info`、`/key/list` | 能取得稳定标识用于 `user_keys` | 以 `key_alias` 作为标识 |
| P-17 | 开户中途失败补偿 | `/user/new` 成功、`/key/generate` 失败后的重试幂等性 | 模拟失败后重试 | 重试不产生重复 key/用户 | 本地状态机 + 幂等 `key_alias` |

### D. 余额与用量查询（§4.2、§4.3）

| ID | 设计项 | 验证内容 | 方法 | 通过标准 | 退路 |
|---|---|---|---|---|---|
| P-18 ★ | `/user/daily/activity` 结构 | 参数（`start_date`/`end_date`/`timezone`/`user_id`/分页）、返回含 spend、tokens、requests、model 拆分 | 造多模型多日数据后查询，保存响应样例 | 满足"月度用量按模型拆分"所需字段 | 用 `/spend/logs/v2` 自行聚合 |
| P-19 ★ | `timezone` 参数语义 | 整数分钟、符号（UTC+8 传 −480）是否如设计；日边界是否按该偏移 | 在边界时间点造请求，分别用 −480 与 0 查询 | 日归属与偏移一致 | 以 spend logs 自行按时区聚合 |
| P-20 | daily 与 `spend` 差异 | daily 累计与 `spend` 在边界/失败请求上的差异 | 月内累计对比 | 差异小且可解释 | 界面标注参考口径（已在设计中） |
| P-21 | 分页与数据保留 | `page`/`page_size` 上限；历史数据保留期；是否能一次取整月 | 造 >1 页的数据 | 可循环取完；保留策略明确 | 已设计月度固化 |
| P-22 | `/user/daily/activity` 是否需要企业版 | 开源版可用 | 在开源配置下调用 | 可用 | 评估替代接口或购买许可 |
| P-23 | 用户隔离 | 查询带 `user_id` 时不泄露他人数据（后端可控，LiteLLM 侧确认 `user_id` 过滤有效） | 两用户交叉查询 | 过滤有效 | 后端再做一次过滤 |

### E. 对账与密钥核对（§4.4）

| ID | 设计项 | 验证内容 | 方法 | 通过标准 | 退路 |
|---|---|---|---|---|---|
| P-24 ★ | `GET /user/list` | 分页参数、返回 `spend`/`max_budget`、规模（1 万用户的耗时） | 批量建用户后扫描 | 单次扫描耗时可接受 | 对账改为按 `user_id` 查 `/v2/user/info` |
| P-25 ★ | `GET /key/list` 按 `user_id` 过滤 | 过滤参数、返回字段、是否包含 UI/其他方式创建的 key | 用 master key 与用户创建（若可）多种方式建 key，再列出 | 能列出该用户全部 key 并含可去重标识 | 用 `/user/info` 的 keys 数组 |
| P-26 | ~~预算变更跨实例传播~~ | **本轮不测**（不做多实例测试）。仅记录：向用户确认目标实例是单实例还是多实例/是否配了 Redis，写入报告，作为 design.md §9 该风险的已知前提 | 询问部署方 | 部署形态已记录 | 生产为多实例时再补测 |

### F. 模型与 safety_reserve（§4.4、§4.9）

| ID | 设计项 | 验证内容 | 方法 | 通过标准 | 退路 |
|---|---|---|---|---|---|
| P-27 ★ | `GET /model_group/info` | 是否返回 `max_input_tokens`、`max_output_tokens`、`input/output_cost_per_token`；是否仅含对调用者开放的模型 | 调用并核对所配置模型 | 字段齐全且与配置一致 | 使用 `/model/info` 或管理员手填（`fixed` 模式） |
| P-28 | `safety_reserve` 估算合理性 | 按公式算出金额是否可接受（长上下文模型会很大） | 用真实模型清单计算 | 在业务可接受范围 | `fixed` 模式 / 缩小开放模型 |
| P-29 | 模型可见性 | 用户可用模型就是 LiteLLM 中配置的；用户/key 的 `models` 限制是否生效 | 设置 `models` 后请求未授权模型 | 被拒 | 无 |

### G. Key 管理（§4.6）

| ID | 设计项 | 验证内容 | 方法 | 通过标准 | 退路 |
|---|---|---|---|---|---|
| P-30 ★ | 新建/删除 key | `/key/generate`、`/key/delete` 参数（按 key / key_alias） | 增删后回读 | 可靠、幂等 | 无 |
| P-31 ★ | key 轮换 | `/key/{key}/regenerate` 是否开源可用；`grace_period`；新旧 key 并存期 | 开源版调用；若不可用则测"新建+删除旧" | 找到可行路径 | 新建新 key 再删旧 key（无企业版依赖） |
| P-32 | `/key/update` | 修改 `key_alias`、`allowed_routes`，不影响预算 | 更新后回读 | 通过 | 无 |

### H. 受限管理 key（§8.1）

| ID | 设计项 | 验证内容 | 方法 | 通过标准 | 退路 |
|---|---|---|---|---|---|
| P-33 ★ | 用 `allowed_routes` 受限 key 替代 master key | 受限 key 能否完成 AIMeter 所需全部管理调用（见 §6 清单），且无法调用其他管理路由 | 用 proxy_admin 所有的受限 key 逐路由测试（含 `/user/new`、`/user/update`、`/v2/user/info`、`/user/list`、`/key/*`、`/user/daily/activity`、`/model_group/info`） | 清单内全部可用，清单外被拒 | 直接使用 master key，强化存放与网络隔离 |
| P-34 | master key 配置要求 | `sk-` 前缀、必须配数据库 | 按 §8.1 起实例 | 与文档一致 | 更新文档 |

### I. 备选与可选项（§6）

| ID | 设计项 | 验证内容 | 方法 | 通过标准 | 退路 |
|---|---|---|---|---|---|
| P-35 | `GET /spend/logs`（或 v2）明细对账 | 按 `user_id`/时间过滤，分页、1 万条上限 | 造数据后查询 | 能支撑月度校验 | 仅用 daily activity |
| P-36 | Customer 模式（备选） | `/customer/new`、`/customer/block`、`/customer/daily/activity` 能否满足单 key/无登录场景 | 仅在 P-04 或 P-13 失败时执行 | 能表达余额与停服 | — |

### J. 与 LiteLLM 无关、不需要 POC 的设计项

自建认证、会话、API 令牌、`topups`/`billing_cycles` 账本、月底结算、站内提醒、系统配置、前端——全部在 AIMeter 内实现，不依赖 LiteLLM 能力，无需 POC（结算算法可在 M1 用单元测试验证）。

## 3. 实现方案

### 3.1 目录与结构

```
poc/
  .env.example            # LITELLM_URL / LITELLM_ADMIN_KEY / FAKE_UPSTREAM_URL / POC_MAX_REAL_SPEND
  fake_upstream/          # 假上游：/v1/chat/completions（含流式），按请求头/参数控制延迟、报错、中断，返回固定 usage
  client.py               # httpx 封装：admin(管理 key) / user(virtual key)，超时、重试、错误统一处理
  conftest.py             # 全局 fixture：前置检查、测试用户/key 工厂、清理
  test_budget.py          # P-01~P-12
  test_roles.py           # P-13~P-17, P-33, P-34
  test_usage.py           # P-18~P-23
  test_reconcile.py       # P-24, P-25, P-26（仅记录）
  test_models.py          # P-27~P-29
  test_keys.py            # P-30~P-32
  test_logs.py            # P-35, P-36
  report/                 # 每项原始请求/响应样例（脱敏后的 JSON）
```

`client.py` 是 AIMeter 适配层的雏形，M1 可复用。

### 3.2 共享实例的安全约束（因使用现成实例）

- **只操作自己创建的对象**：所有测试用户 `user_id` 带前缀 `aim-poc-<运行ID>-`，key 的 `key_alias` 同前缀。绝不读取、修改、删除不带该前缀的用户或 key（与 design.md "只管理自己创建的用户"原则一致）。
- **前置检查**（`conftest.py` 会话级）：能连通、管理 key 有效、读取版本；任一失败整体中止。
- **清理**：每个用例结束与会话结束都按前缀清理（先删 key，再删用户）；清理失败只记录，不影响其他对象；另提供 `python -m poc.cleanup` 手动按前缀清理残留。
- **不改实例级配置**：不改 config、不重启、不调用 `/global/spend/reset` 等全局接口；**唯一例外**是经 `/model/new` 新增、并在结束时 `/model/delete` 删除带 `aim-poc-` 前缀的测试模型。依赖"重启/改配置"的验证（如重启后 `spend` 持久性、默认用户参数）仍为**只读检查**，其余写入报告的"待部署方确认"。
- **测试模型隔离**：测试用户的 `models` 只授权 `aim-poc-*`，避免误用真实模型。
- **真实模型花费上限**：`POC_MAX_REAL_SPEND`（默认如 $0.5）仅约束少量对照用例；fake 模型的"花费"不是真钱，不计入。`client.py` 对真实模型调用后累计读取，超限即中止；对照请求用极短 prompt 与小 `max_tokens`。
- **破坏性动作需确认**：运行前打印将执行的操作摘要；首次运行需 `--yes` 确认。

### 3.3 用例套路

固定为：**准备状态 → 调管理接口 → 用用户自己的 key 发真实请求 → 断言并存下原始响应**。

- P-05（停服边界）：建用户与 key → 发一次请求，读 `/v2/user/info` 得 `spend` → `/user/update` 设 `max_budget = spend` → 请求应被拒（记录状态码与错误体）→ 设 `spend + 1` → 请求应成功。
- P-04（多 key）：同一用户 2 个 key，交替请求至总额超限，断言两个 key 都被拒。
- P-06（生效延迟）：改预算后每 200ms 请求一次，记录翻转耗时，多次取分布。
- P-08（并发）：fake 上游设固定延迟（如 3s），`asyncio.gather` 同时发 4 个请求，统计 429 数；分别用 1 个 key 与 2 个 key 对比，判断限制是 key 级还是用户级。
- P-09（并发超支）：用 `aim-poc-expensive`，已知单请求成本 C；把用户 `max_budget` 设到剩余约 1×C → 并发连发（并发 2、并发 N）→ 比较实际超出量与 `safety_reserve = 2×C`；另测不同上游延迟（记账延迟）下的超出量；多轮取最大值。
- P-10（流式/失败）：用 fake 上游分别制造：正常流式、流式中途断开、上游 500、超时、客户端取消；对比 `spend`（已知单价×usage）与 `/spend/logs` 记录，得出各类请求的计费规则。
- P-11/P-12（精度）：下发 NUMERIC 值，回读比较，测边界值（如 `spend` 的最小增量附近）。
- P-18/P-19（daily activity 与时区）：先造一天内跨日界点附近的请求（需在接近日界点时执行，或用 `/spend/logs` 对照），分别用 `timezone=-480` 与 `0` 查询比较归属；无法造边界数据时改为"对照已有历史数据"。
- P-33（受限管理 key）：用 master key 生成带 `allowed_routes` 的管理 key，对 §6 清单内每个路由正向测试、清单外路由反向测试。

### 3.4 产出

- 每项结论为 **通过 / 失败 / 有条件通过 / 受限（未能验证）**，附原始响应样例。
- 汇总成 `docs/litellm-poc-report.md`，并列出对 design.md 的修订清单（角色弃用、企业版依赖、字段名等）。
- 开始前先下载 `openapi.json` 存入 `poc/report/`，作为接口参数的依据。

### 3.5 受限项（需在报告中明确标注）

| 受限点 | 影响项 | 处理 |
|---|---|---|
| 无法重启/改配置 | P-07 中重启与默认用户参数部分 | 只读检查 + 待部署方确认 |
| 不能多实例 | P-26 | 不测，仅记录部署形态 |
| 管理 key 权限未知 | 全部 | 前置检查时探测，权限不足的项标注受限 |
| fake-upstream 不可达或不能新增模型（前置条件不满足时） | P-02、P-08、P-09、P-10 | 退回真实模型：小请求 + 花费上限；P-08 用长输出拉长时间窗；P-10 无法制造故障的子项标注受限 |
| fake 模型的元数据是我们自己配的 | P-27、P-28 | 只验证 `/model_group/info` 的字段齐全与计算逻辑；`safety_reserve` 的金额合理性须对照实例已有真实模型 |

## 4. 执行顺序建议

1. 前置检查 + P-02、P-03（半天）。
2. P0 否决项：P-04、P-05、P-06、P-07、P-08、P-10、P-11（1 天）。
3. 权限类：P-13、P-14、P-15、P-16、P-33（半天）。
4. 查询与对账：P-18–P-25、P-27（半天）。
5. 其余 P1/P2，及 P-09 超支压测（半天）。
6. 产出 `docs/litellm-poc-report.md`：每项结论 + 对 design.md 的修订清单（`internal_user_viewer` 弃用、企业版依赖、字段名等）。

## 5. 退出判据

- P0 全部通过 → 方案可行，进入 M1。
- P-04 或 P-08 失败 → 限制每用户单 key（或改 Customer 模式），修订设计后重评。
- P-05 失败且无退路 → 方案核心（预算停服）不成立，需 pre-call 钩子（v2 提前）。
- 任一依赖企业版的能力（P-22、P-31）无开源替代 → 评估许可成本后再决定。
