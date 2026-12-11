# Codex 会话与终端适配

本次以 Codex CLI 0.157.1 的 rollout 格式和默认 TUI 作答逻辑为基准，继续使用共用 Session、PTY 和聊天消息 schema。

## 生命周期

- `task_started` 开始真实回合与工时；用户输入、排队输入和 steering 不会重复开启已开始的回合。
- `task_complete`、`turn_aborted` 结束对应回合；旧 turn 的完成事件不覆盖新 turn。
- 工具按 call_id 配对并清除 current_tool；工具返回不代表整个回合完成。
- Codex 的 Ctrl-C 只发送中断请求，收到 rollout 的取消确认后才显示空闲。
- 同 cwd 存在多个未绑定会话时不猜归属，暂存投影，等启动绑定器给出精确身份后发布状态更新。
- Codex 身份由 `external_session_id` 与 `rollout_path` 共同确定：通知层只允许唯一且两字段均为空的新会话按 cwd 补绑定，并原子写入两字段；已绑定会话不接受 cwd 改绑。EventStream 通过精确 rollout path 命中旧脏记录时，以该文件的 `session_meta` 修复 ID；Resume 和手工 bind 同样校验并保持这组身份一致。
- 桌面消费投影提交后的 `session_state`；手机直接消费 Session.status。进程存活与终端连接不能代替回合状态。

## 聊天与问答

聊天保留可见 user、assistant commentary/final；过滤带 provenance 的注入上下文与内部 team message。缺少 `content_item_kinds` 的旧版或迁移 rollout 只按完整的 Codex 注入 envelope 回退过滤，不能因缺少 kinds 而丢弃普通用户输入。response_item、item_completed、旧 event_msg 和 task_complete 的重复载体在每个文件的有界路由状态中去重，状态跨 history/live tail 边界传递。不同回合的重复文本仍保留。

阻塞问答进入 waiting_input；非阻塞问答保留运行状态与独立 pending_choice。`accepted:true` 只表示收到了请求。pending_choice 保存请求 ID、问题序号和后续排队请求。

手机通过 `/api/sessions/{sid}/message` 的 `choice_tool_id`、`choice_step` 和 `client_msg_id` 作答。后端检查当前请求/问题，成功写入后推进游标；相同请求重试不重复输入，过期问题返回 409。Codex 默认 TUI 的 1–9 数字键选择并前进，最后一题直接提交；无需 Claude 的额外 review/Submit 步骤。没有选项的问题使用文本输入。

带 `questionItemId` 的明确 host 回答 envelope 能按请求/问题关联解决待答状态。没有身份关联的普通文本不被猜作某个问题的答案。自定义 TUI 键位与超过九个选项的请求需通过终端手动导航；面板保留原始方向键/Enter 控件。

## 终端与结果

页面控制按钮通过 raw WS 字节发送；剪贴板仍使用 xterm.paste 的 bracketed-paste 语义。已有重连、ring replay、心跳和窗口尺寸同步保持原路径。

工具结果的 ok 可以为 null，表示已返回、结果未知。只有明确的 exit_code、success 或标准命令退出行才显示成功/失败。CommandExecution 的 item id 不一定等于 model call_id，不猜配对，也不创建孤立卡片。用量按当前 turn_context.model 归属，恢复与文件截断保持一致。

## 验证与边界

后端回归见 `tests/unit/test_codex_session_compatibility.py`、`tests/unit/test_notification_bus.py`、`tests/unit/backends/test_event_stream_multi_adapter.py` 与 `tests/integration/test_session_changes_api.py`，覆盖精确绑定、同 cwd 防串话、旧身份修复、并发工具、同步/异步问答、显式回答、幂等作答、取消确认、工时、消息去重及 history/tail 交接。前端回归覆盖 raw 控制键、状态提示、待答面板和中性结果。桌面、手机均执行类型检查与生产构建。

2026-09-27 补充真实 CLI 启动检查：使用独立临时 CODEX_HOME、XDG_RUNTIME_DIR、工作目录和 PTY，移除 API key 环境变量，运行 Codex 0.157.1 的 `--no-daemon`。默认模式实际输出 alternate-screen 与 bracketed-paste 开启序列；`--no-alt-screen` 不开启 alternate-screen，但仍开启 bracketed-paste。两种模式均显示登录界面，发送窗口尺寸变化后保持运行，连续 Ctrl-C 后以退出码 0 结束。原始 PTY 记录及检查结果保存在 `/tmp/pgf-codex-tui-wsc9bd0r/`，属于本机临时验收产物。

此检查覆盖真实 TUI 初始化、模式切换和退出，不覆盖登录后的模型回合、PGF 浏览器到真实 CLI 的整链路或共享 daemon。未启动付费模型，未重启现有后端；后台 daemon 的真实端到端验收尚未执行。此次没有接管已运行的 app-server/thread，也没有引入数据库迁移。后端源码在用户安排的进程重启后生效。
