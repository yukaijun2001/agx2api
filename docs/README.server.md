# agx2api · 服务器 / Docker 部署

把 `agx` 从「本机 Chrome 单账号」改造成「服务器多账号 API 网关」的部署方式：
导入多个 Gemini 网页端账号，统一暴露 OpenAI / Anthropic / Vertex AI 兼容 API，用 API Key 给外部调用。

> 默认端口：**10007**。所有数据持久化在容器内 `/data`（Docker volume `agx-data`）。

## 一键部署

```bash
git clone https://github.com/yukaijun2001/agx2api.git
cd agx2api
./deploy.sh
```

`deploy.sh` 会自动拉取 `origin/main` 最新代码、构建镜像、启动容器、等待健康检查，并输出 URL / Admin Token / API Key。

常用参数：

```bash
./deploy.sh --no-pull          # 用当前工作区代码部署（不拉取）
./deploy.sh --port 10007       # 指定宿主机端口
./deploy.sh --force            # 丢弃本地修改，强制对齐 origin/main
./deploy.sh --no-cache         # Docker 无缓存构建
./deploy.sh --down             # 停止并移除容器（保留数据卷）
```

## 0. 可视化控制台

部署完成后直接打开：

```text
http://<服务器IP>:10007/
```

控制台支持：

- 输入 Admin Token 登录（Token 获取：`docker compose exec -T agx2api python3 -m server_gateway admin-token`）
- 查看服务状态、账号数、API Key 数、在途请求
- 导入多个 Gemini 网页端账号（粘贴 Copy as cURL / Cookie）
- 账号启用 / 停用 / 重新同步 / 删除
- 创建、查看、吊销 API Key；新建 Key 完整值只显示一次
- 查看 OpenAI / Anthropic / Vertex 接入地址与调用示例

控制台与 API 共用 **10007** 端口，不需要额外服务。

---

## 1. 启动

```bash
docker compose up -d --build
docker compose logs -f agx2api
```

首次启动会自动：

1. 创建 `server_config.json`（含随机 `admin_token`）；
2. 创建一个默认 API Key（完整 Key 只在首次启动日志里打印一次）；
3. 监听 `0.0.0.0:10007`。

查看管理 Token 和 Key：

```bash
docker compose exec agx2api python3 -m server_gateway admin-token
docker compose exec agx2api python3 -m server_gateway key list
```

健康检查：

```bash
curl http://127.0.0.1:10007/healthz
```

---

## 2. 导入 Gemini 网页端账号

服务器上没有 Chrome，账号通过 **Cookie 文本** 导入。获取方式与项目原 `agx login` 相同：

1. 在已登录 `https://gemini.google.com/agent` 的浏览器打开 DevTools → Network；
2. 任选一条发往 `gemini.google.com` 的请求 → 右键 **Copy → Copy as cURL**；
3. 保存成文件，例如 `cookie1.txt`（或直接粘贴整段 cURL）。

### 方式 A：容器内 CLI（推荐）

```bash
# 把 Cookie 文件放进容器可读的目录
docker cp cookie1.txt agx2api:/tmp/cookie1.txt

docker compose exec agx2api python3 -m server_gateway account import \
  --file /tmp/cookie1.txt --label account-1
```

### 方式 B：管理 HTTP API

```bash
ADMIN_TOKEN=$(docker compose exec -T agx2api python3 -m server_gateway admin-token)

curl -X POST http://127.0.0.1:10007/admin/accounts \
  -H "X-Admin-Token: $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"label\":\"account-1\",\"cookie\":\"$(cat cookie1.txt | python3 -c 'import json,sys;print(json.dumps(sys.stdin.read()))' - | tr -d '\"')\"}"
```

更简单的做法是把文件内容作为 JSON 字符串传给 Python：

```bash
python3 - <<'PY'
import json, urllib.request
cookie = open("cookie1.txt", encoding="utf-8").read()
req = urllib.request.Request(
    "http://127.0.0.1:10007/admin/accounts",
    data=json.dumps({"label": "account-1", "cookie": cookie}).encode(),
    headers={"X-Admin-Token": "<ADMIN_TOKEN>", "Content-Type": "application/json"},
    method="POST",
)
print(urllib.request.urlopen(req).read().decode())
PY
```

重复以上步骤导入多个账号。查看账号：

```bash
docker compose exec agx2api python3 -m server_gateway account list
curl -H "X-Admin-Token: $ADMIN_TOKEN" http://127.0.0.1:10007/admin/accounts
```

每个账号会独立保存 `cookie.txt`、`session_state.json`（WIZ / XSRF / 模型缓存）与 `meta.json`。

### 账号运维

```bash
# 用现有 Cookie 重新同步（Cookie 未变、仅页面参数过期时）
docker compose exec agx2api python3 -m server_gateway account refresh acc_xxxxxxxx

# 停用 / 启用
docker compose exec agx2api python3 -m server_gateway account disable acc_xxxxxxxx
docker compose exec agx2api python3 -m server_gateway account enable  acc_xxxxxxxx

# 删除
docker compose exec agx2api python3 -m server_gateway account remove acc_xxxxxxxx
```

Cookie 失效时：重新从浏览器导出，然后调用 `POST /admin/accounts/{id}/cookie` 或删除后重新导入。

---

## Cookie 保活（cookie-keeper）

`docker compose` 会同时启动 `cookie-keeper` 服务，用真实 Chromium 维持 Gemini 网页端会话：

- 每个账号一个独立的持久化浏览器 profile：`/data/keeper/profiles/<account_id>`
- 默认每 **15 分钟**（`KEEPER_INTERVAL_SECONDS=900`）打开一次 `gemini.google.com/agent`
- 让 Google 正常轮换 `__Secure-1PSIDTS` / `__Secure-3PSIDTS`
- 导出最新 Cookie，写回账号并自动执行 `perform_sync` 刷新 WIZ / XSRF / 模型列表

查看保活日志和状态：

```bash
docker compose logs -f cookie-keeper
docker compose exec -T cookie-keeper python3 -m cookie_keeper status
```

手动执行一轮（调试用）：

```bash
docker compose exec -T cookie-keeper python3 -m cookie_keeper once
docker compose exec -T cookie-keeper python3 -m cookie_keeper once --account acc_xxxxxxxx
```

注意：

- 首次使用必须先通过控制台/CLI 导入一份**有效**的 Gemini Cookie；keeper 只能续期，不能替代 Google 登录和二次验证。
- 如果日志显示“页面为未登录状态”，说明 Cookie 已失效，请重新从浏览器导出并导入。
- 默认串行巡检所有启用账号，避免并发打开过多 Chromium；账号很多时可适当调大 `KEEPER_INTERVAL_SECONDS`。
- 如不需要保活，可执行 `docker compose stop cookie-keeper` 或修改 compose 不启动该服务。

---

## 3. 创建 API Key

```bash
docker compose exec agx2api python3 -m server_gateway key create --name client-a
```

输出中的 `api_key` 只显示一次，形如：

```
agx_sk_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

也可以绑定指定账号（不传 `--accounts` 表示自动使用全部启用账号）：

```bash
docker compose exec agx2api python3 -m server_gateway key create \
  --name client-a --accounts acc_1a2b3c4d acc_5e6f7g8h
```

管理：

```bash
docker compose exec agx2api python3 -m server_gateway key list
docker compose exec agx2api python3 -m server_gateway key revoke key_xxxxxxxx
docker compose exec agx2api python3 -m server_gateway key reveal key_xxxxxxxx
```

控制台 API Keys 页对每个 Key 提供「查看 / 复制」；完整 Key 在创建后仍可从管理面重新查看（需 Admin Token）。旧版本创建的 Key 只保存了哈希，无法恢复明文，可点击「重建可查看」生成同配置的新 Key 并停用旧 Key。

---

## 4. 外部调用

假设服务器地址为 `http://SERVER_IP:10007`（生产建议前面加 Nginx/Caddy TLS，并设置 `AGX_PUBLIC_BASE_URL=https://api.example.com`）。

### OpenAI 兼容

```bash
curl http://SERVER_IP:10007/v1/chat/completions \
  -H "Authorization: Bearer agx_sk_xxx" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-4-carbon",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'
```

OpenAI SDK：

```python
from openai import OpenAI
client = OpenAI(base_url="http://SERVER_IP:10007/v1", api_key="agx_sk_xxx")
print(client.chat.completions.create(
    model="gemini-4-carbon",
    messages=[{"role": "user", "content": "你好"}],
).choices[0].message.content)
```

### Anthropic 兼容

```bash
curl http://SERVER_IP:10007/v1/messages \
  -H "x-api-key: agx_sk_xxx" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"gemini-4-carbon","max_tokens":1024,"messages":[{"role":"user","content":"你好"}]}'
```

### Vertex / Gemini 兼容

```bash
curl -X POST \
  "http://SERVER_IP:10007/v1/projects/agx-server/locations/global/publishers/google/models/gemini-4-carbon:generateContent?key=agx_sk_xxx" \
  -H "Content-Type: application/json" \
  -d '{"contents":[{"role":"user","parts":[{"text":"你好"}]}]}'
```

模型列表（`/models` 与 `/v1/models` 等价，均返回 OpenAI 风格 `data` 数组）。为兼容 IDE 的自动拉取，模型列表默认允许无 Key 访问；聊天等业务端点仍强制 API Key（可用 `AGX_PUBLIC_MODEL_LIST=false` 关闭）：

```bash
curl http://SERVER_IP:10007/models -H "Authorization: Bearer agx_sk_xxx"
# 或
curl http://SERVER_IP:10007/v1/models -H "Authorization: Bearer agx_sk_xxx"
```

返回的模型来自当前选中账号实时下发的 `available_models`；不同订阅档位（Ultra / Pro / Free）会自动适配。

---

## 5. 多账号调度规则

- 默认每个账号并发 **1**，请求自动排队；可用 `AGX_ACCOUNT_CONCURRENCY=2` 放宽（不建议超过 2）。
- 选择策略：最少在途请求 → 最久未使用；已停用 / 状态 `error` / 冷却中的账号自动跳过。
- 某个账号返回 401/403（Cookie 失效）会标记为 `error` 并停止被调度，直到重新导入或 `account enable`。
- API Key 可以绑定账号列表；未绑定时使用全部启用账号。
- 同一 Key 的请求会在池内自动负载均衡。

查看实时状态：

```bash
curl -H "X-Admin-Token: $ADMIN_TOKEN" http://127.0.0.1:10007/admin/stats | python3 -m json.tool
```

---

## 6. 管理 API 摘要

所有管理接口需要 `X-Admin-Token`（或 `Authorization: Bearer <admin_token>`）。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/admin/health` | 存活与账号池状态 |
| GET | `/admin/stats` | 账号 / Key / 在途请求完整状态 |
| GET | `/admin/accounts` | 账号列表 |
| POST | `/admin/accounts` | 导入账号 `{label, cookie, id?}` |
| POST | `/admin/accounts/{id}/refresh` | 重新同步 |
| POST | `/admin/accounts/{id}/enable` | 启用 |
| POST | `/admin/accounts/{id}/disable` | 停用 |
| POST | `/admin/accounts/{id}/cookie` | 替换 Cookie |
| DELETE | `/admin/accounts/{id}` | 删除账号 |
| GET | `/admin/keys` | Key 列表（脱敏） |
| POST | `/admin/keys` | 创建 Key `{name, accounts?}` |
| DELETE | `/admin/keys/{id}` | 吊销 Key |

---

## 7. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `AGX_HOME` | `/data` | 数据目录（账号、Key、配置） |
| `AGX_SERVER_HOST` | `0.0.0.0` | 监听地址 |
| `AGX_SERVER_PORT` | `10007` | 监听端口 |
| `AGX_ADMIN_TOKEN` | 自动生成 | 管理 Token |
| `AGX_PUBLIC_BASE_URL` | 空 | 对外展示的 URL |
| `AGX_ACCOUNT_CONCURRENCY` | `1` | 每账号并发 |
| `AGX_PROXY` | 空 | 上游 HTTP 代理（如 `http://127.0.0.1:7890`） |

---

## 8. 数据备份

```bash
docker run --rm -v agx-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/agx-data-$(date +%F).tgz -C /data .
```

`/data/accounts/*/cookie.txt` 与 `/data/server/api_keys.json` 都是 0600 敏感文件，请按凭据管理。
