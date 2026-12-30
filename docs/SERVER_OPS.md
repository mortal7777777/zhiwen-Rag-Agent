# 知问 · 个人服务器运维手册

适用场景：**单人自托管**（一个 API Token、一份数据），用 Docker Compose 长期运行，可从手机/笔记本远程访问。本项目没有多用户、租户隔离或配额；下面的安全措施都是为了保护「唯一账号」，不是企业权限体系。

## 1. 部署组合

| 场景 | 命令 |
|---|---|
| 本机试用 | `docker compose up -d --build` |
| 个人服务器（强制 Token、关闭 /docs、MySQL 非 root） | `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build` |
| 公网 HTTPS（Caddy 自动证书） | `docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.tls.yml up -d --build` |
| full 模式（本地 BGE，GPU） | 在以上命令中加 `-f docker-compose.full.yml` |
| full 模式（CPU，无 N 卡） | 再加 `-f docker-compose.cpu.yml`（无需手删 `deploy.resources`） |
| 需要 PP-StructureV3 OCR | 加 `-f docker-compose.ocr.yml --profile ocr`（见 §3.5） |
| 需要自托管 SearXNG | 在以上命令末尾加 `--profile search` |

默认只启动 4 个核心服务：`opensearch / mysql / backend / frontend`。SearXNG 是可选 profile；不启动时联网搜索默认走 DuckDuckGo。

发布版镜像发布在 GHCR（`v*` tag 触发；`ghcr.io/mortal7777777/zhiwen-rag-agent/{backend,frontend,ocr}`，amd64）。不想在服务器上构建时，用 `BACKEND_IMAGE` / `FRONTEND_IMAGE` / `OCR_IMAGE` 指向对应版本镜像，先 `docker compose pull backend frontend` 再 `up -d --no-build`（完整命令见 README「快速开始」）。发布镜像是 lite 档，GPU full 仍需本地 `--build`。

full 模式首次使用前先在仓库根准备模型（约 2.6GB，脚本只用标准库）：

```bash
python scripts/download_models.py                       # auto：HF 不通回退 ModelScope
HF_ENDPOINT=https://hf-mirror.com python scripts/download_models.py
python scripts/download_models.py --check               # 只校验现有文件
```

## 2. 首次上线

1. 准备 `.env`：

```bash
cp .env.example .env
# 必填
DEEPSEEK_API_KEY=sk-...
# 建知识库索引需要（SiliconFlow 或任意 OpenAI 兼容嵌入/重排端点）
EMBEDDING_API_KEY=...
# 个人服务器必填
ZHIWEN_API_TOKEN=<openssl rand -hex 32>
MYSQL_ROOT_PASSWORD=<强密码>
MYSQL_PASSWORD=<强密码，URL 安全字符>
# 只有公网 Caddy 模式需要
ZHIWEN_DOMAIN=zhiwen.example.com
```

生成 token：

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

2. 启动：

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

3. 验证：

```bash
curl -fsS http://127.0.0.1:5173/api/readyz
curl -fsS http://127.0.0.1:5173/api/health
```

4. 打开 `http://127.0.0.1:5173`。首次请求返回 401 时，把 `ZHIWEN_API_TOKEN` 填进弹窗。

5. 上传第一份文档。嵌入/重排 Key 未配置时，聊天可用但索引会失败；先到设置页确认供应商。

### MySQL 非 root 账号（仅新数据卷自动创建）

`docker-compose.prod.yml` 用 `MYSQL_USER/MYSQL_PASSWORD` 创建应用账号。**已有数据卷不会重新执行初始化**；旧卷迁移时手动执行：

```bash
docker compose exec mysql mysql -uroot -p
```

```sql
CREATE USER IF NOT EXISTS 'zhiwen'@'%' IDENTIFIED BY '你的 MYSQL_PASSWORD';
GRANT ALL PRIVILEGES ON rag_assistant.* TO 'zhiwen'@'%';
FLUSH PRIVILEGES;
```

密码请使用字母/数字/`-`/`_`，避免 `@ : / ? #` 破坏 `MYSQL_URL`。

## 3. 远程访问

### 推荐：Tailscale / WireGuard（不开公网端口）

宿主机安装 Tailscale 后：

```bash
tailscale up
tailscale serve --bg 5173
```

然后从手机/笔记本访问 `https://<机器名>.<tailnet>.ts.net`。`tailscale serve` 会代理本机 5173，前端仍然只绑 `127.0.0.1`，不需要把端口暴露到公网。

### 局域网直连（HTTP，仅可信网络）

同一路由器/交换机下（家里、办公室内网）可以不开 Tailscale，直接把前端绑到局域网：

```bash
# .env
FRONTEND_BIND=0.0.0.0        # 默认 127.0.0.1，只绑本机
FRONTEND_PORT=5173           # 宿主 5173 被 dev server 占用时换成 5174
ZHIWEN_API_TOKEN=<随机串>    # 局域网同样不可信，必须开
EXPOSE_DOCS=0                # 不暴露 /docs 与 /openapi.json
```

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

放行宿主防火墙的 `FRONTEND_PORT`（Windows 防火墙入站规则，或 Linux `ufw allow 5173/tcp`），然后用手机/笔记本访问 `http://<宿主机局域网 IP>:5173`（`ipconfig` / `ip addr` 查地址）。首次请求 401 时把同一个 `ZHIWEN_API_TOKEN` 填进弹窗；每台设备各输一次，之后可在「设置 → 维护 → 访问令牌」查看、更新或清除。

注意：

- 只映射前端。8000/9200/3306/8090 仍只在容器内网（compose 默认如此，不要额外加端口映射）。
- 纯 HTTP 下浏览器把页面当「不安全来源」，剪贴板、Service Worker 等能力受限；只在可信局域网使用，不可信网络走 Tailscale 或 Caddy。
- 手机连不上先查三处：`FRONTEND_BIND` 是否生效（`docker compose config | grep FRONTEND`）、防火墙是否放行该端口、手机是否开着代理/VPN 把局域网地址也劫持了。
- 改动 `FRONTEND_PORT` 后访问地址要同步换；与本机 dev server（5173）和后端（8000）错开。

### 公网：Caddy 自动 HTTPS

`.env` 设置 `ZHIWEN_DOMAIN`，域名 A/AAAA 指向本机，放行 80/443，然后叠加 `docker-compose.tls.yml`。Caddy 自动申请/续期证书，并在 `deploy/Caddyfile` 里加了 HSTS 与基础安全头。

### 本地演练 TLS（无公网域名）

没有域名时可用 `ZHIWEN_DOMAIN=localhost` 演练同一套叠加层：Caddy 会改用内部 CA 自动签发证书（浏览器不信任属预期，真实对外仍需域名 + 80/443 再验一次）。严格校验时把根证书取出来给客户端用：

```bash
docker cp zhiwen-caddy:/data/caddy/pki/authorities/local/root.crt ./caddy-root.crt
# Git Bash 的 curl 是 Schannel 后端，不认 --cacert；用 Python requests / WSL / 容器内 curl 验证
python -c "import requests;print(requests.get('https://localhost/api/readyz', verify='caddy-root.crt').status_code)"
```

宿主 80 被占用时可在本地覆盖文件里把 Caddy 的 `80:80` 改成其他端口演练 HTTPS；Caddy 的 HTTP→HTTPS 自动跳转按 443 设计，正式验证仍需 80/443 可用。

### 永远不要暴露

`8000`（后端）、`9200`（OpenSearch）、`3306`（MySQL）、`8090`（OCR Worker）都不要映射到宿主公网。Agent 带文件与命令工具，token 泄露等同服务器被控；远程使用时保持 `TOOL_PERMISSION_MODE=ask`。

## 3.5 OCR sidecar（可选）

用于扫描书/课件的高质量版面/表格/图片解析。不启动时，lite 默认走 PyMuPDF 原生文本层（或按上一节的 VLM 兜底）。

```bash
# .env 里设置共享令牌（后端与 OCR 必须一致）
PADDLE_OCR_TOKEN=<openssl rand -hex 16>

docker compose -f docker-compose.yml -f docker-compose.ocr.yml --profile ocr up -d --build
# full 模式再加 -f docker-compose.full.yml；生产再加 -f docker-compose.prod.yml
```

- 镜像只含 CPU 版 Paddle（x86_64），不装 torch/LangChain；首次 OCR 会从 `PADDLE_PDX_MODEL_SOURCE`（默认 BOS）下载 2–4GB 模型到 `paddlex-models` 卷。`/api/index/health` 的 `paddle_ocr.model_ready` 转 true 表示模型已就绪（健康接口本身会先可用）。
- **路径契约**：OCR 与 backend 必须把 `app-data` 挂到 `/data`、`app-meta` 挂到 `/meta`，路径完全一致；`docker-compose.ocr.yml` 已按此配置。不要单独改挂载点，也不要在设置页把数据目录改到 `/data` 之外，否则后端传的绝对路径在 OCR 容器里不存在。
- `PADDLE_OCR_LAZY_START=0`：容器生命周期交给 compose，后端不会在容器内拉起 Worker。
- CPU 单页约 5–13s；批量入库请用后台任务（任务账本会显示进度，重启后标记 interrupted 可重试）。
- Paddle CPU 偶发 `exit 139`，`restart: unless-stopped` 会自动重启；当前页会回退原生/VLM，重建可从页缓存继续。
- `docker compose down -v` 会删除 `paddlex-models`，下次 OCR 重新下载；普通 `down` 保留。
- 不要给 8090 加宿主端口映射；OCR 只走 compose 内网。

## 4. 备份

在仓库根目录、stack 运行中执行：

```bash
python scripts/backup.py --out /backups
# 跳过体积大的解析缓存（恢复后需重新 OCR/解析）
python scripts/backup.py --out /backups --exclude './ocr_cache' --exclude './traces'
```

产物：

- `mysql.sql`：会话、记忆、模板、运行记录
- `app-data.tar.gz`：原始文档（`/data`）
- `app-meta.tar.gz`：索引 manifest、解析报告、OCR 缓存、任务账本、trace
- `app-versions.tar.gz`：同名重传的历史版本归档（`/data_versions`；旧部署未挂载该卷时自动跳过）
- `manifest.json`：时间、git commit、文件大小

不包含：`.env`（含密钥）、OpenSearch 物理索引（可从 `/data` 重建）。

Linux 定时任务示例：

```cron
0 3 * * * cd /opt/zhiwen && /usr/bin/python3 scripts/backup.py --out /backups >> /var/log/zhiwen-backup.log 2>&1
```

Windows 用任务计划程序执行 `python scripts\backup.py --out D:\zhiwen-backups`。备份完成后请再复制到外置盘/对象存储。

### 4.1 OpenSearch 原生快照（推荐在重建前打一枪）

`backup.py` 不备份 OpenSearch 物理索引，恢复靠从 `/data` 全量重建（分钟到小时级）。原生快照是增量的，重建/换模型前建议先创建。

前提：`config/opensearch.yml` 配置 `path.repo` 并重启 OpenSearch（Windows 用正斜杠）：

```yaml
path.repo: ["D:/AI/opensearch-snapshots"]
```

```bash
python scripts/opensearch_snapshot.py check
python scripts/opensearch_snapshot.py register --path D:/AI/opensearch-snapshots
python scripts/opensearch_snapshot.py create --name snap_before_rebuild
python scripts/opensearch_snapshot.py list
```

恢复默认重命名（`zhiwen_*_restored`），避免覆盖在线索引：

```bash
python scripts/opensearch_snapshot.py restore --name snap_before_rebuild --suffix _restored
```

恢复后把别名切到恢复出的物理索引（或停写后原地 restore）。快照与 `backup.py` 互补：前者保索引、后者保文档与数据库，两个都要有。

## 5. 恢复

在**空环境**恢复最稳（同一 compose 项目名）。以下命令以基础 compose 为例；如果你启动时叠加了
`docker-compose.prod.yml` / `docker-compose.tls.yml`，恢复和启动请沿用同一组 `-f` 参数。

```bash
# 1. 只起 MySQL，等健康
docker compose up -d mysql

# 2. 重建空库（会删现有数据，确认后再执行）
docker compose exec -T mysql sh -c \
  'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot -e "DROP DATABASE IF EXISTS rag_assistant; CREATE DATABASE rag_assistant CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"'

# 3. 导入 MySQL
docker compose exec -T mysql sh -c \
  'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot rag_assistant' < backups/<stamp>/mysql.sql

# 4. 停后端/前端，恢复三个卷（run 会挂载同名卷）
docker compose stop backend frontend
docker compose run --rm --no-deps -T backend tar xzf - -C /data < backups/<stamp>/app-data.tar.gz
docker compose run --rm --no-deps -T backend tar xzf - -C /meta < backups/<stamp>/app-meta.tar.gz
docker compose run --rm --no-deps -T backend tar xzf - -C /data_versions < backups/<stamp>/app-versions.tar.gz

# 5. 起全栈
docker compose up -d
```

旧备份没有 `app-versions.tar.gz` 时跳过第 4 步的最后一行即可（历史版本归档丢失，当前文档不受影响）。

OpenSearch 索引未备份，恢复后重建：

```bash
curl -X POST http://127.0.0.1:5173/api/index/rebuild \
  -H "Authorization: Bearer $ZHIWEN_API_TOKEN" \
  -H "X-Zhiwen-Rebuild: confirm"
```

也可以在「知识库 → 索引健康」里点重建。恢复后若页面提示「需重建」（索引不存在 /
解析器升级 / 索引结构或嵌入维度变化），按提示点「重建索引」即可。

## 6. 升级

1. 先备份：`python scripts/backup.py`。
2. 拉代码/镜像：`git pull` 或 `docker compose pull`（发布镜像后）。
3. 重建并启动：`docker compose ... up -d --build`。容器入口会自动跑 Alembic（旧库先 stamp，再 upgrade）。
4. 检查：`/api/readyz`、`/api/health?deep=1`、`/api/index/health`。
5. 若索引 schema / 解析器版本变化，UI 会提示重建；确认后再点「重建索引」。重建期间旧索引继续服务（蓝绿）。
6. 验证聊天与检索正常后，再删旧备份。

## 7. 磁盘与保留

**设置页「维护」**提供三块能力（也可以直接调接口）：

- **运行自检** `GET /api/doctor`：聚合单实例锁、MySQL/OpenSearch、索引兼容与增量、最近索引任务、OCR Worker、本地模型、对话供应商、磁盘水位、API Token/文档暴露，逐项给出修复建议；
- **存储占用** `GET /api/storage`：磁盘余量 + 分类大小（文档 `/data`、历史版本 `/data_versions`、元数据 `/meta`、日志、备份、OpenSearch、MySQL），并给出 `/meta` 明细（traces / OCR 缓存 / 检查点）；
- **保留策略**：`retention_traces_days`（默认 30）、`retention_ocr_cache_days`（30）、`retention_agent_runs_days`（90）、`retention_conversations_days`（0=关闭）——每日后台执行一次；`POST /api/storage/cleanup {"dry_run":true}` 可先预览。文档、历史版本归档、备份与 OpenSearch 物理索引不在自动清理范围。

```bash
docker system df
docker compose exec opensearch curl -s 'localhost:9200/_cat/indices/zhiwen_kb_current*?v'
```

常见增长点：

- `/meta/traces/*.jsonl`：逐轮 trace，按天增长（保留策略默认清理 30 天前）
- `/meta/ocr_cache/`：页级 OCR 缓存，扫描书多时可达数 GB（默认清理 30 天未用）
- `checkpoints`：原生检查点，每线程保留最近 20 条；可手动清理：
```bash
docker compose stop backend
docker compose run --rm --no-deps -T backend python scripts/dev/prune_checkpoints.py --keep 20
docker compose start backend
```

- 旧蓝绿索引：确认别名指向新索引后再删除旧物理索引
- 索引任务：「知识库 → 任务历史」可查看最近 50 条并取消运行中的任务（取消在下一个解析/嵌入检查点生效；大文件需等当前文件解析结束；重建取消时半成品索引会被清理，旧索引继续服务）；已结束的记录可逐条「删除」或「清理已结束」（运行中的任务保留，只删记录，不影响索引与文档）
- 成本护栏：「设置 → 维护」可设月度预算（0=关闭）、预警比例与超预算动作（仅提醒/拦截）；当月估算与「运行记录 → 用量」同一口径，拦截时新的 Agent 请求返回 402（code=cost_budget_exceeded）。`GET /api/cost/summary` 可直接查看状态。
- 容器日志已限制 `10m × 5`；`/meta` 与 OpenSearch 数据卷仍需自己关注

## 8. 排障

| 现象 | 先看 |
|---|---|
| 页面 502 | `docker compose ps`；`docker compose logs --tail=200 backend`；`/api/readyz` |
| 一直 401 | `.env` 的 `ZHIWEN_API_TOKEN` 与浏览器保存的是否一致；「设置 → 维护 → 访问令牌」可验证/更新/清除 |
| 局域网手机连不上 | `FRONTEND_BIND=0.0.0.0` 是否生效、宿主防火墙是否放行端口、手机代理/VPN 是否劫持了局域网地址 |
| `readyz` 503 | MySQL / OpenSearch 是否 healthy；`docker compose logs mysql opensearch` |
| 上传成功但检索为空 | 嵌入 Key 是否配置；`/api/index/health` 的 parse report；PDF 是否扫描件 |
| 扫描件没内容 | 设 `PDF_PARSE_BACKEND=vlm`（整本 VLM，按页计费），或 `PDF_VISION_OCR_ENABLED=1` + `PDF_VISION_OCR_FULL=1`（auto 兜底）；看 parse report 的 `vlm_pages / vlm_failed_pages` |
| 模型 401/404 | 供应商 Key、`base_url`、模型名；设置页「测试连接」 |
| SSE 不流式 | 外层代理是否关 buffering；本项目 nginx 已关，Caddy 默认流式 |
| 磁盘满 | traces / ocr_cache / 旧索引 / 日志；见上一节 |
| 更新后检索异常 | `/api/index/health` 的 schema/解析器版本；重建索引 |

## 9. 单用户安全清单

- Token 用 32 字节随机值；轮换时改 `.env` 并重启，所有设备在「设置 → 维护 → 访问令牌」更新（或等 401 弹窗重输）。
- 只暴露 443（Caddy）或 Tailscale 网络；局域网直连只用于可信网段，不暴露 8000/9200/3306/8090。
- `docker-compose.prod.yml` 已关闭 `/docs`、`/redoc`、`/openapi.json`。
- 保持 `TOOL_PERMISSION_MODE=ask`；命令白名单只加你确认过的前缀。
- `.env` 权限设为仅本人可读；备份离线保管，不要提交到 git。
- 不在公网使用 `TOOL_PERMISSION_MODE=allow`。
