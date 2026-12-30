# 知问 ZhiWen · 个人知识库智能助手

<p>
  <img src="https://img.shields.io/badge/version-1.0.0-blue" alt="version">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="license">
  <img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="python">
  <img src="https://img.shields.io/badge/node-18%2B-green" alt="node">
  <img src="https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white" alt="docker">
</p>

基于 **LangChain / LangGraph** 的个人知识库 + 智能助手：把散落的本机文档（PDF / EPUB / Word / 笔记）建成可检索的私人知识库，
用带工具调用与人工确认的 Agent 回答问题——**答案带原文出处、可追溯**；
同时支持联网搜索、图片识别、本机 Skills 复用、长期记忆、代码文件与命令执行（类 Claude Code 工作流）。

> ⚠️ **单用户本机项目**：默认无认证，假设单用户本机使用。对外/局域网部署**必须**设置环境变量
> `ZHIWEN_API_TOKEN`（全局 API Token：所有 `/api/*` 请求需携带 `Authorization: Bearer <token>`，探针
> `/api/livez`、`/api/readyz` 除外；前端首次收到 401 会弹窗索取并保存，CLI 需 `export ZHIWEN_API_TOKEN`），
> 并配合 nginx/网关层的 HTTPS 与限流、`EXPOSE_DOCS=0` 关闭接口文档。另有 `PROMPT_ADMIN_TOKEN`
> 单独保护提示词管理接口。后端启动时若未设置 token 会在日志中显式告警。

- **轻量核心 + 可选扩展**：默认只需 MySQL 即可使用对话、工具调用、受控文件/命令、提示词、记忆与联网搜索；知识库（OpenSearch + 嵌入/重排）与 OCR（PP-StructureV3 Worker）在「设置 → 扩展」按需开启，桌面端启动器会按启用的扩展自动拉起依赖
- **后端**：FastAPI + LangGraph（7 节点状态图）+ OpenSearch 混合检索 + 本地 BGE Embedding/Reranker + 任意 OpenAI / Anthropic 兼容模型 + MySQL
- **前端**：Vue 3 + Element Plus（流式打字机、执行计划、审批卡片、来源引用、浅色/深色主题）
- **一键部署**：`docker compose up`（自带 OpenSearch / MySQL / SearXNG，无需本机环境）

![欢迎页](docs/screenshots/01-chat-welcome.png)

## 核心特性

- **Agent 编排（LangGraph 状态图）**：`prepare → agent ⇄ tools → finalize`，模型自主声明并行子代理、自主进入计划模式先出方案，全程可审计
- **RAG 检索管道**：Parent-Child 切分 + Multi-Query/HyDE 查询扩展 + kNN×BM25 混合检索 + RRF 融合 + 本地 bge-reranker 精排；文件级增量索引（增改只嵌入该文件，删除秒级生效）；支持**限定范围提问**（单文档 / 整本书 / 多文档），从知识库页一键带范围进入对话
- **网页剪藏**：粘贴网址由后端抓取正文，或从浏览器直接粘贴已渲染的页面内容（覆盖登录墙 / JS 渲染 / 反爬拦截）；自动去导航/脚本/页脚并转 Markdown，保留来源与抓取时间；同一网址再次导入且内容有变时，旧版本自动归档为历史版本
- **扫描件兜底与任务恢复**：无 Paddle 时可按整本走 VLM OCR（页级缓存，避免重复计费）；Docker 可叠加 PP-StructureV3 OCR sidecar（`profile: ocr`）；重建/入库/单文件重解析的任务状态落盘，重启后标记中断、可重试，长任务显示逐页进度
- **引用可追溯**：逐条来源卡片与 `[n]` 角标，点角标跳到原文；PDF / EPUB / Word 内置文档查看器；**划选原文即可解释/翻译/总结**（引用直接进上下文，范围自动限定到当前文档）
- **类 Claude Code 的文件与命令执行**：读文件/检索自动执行；写文件、执行命令走**人工确认**（原生 interrupt 挂起，批准后原轮续跑），命令可跑在 Docker 沙箱里
- **Prompt caching 友好**：消息链严格纯追加，DeepSeek 前缀缓存实测轮内命中 ~94%，长会话输入成本大幅下降
- **三层对话记忆**：MySQL 持久会话 + 滚动摘要（粘滞窗口）+ 长期事实记忆（自动提取/分类/整合/语义召回）
- **多供应商模型管理**：OpenAI 兼容与 Anthropic 兼容两种 API 格式，设置页即切即用
- **联网可信度分级**：结果自动标注 high / medium / low 并约束模型引用；DuckDuckGo → Bing → 百度 多级降级
- **终端客户端（类 Claude Code）**：`zhiwen` 一条命令进终端问答，支持审批弹窗、按目录加载 `AGENTS.md`、`/resume` 恢复会话
- **可观测性**：逐轮运行记录（用时 / token / 缓存命中 / 工具轨迹）+ JSONL trace；**运行回放**面板展示分阶段耗时、逐调用缓存、工具面/消息链指纹；**索引健康**面板给出新增/变化/缺失文件并支持一键增量

> 每一项的完整细节（记忆体系、HITL 流程、沙箱、键盘快捷键、全部环境变量与 API 一览）见 **[docs/GUIDE.md](docs/GUIDE.md)**。

## 界面预览

**Agent 对话** — `[n]` 引用角标、来源卡片与工具轨迹

![Agent 对话](docs/screenshots/02-agent-chat.png)

**知识库管理** — 文档上传与增量索引状态

![知识库管理](docs/screenshots/03-knowledge.png)

**运行记录** — 逐轮用时、token 用量与缓存命中

![运行记录](docs/screenshots/04-runs.png)

**设置** — 多供应商管理（OpenAI / Anthropic 兼容）

![设置](docs/screenshots/05-settings.png)

## 快速开始

### Docker 一键启动（推荐）

无需本机安装 Python / Node / OpenSearch / MySQL，四个核心服务一条命令拉起（SearXNG 为可选 profile）：

```bash
cp .env.example .env          # 填 DEEPSEEK_API_KEY（必填）；EMBEDDING_API_KEY 推荐填（不填无法建知识库索引）
docker compose up -d --build  # 首次构建 5~10 分钟
# 打开 http://localhost:5173 · 接口文档 http://localhost:5173/docs
```

个人服务器/远程访问建议叠加 `docker-compose.prod.yml`（强制 API Token、关闭 /docs、MySQL 非 root）；
公网 HTTPS 再叠加 `docker-compose.tls.yml`（Caddy 自动证书）。完整步骤、备份/恢复、升级与排障见
[docs/SERVER_OPS.md](docs/SERVER_OPS.md)。

发布版镜像在 GHCR（推送 `v*` tag 触发，linux/amd64）：`ghcr.io/mortal7777777/zhiwen-rag-agent/{backend,frontend,ocr}`。
服务器可以免构建、直接拉取：

```bash
export TAG=1.0.0
export BACKEND_IMAGE=ghcr.io/mortal7777777/zhiwen-rag-agent/backend:$TAG
export FRONTEND_IMAGE=ghcr.io/mortal7777777/zhiwen-rag-agent/frontend:$TAG
# 需要 OCR 时再设：export OCR_IMAGE=ghcr.io/mortal7777777/zhiwen-rag-agent/ocr:$TAG
docker compose -f docker-compose.yml -f docker-compose.prod.yml pull backend frontend
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --no-build
```

> 发布镜像是 lite 档（嵌入/重排走 API）；GPU「full」模式仍需在目标机本地 `--build`（torch 体积大，不随发布分发）。

需要本地 Paddle OCR（扫描书/课件）时，叠加 `docker-compose.ocr.yml`：

```bash
# .env 里设置 PADDLE_OCR_TOKEN（后端与 sidecar 共享）
docker compose -f docker-compose.yml -f docker-compose.ocr.yml --profile ocr up -d --build
# 首次 OCR 会下载 2~4GB 模型到 paddlex-models 卷；CPU 单页约 5~13s
```

> 本地 BGE 模型 + GPU 的 full 模式：先 `python scripts/download_models.py` 准备模型（支持
> hf-mirror / ModelScope 镜像源），再叠加 `-f docker-compose.full.yml`；无 N 卡再加
> `-f docker-compose.cpu.yml`（不再需要手删 GPU 预留）。镜像分层与数据卷说明见
> [docs/GUIDE.md · Docker](docs/GUIDE.md#docker-一键启动推荐)。

### 本机开发

```powershell
# 依赖
cd backend; pip install -r requirements.txt
cd ..\frontend; npm install
# 环境变量（必填 DEEPSEEK_API_KEY；本机还需 OpenSearch 9200 / MySQL 3306）
$env:DEEPSEEK_API_KEY = "sk-..."
# 启动（或双击 start_all.bat 一键拉起全部组件）
cd backend; python run.py        # 127.0.0.1:8000
cd ..\frontend; npm run dev      # http://localhost:5173
```

详细步骤（环境要求 / 终端客户端 / 测试 / 评测）见 [docs/GUIDE.md](docs/GUIDE.md)。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/GUIDE.md](docs/GUIDE.md) | **完整使用指南**：功能细节、架构设计、环境变量、API 一览、注意事项 |
| [docs/SERVER_OPS.md](docs/SERVER_OPS.md) | **个人服务器运维**：远程访问、Token、备份/恢复、升级、磁盘与排障 |
| [docs/EVALUATION.md](docs/EVALUATION.md) | 评测体系（RAGAS 指标口径与实测基线） |
| [docs/INDEX_REDESIGN_PLAN.md](docs/INDEX_REDESIGN_PLAN.md) | 索引重构方案（蓝绿别名切换 / 增量账本） |
| [LICENSE](LICENSE) | MIT 许可证 |

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
