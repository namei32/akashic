# Wave 3 宿主清理与离线 SQLite VACUUM 维护手册

- 状态：runbook / design（未对正式宿主执行变更；执行权归运维人员）
- 关联条款：STA-003、BAK-001（[projectneed.md](../projectneed.md)），存储语义沿用 [持久化状态地图](persistence-state-map.md)、[0099 WAL NORMAL](../decisions/0099-ledger-commits-use-wal-normal.md) 与 [0105 Ledger 归属](../decisions/0105-ledger-owns-business-storage.md)，启停规范沿用 [部署操作手册](operator-deployment.md)
- 维护工具：[maintain_sqlite_vacuum.py](../../scripts/maintain_sqlite_vacuum.py)

## 1. 当前宿主只读盘点与状态边界

以下均为对当前宿主的只读观测事实（不构成自动执行授权）：

| 对象 | 真实 owner / 单元 | 观测事实（只读） | 处理定位 |
|---|---|---|---|
| `akashic-workload-controller.service` | `/etc/systemd/system/akashic-workload-controller.service` | PID 1001，`/opt/akashic-workload-native/1eebfc78d241da9e/native_controller.py`，监听 `/run/akashic-workloads-namei/controller.sock`，RSS 约 54.8～56.3 MiB，外部连接为 0；正式工作负载由容器 `akashic-core-workloads` 经 `/home/namei/.akashic/workload-runtime/controller.sock` 承载 | 预检 0 客户端后由运维退役 |
| `akashic-core.service` Compose 前台包装 | `/etc/systemd/system/akashic-core.service`（模板 [akashic-core.service](../../docker/host-runtime/systemd/akashic-core.service)） | `Type=simple` 常驻 `docker compose up`（~28 MiB）与 `docker-compose`（~52.5～54 MiB），合计约 80.4～82.4 MiB RSS | 权衡重启语义后由运维决策 |
| `sessions.db` | Ledger（`plugins/ledger/`） | `1,334,730,752 B`（`1,272.9 MiB`），`page_size=4096`，`page_count=325,862`，`freelist_count=129,530`（约 `506.0～508 MiB` 可回收空闲页），`journal_mode=wal` | 离线窗口 `VACUUM INTO` |
| `model-registry.sqlite3` | Models（`plugins/models/`） | `209,633,280 B`（`199.9 MiB`），`freelist_count=0`，`model_calls=23,853`，持有 `.hostlock` | 当前无需压缩；Wave 2 后续产生空闲页后沿同流程整理 |

持久状态增、改、减合同（STA-003 / BAK-001）：
- `maintain_sqlite_vacuum.py` 不拥有业务删除权；`--dry-run`（默认）仅以 `?mode=ro` 只读探测，不创建或改写任何文件。
- `--apply` 仅在离线且取得 `.supervisor.lock`/`.instance.lock`/`.hostlock` 与 SQLite `EXCLUSIVE` 写锁后执行同目录 `VACUUM INTO`（`0600`），替换前核对 `integrity_check == ok`、`foreign_key_check == []`、全部表行数精确相等及 `messages` 按 `(session_key, seq, id)` 排序的 SHA-256 一致；原文件先保存为不可覆盖的 `0600` 备份 `<db>.before-vacuum.<UTC>.bak`，脚本不自动删除备份。

## 2. 退役遗留 `akashic-workload-controller.service`

`akashic-core` 容器已通过 `/home/namei/.akashic/workload-runtime/controller.sock` 使用容器版 `akashic-core-workloads`（`leases.json` 持有 `computer@release` 活跃租约），宿主遗留原生服务无活跃消费者。

停用前只读预检（确认旧 socket 仅被 `native_controller.py` 监听且 0 外部客户端，同时容器侧控制器健康）：

```bash
ss -xap | grep -E 'akashic-workloads-namei|workload-runtime/controller\.sock'
sudo lsof /run/akashic-workloads-namei/controller.sock
docker ps --filter name=akashic-core-workloads --format 'table {{.Names}}\t{{.Status}}'
```

确认无异常连接后执行停用（保留单元文件与 `/opt/akashic-workload-native` 以便回滚）：

```bash
sudo systemctl disable --now akashic-workload-controller.service
systemctl is-active akashic-workload-controller.service || true
```

回滚（若发现外部脚本仍依赖旧 socket）：

```bash
sudo systemctl enable --now akashic-workload-controller.service
systemctl status akashic-workload-controller.service --no-pager
```

## 3. 评估 `akashic-core.service` Compose 包装进程

| 方案 | 包装进程 RSS | 崩溃与重启语义 | 日志与发布兼容 |
|---|---|---|---|
| 现状：`Type=simple` + 前台 `compose up --abort-on-container-exit --exit-code-from akashic-core` | ~80.4～82.4 MiB | 容器异常退出立即导致 `MainPID` 非零退出，触发 systemd `Restart=on-failure`、`StartLimitBurst=3` 与 `PartOf=akashic-host-bridge.service`；`ExecStop` 等待主进程收尾 | 聚合日志直入 journald；与现行 [部署操作手册](operator-deployment.md) 启停/自部署合同一致 |
| 候选：`Type=oneshot` + `RemainAfterExit=yes` + `compose up -d` | 启动后释放（~0 MiB） | **systemd 失去容器存活监控**：容器崩溃后单元仍显示 `active (exited)`，不再触发 `Restart=on-failure`；须改由 Compose `restart:` 接管重启，且双容器联动退出与退出码传播需重做 | journald 不再接收容器 stdout（须查 `docker logs`）；需同步调整发布器状态检测与停服逻辑 |

建议：默认保留 `Type=simple`；仅在宿主内存吃紧且运维显式批准将重启与日志责任迁至 Docker 并同步更新发布合同时再切换。

## 4. `sessions.db` 与 `model-registry.sqlite3` 离线安全 `VACUUM` 手册

1. **窗口前在线只读诊断**（检查空闲页、表行数、运行锁及分区余量 `df -h /home/namei/.akashic/workspace`）：

```bash
python3 scripts/maintain_sqlite_vacuum.py \
  --workspace /home/namei/.akashic/workspace \
  --include-model-registry --dry-run
```

2. **停服并离线执行 `VACUUM INTO`**（在线运行 `--apply` 会被 `.instance.lock`/`.hostlock`/`.runtime-ready.json` 活 PID 拒绝；如 Wave 2 后 `model-registry.sqlite3` 亦产生空闲页可追加 `--db /home/namei/.akashic/workspace/model-registry.sqlite3`）：

```bash
sudo systemctl stop akashic-core.service
docker ps --filter name=akashic-core
python3 scripts/maintain_sqlite_vacuum.py \
  --db /home/namei/.akashic/workspace/sessions.db --apply
```

验收输出 JSON：退出码为 `0`、`integrity_check == "ok"`、`foreign_key_violations == 0`、`after_freelist_count == 0`、`after_bytes < before_bytes`、`table_counts` 无缺失、`messages_sha256` 非空，且 `backup_path` 存在且权限为 `0600`。

3. **启动服务与健康验收**：

```bash
sudo systemctl start akashic-core.service
systemctl is-active akashic-core.service
curl -fsS http://127.0.0.1:2236/api/chat/health
```

预期返回 `{"status":"ready"}`，并在 Web Chat 抽查近期会话历史可完整回读。

4. **从 `.before-vacuum.<UTC>.bak` 离线回滚**（切勿在线覆盖）：

```bash
sudo systemctl stop akashic-core.service
BAK="/home/namei/.akashic/workspace/sessions.db.before-vacuum.<UTC时间戳>.bak"
rm -f /home/namei/.akashic/workspace/sessions.db-wal /home/namei/.akashic/workspace/sessions.db-shm
cp -p "$BAK" /home/namei/.akashic/workspace/sessions.db.restore.tmp
chmod 600 /home/namei/.akashic/workspace/sessions.db.restore.tmp
mv -f /home/namei/.akashic/workspace/sessions.db.restore.tmp /home/namei/.akashic/workspace/sessions.db
sudo systemctl start akashic-core.service
curl -fsS http://127.0.0.1:2236/api/chat/health
```

运行稳定后由运维手动归档或清理 `.before-vacuum.*.bak`。
