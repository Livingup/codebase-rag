# Codebase RAG

**Codebase RAG** 是面向编程 Agent 的 **Git 感知多模态代码语义知识库与 MCP 服务**（Python 3.11 + FastAPI + asyncio + Qdrant + Gemini Multimodal Embedding）。不同于传统按字面字符或 AST 机械切分的代码索引，本服务推行 **“谁修改、谁更新”的语义快照机制**——由编码 Agent 或后台 Git 事件工作流将源码文件与 UI 设计图沉淀为高信噪比的自包含业务语义快照，并通过两阶段语义检索与 `ripgrep` 深度上下文分析为多 Agent 研发提供精准导航。

> **Spread AI 开源生态一览**
> - **AgentRuntime**：多 Agent 协作运行时后端 — `https://gitee.com/mindloop/agentruntime`
> - **Agent-Frontend**：三端同构工作台（Electron / Web / Mobile-Web）— `https://gitee.com/mindloop/agent-frontend`
> - **Codebase RAG（本仓库）**：Git 感知多模态代码语义知识库 MCP 服务（13 个业务域、76 个 Python 模块）
> - **LACP**：跨设备 / 跨应用 Agent 协作注册中心协议服务 — `https://gitee.com/mindloop/lacp`

---

## 一、核心架构特性

1. **根提交锚定身份、多副本解耦与仓库移动自愈**
   - `project_id` 唯一派生自 Git 仓库根提交（`uuid5("codebase-rag:project_id:v1:{root_commit}")`），与本地克隆路径 `repo_key` 解耦，同一仓库多工作树/多副本共享底层版本知识而不串扰。
   - 已登记副本在本地被移动或重命名后，下次 MCP 读请求通过 `single-flight` 自动完成路径迁移自愈，不影响同项目其他存活副本。
2. **文件版本内容寻址与“纯重命名零重算”**
   - 知识条目严格绑定 `file_path + blob_hash`（`file_version_id`），并以完整分块集合（`chunk 0..chunk_count-1` 全齐）作为唯一可读原子边界；
   - Git 提交中 `blob_hash` 未变的纯重命名/移动操作直接复用既有知识与向量，零额外 LLM 总结与 Embedding 开销。
3. **图文同库的多模态语义快照（源码 + UI 设计稿）**
   - 同时支持文本源码与 UI 视觉资产（`.png` / `.jpg` / `.jpeg`，单条上限 8192 tokens，图片固定计入 258 tokens）；
   - 基于 Gemini `gemini-embedding-2`（3072 维 Cosine）对「结构化业务描述 + 原始图片」联合生成多模态稠密向量，检索命中图片资产时直接向客户端附带 `ImageContent` 返回。
4. **Outbox 可靠持久化 + 分支内存实例 Staging 原子切换**
   - 知识提交经 `knowledge_sync` 双级互斥锁与本地 JSON Outbox 持久化，配合失败退避重试与死信队列保障最终一致；
   - 持久化存储采用 Qdrant Server，热检索层按分支维护内存向量实例（`memory_qdrant`）：切分支或全量构建先在 `staging` 实例后台装载，就绪后原子晋升为 `active`，并具备 LRU 容量淘汰、空闲超时释放与 `single-flight` 懒重建。
5. **两阶段语义检索、深度上下文分析与零停机热重载**
   - **Streamable HTTP MCP 服务**（默认 `127.0.0.1:19090/mcp`）：提供稠密召回 + LLM 重排两阶段检索（`codebase_search`）、版本知识精确读取/提交（`get_file_knowledge` / `add_file_knowledge`）、仓库状态与忽略规则管理（`list_projects` / `project_status` / `register_project` / `manage_project_ignore`）及结合 `ripgrep` 的多轮深度代码分析（`codebase_context_analysis`）。
   - **REST 管理后台与增量 Reconciler 热重载**（默认 `127.0.0.1:18080`）：调用 `POST /api/v1/config/reload` 即可无损热刷新 LLM/Embedding Provider、KeyPool（完整保留现有密钥健康度与冷却计数）、并发信号量与外部连接；命中端口/数据目录等进程不可变参数时安全返回 `requires_restart: true`。

---

## 二、13 业务域分层结构

```text
src/codebase_rag/
├── common/                 # KeyPool 多密钥轮换熔断、三级 Token 计数、structlog 轮转日志与组装根
├── config/                 # Pydantic 配置 Schema、环境变量注入与 ConfigManager 增量热重载协调器
└── services/
    ├── workflow/           # Git 事件驱动知识生产、项目全量/增量初始化、staging 晋升与死信补偿
    ├── event_detection/    # Git post-commit/post-checkout hook 托管注入、.git watcher 兜底与事件去重
    ├── git_operations/     # 异步 Git CLI 执行器、diff/纯重命名解析、.git/codebase-rag/ignore 过滤与模态识别
    ├── knowledge_sync/     # 知识提交受理、两级互斥锁、原子 JSON Outbox 与幂等快路径
    ├── qdrant_storage/     # Qdrant 连接自愈、确定性 uuid5 点写入、完整知识集校验读取与迁移
    ├── memory_qdrant/      # 分支级内存检索实例、staging 原子转正、LRU + 空闲清扫与单飞懒重建
    ├── mcp_service/        # 面向编码 Agent 的 MCP 工具集与两阶段召回重排引擎
    ├── context_engine/     # 基于本地 ripgrep + 多轮读码推理的深度上下文分析编排
    ├── management_api/     # 项目注册/注销/移动自愈、健康诊断 REST 接口与本地单页 Admin UI
    ├── agent/              # 多协议 LLM 客户端（Gemini/OpenAI/Anthropic/GLM/DeepSeek）与双层重试执行循环
    ├── embedding/          # Gemini Embedding-2 文本与图文多模态向量化及批处理门禁
    └── mcp_client/         # 外部 MCP Server 懒初始化连接与差量工具缓存
```

---

## 三、快速开始

### 1. 前置依赖
- Python `>= 3.11`、Git、`ripgrep`（`rg` 命令在 `PATH` 中，供 `codebase_context_analysis` 使用）
- 可用的 **Qdrant** 实例（本机或远端，兼容 `qdrant-client >=1.12.0,<1.19.0`，向量维度 `3072`）
- Gemini API Key（用于 `gemini-embedding-2` 稠密/多模态嵌入）及任一支持工具调用的对话 LLM API Key

### 2. 安装依赖与准备配置

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 仓库 wheels/ 目录随附 multi-protocol-llm-client 离线包，安装时请指定 --find-links
pip install --find-links ./wheels -e ".[dev]"

# 复制配置模板并按实际环境填入密钥与 Qdrant 连接参数（切勿将真实 .env / config.yaml 提交至 Git）
Copy-Item .\.env.example .\.env
Copy-Item .\config.example.yaml .\config.yaml
```

### 3. 启动服务与健康检查

```powershell
python -m codebase_rag --config .\config.yaml

# 验证 REST 管理接口与 MCP 端点
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:18080/api/v1/health
```

- **REST 管理 API / 本地 Admin UI**：`http://127.0.0.1:18080`
- **Streamable HTTP MCP 接入地址**：`http://127.0.0.1:19090/mcp`
- Windows 长期驻留服务安装、NSSM 注册、配置热刷新与离线 Zip 升级回滚脚本详见 `ops/windows/` 与 `AGENTS.md`。

### 4. 运行单元测试

```powershell
pytest -m "not integration"
```
