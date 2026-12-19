# Akashic — 装在自己电脑里的 24 小时多终端个人 AI 助手系统

**多端生态仓库**：**Core (`akashic`)** · [Plugins (`akashic-plugins`)](https://github.com/namei32/akashic-plugins) · [Android (`akashic-android-shell`)](https://github.com/namei32/akashic-android-shell) · [Watch (`akashic-wrist`)](https://github.com/namei32/akashic-wrist)

**Akashic** 不是一个“打开网页问一句答一句”的聊天框，而是一套可以部署在个人主机或私有容器中的**全天候个人 AI 助手系统**：它能够长期记住你的工作与生活上下文，在后台持续值班并只在必要时主动找你，支持 40+ 功能插件零重启热扩展，还能直接联动 **Web 工作台、云端浏览器、锁屏状态下的 Android 手机以及智能手表**，把“聊天建议”真正变成“替你办完事”。[MIT 许可证](./LICENSE)

---

## 一、它和普通 AI 聊天框有什么本质区别？

| 维度 | 普通网页 AI 聊天框 | Akashic 多终端个人助手系统 |
|---|---|---|
| **交互方式** | 被动问答，你不打开它就不存在 | **24 小时在线值班**：持续关注你授权的信号，只在真正重要时主动联系你 |
| **长期记忆** | 换新窗口失忆，对话长了截断丢细节 | **保留对话原文 + 分层长期记忆**：先召回线索与摘要，需要核实时按引用回读原始记录 |
| **动手能力** | 只能给文字建议，操作全靠你自己 | **跨终端真正执行**：操作本机 Shell、云端浏览器、锁屏 Android 手机虚拟屏与智能手表 |
| **扩展维护** | 加功能要改主代码并重启服务 | **微内核 + 热插拔插件**：40+ 扩展插件支持在线热安装与零重启升级，甚至让 AI 自己写插件 |
| **数据隐私** | 对话和隐私留在第三方云端 | **本地优先（Local-First）**。对话账本和记忆保存在部署设备上。使用云端模型时，对话或摘要所需的输入会发送给对应的模型提供商。 |

---

## 二、真实生活与工作里，它能帮你做什么？

1. **按来源回查长期记忆**
   - 你随口提过“隔周周六早上 9 点开组会”，到了对应周六早上它会自动保持安静；你几天后问“上次简历投递那几家公司分别回复了什么”，它会先快速检索时间线和索引，再精确回读原始消息核实细节，不会因为聊了上千轮就失忆或胡编。
2. **后台主动值班，帮你过滤掉 95% 的噪音**
   - 后台低成本值班模型会持续看着你关心的事件流（天气骤降、外卖/快递到达、重要招聘回复、长期关注的博客与代码发布、手表久坐体征等）。普通流水只静默记录日志，只有真正值得提醒的事才会叫醒主会话开口提醒你。
3. **手机黑屏锁着放在桌上，也能在后台默默把事办完**
   - 配合 [Android Shell](https://github.com/namei32/akashic-android-shell)，AI 可以在你手机**息屏锁屏**状态下唤醒一块独立的后台虚拟屏幕（`VirtualDisplay`），安静地打开 App 查物流、比价加购物车或整理信息——物理主屏全程保持黑屏不打扰；一旦涉及付款或指纹验证，立刻停在结算前移交给你确认。
4. **手腕防骚扰唤醒 + 一屏拍板确认**
   - 配合 [Akashic Wrist](https://github.com/namei32/akashic-wrist)（REDMI Watch 6），你正亮屏玩手机时普通提醒自动静默不震表，只有手机锁屏时才震表（取餐码/取件码等强凭证则直接置顶穿透）；AI 准备好的提议推到手表一屏拍板器上，抬腕点一下「好呀去办」，兜里的锁屏手机立刻在后台开始执行。

---

## 三、系统整体架构与四个仓库的分工

整个系统按“**一个极简内核 + 一套插件能力仓 + 两个原生硬件端**”拆分为四个仓库，既能单独部署 Core + 插件作为电脑桌面/网页助手，也可以逐一接入手机和手表：

```mermaid
flowchart TB
    subgraph Terminals["用户身边的多终端入口"]
        WEB["Web 工作台\n日常对话 · 项目空间 · 改动审计 · 终端"]
        PHONE["Android 手机客户端 (akashic-android-shell)\n锁屏后台独立虚拟屏 · 看屏浮层助理 · 低功耗感知"]
        WATCH["REDMI Watch 6 (akashic-wrist)\n亮屏避让无骚扰通知 · 一屏拍板确认"]
    end

    subgraph Core["Akashic Core 核心微内核 (本仓库)"]
        GW["控制面与路由网关 (Gateway JSON-RPC 2.0)"]
        LEDGER["不可变消息账本 (SQLite WAL)\n原始对话只追加，支持故障断点恢复"]
        MEM["非破坏性上下文投影 + 三层基础记忆\n(压缩只做摘要投影，原话永远可查)"]
        SANDBOX["基础执行原语\n受控文件/Shell · QuickJS Wasm 代码沙箱"]
        PLUGMGR["插件组合与零重启热更新引擎\n(契约隔离 · 平滑排空旧实例)"]
    end

    subgraph Plugins["官方热插拔插件仓 (akashic-plugins · 40+ 插件)"]
        P1["主动值班与自主学习 (watch / userinformation / feed)"]
        P2["长期图谱与笔记记忆 (akasha / markdown_memory / history_lookup)"]
        P3["手机操控与云端浏览器 (phone-use / phone-assist / computer)"]
        P4["多 Agent 委派与长目标 (subagent / codex_control / goal / scheduler)"]
    end

    Terminals <--> GW
    GW <--> LEDGER
    LEDGER <--> MEM
    MEM <--> SANDBOX
    PLUGMGR --- Core
    PLUGMGR <-->|"窄接口隔离 · 在线热装/热升"| Plugins
```

| 仓库 | 一句话定位 | 主要技术栈 |
|---|---|---|
| [**namei32/akashic**](https://github.com/namei32/akashic)（本仓） | **系统核心（Core）**：消息账本、上下文与基础记忆、安全执行原语、Web 工作台与零重启插件底座 | Python 3.12+、FastAPI、SQLite WAL、QuickJS Wasm、React / TypeScript |
| [**namei32/akashic-plugins**](https://github.com/namei32/akashic-plugins) | **能力扩展仓**：40+ 热插拔插件（主动值班、手机操控、云端浏览器、多 Agent、语义记忆）与自动化单包 CI 发布 | Python 插件运行时、Playwright/H.264 浏览器、多 Agent 编排 |
| [**namei32/akashic-android-shell**](https://github.com/namei32/akashic-android-shell) | **Android 端侧执行器**：锁屏后台独立虚拟屏 + 亮屏前台双模操控、看屏浮层助理与低功耗端侧事件流 | Kotlin、Android SDK、AccessibilityService、`VirtualDisplay` |
| [**namei32/akashic-wrist**](https://github.com/namei32/akashic-wrist) | **智能手表穿戴端**：内网 `ntfy` 五道防骚扰通知闸门 + 一屏通用拍板器，点确认直连锁屏手机后台执行 | Xiaomi Vela 快应用、Python UDS 服务、`ntfy`、Tailscale |

---

## 四、核心工程难点与设计方案

本仓库遵循四条底层原则：**保存事实按需投影**、**一个事实一个唯一写入者**、**少量正交概念表达系统**、**外部效果与失败语义必须真实**。以下是落地过程中解决的五个关键工程问题：

### 1. 长对话上下文爆炸，一压缩就丢细节怎么办？
- **痛点**：普通 Agent 超过窗口后直接截断或用摘要覆盖历史，过几天关键细节彻底丢失；而每次全量向量检索又贵又容易召回无关噪音。
- **方案**：把“存”和“看”彻底分离——SQLite WAL 账本永久只追加不可变原始消息；后台空闲压缩（`compaction`）仅生成非破坏性投影视图，绝不删改原件。检索侧内置 `default_memory` 三层记忆与双触发微批学习（默认关闭高开销的 HyDE 改写），并配合扩展层 `akasha` 先注入“时间 + 短预览 + 引用”索引、模型确需核实时再按引用精确回读原文。

### 2. 给 Agent 塞进 40+ 功能后，代码耦合、一改插件就重启掉线怎么办？
- **痛点**：单体 Agent 越写越重，任一插件改动或升级都要重启整个进程，直接打断正在进行的长任务和聊天会话。
- **方案**：Core 严格收敛为微内核，所有扩展能力通过显式 `ServiceKey` 窄接口通信，CI 运行 `plugin_boundary.py` 强制禁止跨层越权调用。安装与升级采用 `generation` 换代机制——新版本在线加载就绪后原子切换指针，旧版本平滑排空在途任务后回收，全程零重启。

### 3. AI 主动找人，怎样避免沦为烦人的“定时闹钟/推送轰炸机”？
- **痛点**：简单写死 Cron 规则或固定提示词会疯狂刷屏，用户用两天就会关通知。
- **方案**：采用“语义分流 + 硬闸门兜底”两级治理——多端事件流先由廉价模型按长期记忆与近期时间线判断 `忽略 / 记日志 / 待看 / 唤醒`；推往手腕时再经过五道确定性代码闸门（深夜 23:00–08:30 静音、7 天去重、手机亮屏自动避让、取餐/取件码强凭证穿透、文案限宽蒸馏），从代码层锁死防骚扰底线。

### 4. AI 工具调用中途崩溃或外部动作不确定，如何保证系统不乱套？
- **痛点**：进程崩溃或模型中途超时后，简单把失败吞掉或盲目重试会导致重复发消息、重复下单等灾难。
- **方案**：基于 Turn 粒度恢复协议持久化工具调用状态——重启后未完结的工具调用明确向模型报告“结果未知”，由模型先观察现场再决定下一步；代码执行隔离在内置 QuickJS Wasm 沙箱（`codemode`）中；所有外部动作严格区分“合法跳过 / 降级 / 真实失败”。

### 5. 多仓演进如何防止“改了主仓把外置插件或前端搞崩”？
- **方案**：建立全链路自动化门禁与真实入口验证防线——全量内置插件纳入 `pyright` 类型检查与 `ruff` 异步阻塞检查；前端覆盖 ESLint、TypeScript 与样式合同；主仓修改底层公共合同时，CI 自动拉取并合成联验外置插件仓；同时配备 Chrome 真实浏览器探针、Host Bridge / Docker Computer 探针、`SIGKILL` 恢复与旧库迁移夜间探针以及 Android 隔离 ADB 验收探针。

---

## 五、5 分钟快速开始

### 方式 A：源码运行（Linux 或 WSL2，推荐开发调试）

环境要求：Git、Python 3.12+、Node.js 20+ 和 npm。

```bash
git clone --branch main https://github.com/namei32/akashic.git
cd akashic
./start
```

首次启动会自动初始化运行环境并引导选择功能，就绪后自动输出/打开浏览器登录页面。按 `Ctrl+C` 停止。

### 方式 B：Docker Compose 运行（推荐日常常驻）

先安装并启动 Docker Desktop 或 Linux Docker Engine：

```bash
git clone --branch main https://github.com/namei32/akashic.git
cd akashic
printf 'AKASHIC_REVISION=%s\n' "$(git rev-parse HEAD)" > .env
docker compose up -d --build --wait
docker compose exec akashic python main.py web-login
```

首次启动默认仅安装 Core 核心；可通过 `docker compose logs -f` 观察进度，最后一条命令会输出一次性浏览器登录链接。

> 若默认端口 `2236` 被占用，保留 `.env` 中已有的 `AKASHIC_REVISION`，追加 `AKASHIC_PORT=2237` 后重新执行 `docker compose up -d --wait`。

### 首次登录后的 3 步配置
1. **设置访问密码**：设置至少 10 位本地密码用于跨设备登录。
2. **接入模型 API**：填入你常用的模型服务 Key（内置 DeepSeek 等预设，支持任意 OpenAI 兼容接口）。
3. **热安装扩展插件**：在网页「功能设置 → 插件」或直接对话说“帮我装上某功能”，零重启即刻生效。

---

## 六、日常运维与文档导航

| 常见操作 | Docker 模式（`akashic` 目录内） | 源码模式（`akashic` 目录内） |
|---|---|---|
| 停止服务 | `docker compose stop` | 按 `Ctrl+C` |
| 重新启动 | `docker compose up -d --wait` | `./start` |
| 查看日志 | `docker compose logs --tail=200` | 终端打印日志路径 |
| 获取登录链接 | `docker compose exec akashic python main.py web-login` | `./start --login` |

> **切勿执行 `docker compose down -v`**，该命令会清空挂载卷中的全部历史消息与记忆数据。

<details>
<summary>给 AI 助手的自动化安装参考</summary>

- **Docker 部署**：按方式 B 顺序执行；`docker compose up -d --wait` 退出码为 0 即就绪，把 `web-login` 链接交给用户；非 0 时查看 `docker compose logs --tail=200 akashic`。
- **源码启动**：执行 `./start --no-browser --yes`（一次装全加 `--profile full`），待出现 `WebUI 已就绪` 后用 `./start --login` 拿登录链接。
- **操作红线**：不要替用户填写 API Key 或密码，不要执行 `docker compose down -v`。

</details>

| 主题 | 文档入口 |
|---|---|
| 完整使用手册（备份、远程访问、更新） | [docs/user-guide.md](./docs/user-guide.md) |
| 项目总览索引与设计原则 | [docs/INDEX.md](./docs/INDEX.md) |
| 插件能力模型与自建热更新技能 | [插件能力手册](./docs/design/plugin-v3-capabilities.md) · [`develop-akashic-plugin`](./skills/develop-akashic-plugin/SKILL.md) · [`plugin-system`](./plugins/plugin_update/skills/plugin-system/SKILL.md) |
| 跨会话按需召回记忆设计 | [ADR-0141 Akasha 按需索引回读](./docs/decisions/0141-akasha-recall-injects-an-index.md) |
| Python SDK 与控制面协议 | [Python SDK](./sdk/python/README.md) · [app-server v2 Schema](./schema/app-server-v2.json) |
| 启动架构与部署操作手册 | [启动设计](./docs/design/product-startup.md) · [部署手册](./docs/design/operator-deployment.md) |
