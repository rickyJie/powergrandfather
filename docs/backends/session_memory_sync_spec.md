# CSM 跨 Agent 记忆同步 · v3 · 代码方案

状态：设计定稿（两条写入链路已实测通过），待实现
关联：`docs/backends/multi_agent_sync_spec.md`、ADR-0002（单进程本地）、ADR-0004（adapter 层）

> v1（注入 `AGENTS.md`）、v2（发 skill）均已废弃。v3 基于 2026-09-22 的实测结论重写：
> 两家 agent 的记忆入口都是**普通 markdown 文件**，CSM 直接写即可，全链路不依赖任何 agent。

---

## 0. 实测结论（本方案的全部前提）

### 0.1 claude

- 记忆在 `~/.claude/projects/<slug>/memory/`，一条一个 `.md`，frontmatter 为
  `name` / `description` / `type` / `originSessionId`。
- `MEMORY.md` 是索引，**每个 session 无条件从磁盘加载进上下文**；`description`
  用于决定召回哪条正文。索引行由 agent 自己维护，不是 harness 生成的。
- **实测**：脚本写入 `csm_probe_vz4.md` + 追加一行索引后，全新 `claude -p`
  会话直接答出了只存在于该文件中的口令。零工具调用。

### 0.2 codex

- `memories` 是 **stable 特性，默认关闭**（`codex features list`）。
- 开启后布局为
  `~/.codex/memories/{MEMORY.md, memory_summary.md, raw_memories.md, rollout_summaries/, extensions/<name>/, skills/<name>/}`，
  且该目录是一个 **git 仓库**。
- 注入形态（从实测 rollout 的 developer prompt 中取得原文）：

  ```
  Memory layout (general -> specific):
  - <root>/memories/memory_summary.md (already provided below; do NOT open again)
  - <root>/memories/MEMORY.md (searchable registry; primary file to query)
  - <root>/memories/skills/<skill-name>/ (skill folder)
  ```

  即 **`memory_summary.md` 全文内联进 prompt，`MEMORY.md` 由 agent 用 grep 按需检索**。
- **实测**：直接写入 `MEMORY.md` 后，交互式会话对一句无路径提示的提问
  （「CODEX-PROBE-MK3 的口令是什么？」）自行 `rg` 到该文件并答对，回答携带
  `memory_citation: {path: "MEMORY.md", lineStart: 3, lineEnd: 5}`。

### 0.3 由此确定的三件事

1. **两条写入链路都是纯文件操作**，不依赖 consolidation agent、app-server daemon、
   bubblewrap、`extensions/` 扩展机制或任何异步任务。前述机制一概不用。
2. **检索必须允许 agent 执行命令。** codex 的 `MEMORY.md` 靠 grep 查；禁用命令
   等于禁用检索（这是 v2 实测四次误判为失败的原因）。CSM 侧无动作，但文档需留此注记。
3. **codex 的记忆流水线（stage1 / consolidation）与本方案无关**，且在本机从未跑通
   （`stage1_outputs` 恒 0，`memory_consolidate_global` 报 `failed_agent`）。
   CSM 必须保证 `generate_memories` 关闭时功能依然完整——本方案天然满足。

---

## 1. D1 · CSM 是记忆的所有者，agent 侧是物化副本

单一真相源为 CSM DB。每个 agent 的记忆文件中，CSM 只拥有一个 **marker 围栏块**
及其名下的正文文件；围栏外的一切（agent 自己写的记忆）CSM 永不读作己有、永不改写。

这既是所有权边界，也是**回声防护**：见 §5。

---

## 2. 数据模型

新表一张。不复用 `Instruction`（其语义是"注入 CLAUDE.md 的静态规则"，与记忆的
按需检索语义不同）。

```sql
CREATE TABLE memory_entry (
    id                 INTEGER PRIMARY KEY,
    key                TEXT    NOT NULL,            -- 稳定主键, kebab-case
    title              TEXT    NOT NULL,
    summary            TEXT    NOT NULL,            -- 一行钩子, 进索引
    body               TEXT    NOT NULL,            -- 正文 markdown
    kind               TEXT    NOT NULL,            -- feedback|project|user|reference
    project_cwd        TEXT,                        -- NULL = 全局
    origin             TEXT    NOT NULL,            -- manual|claude|codex
    origin_ref         TEXT,                        -- 来源文件名 / session id
    share_scope        TEXT    NOT NULL DEFAULT '[]',
    last_synced_hashes TEXT    NOT NULL DEFAULT '{}',
    archived_at        TEXT,
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL,
    UNIQUE (key)
);
CREATE INDEX ix_memory_entry_project ON memory_entry(project_cwd);
```

- `key` 是全局主键，沿用 claude 的 `name` slug 形态（`main-sync-return-llj-dev`）。
  claude 侧 ingest 直接取其 `name` slug 化；手工录入时由 title 生成并校重。
- `last_synced_hashes` 复用 `modules/sync/sentinels.py` 的既有语义与哨兵值
  （`UNSUPPORTED` / `UNKNOWN` / `DIVERGED:<hex>`），不另造一套。
- `archived_at` 非空 = 逻辑删除，同步时从各 agent 移除但保留审计。

alembic：`down_revision = "y8z9a0b1c307"`。

---

## 3. D2 · Adapter 抽象

新增 capability 一枚：

```python
# backends/base.py Capability
MEMORY_STORE = "memory_store"   # adapter 能读写 CLI 的长期记忆库
```

与既有 `SYNC_MEMORY` 区分：后者是往 `CLAUDE.md` / `AGENTS.md` 写静态规则围栏块，
前者是往 CLI 的记忆体系写可检索条目。两者目标文件、语义、生命周期都不同。

`CLIAdapter` 新增三个方法，均由 `MEMORY_STORE` 守卫：

```python
def memory_store_root(self, project_cwd: str | None) -> Path | None:
    """返回该 project 的记忆库根目录；None = 不支持该 scope。"""

def write_memory_store(
    self, entries: list[MemoryEntryDTO], *, project_cwd: str | None,
) -> MemoryStoreResult:
    """幂等地把 CSM 拥有的条目物化进本 CLI 的记忆库。

    必须满足：
    - 围栏外内容 byte-for-byte 保留
    - 同参数重复调用可观测等价（adapter 幂等契约）
    - entries 为空 = 清空 CSM 围栏块及其名下正文文件
    """

def read_memory_store(self, project_cwd: str | None) -> list[MemoryEntryDTO]:
    """读出本 CLI 记忆库中**不属于 CSM 围栏**的条目，用于 ingest。"""
```

`MemoryEntryDTO` 为 `core/` 下的纯数据类型（key/title/summary/body/kind/origin_ref）。

`generic_pty` 一律返回 `None` / 空列表 / `raise NotImplementedError`，与其现有
`memory_paths()` 的处理一致（"no surface we can honestly claim"）。

---

## 4. 各 adapter 的物化形态

两家的原生形状不同，差异**全部吸收在 adapter 内**，上层不得按 agent 名字分支。

### 4.1 ClaudeAdapter

根目录：`~/.claude/projects/<slugify(project_cwd)>/memory/`。
`project_cwd is None` → 返回 `None`（claude 的记忆天然按项目分区，无全局位置）。

- **正文**：每条一个文件 `csm_<key>.md`，frontmatter 与 claude 原生格式一致
  （`name` / `description` / `metadata.type`），保证被正常召回。
- **索引**：在该目录 `MEMORY.md` 末尾维护一个围栏块，块内一行一条，格式沿用
  `- [<title>](csm_<key>.md) — <summary>`。围栏外 claude 自己写的行不动。
- 清理：按 `csm_*.md` 前缀 + 围栏块内容做差集，删除本次不再存在的条目文件。

### 4.2 CodexAdapter

根目录：`~/.codex/memories/`（无 project 分区，全局一份；`project_cwd` 落为条目上的
一个 `## Project: <cwd>` 分组标题）。

- **正文内联**：codex 靠 grep 查 `MEMORY.md`，grep 不会把整文件读进上下文，所以
  正文直接写在围栏块内、按 project 分组，是最省也最贴合其检索方式的形态。
  **不要为 codex 拆分正文文件**——那会让它多一跳。
- **围栏块**：写在 `memories/MEMORY.md` 内，用既有 `marker_block.py`。
- **路由行**：在 `memories/memory_summary.md` 的 `## What's in Memory` 下维护一个
  同名围栏块，内容为一行指路（"项目 X 的长期记忆见 MEMORY.md"）。这个文件是
  **全文内联进 prompt** 的，所以块内**只能放路由，不能放条目正文**，大小必须恒定。
- 首次写入时若 `memories/` 不存在则创建，并落最小骨架
  （`MEMORY.md` + `memory_summary.md`），无需启动 codex。

> 注：`memories/` 是 git 仓库。CSM **不执行任何 git 命令**——写文件即可，
> codex 自己会在下次启动时处理基线。实测确认 CSM 写入的文件会被它收进基线提交。

---

## 5. D3 · 回声防护是结构性的，不靠标签

双向同步的核心风险：CSM 写进 agent 的条目被 ingest 回来，当作"agent 新产生的记忆"，
再散布到其他 agent，转圈复制。

防护**不依赖模型打标签**（`[csm]` 那种），而是靠所有权边界：

| agent | CSM 写入位置 | ingest 时跳过 |
|---|---|---|
| claude | `csm_<key>.md` + MEMORY.md 围栏块 | 文件名前缀 `csm_` |
| codex | MEMORY.md 围栏块内 | 围栏块内全部内容 |

`read_memory_store()` 的契约就是"**只返回围栏外的条目**"，所以回声在 adapter 层
被结构性排除，上层不需要做任何去重。

---

## 6. 执行路径

新模块 `backend/csm/modules/memory/`：

```
store.py      MemoryStore —— CRUD + key 生成/校重 + 差集计算
writer.py     MemoryWriter —— 遍历 enrolled adapter 做 fanout
ingest.py     MemoryIngest —— 从各 adapter read_memory_store() 收编
```

挂在既有 `SyncTickScheduler` 上，**不新建后台任务**，且（2026-09-23 起）
**和别的模块同一个节奏**：fanout 跟着 `_should_tick_now()` 走，由 Sync 页那个
Auto-sync 开关和同一个 interval 统一管。

第一版把 fanout 放在闸门之前、每 60 秒跑一次，理由是它不调模型所以不该被限流。
这个理由本身没错，但后果是 Auto-sync 显示 OFF 的时候记忆还在继续投递 —— 一个
盖不住它看起来能盖住的东西的开关，比一个慢一点的开关更糟。现在：

- 新增 `SyncModule.MEMORY_STORE = "memory_store"`（和 `MEMORY` 是两回事，
  后者是每轮常驻的指令文件，见枚举 docstring），有自己的 `sync_config` 行，
  `enabled` 可单独关；迁移 `a1b2c3d4e509` 从已有模块行继承 interval。
- **只读 `enabled`，不读 `enrolled_agents`**：发给谁已经由每条记忆的
  `share_scope` 决定，而模块级 enrollment 到今天在任何模块上都没有 UI
  （`toggleEnrollment` 未渲染）。加一个用户看不见的第二道闸，会把
  「我勾了 codex 但没收到」变成没法回答的问题。
- fanout 放在 `try_acquire_tick()` **之外**：它是拿表写文件，不做 agent 决策，
  和进行中的 tick 没有可竞争的东西；放进锁里等于手动 tick 会静默吞掉这一轮。
- `GET /api/memory` 返回 `auto: {enabled, interval_minutes, scheduled}`，
  面板据此显示「every 24h」还是「Auto-sync is off」—— 因为等待从一分钟变成了
  小时级，一个不解释的 `pending` 会被读成同步卡死。

```
tick
 ├─ 若无 memory_entry 变更且所有 target 的 last_synced_hashes 均匹配 → 直接返回
 ├─ 按 project_cwd 分组
 └─ for agent in enrolled ∩ share_scope:
        MEMORY_STORE not in caps        → 记 UNSUPPORTED 哨兵, continue
        root = adapter.memory_store_root(cwd);  root is None → UNSUPPORTED
        adapter.write_memory_store(entries, project_cwd=cwd)
        last_synced_hashes[agent] = sha256(canonical(entries))
```

ingest 为**手动触发**，不进 tick：`POST /api/memory/ingest?agent=claude`。
理由是 ingest 会产生候选条目需要人工确认，自动跑会积压；且 §7 的第一版是人工维护。

写入用 `modules/sync/atomic_write.py` 的 `atomic_write_with_hash_guard`
（temp + rename + fsync + 并发写守卫），不要另写一套。

---

## 7. API 与前端

```
GET    /api/memory                 列表, 支持 project_cwd / kind / origin 过滤
POST   /api/memory                 新建（手工录入）
PATCH  /api/memory/{id}            编辑 / 改 share_scope / archive
DELETE /api/memory/{id}            逻辑删除 + 从各 agent 移除
POST   /api/memory/sync            立即触发一次 fanout
POST   /api/memory/ingest          从指定 agent 收编（返回候选，不直接入库）
POST   /api/memory/ingest/confirm  确认候选入库
```

前端 `frontend/src/components/MemoryPanel.vue`：列表 + 编辑弹窗 + 按项目分组 +
每条显示各 agent 的同步状态（沿用 Sync 页的哨兵渲染）。

**入口定在 `Settings > Sync` 的 Memory 标签页**（2026-09-23 定，先做成一级侧边栏
入口是错的）。理由：一条记忆你真正想看的是「哪个 agent 拿到了」，那是同步问题，
和这个面板其余部分用的是同一套哨兵词汇；侧边栏一级入口也和 2026-08-04 把 `/sync`
收进 Settings 的那次收敛相矛盾。`/memory` 保留为重定向 →
`/settings?section=sync&tab=memory`。

连带把 Sync 标签页里的 `Memory (md)` 按钮改名 `Instructions (md)`：它迁的是每轮
常驻的指令文件，和这里按需检索的记忆库成本模型相反，同一个面板里两个东西都叫
memory 恰好盖住了唯一要紧的区别。后端 `SyncModule.MEMORY` 的取值不动。

---

## 8. 实现切分

| Stage | 产出 | 验收 | 依赖 |
|---|---|---|---|
| S1 | `memory_entry` 模型 + alembic + `MemoryStore` CRUD | 单测：key 生成/校重/差集 | — |
| S2 | `Capability.MEMORY_STORE` + 三个 adapter 方法签名 + `generic_pty` 诚实兜底 | `test_adapter_idempotency` 覆盖新方法 | — |
| S3 | `ClaudeAdapter` 物化 | 集成测：写两条→`claude -p` 能召回；围栏外行不变 | S2 |
| S4 | `CodexAdapter` 物化 | 集成测：写两条→交互式 codex 能 grep 到；`memory_summary.md` 块大小恒定 | S2 |
| S5 | `MemoryWriter` + 接入 `SyncTickScheduler` + 哨兵 | 无变更的 tick 不产生任何 adapter 调用 | S1,S3,S4 |
| S6 | API + `MemoryPanel.vue`（Sync 面板 Memory 页） | 手工录入→同步→两端可召回，端到端 | S5 |
| S7 | `MemoryIngest`（claude 方向）+ 候选确认流 | ingest 不返回任何 `csm_*` 文件（回声防护回归） | S1,S3 |

S1 与 S2 无依赖可并行；S3 与 S4 无依赖可并行。S7 可延后到 S6 之后单独做。

`codex → CSM` 的 ingest（第四条边）**不在本期**：codex 的 `MEMORY.md` 围栏外内容
由其 consolidation 生成，本机从未跑通，无真实样本可对齐格式。等它真产出后单独设计。

---

## 9. 不得推翻的约束

1. **CSM 只拥有围栏块及其名下文件**，围栏外 byte-for-byte 保留（§1）。
2. **不拷贝、不执行 git、不依赖任何 agent 侧异步任务**（§0.3）。
3. **回声防护靠所有权边界，不靠标签**（§5）。
4. **`memory_summary.md` 的块大小恒定**——它全文进 prompt，放条目正文即为回归到
   已被否决的 v1 方案（§4.2）。
5. **上层不得按 agent 名字分支**，一切差异吸收在 adapter 内（ADR-0004）。

改动任何一条，回到本文档改设计，不要在实现里就地变通。
