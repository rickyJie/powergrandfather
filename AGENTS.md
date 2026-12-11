# AGENTS.md

本文件供 Codex 等 coding agent 在 PowerGrandFather / CSM 仓库中使用。
当前用户指令优先。

## 项目与目录

CSM 是单用户本地控制台，管理 Claude Code / Codex 等 CLI 会话、workflow 自动化、用量和通知。
部署采用一个 FastAPI 进程、Vue 3 前端和 SQLite；架构决策见 `docs/decisions/`。

- `backend/csm/main.py`：应用入口及 lifespan，负责子系统创建、启动和关闭。
- `backend/csm/api/`、`models/`、`modules/`：HTTP 路由、ORM 模型和业务模块。
- `backend/csm/core/`：事件流、通知、生命周期和单实例锁。
- `backend/csm/backends/`、`adapters/`：CLI 后端能力与外部系统适配；CLI 目录数据在 `backend/csm/data/agent_clis.yaml`。
- `frontend/src/`：桌面 Vue / TypeScript UI；`api/` 对应后端路由，`views/` 对应页面。
- `mobile/frontend/`、`mobile/android/`：独立移动 UI 和 Android APK，复用后端契约。
- `tasks/*.workflow.yaml`：workflow 模板；`alembic/versions/`：数据库迁移。
- `tests/`：默认 Python 测试；`mobile/tests/backend/`：需要显式运行的移动端后端测试。

Python 包名为 `csm`，源码根目录为 `backend/`。使用 `csm.*` 导入和 `csm.main:app` 启动入口。

## 环境与常用命令

后端优先使用已有 `csm` conda 环境，Python 版本要求见 `pyproject.toml`（当前 >= 3.11）。
安装依赖只在 conda 环境或用户目录中进行。

```sh
conda activate csm

# 需要安装开发依赖时，在已激活的环境中执行
python -m pip install -e '.[dev]' -i https://pypi.tuna.tsinghua.edu.cn/simple

# 按改动范围选择测试
python -m pytest tests/unit
python -m pytest tests/integration
python -m pytest tests/unit/test_event_stream.py
python -m pytest

# Lint：优先指定改动文件
ruff check backend/csm/path/to/changed.py

# 桌面前端（从仓库根目录执行）
(cd frontend && npm test)
(cd frontend && npm run build)

# 移动端：默认 pytest 不会覆盖这些测试
python -m pytest mobile/tests/backend
(cd mobile/frontend && npm test)
(cd mobile/frontend && npm run build)
```

- 涉及 session WebSocket、消息 POST、通知或共享 API 契约时，同时验证移动端后端测试。
- 测试会创建 CLI 会话时，使用 `CSM_CLAUDE_ARGV='bash -i'` 替代真实 Claude；若路径启用 argv 校验，配合测试专用 `CSM_ALLOW_ARBITRARY_ARGV=1`。不要通过默认测试消耗真实 agent 配额。
- 本仓库不要运行 `ruff format`，包括整文件格式化，除非用户明确要求；保留已有排版和未提交改动。
- 文档类小改动只需检查内容、路径和 diff；代码改动运行相关测试，前端改动按需运行构建。

开发服务入口为 `./scripts/dev.sh`（后端 8000、Vite 5173）；生产入口为 `./scripts/start.sh`。
生产桌面 UI 依赖 `frontend/dist/index.html`，先构建才会挂载 SPA。默认绑定 `127.0.0.1`。
数据库迁移用 `alembic revision -m '...'` 编写、`alembic upgrade head` 应用；执行前确认目标库。

## 实现约定

- 新子系统由 lifespan 管理并放入 `app.state`，不要添加模块级单例。
- EventStream 是内存事件总线，不负责持久化；需要跨重启重放的数据由消费者保存。
- 自动化采用 workflow 模板和 mission 执行；阶段记录为 `stage_execution`，不要恢复已退役的 M4 TaskDefinition / `/api/tasks/*`。
- 各类会话共用 `Session` 及生命周期。新增 CLI adapter 优先映射到共用 schema、单位和 UI 模板；不要默认新增专属列或平行会话表。
- transcript 与 Session 绑定需要维护唯一归属；外部会话 id 在启动时可能尚未就绪，不要猜测绑定其他会话的记录。
- 修改 sync adapter 的写方法前读 `docs/backends/adapter_idempotency_contract.md`；崩溃恢复会重放调用，写方法必须幂等。
- Skill 同步单位是整个目录 bundle，包含 `SKILL.md`、脚本、引用文件和执行权限；清理范围限于该 skill 已同步的文件。
- API enum 使用小写的 `Enum.value`；无时区的 API datetime 按 UTC 解释。
- JSONL、文件解析等耗时操作不要阻塞 asyncio 事件循环；遵循已有线程池、缓存和增量读取方式。
- CSM 启动真实 Claude CLI 的路径默认保留 `--dangerously-skip-permissions`，让权限交互走现有 CSM hook 链路；测试替代命令由测试配置控制。

## 运行中的服务与分支

- 后端持有活跃 CLI 会话。代码改完不要自行停止或重启后端，也不要催用户重启；需要时说明重启后生效及验证点，时机由用户决定。
- 同一个 SQLite 库只允许一个后端 owner；`<db_path>.lock` 的拒绝启动是保护机制。独立调试实例使用独立数据库，并确认不会争用同一 transcript 数据源。
- 判断改动是否已生效看运行进程和接口实际行为，不能仅根据 Git HEAD 判断。
- 修改前查看 `git status`，保留用户已有改动；不要从历史记录推断当前分支、WIP 或服务状态。
- 用户要求 commit 时，沿用仓库前缀，整条 message 单行且不超过 50 字。

## 按任务读取的资料

- `CLAUDE.md`：现有项目指南及具体故障经验；按相关章节读取。其命令列表中的 `ruff format` 已被上述后续反馈替代。
- `README.md`、`README.zh-CN.md`：功能入口及 API wire format。
- `docs/architecture.md`：模块边界、数据流和 lifespan 顺序。
- `docs/USAGE.md`：已验证的接口使用方式。
- `docs/known_issues.md`、`docs/decisions/`：限制、延后事项和架构取舍。
- `docs/workflow_authoring_guide.md`：编写或修改 workflow YAML。
- `docs/backends/adding_a_usage_probe.md`：新增 CLI 用量探针。
- `mobile/README.md`、`mobile/docs/`、`mobile/tests/backend/README.md`：移动端开发与契约验证。
