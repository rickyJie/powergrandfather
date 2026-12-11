# Cursor Agent / OpenCode ACP 会话

桌面 Web 已移除 ACP 创建入口与交互面板，只创建原生 terminal 会话。
手机 Web 保留 ACP 聊天，并明确选择 `acp-v1`，不跟随桌面 terminal 默认值。
OpenCode 和 Cursor Agent 默认配置为 `terminal-v1`。OpenCode 创建时通过本机 API 分配原生 ID，
再执行 `opencode --session <ID>`。Resume 沿用该 ID，不使用最近会话推断。
桌面恢复旧 OpenCode ACP 会话时传 `terminal=true`，保留 Conversation，创建新的 PTY Binding。
Cursor Agent 也支持上述 terminal 转换；原生历史必须仍在原 cwd 下。
旧 terminal 会话没有原生 ID 时无法自动恢复；需明确提供原生 ID 创建会话，不能按 cwd 猜测归属。

OpenCode terminal 的回复通知由 `OpenCodeEvents` 只读轮询原生
`$XDG_DATA_HOME/opencode/opencode.db`（默认 `~/.local/share/opencode/opencode.db`），
接入 EventStream 和共用 NotificationBus。工具调用与未完成输出不算最终回复；
首次接入跳过已有历史，游标通过 FileState 保存。通知仅归属原生 ID 精确匹配的
当前 PTY 会话，Resume 后不会发到旧会话；手机 ACP 继续使用自己的结构化通知链路。
该读取能力声明为 `events`，不声明 `transcript`，不开放 JSONL 聊天接口。

Cursor Agent 用本机 `create-chat` 返回的 ID 启动 `--resume <ID>`；Resume
验证原 cwd 对应的 `chats/<workspace hash>/<ID>/store.db`，不使用最近聊天推断。
启动时用 `--plugin-dir` 加载 CSM 观察 hooks，插件文件幂等生成，保留用户已有 hooks。
脚本只在进程携带 `CSM_CURSOR_EVENTS_FILE` 时记录事件，不修改权限决定，
不影响手机 ACP 或独立 Cursor 进程。`beforeSubmitPrompt` 设置 running，
`preToolUse` 展示当前工具，`stop` 设置 idle；只有 completed stop 生成回复通知。
`afterAgentResponse` 缓存本回合文本，不能单独触发通知；取消和失败不算新回复。
事件日志由 EventStream 读取，游标沿用 FileState 持久化。原生回合 ID 用于去重。
权限等待和终端内部切换到另一聊天尚未纳入此状态同步；不能据此声称全部状态覆盖。

```mermaid
flowchart LR
    Web[桌面 Web] --> API[会话 API]
    Phone[手机 Web / Android] --> API
    API --> Manager[SessionManager]
    Manager -->|control=pty| PTY[现有终端与原生 transcript]
    Manager -->|control=acp| Runtime[AcpConversationRuntime]
    Runtime --> Client[AcpSession / AcpClient]
    Client --> Cursor[Cursor Agent acp]
    Client --> OpenCode[OpenCode acp]
    Runtime --> Projection[AcpProjection / AcpInteractionBroker]
    Projection --> Store[ConversationStore]
    Store --> DB[(SQLite: Session / Conversation / Binding / Turn / Item / Change)]
    DB --> API
```

## 代码位置

| 职责 | 路径 |
| --- | --- |
| CLI 清单与可选运行配置 | `backend/csm/data/agent_clis.yaml`、`backend/csm/backends/catalogue.py` |
| 创建、停止、恢复与进程监管 | `backend/csm/modules/session_manager/manager.py` |
| ACP stdio 协议与 session/new、session/load | `backend/csm/runtime/acp_client.py`、`backend/csm/runtime/acp_session.py` |
| 消息、权限、用量投影 | `backend/csm/runtime/acp_projection.py`、`backend/csm/runtime/acp_interactions.py`、`backend/csm/runtime/acp_usage.py` |
| 持久化与断线补发序列 | `backend/csm/runtime/store.py` |
| HTTP / WebSocket 契约 | `backend/csm/api/sessions.py` |
| 会话与运行配置模型 | `backend/csm/models/session.py`、`backend/csm/models/conversation.py` |
| 桌面 terminal 与旧 OpenCode ACP 转换入口 | `frontend/src/views/Sessions.vue` |
| 手机会话入口与 ACP 面板 | `mobile/frontend/src/views/ChatView.vue`、`mobile/frontend/src/components/AcpConversationPanel.vue` |
| 桌面与手机的消息状态投影 | `frontend/src/lib/acpConversation.ts`、`mobile/frontend/src/lib/acpConversation.ts` |

`Cursor Agent` 和 `OpenCode` 各自在清单中声明 `acp-v1` 与 `terminal-v1`。API 根据配置选择运行方式；ACP 的协议、消息投影和持久化由两者共用。每次启动创建一个 `Session` 和一个协商后的 `RuntimeBinding` 快照；恢复时沿用同一 `Conversation`，创建新的 Binding 与 epoch。`SessionManager` 按 Binding 的 `control` 分派到 PTY 或 ACP。

## API 契约

- `POST /api/sessions`：默认使用清单推荐配置，OpenCode 为 `terminal-v1`。手机客户端明确传 `profile_id: acp-v1` 使用聊天。ACP 命令由清单解析，不能附加任意 argv、launcher 或后台模式。ACP 客户端可传 `start_async: true`，收到已持久化的 `Session`（HTTP 202、状态 `starting` 或 `waiting_auth`）后立即进入会话，处理 `session/new` 期间出现的权限请求；随后通过会话状态和变更流观察初始化结果。
- `POST /api/sessions/{sid}/message`：ACP 只接收纯文本与必填的 `client_msg_id`；返回持久化的 `command_id` 和状态。相同 id 重试返回原回执，不再次发送。
- `GET /api/sessions/{sid}/conversation/snapshot`：返回最近一页消息、回合、待答交互、命令回执、会话用量，以及 `stream_seq`。`before_ordinal` 向前翻页。
- `GET /api/sessions/{sid}/conversation/changes?after=N` 和 `WS /api/sessions/{sid}/conversation/stream?after=N`：按单调递增的 `stream_seq` 补发消息、回合、交互、命令和用量变化。客户端先读 snapshot，再从其 `stream_seq` 继续。
- ACP WebSocket 收到文本 `ping` 时返回 JSON `{"type":"pong"}`，与手机端共用连接看门狗的心跳契约一致。
- `POST /api/sessions/{sid}/conversation/interactions/{id}/answer`：提交 `revision` 与 ACP 原生 `response`；过期或重复答复返回 409。
- `POST /api/sessions/{sid}/conversation/cancel`：取消正在执行的 ACP 回合。`DELETE /api/sessions/{sid}` 停止 ACP 子进程。
- `POST /api/sessions/{sid}/resume`：仅对已结束且支持 `session/load` 的 ACP 会话恢复。使用原 cwd、原 native session id 和原命令快照；恢复失败不会偷偷新建另一条 native 对话。ACP 客户端可加 `?start_async=true`，先收到新会话行（HTTP 202）并处理 `session/load` 期间的权限请求；只有加载成功后旧行才标记为已恢复。

`turn_usage` 是一次回合的可选标准化 token 报告，`raw_usage` 保留 CLI 返回的原始字段；`session_usage` 是上下文占用和可选累计费用。两者不能相加。若 CLI 没有报告用量，界面应显示“未提供”，不能显示为零。

## 已验证边界

假 ACP 集成测试覆盖了创建、消息去重、权限答复、停止、恢复、失败重试与用量。桌面和手机端的组件测试覆盖创建配置、历史展示、消息发送与权限交互；两个前端均通过构建。另用独立 SQLite、假 ACP 子进程和 Chromium 浏览器验证了桌面与手机完整应用路由中的创建、导航、发送、权限答复、回复、用量与恢复后历史。隔离后端未挂载正式的会话状态推送组件，因此异步启动后的状态用页面刷新确认；不能据此证明正式服务的启动状态推送。使用独立 SQLite 库的本机真实 CLI 空会话验证：OpenCode 和 Cursor Agent 均可通过 SessionManager 创建并停止；OpenCode 的空会话 `session/load` 成功，Cursor Agent 的空会话 `session/load` 返回 `Invalid params`。没有向真实 CLI 发送模型 prompt，因此 Cursor 有内容会话的恢复和两个 CLI 的实际用量仍需端到端验证。当前运行中的 CSM 后端未重启，不能据此断言上述代码已经在线生效。
