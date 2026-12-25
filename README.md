# AI Router — 统一 OpenAI 兼容中转站

基于 **Sub2API** 的个人/小团队统一模型网关，将 **WorkBuddy** 与 **Dola**（聊天 / 生图 / 视频）统一封装为 OpenAI 兼容接口。

```text
客户端（OpenAI SDK / Cherry Studio / Codex 等）
        │  HTTPS + Authorization: Bearer <ROUTER_API_KEY>
        ▼
Cloudflare Edge（HTTPS / TLS 1.2+ / WAF 路径白名单 / Bearer 校验 / 速率限制）
        │  Cloudflare Tunnel（纯出站，源站零公网入站端口）
        ▼
Sub2API (127.0.0.1:18080)
   ├── workbuddy     → http://workbuddy:8788/v1 → WorkBuddy 号池
   └── dola-unified  → http://dola:8000/v1      → dola.com 号池
                         ├ /v1/chat/completions
                         ├ /v1/images/generations
                         └ /api/v3/contents/generations/tasks
```

## 目录结构

```text
.
├── adapters/dola-unified/       # Dola 合并版适配器（纯 API + curl_cffi TLS/HTTP2 + BDMS 签名）
├── deploy/Caddyfile.example     # 可选 Caddy 反代模板（未用 Cloudflare Tunnel 时使用）
├── scripts/
│   ├── wire_sub2api.py          # 幂等初始化 Sub2API 上游账号、模型白名单、生图权限与客户端 Key
│   └── status.sh                # 服务状态与健康探测脚本
├── .github/workflows/ci-cd.yml  # GitHub Actions CI/CD（校验 → 构建推送 GHCR → 自动部署）
├── docker-compose.yml           # 编排文件（含资源限制、日志轮转、Cloudflare Tunnel profile）
└── .env.example                 # 环境变量模板（真实 .env 与 data/ 已加入 .gitignore）
```

## 快速启动

### 1. 准备环境变量

```bash
cp .env.example .env
chmod 600 .env
# 填写随机密钥与配置（POSTGRES_PASSWORD / REDIS_PASSWORD / ADMIN_PASSWORD / JWT_SECRET / TOTP_ENCRYPTION_KEY / WB_API_KEY / DOLA_ADMIN_PASSWORD / DOLA_CLIENT_KEY）
```

### 2. 本地启动

```bash
docker compose up -d --build
./scripts/status.sh
```

### 3. 云端部署（推荐搭配 Cloudflare Tunnel）

1. 在 `.env` 中配置：
   - `ROUTER_BIND_HOST=127.0.0.1`（所有管理端口仅监听回环，绝不暴露公网）
   - `DOLA_IMAGE=ghcr.io/<owner>/<repo>-dola:latest`（拉取 CI 构建的成品镜像，避免小内存机器编译）
   - `DOLA_PURE_REGION=SG`（与出口地区一致：SG/JP/KR/HK）
   - `DOLA_PUBLIC_BASE=https://<你的域名>`（生图/视频公网链接基址）
   - `DOLA_IMPERSONATE=chrome`（启用 `curl_cffi` 模拟 Chrome TLS/HTTP2 指纹）
   - `CLOUDFLARE_TUNNEL_TOKEN=<tunnel-token>`
2. 启动栈：
   ```bash
   docker compose --profile tunnel up -d
   ```
3. 接入 Sub2API（先登录管理台确认合规声明，再执行）：
   ```bash
   python3 scripts/wire_sub2api.py
   ```

## Cloudflare 安全配置建议

- **Tunnel 路由**：仅发布两条公共主机名路由（**不要添加根路径 `/` 路由**）：
  - `^/v1/` → `http://sub2api:8080`
  - `^/videos/` → `http://dola:8000`
- **SSL/TLS**：开启 `Always Use HTTPS`，最低 TLS 版本 `TLS 1.2`。
- **WAF 自定义规则**：
  1. 拦截所有非 `/v1/`、`/videos/` 路径：
     `(not starts_with(http.request.uri.path, "/v1/") and not starts_with(http.request.uri.path, "/videos/"))` → `Block`
  2. 强制 `/v1/` 携带 `Authorization: Bearer `：
     `(starts_with(http.request.uri.path, "/v1/") and not any(http.request.headers["authorization"][*] contains "Bearer "))` → `Block`
- **速率限制**：单 IP 每 10 秒超过 60 次请求 → `Block` 10 秒。

## 管理后台访问（仅 SSH 隧道）

```bash
# 常规 SSH
ssh -L 28080:127.0.0.1:18080 -L 28788:127.0.0.1:8788 -L 28081:127.0.0.1:18081 <user>@<server>

# 或 GCP IAP 隧道
gcloud compute ssh <instance> --zone=<zone> --tunnel-through-iap -- \
  -L 28080:127.0.0.1:18080 -L 28788:127.0.0.1:8788 -L 28081:127.0.0.1:18081
```

连接后浏览器打开：Sub2API `http://127.0.0.1:28080`、WorkBuddy `http://127.0.0.1:28788`、Dola `http://127.0.0.1:28081`。

## GitHub Actions CI/CD

工作流文件：[.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml)

1. **validate**：防密钥跟踪守卫、`py_compile` 语法检查、核心单元测试、`docker compose config` 校验。
2. **build-and-push**：推送到 `main`（或手动触发）时构建 `adapters/dola-unified`（`linux/amd64` + GHA 缓存）并推送至 GHCR（`latest` 与 `sha-<commit>`）。
3. **deploy**：仅同步编排与脚本文件（`docker-compose.yml`、`.env.example`、`scripts/`、`deploy/`），**绝不覆盖服务器 `.env` 和 `data/`**；拉取最新镜像平滑重启并校验全部容器健康及宿主机关键服务状态。

### 所需 GitHub Repository Secrets

| Secret | 说明 |
| --- | --- |
| `DEPLOY_HOST` | 目标服务器公网 IP 或域名 |
| `DEPLOY_USER` | 部署 SSH 用户名 |
| `DEPLOY_SSH_KEY` | 专用部署 Ed25519 私钥 |
| `DEPLOY_HOST_KEY` | 目标服务器 `ed25519` 主机公钥（`ssh-keyscan` 获取） |

## 常用运维与备份

```bash
docker compose --profile tunnel ps
docker compose --profile tunnel logs -f --tail=100 dola
docker compose --profile tunnel logs -f --tail=100 sub2api

# 备份适配器数据
tar czf backup-adapters-$(date +%F).tgz data

# 备份 Sub2API PostgreSQL
docker exec router-postgres pg_dump -U sub2api sub2api > sub2api-$(date +%F).sql
```
