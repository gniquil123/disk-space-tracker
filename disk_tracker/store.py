import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


READY = ("complete", "warnings")
SCHEMA_VERSION = 2

KIND_DIR = 0
KIND_FILE = 1
KIND_LINK = 2
KIND_EXCLUDED = 3
KIND_UNKNOWN = 4
KIND_NAMES = {KIND_DIR: "dir", KIND_FILE: "file", KIND_LINK: "link",
              KIND_EXCLUDED: "excluded", KIND_UNKNOWN: "unknown"}
KIND_CODES = {name: code for code, name in KIND_NAMES.items()}
BLOCKING_KINDS = (KIND_LINK, KIND_EXCLUDED, KIND_UNKNOWN)

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY, root TEXT NOT NULL, label TEXT NOT NULL,
    volume_key TEXT NOT NULL, rules TEXT NOT NULL, status TEXT NOT NULL,
    started TEXT NOT NULL, finished TEXT, files INTEGER DEFAULT 0, dirs INTEGER DEFAULT 0,
    size INTEGER DEFAULT 0, allocated INTEGER DEFAULT 0, unknown INTEGER DEFAULT 0,
    incomplete INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, error TEXT DEFAULT '',
    used_before INTEGER, used_after INTEGER, starred INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS paths (
    id INTEGER PRIMARY KEY, parent INTEGER REFERENCES paths(id), text TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS paths_text ON paths(text);
CREATE INDEX IF NOT EXISTS paths_parent ON paths(parent);
CREATE TABLE IF NOT EXISTS entries (
    snapshot INTEGER NOT NULL REFERENCES snapshots(id),
    path INTEGER NOT NULL REFERENCES paths(id),
    kind INTEGER NOT NULL, depth INTEGER NOT NULL, size INTEGER NOT NULL DEFAULT 0,
    allocated INTEGER, charged INTEGER NOT NULL DEFAULT 0,
    files INTEGER NOT NULL DEFAULT 0, dirs INTEGER NOT NULL DEFAULT 0,
    unknown INTEGER NOT NULL DEFAULT 0, incomplete INTEGER NOT NULL DEFAULT 0,
    own_error INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0,
    alias INTEGER NOT NULL DEFAULT 0, modified INTEGER,
    warning TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(snapshot, path)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS entries_depth ON entries(snapshot, depth, kind);
CREATE INDEX IF NOT EXISTS entries_blocked ON entries(snapshot, path)
    WHERE own_error>0 OR kind IN (2,3,4);
"""

COPY_CHUNK = 20000


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir).absolute()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "snapshots.sqlite3"
        self.ready = False
        self.pending_migration = False
        self.migration = None
        self._inspect()

    # --- connection helpers -------------------------------------------------

    def _raw(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA cache_size=-32768")
        db.execute("PRAGMA temp_store=MEMORY")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def require_ready(self):
        if not self.ready:
            raise ValueError("正在压缩历史快照数据，请稍候再试。")

    # --- schema and migration ----------------------------------------------

    @staticmethod
    def _is_legacy(db):
        columns = {row[1] for row in db.execute("PRAGMA table_info(entries)")}
        return "parent" in columns

    def _inspect(self):
        db = self._raw()
        try:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("PRAGMA journal_mode=WAL")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if "entries" in tables and "entries_v1" not in tables and self._is_legacy(db):
                self.pending_migration = True
                self.migration = {"phase": "pending", "processed": 0, "total": 0, "error": ""}
                return
            if "entries_v1" in tables:
                self.pending_migration = True
                self.migration = {"phase": "pending", "processed": 0, "total": 0, "error": ""}
                return
            if version < SCHEMA_VERSION or "snapshots" not in tables:
                db.executescript(SCHEMA)
                db.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
            db.execute("""UPDATE snapshots SET status='interrupted', finished=?, error=?
                          WHERE status='scanning'""",
                       (now(), "上次程序退出时扫描尚未完成，不能用于差异对比。"))
            self.ready = True
        finally:
            db.close()

    def migrate(self):
        """Rewrite a v1 database into the normalised v2 layout. Idempotent."""
        db = self._raw()
        try:
            self.migration = {"phase": "preparing", "processed": 0, "total": 0, "error": ""}
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "entries" in tables and "entries_v1" not in tables and self._is_legacy(db):
                db.execute("BEGIN IMMEDIATE")
                db.execute("ALTER TABLE entries RENAME TO entries_v1")
                for name in ("entries_parent", "entries_depth", "entries_identity", "entries_blocked"):
                    db.execute("DROP INDEX IF EXISTS %s" % name)
                db.execute("COMMIT")
            columns = {row[1] for row in db.execute("PRAGMA table_info(snapshots)")}
            if "starred" not in columns:
                db.execute("ALTER TABLE snapshots ADD COLUMN starred INTEGER NOT NULL DEFAULT 0")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "entries_v1" not in tables:
                self.migration.update(phase="done")
                self.ready = True
                return
            db.execute("DROP TABLE IF EXISTS entries")
            db.execute("DROP TABLE IF EXISTS paths")
            db.executescript(SCHEMA)
            self._copy_paths(db)
            self._copy_entries(db)
            legacy_rows = db.execute("SELECT COUNT(*) FROM entries_v1").fetchone()[0]
            new_rows = db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
            if legacy_rows != new_rows:
                raise RuntimeError("迁移校验失败：明细行数 %d → %d 不一致，已保留原表。" %
                                   (legacy_rows, new_rows))
            broken = [row[0] for row in db.execute("PRAGMA quick_check") if row[0] != "ok"]
            if broken:
                raise RuntimeError("迁移校验失败：%s" % broken[0])
            db.execute("DROP TABLE entries_v1")
            db.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
            self.migration.update(phase="vacuuming", processed=new_rows)
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("VACUUM")
            db.execute("ANALYZE")
            db.execute("""UPDATE snapshots SET status='interrupted', finished=?, error=?
                          WHERE status='scanning'""",
                       (now(), "上次程序退出时扫描尚未完成，不能用于差异对比。"))
            self.migration.update(phase="done")
            self.ready = True
        except Exception as error:
            self.migration.update(phase="failed", error=str(error))
            raise
        finally:
            db.close()

    def _copy_paths(self, db):
        total = db.execute("SELECT COUNT(DISTINCT path) FROM entries_v1").fetchone()[0]
        self.migration.update(phase="paths", processed=0, total=total)
        db.execute("BEGIN IMMEDIATE")
        rows = []
        known = {}
        index = 0
        # A path always sorts before its own children, but siblings may sort between a
        # parent and its children (e.g. "Program Files (x86)" < "Program Files/x"), so a
        # plain ancestor stack is wrong here. Keep the text -> id map instead.
        for (text,) in db.execute("SELECT path FROM entries_v1 GROUP BY path ORDER BY path"):
            parent = known.get(text.rpartition("/")[0] if "/" in text else "")
            index += 1
            known[text] = index
            rows.append((index, parent, text))
            if len(rows) >= COPY_CHUNK:
                db.executemany("INSERT INTO paths (id,parent,text) VALUES (?,?,?)", rows)
                rows.clear()
                self.migration.update(processed=index)
        if rows:
            db.executemany("INSERT INTO paths (id,parent,text) VALUES (?,?,?)", rows)
        db.execute("COMMIT")
        self.migration.update(processed=index)

    def _copy_entries(self, db):
        total = db.execute("SELECT COUNT(*) FROM entries_v1").fetchone()[0]
        self.migration.update(phase="entries", processed=0, total=total)
        copied = 0
        insert = """
            INSERT INTO entries (snapshot, path, kind, depth, size, allocated, charged,
                                 files, dirs, unknown, incomplete, own_error, skipped,
                                 alias, modified, warning)
            SELECT e.snapshot, (SELECT p.id FROM paths p WHERE p.text=e.path),
                   CASE e.kind WHEN 'dir' THEN 0 WHEN 'file' THEN 1 WHEN 'link' THEN 2
                               WHEN 'excluded' THEN 3 ELSE 4 END,
                   e.depth, e.size, e.allocated, e.charged, e.files, e.dirs, e.unknown,
                   e.incomplete, e.own_error, e.skipped, e.alias, e.modified, e.warning
            FROM entries_v1 e WHERE e.snapshot=? AND %s
        """
        for (snapshot,) in db.execute("SELECT DISTINCT snapshot FROM entries_v1").fetchall():
            after = None
            while True:
                if after is None:
                    window = db.execute(
                        "SELECT path FROM entries_v1 WHERE snapshot=? ORDER BY path LIMIT ?",
                        (snapshot, COPY_CHUNK)).fetchall()
                else:
                    window = db.execute(
                        "SELECT path FROM entries_v1 WHERE snapshot=? AND path>? ORDER BY path LIMIT ?",
                        (snapshot, after, COPY_CHUNK)).fetchall()
                if not window:
                    break
                upper = window[-1][0]
                db.execute("BEGIN IMMEDIATE")
                if after is None:
                    db.execute(insert % "e.path<=?", (snapshot, upper))
                else:
                    db.execute(insert % "(e.path>? AND e.path<=?)", (snapshot, after, upper))
                db.execute("COMMIT")
                copied += len(window)
                self.migration.update(processed=copied)
                after = upper
        self.migration.update(processed=copied)

    # --- public API ---------------------------------------------------------

    @staticmethod
    def _public(row):
        data = dict(row)
        try:
            data["max_depth"] = json.loads(data.get("rules") or "{}").get("depth")
        except (TypeError, ValueError):
            data["max_depth"] = None
        return data

    def snapshots(self):
        self.require_ready()
        with self.connect() as db:
            return [self._public(row) for row in db.execute("SELECT * FROM snapshots ORDER BY id DESC")]

    def snapshot(self, snapshot_id):
        self.require_ready()
        with self.connect() as db:
            row = db.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
            if row is None:
                raise ValueError("找不到该快照。")
            return self._public(row)

    def create_snapshot(self, root, label, volume_key, used, max_depth=None):
        self.require_ready()
        rules = json.dumps({"version": 3, "excluded": os.path.normcase(str(self.data_dir)),
                            "reparse": "skip", "hardlinks": "first-lexical-path",
                            "depth": max_depth}, sort_keys=True)
        with self.connect() as db:
            cursor = db.execute("""INSERT INTO snapshots
                (root,label,volume_key,rules,status,started,used_before) VALUES (?,?,?,?,?,?,?)""",
                (root, label, volume_key, rules, "scanning", now(), used))
            return cursor.lastrowid

    def set_starred(self, snapshot_id, starred):
        self.require_ready()
        with self.connect() as db:
            cursor = db.execute("UPDATE snapshots SET starred=? WHERE id=?",
                                (1 if starred else 0, snapshot_id))
            if cursor.rowcount == 0:
                raise ValueError("找不到该快照。")
            row = db.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
            return self._public(row)

    def delete_snapshot(self, snapshot_id):
        self.require_ready()
        with self.connect() as db:
            row = db.execute("SELECT id,status FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
            if row is None:
                raise ValueError("找不到该快照。")
            if row["status"] == "scanning":
                raise ValueError("该快照仍在扫描，请先取消扫描再删除。")
            db.execute("CREATE TEMP TABLE IF NOT EXISTS doomed(path INTEGER PRIMARY KEY)")
            db.execute("CREATE TEMP TABLE IF NOT EXISTS live(path INTEGER PRIMARY KEY)")
            db.execute("DELETE FROM doomed")
            db.execute("DELETE FROM live")
            db.execute("INSERT OR IGNORE INTO doomed SELECT path FROM entries WHERE snapshot=?",
                       (snapshot_id,))
            removed = db.execute("SELECT COUNT(*) FROM entries WHERE snapshot=?",
                                 (snapshot_id,)).fetchone()[0]
            db.execute("DELETE FROM entries WHERE snapshot=?", (snapshot_id,))
            db.execute("DELETE FROM snapshots WHERE id=?", (snapshot_id,))
            db.execute("INSERT OR IGNORE INTO live SELECT path FROM entries")
            db.execute("""DELETE FROM paths WHERE id IN (SELECT path FROM doomed)
                          AND id NOT IN (SELECT path FROM live)""")
            db.execute("DROP TABLE doomed")
            db.execute("DROP TABLE live")
        self.reclaim()
        return {"id": snapshot_id, "entries": removed}

    def reclaim(self):
        """Give freed pages back to the filesystem.

        SQLite only removes one page per incremental_vacuum call here, so a full VACUUM is
        used when affordable; when the disk is too full for VACUUM's scratch copy we fall
        back to stepping the incremental vacuum.
        """
        db = self._raw()
        try:
            if db.execute("PRAGMA freelist_count").fetchone()[0] <= 64:
                return
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            try:
                db.execute("VACUUM")
            except sqlite3.Error:
                for _ in range(20000):
                    if db.execute("PRAGMA freelist_count").fetchone()[0] <= 64:
                        break
                    db.execute("PRAGMA incremental_vacuum")
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            db.close()

    def entry(self, snapshot_id, path):
        self.require_ready()
        with self.connect() as db:
            row = db.execute("""SELECT e.*, p.text AS path_text, pp.text AS parent_text
                FROM entries e JOIN paths p ON p.id=e.path
                LEFT JOIN paths pp ON pp.id=p.parent
                WHERE e.snapshot=? AND p.text=?""", (snapshot_id, path)).fetchone()
            if row is None:
                raise ValueError("该路径不在快照中。")
            data = dict(row)
            data["path"] = data.pop("path_text")
            data["parent"] = data.pop("parent_text")
            data["kind"] = KIND_NAMES.get(data["kind"], "unknown")
            data["name"] = (data["path"].rsplit("/", 1)[-1] if data["path"]
                            else self.snapshot(snapshot_id)["root"])
            return data

    @staticmethod
    def _path_id(db, text):
        row = db.execute("SELECT id FROM paths WHERE text=?", (text,)).fetchone()
        return row[0] if row else -1

    def view(self, after_id, before_id=None, mode="folders", parent="", metric="allocated",
             depth=5, offset=0, search="", filter_mode="growth", min_delta=0):
        self.require_ready()
        if mode not in ("folders", "files", "tree") or metric not in ("allocated", "size"):
            raise ValueError("无效的查看模式。")
        if filter_mode not in ("growth", "changes", "all"):
            raise ValueError("无效的筛选方式。")
        if depth not in (0, 5, 10) or offset < 0:
            raise ValueError("无效的层级或页码。")
        if not 0 <= min_delta <= (1 << 63) - 1:
            raise ValueError("无效的最小差异。")
        after = self.snapshot(after_id)
        before = self.snapshot(before_id) if before_id else None
        if after["status"] not in READY or (before and before["status"] not in READY):
            raise ValueError("扫描未完成或已中断的快照不能用于查看和比较。")
        if before and (os.path.normcase(before["root"]) != os.path.normcase(after["root"])
                       or before["volume_key"] != after["volume_key"]
                       or before["rules"] != after["rules"]):
            raise ValueError("只能比较同一磁盘、同一扫描目录和相同扫描规则的快照。")

        field = "charged" if metric == "allocated" else "size"
        before_metric, after_metric = ("bc", "ac") if field == "charged" else ("bs", "az")
        unknown_before = "OR bu>0" if metric == "allocated" else ""
        unknown_after = "OR au>0" if metric == "allocated" else ""
        columns = """
            coalesce(a.path,b.path) pid, coalesce(a.kind,b.kind) kind,
            coalesce(a.depth,b.depth) depth,
            b.path IS NOT NULL bp, a.path IS NOT NULL ap, b.kind bk, a.kind ak,
            coalesce(b.size,0) bs, coalesce(a.size,0) az,
            coalesce(b.charged,0) bc, coalesce(a.charged,0) ac,
            coalesce(b.unknown,0) bu, coalesce(a.unknown,0) au,
            coalesce(b.incomplete,0) bi, coalesce(a.incomplete,0) ai,
            coalesce(b.modified,0) bmod, coalesce(a.modified,0) amod,
            coalesce(a.alias,b.alias,0) alias,
            coalesce(nullif(a.warning,''),b.warning,'') warning
        """
        problem = "bi+ai>0 OR blocked"
        if metric == "allocated":
            problem += " OR bu+au>0"

        with self.connect() as db:
            db.create_function("casefold", 1, lambda text: text.casefold())
            db.execute("CREATE TEMP TABLE IF NOT EXISTS scope(id INTEGER PRIMARY KEY)")
            db.execute("CREATE TEMP TABLE IF NOT EXISTS tainted(id INTEGER PRIMARY KEY)")
            db.execute("DELETE FROM scope")
            db.execute("DELETE FROM tainted")
            params = {"a": after_id, "b": before_id or 0, "depth": depth,
                      "offset": offset, "min_delta": min_delta}
            driven = False
            if mode == "tree":
                parent_id = self._path_id(db, parent)
                if search:
                    db.execute("""INSERT OR IGNORE INTO scope SELECT id FROM paths
                                  WHERE parent=? AND instr(casefold(text),?)>0""",
                               (parent_id, search.casefold()))
                else:
                    db.execute("INSERT OR IGNORE INTO scope SELECT id FROM paths WHERE parent=?",
                               (parent_id,))
                driven = True
            elif search:
                db.execute("""INSERT OR IGNORE INTO scope SELECT id FROM paths
                              WHERE instr(casefold(text),?)>0""", (search.casefold(),))
                driven = True
            db.execute("""INSERT OR IGNORE INTO tainted
                WITH RECURSIVE t(id) AS (
                    SELECT e.path FROM entries e WHERE e.snapshot IN (:a,:b)
                        AND (e.own_error>0 OR e.kind IN (2,3,4))
                    UNION
                    SELECT p.id FROM paths p JOIN t ON p.parent=t.id
                ) SELECT id FROM t""", params)

            if driven:
                first = ("scope s JOIN entries a ON a.snapshot=:a AND a.path=s.id "
                         "LEFT JOIN entries b ON b.snapshot=:b AND b.path=a.path")
                second = ("scope s JOIN entries b ON b.snapshot=:b AND b.path=s.id "
                          "LEFT JOIN entries a ON a.snapshot=:a AND a.path=b.path "
                          "WHERE a.path IS NULL")
            else:
                first = ("entries a LEFT JOIN entries b ON b.snapshot=:b AND b.path=a.path "
                         "WHERE a.snapshot=:a")
                second = ("entries b LEFT JOIN entries a ON a.snapshot=:a AND a.path=b.path "
                          "WHERE b.snapshot=:b AND a.path IS NULL")

            clause = ["p.text<>''"]
            if mode == "tree":
                if before:
                    clause.append("kind<>1")
            elif mode == "files":
                clause.append("kind=1")
            else:
                clause.append("kind=0")
                if depth:
                    clause.append("depth<=:depth")
            if before:
                if filter_mode == "growth":
                    clause.append("delta>0")
                elif filter_mode == "changes":
                    clause.append("status<>'unchanged'")
                if min_delta:
                    clause.append("(delta IS NULL OR abs(delta)>=:min_delta)")
            where = ("WHERE " + " AND ".join(clause)) if clause else ""
            order = "CASE WHEN kind=0 THEN 0 ELSE 1 END," if mode == "tree" else ""
            if before:
                order += "abs(delta) DESC, after_value DESC, p.text"
            else:
                order += "after_value DESC, p.text"
            sql = f"""
                WITH joined AS (
                    SELECT {columns} FROM {first}
                    UNION ALL
                    SELECT {columns} FROM {second}
                ), checked AS MATERIALIZED (
                    SELECT j.*, EXISTS(SELECT 1 FROM tainted t WHERE t.id=j.pid) blocked
                    FROM joined j
                ), measured AS (
                    SELECT *, CASE WHEN {problem} THEN NULL
                                   ELSE {after_metric}-{before_metric} END delta,
                        CASE WHEN bi>0 OR blocked {unknown_before}
                             THEN NULL ELSE {before_metric} END before_value,
                        CASE WHEN ai>0 OR blocked {unknown_after}
                             THEN NULL ELSE {after_metric} END after_value
                    FROM checked
                ), classified AS (
                    SELECT *, CASE WHEN delta IS NULL THEN 'unknown'
                        WHEN :b=0 THEN 'existing' WHEN NOT bp THEN 'added' WHEN NOT ap THEN 'deleted'
                        WHEN bk<>ak THEN 'replaced' WHEN delta>0 THEN 'grown' WHEN delta<0 THEN 'shrunk'
                        WHEN bs<>az OR bc<>ac OR bmod<>amod THEN 'modified'
                        ELSE 'unchanged' END status
                    FROM measured
                )
                SELECT c.*, p.text AS path, pp.text AS parent_text, COUNT(*) OVER () AS total
                FROM classified c JOIN paths p ON p.id=c.pid
                LEFT JOIN paths pp ON pp.id=p.parent
                {where}
                ORDER BY {order}
                LIMIT 101 OFFSET :offset
            """
            rows = db.execute(sql, params).fetchall()

        items = []
        total = int(rows[0]["total"]) if rows else 0
        for row in rows[:100]:
            path_text = row["path"] or ""
            warning = row["warning"]
            if row["status"] == "unknown" and not warning:
                warning = "本路径或下级存在未读取项/未测得占用，无法给出可靠差值。"
            items.append({"path": path_text,
                          "parent": row["parent_text"],
                          "name": path_text.rsplit("/", 1)[-1] if path_text else after["root"],
                          "kind": KIND_NAMES.get(row["kind"], "unknown"),
                          "depth": row["depth"],
                          "before": row["before_value"] if before else None,
                          "after": row["after_value"],
                          "delta": row["delta"] if before else None,
                          "size_before": row["bs"] if not row["bi"] else None,
                          "size_after": row["az"] if not row["ai"] else None,
                          "allocated_before": row["bc"] if not (row["bi"] or row["bu"]) else None,
                          "allocated_after": row["ac"] if not (row["ai"] or row["au"]) else None,
                          "status": row["status"], "warning": warning, "alias": bool(row["alias"]),
                          "modified": str(row["amod"])})
        key = "allocated" if metric == "allocated" else "size"

        def amount(snapshot):
            if snapshot is None:
                return None
            if snapshot["incomplete"] or (metric == "allocated" and snapshot["unknown"]):
                return None
            return snapshot[key]

        old, new = amount(before), amount(after)
        used_delta = None
        if before and before["used_after"] is not None and after["used_after"] is not None:
            used_delta = after["used_after"] - before["used_after"]
        summary = {"before": before, "after": after, "metric": metric, "before_bytes": old,
                   "after_bytes": new, "delta": new - old if old is not None and new is not None else None,
                   "disk_used_delta": used_delta,
                   "incomplete": after["incomplete"] + (before["incomplete"] if before else 0),
                   "unknown": after["unknown"] + (before["unknown"] if before else 0)}
        return {"items": items, "has_more": offset + len(items) < total, "offset": offset,
                "total": total, "page_count": (total + 99) // 100,
                "parent": parent, "mode": mode, "summary": summary}
