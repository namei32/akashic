# NOW

这份文件只保存 Akashic 当前仍未完成的工作。事项完成后删除，不保留“已完成”记录。

## P1 · 前端宿主与聊天壳层解耦（#1179 P5）

`ui` 与 `akashic_clients` 在浏览器启动链与静态产物上仍存在隐式耦合：
`frontend/plugins/ui/dashboard/` 仍直接预热 `/api/chat/web-ui/*`、`/api/shell/state` 并预加载 `/assets/chat-app.js`；
`conversation_ui` 之上仍有部分会话专属区域（如 steer 交互、停止动作与模型深链）留在 `akashic_clients` 聊天包内。
后续独立推进前端区域 owner slot 化与宿主路由收口。

## P1 · 验证优先防线建设（[0173](decisions/0173-verification-first-static-gates-and-real-probes.md)）

- **阶段 1（静态门禁与跨仓阻断）**：将主仓其余 45 个内置插件分批纳入 `pyrightconfig.json`；在 `pyproject.toml` 增开 `RUF006`、`ASYNC`、`B` 缺陷规则（只查缺陷不强制格式）；扩充 `eslint.config.js` 覆盖全部 `frontend/plugins/**` 并把 `npm run lint` 与完整 `npm run build` 接入 `ci.yml`；主仓修改 `agent/`、`core/` 或公共合同时默认拉取 `akashic-plugins@main` 执行阻断式合体校验，并支持 PR 正文 `Extra-Ref` 配对联验。
- **阶段 2（状态体检与核心业务探针）**：建立通用隔离 workspace 前后状态审计工具（`scripts/workspace_audit.py`），以及 `compaction` + `default_memory` / `markdown_memory`、`watch` / `scheduler`、`files` / `codemode` 的真实入口探针（使用本地确定性模型 HTTP 桩）。
- **阶段 3（浏览器主流程探针）**：补齐 `web_auth` + Onboarding + 插件设置、聊天主流程与工作台的 Chrome 探针，并在临时真实实例上串联 `scripts/check_narrow_ui.mjs` 与 `scripts/check_optical_alignment.mjs`。
- **阶段 4（Nightly 真实制品与救灾彩排）**：将发行制品构建、`akashic pkg` 在线装包与 `capability_snapshot.py` 核对、旧数据 Yoyo 升级、强杀未知发送恢复、派生向量丢库补算及 `rolling_backup.py` 隔离恢复演练接入定时工作流；原退役场景可从 `dc5be63d2` 回溯并按现行合同恢复。

## P1 · 宿主边界与真机一键验收（阶段 5 衔接）

- 独立复核 Host Bridge 的 checkout 服务端与可更新客户端协议、停用后的旧 boot 资源隔离、systemd 单元与 release 路径边界，并沉淀本机一键验证脚本（当前属待复核风险项，不预判为已验证缺陷或已验证安全）。
- 按 [`容器与 Host Bridge 非迁移实验合同`](design/akashic-container-host-bridge-experiment-contract.md) 补齐本机 Local / Bridge / 容器分层验证与隔离候选运行时证据。
- **真实 Workload 资源验收**：本地协议检查不替代真实 Docker Controller 挂载、跨 boot 资源恢复与浏览器显示代理验收。
- **Android Shell 真机验收**：按 [0076](decisions/0076-android-shell-retires-legacy-mobile-stack.md) 与 `TST-008` 在正式部署后核对 Shell 的 Web 聊天、后台通知与断线重放，并沉淀隔离验收入口。

## P1 · 持久化状态确认、备份清单与历史遗留清理授权

- 由维护者继续确认 [`design/persistence-state-map.md`](design/persistence-state-map.md) 的 `INT-009`、`INT-010`、`INT-012`～`INT-014`，以及旧消息编辑和 turns retention。
- 将已确认的持久化状态地图转为机器可读备份 manifest，补齐目录快照、companion state 与只读 runtime 隔离恢复演练。
- 历史退役库（如 `memory/akasha-v2-index.db`、`proactive.db`、`wake_proactive.db` 及旧移动栈残留）的物理删除须单独列清单、备份并获维护者明确授权。

## P2 · Shell 插件 PTY resize 透出差距

`SH-003` 规定支持终端 resize；当前 `plugins/host_execution` 与 Host Bridge Protocol V2 已具备 `resize_terminal` / `resize` 接口，但 `plugins/shell` 的 `ShellProcessManager` 尚未向工具层暴露 resize 入口，后续独立确认实现范围。
