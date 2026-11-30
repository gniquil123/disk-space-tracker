import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


READY = ("complete", "warnings")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir).absolute()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "snapshots.sqlite3"
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY, root TEXT NOT NULL, label TEXT NOT NULL,
                    volume_key TEXT NOT NULL, rules TEXT NOT NULL, status TEXT NOT NULL,
                    started TEXT NOT NULL, finished TEXT, files INTEGER DEFAULT 0,
                    dirs INTEGER DEFAULT 0, size INTEGER DEFAULT 0, allocated INTEGER DEFAULT 0,
                    unknown INTEGER DEFAULT 0, incomplete INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0,
                    error TEXT DEFAULT '', used_before INTEGER, used_after INTEGER
                );
                CREATE TABLE IF NOT EXISTS entries (
                    snapshot INTEGER NOT NULL REFERENCES snapshots(id), path TEXT NOT NULL,
                    parent TEXT, name TEXT NOT NULL, kind TEXT NOT NULL, depth INTEGER NOT NULL,
                    size INTEGER NOT NULL DEFAULT 0, allocated INTEGER,
                    charged INTEGER NOT NULL DEFAULT 0, files INTEGER NOT NULL DEFAULT 0,
                    dirs INTEGER NOT NULL DEFAULT 0, unknown INTEGER NOT NULL DEFAULT 0,
                    incomplete INTEGER NOT NULL DEFAULT 0, own_error INTEGER NOT NULL DEFAULT 0,
                    skipped INTEGER NOT NULL DEFAULT 0, alias INTEGER NOT NULL DEFAULT 0,
                    file_key TEXT, modified INTEGER, warning TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(snapshot, path)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS entries_parent ON entries(snapshot, parent);
                CREATE INDEX IF NOT EXISTS entries_depth ON entries(snapshot, depth, kind);
                CREATE INDEX IF NOT EXISTS entries_identity ON entries(snapshot, file_key, path)
                    WHERE file_key IS NOT NULL;
                CREATE INDEX IF NOT EXISTS entries_blocked ON entries(snapshot, path)
                    WHERE own_error>0 OR kind IN ('link','excluded','unknown');
            """)
            db.execute("UPDATE snapshots SET status='interrupted', finished=?, error=? WHERE status='scanning'",
                       (now(), "上次程序退出时扫描尚未完成，不能用于差异对比。"))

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

    @staticmethod
    def _public(row):
        data = dict(row)
        try:
            data["max_depth"] = json.loads(data.get("rules") or "{}").get("depth")
        except (TypeError, ValueError):
            data["max_depth"] = None
        return data

    def snapshots(self):
        with self.connect() as db:
            return [self._public(row) for row in db.execute("SELECT * FROM snapshots ORDER BY id DESC")]

    def snapshot(self, snapshot_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
            if row is None:
                raise ValueError("找不到该快照。")
            return self._public(row)

    def create_snapshot(self, root, label, volume_key, used, max_depth=None):
        rules = json.dumps({"version": 3, "excluded": os.path.normcase(str(self.data_dir)),
                            "reparse": "skip", "hardlinks": "first-lexical-path",
                            "depth": max_depth}, sort_keys=True)
        with self.connect() as db:
            cursor = db.execute("""INSERT INTO snapshots
                (root,label,volume_key,rules,status,started,used_before) VALUES (?,?,?,?,?,?,?)""",
                (root, label, volume_key, rules, "scanning", now(), used))
            return cursor.lastrowid

    def entry(self, snapshot_id, path):
        with self.connect() as db:
            row = db.execute("SELECT * FROM entries WHERE snapshot=? AND path=?", (snapshot_id, path)).fetchone()
            if row is None:
                raise ValueError("该路径不在快照中。")
            return dict(row)

    def view(self, after_id, before_id=None, mode="folders", parent="", metric="allocated",
             depth=5, offset=0, search="", filter_mode="growth", min_delta=0):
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
                       or before["volume_key"] != after["volume_key"] or before["rules"] != after["rules"]):
            raise ValueError("只能比较同一磁盘、同一扫描目录和相同扫描规则的快照。")
        field = "charged" if metric == "allocated" else "size"
        params = {"a": after_id, "b": before_id or 0, "parent": parent,
                  "depth": depth, "offset": offset, "search": search.casefold(),
                  "min_delta": min_delta}
        columns = """
            coalesce(a.path,b.path) path, coalesce(a.parent,b.parent) parent,
            coalesce(a.name,b.name) name, coalesce(a.kind,b.kind) kind,
            coalesce(a.depth,b.depth) depth, b.path IS NOT NULL bp, a.path IS NOT NULL ap,
            b.kind bk, a.kind ak, coalesce(b.size,0) bs, coalesce(a.size,0) az,
            coalesce(b.charged,0) bc, coalesce(a.charged,0) ac,
            coalesce(b.unknown,0) bu, coalesce(a.unknown,0) au,
            coalesce(b.incomplete,0) bi, coalesce(a.incomplete,0) ai,
            coalesce(b.modified,0) bm, coalesce(a.modified,0) am,
            coalesce(a.alias,b.alias,0) alias,
            coalesce(nullif(a.warning,''),b.warning,'') warning
        """
        problem = "bi+ai>0 OR blocked_path"
        if metric == "allocated":
            problem += " OR bu+au>0"
        bm, am = ("bc", "ac") if field == "charged" else ("bs", "az")
        clause = ["path<>''"]
        if mode == "tree":
            clause.append("parent=:parent")
            if before:
                clause.append("kind<>'file'")
        elif mode == "files":
            clause.append("kind='file'")
        else:
            clause.append("kind='dir'")
            if depth:
                clause.append("depth<=:depth")
        if search:
            clause.append("instr(casefold(path),:search)>0")
        if before:
            if filter_mode == "growth":
                clause.append("delta>0")
            elif filter_mode == "changes":
                clause.append("status<>'unchanged'")
            if min_delta:
                clause.append("(delta IS NULL OR abs(delta)>=:min_delta)")
        order = ("CASE WHEN kind='dir' THEN 0 ELSE 1 END," if mode == "tree" else "")
        order += "abs(delta) DESC, after_value DESC, path" if before else "after_value DESC, path"
        sql = f"""
            WITH joined AS (
                SELECT {columns} FROM entries a LEFT JOIN entries b ON b.snapshot=:b AND b.path=a.path
                WHERE a.snapshot=:a
                UNION ALL
                SELECT {columns} FROM entries b LEFT JOIN entries a ON a.snapshot=:a AND a.path=b.path
                WHERE b.snapshot=:b AND a.path IS NULL
            ), checked AS MATERIALIZED (
                SELECT j.*, is_blocked(j.path) blocked_path FROM joined j
            ), measured AS (
                SELECT *, CASE WHEN {problem} THEN NULL ELSE {am}-{bm} END delta,
                    CASE WHEN bi>0 OR blocked_path {"OR bu>0" if metric == "allocated" else ""}
                        THEN NULL ELSE {bm} END before_value,
                    CASE WHEN ai>0 OR blocked_path {"OR au>0" if metric == "allocated" else ""}
                        THEN NULL ELSE {am} END after_value FROM checked
            ), classified AS (
                SELECT *, CASE WHEN delta IS NULL THEN 'unknown'
                    WHEN :b=0 THEN 'existing' WHEN NOT bp THEN 'added' WHEN NOT ap THEN 'deleted'
                    WHEN bk<>ak THEN 'replaced' WHEN delta>0 THEN 'grown' WHEN delta<0 THEN 'shrunk'
                    WHEN bs<>az OR bc<>ac OR bm<>am THEN 'modified' ELSE 'unchanged' END status
                FROM measured
            ) SELECT *, COUNT(*) OVER () AS total FROM classified WHERE {' AND '.join(clause)} ORDER BY {order} LIMIT 101 OFFSET :offset
        """
        with self.connect() as db:
            blocked = {row[0] for row in db.execute("""SELECT path FROM entries INDEXED BY entries_blocked
                WHERE snapshot IN (:a,:b) AND (own_error>0 OR kind IN ('link','excluded','unknown'))""", params)}

            def is_blocked(path):
                if not blocked:
                    return 0
                while True:
                    if path in blocked:
                        return 1
                    if not path:
                        return 0
                    path = path.rpartition("/")[0]

            db.create_function("is_blocked", 1, is_blocked)
            db.create_function("casefold", 1, lambda text: text.casefold())
            rows = db.execute(sql, params).fetchall()
        items = []
        total = int(rows[0]["total"]) if rows else 0
        for row in rows[:100]:
            warning = row["warning"]
            if row["status"] == "unknown" and not warning:
                warning = "本路径或下级存在未读取项/未测得占用，无法给出可靠差值。"
            items.append({"path": row["path"], "parent": row["parent"], "name": row["name"],
                          "kind": row["kind"], "depth": row["depth"],
                          "before": row["before_value"] if before else None, "after": row["after_value"],
                          "delta": row["delta"] if before else None,
                          "size_before": row["bs"] if not row["bi"] else None,
                          "size_after": row["az"] if not row["ai"] else None,
                          "allocated_before": row["bc"] if not (row["bi"] or row["bu"]) else None,
                          "allocated_after": row["ac"] if not (row["ai"] or row["au"]) else None,
                          "status": row["status"], "warning": warning, "alias": bool(row["alias"]),
                          "modified": str(row["am"])})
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
