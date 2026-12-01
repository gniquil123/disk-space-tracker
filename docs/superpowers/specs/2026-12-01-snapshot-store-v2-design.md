# 快照存储 v2：路径字典归一化 + 星标 / 删除

日期：2026-12-01
状态：已批准，实施中

## 1. 背景与实测数据

用户反馈 `D:\snapshots.sqlite3` 过大（1458.8 MB，2 份 C 盘快照、1,475,881 行明细），
要求压缩到当前体积的 30% 以内。

在原文件副本上实测（`VACUUM INTO` 变体对比）：

| 组成 | 大小 | 占比 |
|---|---|---|
| 文件当前大小 | 1458.8 MB | 100% |
| 页内碎片（仅 VACUUM 可回收） | 542.1 MB | 37.2% |
| `entries` 表本体 | 411.9 MB | 28.2% |
| `entries_parent` 索引 | 278.3 MB | 19.1% |
| `entries_depth` 索引 | 180.3 MB | 12.4% |
| `entries_identity` 索引 | 40.5 MB | 2.8% |
| `entries_blocked` 索引 | 5.6 MB | 0.4% |
| VACUUM 后合计 | 916.7 MB | 62.8% |

三个根因：

1. **索引重复存储完整路径**：`entries` 是 `WITHOUT ROWID` 且主键为 `(snapshot, path)`，
   SQLite 的每个二级索引都会把主键整列追加进索引行。实测 `entries_parent` 278.3 MB ÷ 148 万行
   = 188 B/行 ≈ `parent`(70) + `path`(109)。
2. **同一信息存三份**：`name` 是 `path` 末段，`parent` 是 `path` 去掉末段；每份快照 160 MB
   文本中约 80 MB 是自重复。
3. **跨快照不共享**：739,114 条不同路径中 736,767 条两份快照完全一致，却各存一份。

## 2. 目标与非目标

目标：

- 用真实数据把库压到 30% 以内（实测目标 269 MB / 18.4%）。
- 同时交付「删除快照」「快照标星」「只看标星」。
- 保持 `/api/state` 与 `/api/view` 的响应结构不变，前端无需因存储改造而改字段。

非目标：

- 不做无文本路径编码（可再降到 ~11%，但搜索/展示需递归重建，复杂度不值）。
- 不改扫描算法与快照语义。
- 不做跨快照增量存储（快照必须能独立浏览）。

## 3. 数据模型

```sql
PRAGMA user_version = 2;
PRAGMA auto_vacuum = INCREMENTAL;

CREATE TABLE snapshots (
    id INTEGER PRIMARY KEY, root TEXT NOT NULL, label TEXT NOT NULL,
    volume_key TEXT NOT NULL, rules TEXT NOT NULL, status TEXT NOT NULL,
    started TEXT NOT NULL, finished TEXT, files INTEGER DEFAULT 0, dirs INTEGER DEFAULT 0,
    size INTEGER DEFAULT 0, allocated INTEGER DEFAULT 0, unknown INTEGER DEFAULT 0,
    incomplete INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, error TEXT DEFAULT '',
    used_before INTEGER, used_after INTEGER,
    starred INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE paths (id INTEGER PRIMARY KEY, parent INTEGER REFERENCES paths(id),
                    text TEXT NOT NULL);
CREATE UNIQUE INDEX paths_text   ON paths(text);
CREATE INDEX        paths_parent ON paths(parent);

CREATE TABLE entries (
    snapshot INTEGER NOT NULL REFERENCES snapshots(id),
    path     INTEGER NOT NULL REFERENCES paths(id),
    kind INTEGER NOT NULL,              -- 0 dir / 1 file / 2 link / 3 excluded / 4 unknown
    depth INTEGER NOT NULL,
    size INTEGER NOT NULL DEFAULT 0, allocated INTEGER,
    charged INTEGER NOT NULL DEFAULT 0, files INTEGER NOT NULL DEFAULT 0,
    dirs INTEGER NOT NULL DEFAULT 0, unknown INTEGER NOT NULL DEFAULT 0,
    incomplete INTEGER NOT NULL DEFAULT 0, own_error INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0, alias INTEGER NOT NULL DEFAULT 0,
    modified INTEGER, warning TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(snapshot, path)
) WITHOUT ROWID;

CREATE INDEX entries_depth   ON entries(snapshot, depth, kind);
CREATE INDEX entries_blocked ON entries(snapshot, path)
    WHERE own_error>0 OR kind IN (2,3,4);
```

相对 v1 的取舍：

- 路径文本只在 `paths` 存一次，父子关系也只在 `paths` 存一次。
- 丢弃 `entries.name`：读时由 `path.text` 切出末段。
- 丢弃 `entries.file_key`：只用于扫描期硬链接去重，从不对外返回；改为扫描期临时集合。
- `kind` 由 TEXT 改为 1 字节整数码。
- `auto_vacuum=INCREMENTAL`：否则删除快照只把页标记为空闲，文件不会真正变小。

## 4. 迁移

一次性重写 + `VACUUM`，可中断重入。

1. 检测：`PRAGMA user_version < 2` 且 `entries` 含 `parent` 列 → v1。
2. `ALTER TABLE entries RENAME TO entries_v1`，删除 v1 四个索引。
3. `ALTER TABLE snapshots ADD COLUMN starred`（若无）。
4. 建 `paths` / `entries`（v2）。
5. 复制路径字典：按 `ORDER BY path` 流式读取，用祖先栈求 parent id，id 按顺序 1..N 显式写入。
6. 复制明细：按 `(snapshot, path)` 区间分块，每块独立事务，`kind` 转整数码，
   `path` 通过 `paths_text` 唯一索引取 id。
7. 校验：明细行数一致；`PRAGMA integrity_check`。
8. `DROP TABLE entries_v1`；`PRAGMA user_version=2`；`VACUUM`。

中断恢复：只要 `entries_v1` 存在就说明迁移未完成，重新启动时丢弃半成品的
`paths` / `entries` 并重跑；`entries_v1` 是权威源，不会被提前破坏。

执行时机：应用启动后由后台线程执行，`/api/state` 暴露 `migration` 状态，界面显示
「正在压缩历史数据」并禁用操作；迁移期间 `Store` 的读写方法抛错。

## 5. 接口

保持不变：`GET /api/state`（`snapshots[]` 增加 `starred` 字段）、`GET /api/view`、
`POST /api/scans`、`POST /api/cancel`、`POST /api/open`、`POST /api/shutdown`。

新增：

- `POST /api/star` `{id, starred}` → `{ok, snapshot}`。
- `POST /api/delete` `{id}` → `{ok, id, entries}`；删除后清理无引用的 `paths` 行，
  并执行 `PRAGMA incremental_vacuum` 归还未使用空间。
- `/api/state` 增加 `migration: {phase, processed, total, error} | null`。

## 6. 界面

- 历史项由 `<button>` 改为 `div.history-entry` 包裹主按钮 + 星标按钮 + 删除按钮
  （按钮不能嵌套）。
- 星标：同位置分组内置顶，组间仍按最近活动排序。
- 「只看标星」开关位于「快照历史」标题行，状态仅存内存。
- 删除：确认对话框，强调「只删记录，不动磁盘真实文件，不可恢复」；删除当前 A/B 快照后
  自动切换到下一个可用快照。
- 迁移中：顶部提示条 + 禁用创建/浏览控件。

## 7. 风险

| 风险 | 应对 |
|---|---|
| 迁移中断 | 可重入；`entries_v1` 保留到最后 |
| 迁移误删 | 行数比对 + `integrity_check` 通过后才删旧表 |
| 查询变慢 | 实测查询计划；树形浏览必须由 `paths_parent` 驱动，写成 `paths CROSS JOIN entries` |
| 旧代码读新库 | `user_version` 守卫；旧版本会因表结构不符报错而非静默损坏 |

## 8. 验证

- 既有 30+ 项测试全部保持通过（覆盖扫描、层级、硬链接、取消、越界数值、API 鉴权等）。
- 新增：迁移幂等与行数、星标持久化、删除级联与孤儿路径清理、删除被对比快照后视图报错、
  扫描中禁止删除。
- 真实数据实测：`D:\snapshots.sqlite3` 迁移后体积、耗时、`integrity_check`。
