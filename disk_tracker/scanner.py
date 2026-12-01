import os
import stat
import threading

from . import filesystem as fs
from .store import (KIND_CODES, KIND_DIR, KIND_EXCLUDED, KIND_FILE, KIND_LINK,
                    KIND_UNKNOWN, now)


INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
BATCH_SIZE = 2048
LINK_CHUNK = 400


def _fits_int64(value):
    return isinstance(value, int) and INT64_MIN <= value <= INT64_MAX


def _note(entry, message):
    entry["warning"] = f"{entry['warning']}；{message}" if entry["warning"] else message


class ScanCancelled(Exception):
    pass


class Scanner:
    def __init__(self, store):
        self.store = store
        self.cancel_event = threading.Event()
        self.lock = threading.Lock()
        self.thread = None
        self.job = None
        self.excluded_relative = None

    def state(self):
        with self.lock:
            return dict(self.job) if self.job else None

    def active(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self, root, label="", max_depth=7):
        self.store.require_ready()
        root = fs.normalize_root(root)
        if fs.inside(root, self.store.data_dir):
            raise ValueError("不能扫描快照数据库自身的目录，请选择其他目录。")
        if max_depth in (None, "", 0, "0"):
            max_depth = None
        else:
            try:
                max_depth = int(max_depth)
            except (TypeError, ValueError):
                raise ValueError("扫描层数必须是正整数，或选择不限层数。") from None
            if not 1 <= max_depth <= 64:
                raise ValueError("扫描层数必须在 1 到 64 之间，或选择不限层数。")
        label = str(label).strip()[:120] or "空间快照"
        key, used = fs.volume_key(root), fs.disk_usage(root)["used"]
        self.excluded_relative = self._excluded_relative(root)
        with self.lock:
            if self.active():
                raise ValueError("已有扫描正在运行，请先等待完成或取消。")
            snapshot_id = self.store.create_snapshot(root, label, key, used, max_depth)
            self.cancel_event.clear()
            self.job = {"id": snapshot_id, "status": "scanning", "phase": "正在扫描",
                        "depth": max_depth, "files": 0, "dirs": 0, "bytes": 0,
                        "current": root, "error": ""}
            self.thread = threading.Thread(target=self._run, args=(snapshot_id, root),
                                           name="disk-scan", daemon=False)
            self.thread.start()
            return snapshot_id

    def _excluded_relative(self, root):
        data_dir = os.path.normcase(os.path.abspath(self.store.data_dir))
        root_key = os.path.normcase(os.path.abspath(root))
        prefix = root_key.rstrip("\\/") + os.sep
        if data_dir != root_key and not data_dir.startswith(prefix):
            return None
        relative = os.path.relpath(data_dir, root_key)
        if relative == ".":
            return None
        return relative.replace(os.sep, "/").casefold()

    def cancel(self):
        self.cancel_event.set()

    def _progress(self, **values):
        with self.lock:
            self.job.update(values)

    def _check_cancel(self):
        if self.cancel_event.is_set():
            raise ScanCancelled()

    @staticmethod
    def _path_id(db, text, parent_id):
        row = db.execute("SELECT id FROM paths WHERE text=?", (text,)).fetchone()
        if row is not None:
            return row[0]
        cursor = db.execute("INSERT INTO paths (text,parent) VALUES (?,?)", (text, parent_id))
        return cursor.lastrowid

    def _run(self, snapshot_id, root):
        files, directories, logical = 0, 0, 0
        deepest = 0
        max_depth = self.job["depth"]
        batch = []
        links = {}
        columns = ["snapshot", "path", "kind", "depth", "size", "allocated", "charged",
                   "files", "dirs", "unknown", "incomplete", "own_error", "skipped",
                   "alias", "modified", "warning"]
        insert = f"INSERT INTO entries ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"

        def row(path_id, kind, depth):
            return {"snapshot": snapshot_id, "path": path_id, "kind": KIND_CODES[kind],
                    "depth": depth, "size": 0, "allocated": 0, "charged": 0,
                    "files": 0, "dirs": 0, "unknown": 0, "incomplete": 0, "own_error": 0,
                    "skipped": 0, "alias": 0, "modified": None, "warning": ""}

        try:
            with self.store.connect() as db:
                def flush():
                    if not batch:
                        return
                    for entry in batch:
                        if entry["modified"] is not None and not _fits_int64(entry["modified"]):
                            entry["modified"] = None
                            _note(entry, "修改时间超出可记录范围，未记录。")
                        if entry["allocated"] is not None and not _fits_int64(entry["allocated"]):
                            entry.update(allocated=None, charged=0, unknown=1)
                            _note(entry, "实际占用数值超出可记录范围，标记为未知。")
                    db.executemany(insert, [[entry[key] for key in columns] for entry in batch])
                    batch.clear()
                    db.commit()

                def directory(path_id, depth, info=None, occupied=None, message="", error=None):
                    entry = row(path_id, "dir", depth)
                    if info is not None and _fits_int64(info.st_mtime_ns):
                        entry["modified"] = info.st_mtime_ns
                    elif info is not None:
                        _note(entry, "修改时间超出可记录范围，未记录。")
                    if occupied is not None:
                        entry.update(allocated=occupied, charged=occupied)
                    elif error is None:
                        entry["unknown"] = 1
                    if message:
                        _note(entry, message)
                    if error is not None:
                        entry.update(own_error=1, incomplete=1, warning=str(error))
                    return entry

                root_id = self._path_id(db, "", None)
                stack = [(fs.native_path(root), "", 0, root_id)]
                while stack:
                    self._check_cancel()
                    native_dir, relative_dir, depth, dir_id = stack.pop()
                    self._progress(current=native_dir)
                    try:
                        info = os.stat(native_dir, follow_symlinks=False)
                        if fs.is_reparse(info):
                            raise OSError("目录在扫描期间变成了链接，本次不进入。")
                        occupied, message = fs.allocated_size(native_dir, info, native=native_dir)
                        if occupied is not None and not _fits_int64(occupied):
                            occupied, message = None, "实际占用数值超出可记录范围，标记为未知。"
                        with os.scandir(native_dir) as children:
                            for child in children:
                                self._check_cancel()
                                relative = relative_dir + "/" + child.name if relative_dir else child.name
                                path_id = self._path_id(db, relative, dir_id)
                                current = row(path_id, "unknown", depth + 1)
                                deepest = max(deepest, depth + 1)
                                try:
                                    child_info = child.stat(follow_symlinks=False)
                                    if _fits_int64(child_info.st_mtime_ns):
                                        current["modified"] = child_info.st_mtime_ns
                                    else:
                                        _note(current, "修改时间超出可记录范围，未记录。")
                                    lowered = relative.casefold()
                                    if (self.excluded_relative and
                                            (lowered == self.excluded_relative or
                                             lowered.startswith(self.excluded_relative + "/"))):
                                        current.update(kind=KIND_EXCLUDED, skipped=1)
                                        _note(current, "快照数据库目录自动排除，避免统计自身增长。")
                                        batch.append(current)
                                    elif fs.is_reparse(child_info):
                                        current.update(kind=KIND_LINK, skipped=1)
                                        _note(current, "跳过重解析点/符号链接/云占位项，不跟随、不下载。")
                                        batch.append(current)
                                    elif stat.S_ISDIR(child_info.st_mode):
                                        if max_depth is not None and depth + 1 > max_depth:
                                            current.update(kind=KIND_EXCLUDED, skipped=1)
                                            _note(current, f"已达到前 {max_depth} 层目录上限，"
                                                           "内部内容未计入。")
                                            batch.append(current)
                                        else:
                                            current["kind"] = KIND_DIR
                                            directories += 1
                                            stack.append((child.path, relative, depth + 1, path_id))
                                    elif stat.S_ISREG(child_info.st_mode):
                                        allocated, warning, key = fs.file_space(
                                            child.path, child_info, native=child.path)
                                        current.update(kind=KIND_FILE, size=child_info.st_size,
                                                       allocated=allocated, charged=allocated or 0,
                                                       files=1, unknown=int(allocated is None))
                                        if warning:
                                            _note(current, warning)
                                        if key:
                                            links.setdefault(key, []).append((relative, path_id))
                                        files += 1
                                        logical += child_info.st_size
                                        batch.append(current)
                                    else:
                                        current.update(kind=KIND_EXCLUDED, skipped=1)
                                        _note(current, "非普通文件，未统计内容占用。")
                                        batch.append(current)
                                except OSError as error:
                                    current.update(incomplete=1, own_error=1, warning=str(error))
                                    batch.append(current)
                                if len(batch) >= BATCH_SIZE:
                                    flush()
                                    self._progress(files=files, dirs=directories,
                                                   bytes=logical, current=native_dir)
                        batch.append(directory(dir_id, depth, info, occupied, message))
                        if len(batch) >= BATCH_SIZE:
                            flush()
                    except OSError as error:
                        batch.append(directory(dir_id, depth, error=error))
                        if len(batch) >= BATCH_SIZE:
                            flush()
                flush()
                self._check_cancel()
                self._progress(phase="正在去重并汇总目录", files=files, dirs=directories, bytes=logical)
                self._mark_hardlinks(db, snapshot_id, links)
                self._rollup(db, snapshot_id, deepest)
                total = db.execute(
                    "SELECT * FROM entries WHERE snapshot=? AND path=?", (snapshot_id, root_id)).fetchone()
                status = "warnings" if total["incomplete"] or total["unknown"] or total["skipped"] else "complete"
                try:
                    used_after = fs.disk_usage(root)["used"]
                except OSError:
                    used_after = None
                self._check_cancel()
                db.execute("""UPDATE snapshots SET status=?,finished=?,files=?,dirs=?,size=?,allocated=?,
                    unknown=?,incomplete=?,skipped=?,used_after=? WHERE id=?""",
                    (status, now(), total["files"], total["dirs"], total["size"], total["charged"],
                     total["unknown"], total["incomplete"], total["skipped"], used_after, snapshot_id))
            self._progress(status=status, phase="扫描完成", current="", files=files, dirs=directories,
                           bytes=logical)
        except Exception as error:
            status = "cancelled" if isinstance(error, ScanCancelled) else "failed"
            message = "扫描已取消，未完成快照不能用于比较。" if status == "cancelled" else str(error)
            try:
                with self.store.connect() as db:
                    db.execute("UPDATE snapshots SET status=?,finished=?,error=? WHERE id=?",
                               (status, now(), message, snapshot_id))
            except Exception as db_error:
                message += f"；记录状态失败：{db_error}"
            self._progress(status=status, phase="已取消" if status == "cancelled" else "扫描失败",
                           error=message)

    @staticmethod
    def _mark_hardlinks(db, snapshot_id, links):
        aliases = []
        for key, occurrences in links.items():
            if len(occurrences) < 2:
                continue
            occurrences.sort(key=lambda item: item[0])
            aliases.extend(path_id for _, path_id in occurrences[1:])
        for start in range(0, len(aliases), LINK_CHUNK):
            chunk = aliases[start:start + LINK_CHUNK]
            db.execute("""UPDATE entries SET alias=1, charged=0,
                    warning=CASE WHEN warning='' THEN '硬链接：占用计入同文件的字典序首个路径。'
                        ELSE warning||'；硬链接占用计入另一条路径。' END
                    WHERE snapshot=? AND path IN (%s)""" % ",".join("?" * len(chunk)),
                       [snapshot_id] + chunk)
        db.commit()

    @staticmethod
    def _rollup(db, snapshot_id, deepest):
        for depth in range(deepest, 0, -1):
            db.execute("DROP TABLE IF EXISTS agg")
            db.execute("""CREATE TEMP TABLE agg AS
                SELECT p.parent AS pid, sum(c.size) AS size, sum(c.charged) AS charged,
                       sum(c.files) AS files, sum(c.dirs + (c.kind=0)) AS dirs,
                       sum(c.unknown) AS unknown, sum(c.incomplete) AS incomplete,
                       sum(c.skipped) AS skipped
                FROM entries c JOIN paths p ON p.id = c.path
                WHERE c.snapshot=? AND c.depth=? AND p.parent IS NOT NULL
                GROUP BY p.parent""", (snapshot_id, depth))
            db.execute("CREATE INDEX IF NOT EXISTS agg_pid ON agg(pid)")
            db.execute("""UPDATE entries SET
                    size = coalesce((SELECT size FROM agg WHERE pid=entries.path),0),
                    charged = coalesce(allocated,0)
                        + coalesce((SELECT charged FROM agg WHERE pid=entries.path),0),
                    files = coalesce((SELECT files FROM agg WHERE pid=entries.path),0),
                    dirs = coalesce((SELECT dirs FROM agg WHERE pid=entries.path),0),
                    unknown = (allocated IS NULL)
                        + coalesce((SELECT unknown FROM agg WHERE pid=entries.path),0),
                    incomplete = own_error
                        + coalesce((SELECT incomplete FROM agg WHERE pid=entries.path),0),
                    skipped = coalesce((SELECT skipped FROM agg WHERE pid=entries.path),0)
                WHERE snapshot=? AND kind=0 AND depth=?""", (snapshot_id, depth - 1))
            db.commit()
        db.execute("DROP TABLE IF EXISTS agg")
