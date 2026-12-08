# Watch 个人生活与兴趣事件接入设计

- 状态：proposed（设计规范与实施基线）
- 关联条款：PRO-004～PRO-006、STA-003、SEC-011
- 关联决策：[0149 值班取代 Wake](../decisions/0149-watch-replaces-wake.md)、[0150 统一事件入口](../decisions/0150-sources-have-one-event-entry.md)、[0154 自调来源](../decisions/0154-watch-reshapes-its-own-sources.md)、[0162 地点转来源](../decisions/0162-watch-places-to-sources.md)、[0164 时间线](../decisions/0164-watch-timeline.md)、[0165 每日整理记忆](../decisions/0165-watch-dream.md)
- 真实实现入口：extra 仓库 `plugins/watch/`、`plugins/phone_use/`、`plugins/feed/`

---

## 1. 问题和用户意图

用户希望把日常高频且性质各异的个人信号接入 `watch`（值班）体系，使主 Agent 在后台能够理解用户当前所处场景、日常订单进展与长期兴趣变化，同时不造成消息打扰、Token 浪费、账号风控或数据损坏。本设计覆盖六类信号：

1. **地址与定位**（到家、到公司、外出）
2. **外卖软件**（下单、出餐、配送、送达、超时/退款）
3. **购物与物流软件**（付款、发货、派送、驿站取件码、签收异常/退款）
4. **B 站浏览记录**
5. **抖音浏览 / 点赞记录**
6. **小红书浏览 / 收藏记录**

可穿戴设备（手表体征与快捷动作）不在本设计范围内，由外部端侧设计单独覆盖。

---

## 2. 当前真实调用链和状态 owner

`watch` 与 `phone_use` 均由 extra 仓库（`namei32/akashic-plugins`）提供。事件进入 `watch` 的唯一合法路径如下：

```text
┌───────────────────────────┐   ┌───────────────────────────────┐   ┌────────────────────────┐
│ Android 端 Akashic Shell  │   │ 外部推送端 / 主 Agent 后台任务 │   │ 本机状态脚本 / Feed    │
│ (NotificationListener 等) │   │ (围栏定位 / 低频只读历史采集)  │   │ (sources/*.py|.sh/feed)│
└─────────────┬─────────────┘   └───────────────┬───────────────┘   └───────────┬────────────┘
              │ POST /api/phone/events          │ append 整行 JSONL             │ stdout / emit
              ▼                                 ▼                               ▼
┌───────────────────────────┐   ┌───────────────────────────────┐               │
│ phone_use 插件            │   │ watch/sources/<source>.jsonl  │               │
│ · PhoneEventStore(SQLite) │   │ (read_sources 按字节偏移读)    │               │
│ · rules.json 端侧过滤      │   └───────────────┬───────────────┘               │
└─────────────┬─────────────┘                   │                               │
              │ WATCH_EVENTS.emit()             │ _ingest()                     │
              └────────────────────┬────────────┴───────────────────────────────┘
                                   ▼
                 ┌───────────────────────────────────────────┐
                 │ watch Runtime._append()                   │
                 │ 1. normalize() 归一化与长度截断            │
                 │ 2. name_places() 对照 places.md 标【地名】 │
                 │ 3. (source, key) 去重 + state=true 折叠    │
                 │ 4. 追加 watch/events/YYYY-MM-DD.jsonl      │
                 └─────────────┬──────────────┬──────────────┘
                               │              │ (仅 state=true 与用户发言)
                               ▼              ▼
                 ┌───────────────────┐  ┌──────────────────────────┐
                 │ 值班员分拣 _judge │  │ watch/timeline/YYYY-MM.md│
                 │ log / inbox / wake│  │ 永久追加，发言附30m状态   │
                 └─────────┬─────────┘  └──────────────────────────┘
                           │ wake / 每日复盘 / dream
                           ▼
                 ┌───────────────────────────────────────────┐
                 │ 主 Agent 后台会话                          │
                 │ 写 watch/journal/日期.md & memory/topics/ │
                 └───────────────────────────────────────────┘
```

关键状态 owner：
- `watch` 插件拥有 `<workspace>/watch/` 下的 `events/`、`log/`、`inbox.md`、`trail.md`、`timeline/`、`archive.md` 以及 `plugin-data/<watch>/state.json`。
- 主 Agent 与用户共同维护 `<workspace>/watch/WATCH.md`、`cases.md`、`notes.md`、`places.md`、`journal/`。
- `phone_use` 插件拥有 `plugin-data/<phone-use>/rules.json` 与 `events.sqlite3`，通过 `device_subscribe` 管理规则，通过 `WATCH_EVENTS`（`watch.events.v1`）转发事件，并向 `USER_INFORMATION` 暴露 `recent_events` / `app_sessions` / `current_state` / `rules` 只读查询。

---

## 3. 已确认事实、推断和未知边界

### 已确认事实（核对自 extra 仓库源码）
1. **事件字段上限**（`plugins/watch/events.py` `normalize()`）：`source` ≤ 80、`title` ≤ 500、`text` ≤ 20,000、`url` ≤ 2,000、`key` ≤ 300 字符；时间别名支持 `at` / `time` / `published_at` / `observed_at` / `mail_date`，正文别名支持 `text` / `content` / `body` / `message` / `summary` / `description`。
2. **地名标注规则**（`plugins/watch/events.py` `load_places()` / `name_places()`）：
   - `watch/places.md` 行正则：`^- (.+?)[:：]\s*(-?\d{1,3}\.\d+)\s*[,，]\s*(-?\d{1,3}\.\d+)`。
   - 事件文本与标题中的坐标正则：`\(?(-?\d{1,3}\.\d{3,})\s*[,，]\s*(-?\d{1,3}\.\d{3,})\)?`（**经纬度必须至少 3 位小数**）。
   - 距离最近地点 **≤ 300 米** 时，在匹配坐标后自动追加 `【地名】`。
3. **文件来源与脚本来源边界**（`plugins/watch/events.py` `read_sources()`、`scripts.py`）：
   - `watch/sources/<name>.jsonl` 按 `state.json` 字节偏移增量读取完整 `\n` 结尾行，单轮上限 **500 行**；文件重命名为 `<name>.jsonl.<suffix>` 时保留游标暂停读取；文件长度小于游标时自动归零重读。
   - `watch/sources/<name>.py` / `.sh` 每轮（约 10 分钟）执行一次，单轮上限 **200 行**，超时（默认 30 秒级）强制终止，非 0 退出产生 `key="failed:YYYY-MM-DD"` 告警事件。
4. **批处理与状态折叠**（`plugins/watch/runtime.py`）：每轮值班最多分拣 `CHUNK * MAX_CHUNKS = 40 * 5 = 200` 条事件；`state=True` 且 `(title, text)` 与当前最新状态一致时自动折叠不写新事件，但保留期内仍登记 `key` 别名防重试倒流。
5. **时间线关联窗口**（`plugins/watch/timeline.py`）：`LEAD = timedelta(minutes=30)`；用户发言会自动附上之前 30 分钟内最近一次 `state=True` 状态变化。
6. **保留期与去重窗口同步裁剪**（`plugins/watch/runtime.py` `_clean()` / `_sync_keys()`）：`events/` 与 `log/` 保留 **14 天**，`inbox.md` 保留 **3 天**，`trail.md` 保留 **30 天**，`timeline/` 永久追加不删；清理超过 14 天的 `events/` 后，内存去重表 `self._keys` 与 `state.aliases` 会同步裁剪到当前存活事件编号。
7. **手机通知转发机制**（`plugins/phone_use/plugin.py`、`events.py`）：`PhoneSubscriptionRule` 支持 `package` 白名单/排除、`exclude_packages` 黑名单、`match.title_regex` / `text_regex` / `ignore_ongoing`、`actions.watch_source` / `watch_state` / `cooldown_s` / `delivery`；转发到 `WATCH_EVENTS` 时固定使用 `key = f"phone:{ev.device_id}:{ev.event_id}"`。

### 未知边界（落地前须在目标设备核实）
- 目标 Android 设备上各外卖/购物/物流 App 的**确切包名**随 ROM、渠道与版本而异，必须在执行 `device_subscribe` 前通过 `phone_devices` 读取实装列表确认，不得凭经验硬写。
- 手机端地理围栏上报客户端（OwnTracks / MacroDroid / Tasker）的后台保活与定位精度受具体机型省电策略影响，需在真机验证围栏触发延迟与耗电。
- 抖音、小红书客户端 UI 结构随版本更新可能变化，后台虚拟屏只读采集脚本或指令需随实测调整。

---

## 4. 目标结构和权限边界

### 4.1 写入口红线
- **严禁直接写入 `watch/events/YYYY-MM-DD.jsonl`**。任何来源必须经由 `WATCH_EVENTS.emit()`、`watch/sources/<source>.jsonl`、`watch/sources/<source>.py|.sh` 或 `feed` 之一接入。
- **不扩大运行时写权限**：定位推送端只写单个 `location.jsonl`（或调用窄接收插件）；外卖/购物只读通知栏，不授予自动取消通知（`auto_cancel: false`）；内容浏览后台虚拟屏严格只读，禁止点击播放、点赞、评论或关注。

### 4.2 六类信号接入映射

| 信号 | 推荐入口 | `source` 名 | `state` | 频率 | 默认分拣口径（`WATCH.md`） |
|---|---|---|---|---|---|
| 地址 / 定位 | 围栏推送 → `emit()` 或 `sources/location.jsonl` | `location` | `true` | 进出围栏 / 显著位移 | 默认 `log`；仅命中约定场景/定时嘱托时 `wake` |
| 外卖软件 | `phone_use` `notification` 订阅 | `phone.delivery` | `false` | 实时（`realtime`，30s 冷却） | 下单/配送中 `log`；送达/超时/取消/退款 `inbox` 或 `wake` |
| 购物 / 物流 | `phone_use` `notification` 订阅 | `phone.shopping` | `false` | 攒批（`batch`，60s 冷却） | 发货/中转 `log`；取件码/签收异常/退款 `inbox` |
| B 站浏览 | 每日凌晨低频只读采集 → `sources/phone-taste.jsonl`（可选低频网页脚本） | `phone-taste` | `false` | 每日 1 次 | **一律 `log`**，不进 `inbox`、不 `wake` |
| 抖音浏览 / 点赞 | 每日凌晨后台虚拟屏只读采集 → `sources/phone-taste.jsonl` | `phone-taste` | `false` | 每日 1 次 | **一律 `log`**，不进 `inbox`、不 `wake` |
| 小红书浏览 / 收藏 | 每日凌晨后台虚拟屏只读采集 → `sources/phone-taste.jsonl` | `phone-taste` | `false` | 每日 1 次 | **一律 `log`**，不进 `inbox`、不 `wake` |

### 4.3 三类信号具体规范

#### A. 地址与定位（`places.md` + `state: true`）
- 在 `<workspace>/watch/places.md` 按 `- 地名: 纬度,经度` 登记常用地点（属个人隐私文件，不得提交至 Git 仓库）：

```markdown
- 家: 31.2304,121.4737
- 公司: 31.2245,121.5310
```

- 上报端仅在进出围栏或位移 > 200~300 米且停留切换时发送一条事件，禁止按分钟高频刷点；经纬度须保留 4~5 位小数以命中 `_COORD` 正则与 300 米自动标名：

```json
{"title":"位置更新 · 进入围栏","text":"31.23042,121.47371 · 精度 18m","at":"2026-12-08T18:42:10+08:00","state":true,"key":"loc:enter:home:20261208-1842"}
```

#### B. 外卖与购物（`phone_use` `device_subscribe`）
- 拆分为 `delivery-notifications` 与 `shopping-notifications` 两条独立规则，必须开启 `ignore_ongoing: true` 并通过 `match.text_regex` 屏蔽营销弹窗：
  - 外卖关键词白名单示例：`(下单|已接单|已出餐|骑手|配送|即将送达|已送达|放至|外卖柜|取餐|超时|取消|退款)`，`delivery: "realtime"`，`cooldown_s: 30`。
  - 购物/物流关键词白名单示例：`(付款|支付成功|发货|揽收|运输中|派送|派件|驿站|快递柜|取件码|签收|退款|售后|拦截)`，`delivery: "batch"`，`cooldown_s: 60`。
- `package` 列表在执行 `device_subscribe(action="upsert", rule=...)` 前必须以 `phone_devices` 实测结果为准。

#### C. B 站 / 抖音 / 小红书（低频只读 → `sources/*.jsonl`）
- 每日固定静默时间窗（如 `WATCH.md` `[每天 04:00][长期]`）执行一次：先查 `phone_devices` 确认设备在线且主屏未在使用目标 App，再在后台虚拟屏只读抓取**前一日至今的新增条目**（建议单平台单次上限 20~30 条），追加写入 `watch/sources/phone-taste.jsonl`（每行完整 JSON + `\n`），并在当天 `watch/journal/YYYY-MM-DD.md` 留一行摘要。
- 如后续将 B 站改为网页接口脚本，脚本自身必须控制采集频次（如每 24 小时执行一次），认证失效时输出当天单次告警事件（`key="bili:auth-expired:YYYY-MM-DD"`）。

### 4.4 去重 `key` 硬规范
- **禁止进入 `key` 的易变字段**：观看进度（`00:12/08:33`）、相对时间（“3分钟前”“昨天”）、列表排名、点赞/播放/评论数、实时价格、动态角标。
- **标准命名模板**：
  - 定位：`loc:<动作>:<地点或格网>:<YYYYMMDD-HHMM>`
  - `phone_use` 通知：系统自动生成 `phone:<device_id>:<event_id>`
  - 自写订单源：`<平台>:order:<订单号>:<状态阶段>`
  - 内容浏览：有平台原生 ID 时用 `<平台>:<ID>`（如 `bili:BV1xxxxxxxx`）；仅 UI 文本时用 `<平台>:<YYYYMMDD>:<作者归一化>:<标题前24字短hash>`
  - 故障告警：`<来源>:auth-expired:<YYYY-MM-DD>`

---

## 5. 持久化状态生命周期与 14 天清理边界

按 `writing-rules.md` 要求，明确受影响对象的写入、失效、删除与恢复策略：

| 持久化对象 | 单一写入方 | 正常增加与原位更新 | 逻辑失效方式 | 物理删除条件与授权者 | 恢复证据 |
|---|---|---|---|---|---|
| `watch/events/YYYY-MM-DD.jsonl` | `watch` | `Runtime._append()` 按日追加；不原位修改 | 超 14 天后退出内存索引与 `current` | `Runtime._clean()` 自动删除早于 14 天的文件 | 短期事件缓冲；重要状态已入 `timeline/`，原始流水见各源 |
| `watch/log/YYYY-MM-DD.md` | `watch`（值班员） | 每轮分拣追加 | 无单独失效标记 | `Runtime._clean()` 自动删除早于 14 天的文件 | 仅审计流水，不作长期事实库 |
| `watch/inbox.md` | `watch` / 主 Agent | 值班员追加，主 Agent 消化后删行 | 过时条目由主 Agent 放下 | `Runtime._clean()` 自动清理超 3 天未处理条目 | 可由近期 `events/` 与 `log/` 复查 |
| `watch/trail.md` | `watch` | 后台回合结束追加 | 无单独失效标记 | `Runtime._clean()` 自动清理超 30 天条目 | 对应会话账本保留完整工具调用 |
| `watch/timeline/YYYY-MM.md` | `watch` | 按月只追加用户发言与 `state=true` 变化 | 不逻辑失效 | 当前不得自动删除；仅用户手动清理 | 可在 14 天内由 `events/` 与消息账本部分补建 |
| `watch/journal/YYYY-MM-DD.md` | 主 Agent | 按日追加见闻摘要 | 过时读数自然沉降，不覆盖历史 | 当前不得自动删除；仅用户手动清理 | 当日对应来源记录与会话记录 |
| `memory/topics/*.md` | 主 Agent（`dream`） | 夜间 `dream` 轮综合改写、修正过时认知 | 被新认知覆写替代 | 当前不得自动删除；仅用户或 `dream` 清理过时条目 | `journal/`、`timeline/` 与主对话账本 |
| `watch/sources/*.jsonl` | 外部推送端 / 主 Agent | **仅允许尾部追加整行 `\n`**；严禁原位截短或重写 | 重命名为 `*.jsonl.paused` 暂停并保留偏移 | `watch` 不自动删除；仅用户手动归档或删除 | 外部上游记录或按月归档副本 |
| `watch/places.md` | 主 Agent / 用户 | 增改 `- 名字: 纬度,经度` 行 | 删除或修改坐标后仅影响后续新事件 | 当前不得自动删除；仅用户手动编辑 | 历史已标名文本已固化在历史 `events/` 与 `timeline/` |
| `plugin-data/<phone-use>/rules.json` | `phone_use` | `device_subscribe` 原子覆写并下发手机 | `enabled=false` 或 `expires_at` 到期失效 | `device_subscribe(action="remove")` 删除 | 可由本设计规则模板重建 |
| `plugin-data/<phone-use>/events.sqlite3` | `phone_use` | `POST /api/phone/events` 幂等入库，更新 `device_state` | `device_state` 超 `stale_after_seconds` 判为 `stale` | 当前不得自动删除；仅用户手动维护插件数据目录 | 端侧历史不可重放，仅新事件继续入库 |

**14 天去重窗口失忆推论**：`Runtime._clean()` 删除超过 14 天的 `events/` 后，`_sync_keys()` 会裁剪内存去重索引。因此所有外部采集脚本与后台任务**必须自行限制抓取时间窗或维护本地游标**，不得反复全量回灌超过 14 天的历史记录。

---

## 6. 失败、并发、迁移和回滚

1. **`sources/*.jsonl` 截短引发全量重读**：若外部任务原地清空或重写正在读取的 `.jsonl`，`read_sources()` 检测到 `st_size < offset` 会从字节 0 重读，造成大量旧事件重新入流。轮转旧文件时必须先停写并改名归档，再启用新文件名（如按月分文件）。
2. **采集超量拥塞值班通道**：单轮值班最多分拣 200 条事件；若新接入源一次灌入数百条浏览记录，会延迟微信/外卖等高优事件。必须限制单日采集上限并在 `WATCH.md` 标记一律 `log`。
3. **第三方登录失效与风控**：B 站/抖音/小红书采集遇滑块、黑屏或 Cookie 失效时，不得无限重试；按天产出单条失效事件，待人工处理后恢复。
4. **噪音治理与快速回滚**：
   - 仅觉太吵：先改 `WATCH.md` 的 `## 留意` 收紧分拣口径，或收窄 `phone_use` 规则的 `text_regex` 与 `cooldown_s`，不急于删源。
   - 临时停用文件源：将 `watch/sources/<name>.jsonl` 改名为 `<name>.jsonl.paused`（保留游标，改回即无缝恢复）。
   - 临时停用手机通知源：调用 `device_subscribe(action="disable", rule_id=...)` 立即下发端侧停用；彻底回滚调用 `remove`。

---

## 7. 分阶段实施方案与验收标准

### 阶段 1：外卖与购物通知（复用 `phone_use`）
- **步骤**：调用 `phone_devices` 核实目标手机实装包名 → 用 `device_subscribe(action="upsert")` 写入 `delivery-notifications` 与 `shopping-notifications` → 在 `<workspace>/watch/WATCH.md` 的 `## 留意` 补充 `phone.delivery` / `phone.shopping` 口径。
- **验收标准**：
  1. 触发一笔真实外卖或快递状态通知后，1 个值班周期内出现在 `watch/events/YYYY-MM-DD.jsonl`，`source` 与规则一致，`state=false`。
  2. 普通营销弹窗通知被端侧 `text_regex` 过滤，不进入 `watch/events/`。
  3. 正常配送/中转通知在 `watch/log/` 中落为 `log`，不触发 `wake` 推送打扰用户。

### 阶段 2：地址与定位（`places.md` + 永久时间线）
- **步骤**：创建 `<workspace>/watch/places.md` 登记至少 2 个 4 位小数坐标地点 → 接入手机围栏推送写入 `watch/sources/location.jsonl`（带 `state: true`）→ 在 `WATCH.md` 明确日常位移默认 `log`。
- **验收标准**：
  1. 推送一条落在已登记地点 300 米内的 4 位小数坐标事件后，`watch/events/` 中对应事件正文或标题自动带有 `【地名】`。
  2. 连续推送两条 `(title, text)` 完全相同的状态事件，第二条被折叠且 `watch/events/` 新增行数为 `0`。
  3. `watch/timeline/YYYY-MM.md` 记入该状态变化；此后 30 分钟内用户发言自动附带该状态注记。

### 阶段 3：兴趣浏览扩展（B 站 + 抖音 + 小红书）
- **步骤**：复用或扩展每日低频静默采集任务，按第 4.4 节稳定 `key` 追加写入 `watch/sources/phone-taste.jsonl`（或按平台分文件），并在 `WATCH.md` `## 留意` 保持全量只记 `log`。
- **验收标准**：
  1. **双跑去重验收**：在无新浏览记录时连续执行两次采集，第二次完成后 `watch/events/` 新增事件数严格为 `0`。
  2. 采集全过程手机主屏不被抢占、无音频播放。
  3. 次日检查 `watch/log/` 确认对应来源全部落 `log` 且未向主会话推送消息，`watch/journal/` 已写入当日简明摘要。
