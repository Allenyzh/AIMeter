# POC Docker 环境验收清单

本次验收覆盖本机 LiteLLM 网关、PostgreSQL 和管理界面，以及经网关转发到 `fake-upstream` 的 OpenAI 和 Anthropic 非流式请求。计费单独验收。

从仓库根目录执行以下命令，后续 Docker 命令沿用同一终端：

```sh
cd POC/liteLLM
export COMPOSE_FILE=docker-compose.quickstart.yml
```

## AI 判断清单

- [ ] **Docker 可用。** 运行 `docker version` 和 `docker compose version`。前者能读到 Server 版本，后者能输出 Compose 版本。
- [ ] **配置有效。** 运行 `docker compose config --quiet`，退出码为 0。该检查使用现有 `.env`，无需打印或重新生成 `LITELLM_MASTER_KEY` 和 `LITELLM_SALT_KEY`。
- [ ] **三个服务均已启动。** 运行 `docker compose up -d`，再运行 `docker compose ps -a`。等到 `db` 和 `fake-upstream` 均显示 `healthy`、`litellm` 显示 `Up`，再用下面的 HTTP 请求确认网关就绪。
- [ ] **数据库可查询。** 运行 `docker compose exec -T db psql -U litellm -d litellm -Atc 'SELECT 1'`，退出码为 0 且输出 `1`。
- [ ] **宿主机能访问网关，网关已连库。** 用 `docker compose port litellm 4000` 确认发布端口。默认地址下运行 `curl -sS --max-time 10 -w '\nHTTP %{http_code}\n' http://127.0.0.1:4000/health/readiness`。若绑定了其他地址或端口，按实际值替换。通过条件为 HTTP `200`，且 JSON 中 `status` 为 `healthy`、`db` 为 `connected`。记下本次可用的网关地址，供人工验收使用。[LiteLLM 健康检查说明](https://docs.litellm.ai/docs/proxy/health)
- [ ] **网关容器能访问模拟上游。** 在 `litellm` 容器中通过 Compose 服务名请求 `/health`。输出 `200 ok` 即通过。`fake-upstream` 的 8080 端口只在容器网络内使用。

```sh
docker compose exec -T litellm python3 -c '
import json
from urllib.request import urlopen
with urlopen("http://fake-upstream:8080/health", timeout=5) as response:
    print(response.status, json.load(response)["status"])
'
```

若启动后暂未就绪，等几秒再测一次。若仍失败，运行 `docker compose logs --tail=50 litellm db fake-upstream`，在对应项旁记录错误摘要，隐去密钥和数据库连接串。

## 我亲自确认的清单

### 在宿主机终端发送 HTTP 请求

在 `POC/liteLLM` 目录中，用 Node.js 20.6 或更高版本运行三个只读请求：

```sh
node --env-file=.env check-http.mjs
```

脚本从环境变量读取 `LITELLM_MASTER_KEY`，默认访问本机的 `LITELLM_PORT`（默认 `4000`）。如需指定地址，先运行 `export BASE_URL=http://127.0.0.1:4000`，将地址换成 AI 清单确认的值。每项会打印请求路径、HTTP 状态码和判断结果。三项全通过时退出码为 `0`，任一失败时为 `1`。

也可以逐条执行下面的 curl 命令查看完整响应。请在前面设置好 `COMPOSE_FILE` 的终端中导出实际网关地址，例如 `export BASE_URL=http://127.0.0.1:4000`。

- [x] **网关就绪。** 我发送 `GET /health/readiness`，看到 HTTP `200`，并在 JSON 中确认 `"status": "healthy"` 和 `"db": "connected"`。

  ```sh
  curl -sS -i --max-time 10 "$BASE_URL/health/readiness"
  ```

- [x] **模型列表要求鉴权。** 我先不带密钥发送 `GET /v1/models`，确认网关返回 HTTP `401`，响应体提示缺少 API key。

  ```sh
  curl -sS -i --max-time 10 "$BASE_URL/v1/models"
  ```

- [x] **有效密钥可访问 API。** 我用当前容器的 master key 再次请求同一路径，确认返回 HTTP `200`，且 JSON 的 `data` 是数组。新环境尚未配置模型时，`"data": []` 也算通过。下面的命令通过管道把鉴权头交给 curl，无需复制密钥。

  ```sh
  docker compose exec -T litellm sh -c 'printf "Authorization: Bearer %s\n" "$LITELLM_MASTER_KEY"' \
    | curl -sS -i --max-time 10 -H @- "$BASE_URL/v1/models"
  ```

### 经网关调用 fake-upstream

网关鉴权通过后，在同一终端运行下面的脚本。它沿用上面的网关地址设置，从 `.env` 读取 master key，分别向两个模型发送一次非流式请求。两行均显示 `[通过]` 时，脚本退出码为 `0`。

```sh
started_at=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
node --env-file=.env check-upstream.mjs
```

- [ ] **OpenAI 路由。** `aim-poc-openai` 调用 `POST /v1/chat/completions` 返回 HTTP `200`。脚本核对回复为 `fake OpenAI reply`，且 `usage.prompt_tokens` 为 `12`、`usage.completion_tokens` 为 `4`。
- [ ] **Anthropic 路由。** `aim-poc-anthropic` 调用 `POST /v1/messages` 返回 HTTP `200`。脚本核对首个文本块为 `fake Anthropic reply`，且 `usage.input_tokens` 为 `12`、`usage.output_tokens` 为 `4`。
- [ ] **模拟上游收到了本轮请求。** 运行 `docker compose logs --since "$started_at" fake-upstream`，确认上面两个 POST 路径各有一条状态为 `200` 的访问记录。若缺少某条记录，结合脚本报错和 `docker compose logs --since "$started_at" litellm` 排查对应路由。

### 在浏览器中确认管理界面

- [ ] **打开管理界面。** 在我的浏览器中打开上一步确认的网关地址并加上 `/ui/`（默认 `http://127.0.0.1:4000/ui/`），能看到 LiteLLM 登录页。已有登录会话时，用无痕窗口验证。
- [ ] **验证管理员登录。** 当前 Compose 默认用户名为 `admin`，密码取本地 `.env` 中的 `LITELLM_MASTER_KEY`。我在登录页输入凭据后能进入管理后台。[LiteLLM 登录说明](https://docs.litellm.ai/docs/proxy/ui)
- [ ] **确认后台能读取数据。** 打开 Virtual Keys（虚拟密钥）列表并刷新一次。列表正常加载，或明确显示当前没有密钥，即可勾选。若出现权限或服务端错误，记录状态码。

## 验收结论

两份清单全部勾选后，填写“通过”。任一项失败，填写“未通过”并记录失败原因。其余情况保留“待验证”。

| 验收日期 | 实际网关地址 | 结论 | 失败项及错误摘要 |
| --- | --- | --- | --- |
| — | — | 待验证 | — |
