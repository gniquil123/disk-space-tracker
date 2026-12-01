import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import patch

from app import Application, InstanceLock, make_server
from disk_tracker import filesystem as fs
from disk_tracker.scanner import Scanner
from disk_tracker.store import Store


V1_SCHEMA = """
CREATE TABLE snapshots (id INTEGER PRIMARY KEY, root TEXT NOT NULL, label TEXT NOT NULL,
    volume_key TEXT NOT NULL, rules TEXT NOT NULL, status TEXT NOT NULL,
    started TEXT NOT NULL, finished TEXT, files INTEGER DEFAULT 0, dirs INTEGER DEFAULT 0,
    size INTEGER DEFAULT 0, allocated INTEGER DEFAULT 0, unknown INTEGER DEFAULT 0,
    incomplete INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, error TEXT DEFAULT '',
    used_before INTEGER, used_after INTEGER);
CREATE TABLE entries (snapshot INTEGER NOT NULL REFERENCES snapshots(id), path TEXT NOT NULL,
    parent TEXT, name TEXT NOT NULL, kind TEXT NOT NULL, depth INTEGER NOT NULL,
    size INTEGER NOT NULL DEFAULT 0, allocated INTEGER, charged INTEGER NOT NULL DEFAULT 0,
    files INTEGER NOT NULL DEFAULT 0, dirs INTEGER NOT NULL DEFAULT 0,
    unknown INTEGER NOT NULL DEFAULT 0, incomplete INTEGER NOT NULL DEFAULT 0,
    own_error INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0,
    alias INTEGER NOT NULL DEFAULT 0, file_key TEXT, modified INTEGER,
    warning TEXT NOT NULL DEFAULT '', PRIMARY KEY(snapshot, path)) WITHOUT ROWID;
CREATE INDEX entries_parent ON entries(snapshot, parent);
CREATE INDEX entries_depth ON entries(snapshot, depth, kind);
CREATE INDEX entries_identity ON entries(snapshot, file_key, path) WHERE file_key IS NOT NULL;
CREATE INDEX entries_blocked ON entries(snapshot, path)
    WHERE own_error>0 OR kind IN ('link','excluded','unknown');
"""


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="disk-delta-test-")
        self.base = Path(self.temporary.name)
        self.root = self.base / "source"
        self.root.mkdir()
        self.store = Store(self.base / "history")
        self.scanner = Scanner(self.store)

    def tearDown(self):
        self.scanner.cancel()
        if self.scanner.thread:
            self.scanner.thread.join(30)
        self.temporary.cleanup()

    def write(self, relative, size):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        return path

    def scan(self, label="test", max_depth=None):
        snapshot = self.scanner.start(str(self.root), label, max_depth=max_depth)
        self.scanner.thread.join(30)
        self.assertFalse(self.scanner.active(), "scan did not stop")
        result = self.store.snapshot(snapshot)
        self.assertIn(result["status"], ("complete", "warnings"), result)
        return snapshot

    def view(self, after, before=None, **kwargs):
        return self.store.view(after, before, metric=kwargs.pop("metric", "size"),
                               filter_mode=kwargs.pop("filter_mode", "all"), **kwargs)

    def test_full_depth_and_more_than_five_levels(self):
        relative = "/".join([f"level{i}" for i in range(1, 12)]) + "/deep.bin"
        self.write(relative, 12001)
        snapshot = self.scan()
        self.assertEqual(self.store.entry(snapshot, relative)["size"], 12001)
        self.assertEqual(self.store.snapshot(snapshot)["size"], 12001)
        self.assertEqual(len(self.view(snapshot, depth=5)["items"]), 5)
        self.assertEqual(len(self.view(snapshot, depth=0)["items"]), 11)
        deepest = self.view(snapshot, mode="tree", parent=relative.rsplit("/", 1)[0])["items"]
        self.assertEqual(deepest[0]["path"], relative)

    def test_depth_limit_keeps_boundary_and_seventh_folder_contents(self):
        seventh = "/".join(f"level{i}" for i in range(1, 8))
        self.write(seventh + "/inside.bin", 5)
        deep = "/".join(f"level{i}" for i in range(1, 10)) + "/deep.bin"
        self.write(deep, 10)
        snapshot = self.scan("limited", max_depth=7)
        self.assertEqual(self.store.snapshot(snapshot)["max_depth"], 7)
        self.assertEqual(self.store.entry(snapshot, seventh + "/inside.bin")["size"], 5)
        self.assertEqual(self.store.entry(snapshot, seventh)["size"], 5)
        with self.assertRaises(ValueError):
            self.store.entry(snapshot, deep)
        boundary = "/".join(f"level{i}" for i in range(1, 9))
        entry = self.store.entry(snapshot, boundary)
        self.assertEqual(entry["kind"], "excluded")
        self.assertEqual(entry["skipped"], 1)
        self.assertIn("上限", entry["warning"])
        self.assertGreaterEqual(self.store.snapshot(snapshot)["skipped"], 1)
        wider = self.scan("wider", max_depth=6)
        with self.assertRaisesRegex(ValueError, "同一"):
            self.view(snapshot, wider)

    def test_growth_addition_deletion_and_shrink(self):
        self.write("cache/growing.bin", 100)
        self.write("cache/shrinking.bin", 1000)
        removed = self.write("old.bin", 500)
        self.write("stable.bin", 77)
        before = self.scan("before")
        self.write("cache/growing.bin", 600)
        self.write("cache/shrinking.bin", 250)
        removed.unlink()
        self.write("new.bin", 2000)
        after = self.scan("after")
        items = {x["path"]: x for x in self.view(after, before, mode="files")["items"]}
        self.assertEqual(items["cache/growing.bin"]["delta"], 500)
        self.assertEqual(items["cache/shrinking.bin"]["status"], "shrunk")
        self.assertEqual(items["old.bin"]["delta"], -500)
        self.assertEqual(items["old.bin"]["status"], "deleted")
        self.assertEqual(items["new.bin"]["status"], "added")
        self.assertEqual(items["stable.bin"]["status"], "unchanged")
        self.assertEqual(self.view(after, before)["summary"]["delta"], 1250)
        self.assertEqual(self.store.snapshot(before)["size"], 1677)

    def test_allocated_size_and_hardlink_dedup(self):
        original = self.write("a.bin", 8193)
        os.link(original, self.root / "b.bin")
        snapshot = self.scan()
        first = self.store.entry(snapshot, "a.bin")
        alias = self.store.entry(snapshot, "b.bin")
        self.assertGreater(first["charged"], 0)
        self.assertEqual(alias["charged"], 0)
        self.assertEqual(alias["alias"], 1)
        self.assertEqual(self.store.snapshot(snapshot)["allocated"], first["charged"])
        self.assertEqual(self.store.snapshot(snapshot)["size"], 8193 * 2)

    @unittest.skipUnless(os.name == "nt", "Windows sparse-file API")
    def test_sparse_file_allocation_is_not_logical_length(self):
        path = self.write("sparse.bin", 1048576)
        for command in (["fsutil", "sparse", "setflag", str(path)],
                        ["fsutil", "sparse", "setrange", str(path), "0", "1048576"]):
            if subprocess.run(command, capture_output=True).returncode:
                self.skipTest("当前临时卷不支持 fsutil 稀疏文件测试")
        snapshot = self.scan()
        entry = self.store.entry(snapshot, "sparse.bin")
        self.assertEqual(entry["size"], 1048576)
        self.assertEqual(entry["allocated"], 0)
        self.assertEqual(self.store.snapshot(snapshot)["allocated"], 0)

    @unittest.skipUnless(os.name == "nt", "NTFS alternate data streams")
    def test_alternate_stream_growth_in_files_and_directories(self):
        target = self.write("streamed.bin", 100)
        directory = self.root / "streamed-dir"
        directory.mkdir()
        before = self.scan()
        for path in (target, directory):
            with open(str(path) + ":payload", "wb") as output:
                output.write(b"x" * 1048576)
        after = self.scan()
        self.assertEqual(self.store.entry(after, "streamed.bin")["size"], 100)
        self.assertGreaterEqual(self.store.entry(after, "streamed.bin")["charged"], 1048576)
        self.assertGreaterEqual(self.store.entry(after, "streamed-dir")["charged"], 1048576)
        self.assertGreaterEqual(self.view(after, before, metric="allocated")["summary"]["delta"], 2097152)

    def test_cancel_during_final_disk_usage_cannot_commit_complete(self):
        self.write("file.bin", 100)
        entered, release = threading.Event(), threading.Event()
        original = fs.disk_usage
        calls = 0
        def blocked(path):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                release.wait(10)
            return original(path)
        with patch("disk_tracker.scanner.fs.disk_usage", side_effect=blocked):
            snapshot = self.scanner.start(str(self.root))
            self.assertTrue(entered.wait(5))
            self.scanner.cancel()
            release.set()
            self.scanner.thread.join(30)
        self.assertEqual(self.store.snapshot(snapshot)["status"], "cancelled")

    def test_denied_subtree_never_reported_deleted(self):
        self.write("secret/keep.bin", 5000)
        self.write("readable/ok.bin", 150)
        before = self.scan()
        original = os.scandir
        def denied(path):
            if str(path).rstrip("\\/").endswith("secret"):
                raise PermissionError("模拟无权限")
            return original(path)
        with patch("disk_tracker.scanner.fs.os.scandir", side_effect=denied):
            after = self.scan()
        data = self.view(after, before, mode="files")
        hidden = next(item for item in data["items"] if item["path"] == "secret/keep.bin")
        self.assertEqual(hidden["status"], "unknown")
        self.assertIsNone(hidden["delta"])
        self.assertIsNone(data["summary"]["delta"])
        self.assertEqual(self.store.snapshot(after)["incomplete"], 1)
        reverse = self.view(before, after, mode="files")
        self.assertEqual(next(x for x in reverse["items"] if x["path"] == "secret/keep.bin")["status"], "unknown")

    def test_unknown_allocation_does_not_fall_back_to_file_length(self):
        self.write("file.bin", 100)
        with patch("disk_tracker.scanner.fs.file_space", return_value=(None, "模拟占用读取失败", None)):
            snapshot = self.scan()
        allocated = self.view(snapshot, mode="files", metric="allocated")
        self.assertIsNone(allocated["items"][0]["after"])
        self.assertIsNone(allocated["summary"]["after_bytes"])
        self.assertEqual(self.view(snapshot, mode="files")["items"][0]["after"], 100)

    def test_allocation_beyond_sqlite_range_becomes_unknown(self):
        self.write("file.bin", 100)
        with patch("disk_tracker.scanner.fs.file_space", return_value=(1 << 63, "模拟异常占用", None)):
            snapshot = self.scan()
        entry = self.store.entry(snapshot, "file.bin")
        self.assertIsNone(entry["allocated"])
        self.assertEqual(entry["unknown"], 1)
        self.assertIn("超出可记录范围", entry["warning"])
        self.assertEqual(self.store.snapshot(snapshot)["allocated"], 0)

    @unittest.skipUnless(os.name == "nt", "Windows FILETIME range")
    def test_extreme_timestamp_does_not_abort_scan(self):
        self.write("normal.bin", 10)
        sentinel = self.write("sentinel.bin", 4096)
        os.utime(sentinel, ns=(910692730085477580700, 910692730085477580700))
        snapshot = self.scan()
        entry = self.store.entry(snapshot, "sentinel.bin")
        self.assertIsNone(entry["modified"])
        self.assertIn("修改时间", entry["warning"])
        self.assertGreaterEqual(entry["allocated"], 4096)
        normal = self.store.entry(snapshot, "normal.bin")
        self.assertIsNotNone(normal["modified"])
        self.assertEqual(normal["warning"], "")
        self.assertEqual(self.store.snapshot(snapshot)["files"], 2)

    def test_different_roots_are_rejected(self):
        before = self.scan()
        other = self.base / "other"
        other.mkdir()
        after = self.scanner.start(str(other))
        self.scanner.thread.join(30)
        with self.assertRaisesRegex(ValueError, "同一"):
            self.view(after, before)

    def test_different_volume_identity_is_rejected(self):
        before, after = self.scan(), self.scan()
        with self.store.connect() as db:
            db.execute("UPDATE snapshots SET volume_key='other' WHERE id=?", (before,))
        with self.assertRaisesRegex(ValueError, "同一"):
            self.view(after, before)

    def test_large_comparison_has_bounded_sql_work(self):
        before, after = self.scan(), self.scan()
        with self.store.connect() as db:
            db.execute("CREATE TEMP TABLE seeded(name TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO seeded VALUES (?)", [(f"f{i:05d}",) for i in range(10000)])
            db.execute("INSERT OR IGNORE INTO paths (text) SELECT name FROM seeded")
            for snapshot in (before, after):
                db.execute("""INSERT INTO entries
                    (snapshot,path,kind,depth,size,allocated,charged,files)
                    SELECT ?, p.id, 1, 1, 100, 4096, 4096, 1
                    FROM seeded s JOIN paths p ON p.text=s.name""", (snapshot,))
            db.execute("""UPDATE entries SET size=9000,charged=12288 WHERE snapshot=?
                          AND path=(SELECT id FROM paths WHERE text='f05000')""", (after,))
            db.execute("DROP TABLE seeded")
        original = self.store.connect
        calls = 0
        def budget():
            nonlocal calls
            calls += 1
            return int(calls > 700)
        @contextmanager
        def limited_connect():
            with original() as db:
                db.set_progress_handler(budget, 10000)
                yield db
        with patch.object(self.store, "connect", limited_connect):
            result = self.view(after, before, mode="files", metric="allocated", filter_mode="growth")
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["delta"], 8192)

    def test_pagination_and_literal_search(self):
        for i in range(105):
            self.write(f"file{i:03d}.bin", i)
        self.write("计划 & O'Brien 100%.txt", 123)
        snapshot = self.scan()
        first = self.view(snapshot, mode="files")
        second = self.view(snapshot, mode="files", offset=100)
        self.assertTrue(first["has_more"])
        self.assertFalse(second["has_more"])
        self.assertEqual(first["total"], 106)
        self.assertEqual(second["total"], 106)
        self.assertEqual(first["page_count"], 2)
        self.assertEqual(len(first["items"]) + len(second["items"]), 106)
        self.assertEqual(len(self.view(snapshot, mode="files", search="100%")["items"]), 1)

    def test_tree_comparison_shows_directories_only(self):
        self.write("folder/before.bin", 100)
        self.write("root-file.bin", 50)
        before = self.scan("before")
        self.write("folder/after.bin", 200)
        after = self.scan("after")
        compared = self.view(after, before, mode="tree")["items"]
        self.assertEqual([item["name"] for item in compared], ["folder"])
        self.assertEqual(compared[0]["kind"], "dir")
        browsed = self.view(after, mode="tree")["items"]
        self.assertTrue(any(item["kind"] == "file" for item in browsed))

    def test_min_delta_filters_small_changes(self):
        self.write("small/data.bin", 100)
        self.write("big/data.bin", 100)
        before = self.scan("before")
        self.write("small/data.bin", 100 + 2 * 1024 * 1024)
        self.write("big/data.bin", 100 + 20 * 1024 * 1024)
        after = self.scan("after")
        unfiltered = self.view(after, before, mode="folders", depth=0, filter_mode="all")["items"]
        self.assertEqual({item["name"] for item in unfiltered}, {"small", "big"})
        filtered = self.view(after, before, mode="folders", depth=0, filter_mode="all",
                             min_delta=10 * 1024 * 1024)
        self.assertEqual([item["name"] for item in filtered["items"]], ["big"])
        self.assertEqual(filtered["total"], 1)

    def test_cancelled_scan_cannot_be_compared(self):
        self.write("file.bin", 100)
        entered, release = threading.Event(), threading.Event()
        original = fs.file_space
        def blocked(path, info, native=None):
            entered.set()
            release.wait(10)
            return original(path, info, native)
        with patch("disk_tracker.scanner.fs.file_space", side_effect=blocked):
            snapshot = self.scanner.start(str(self.root))
            self.assertTrue(entered.wait(5))
            self.scanner.cancel()
            release.set()
            self.scanner.thread.join(30)
        self.assertEqual(self.store.snapshot(snapshot)["status"], "cancelled")
        with self.assertRaises(ValueError):
            self.view(snapshot)

    def test_interrupted_scan_remains_unusable(self):
        snapshot = self.store.create_snapshot(str(self.root), "unfinished", "abc", 0)
        reopened = Store(self.base / "history")
        self.assertEqual(reopened.snapshot(snapshot)["status"], "interrupted")
        with self.assertRaises(ValueError):
            reopened.view(snapshot)

    def test_database_directory_is_excluded(self):
        nested = Store(self.root / "data")
        scanner = Scanner(nested)
        self.write("real.bin", 75)
        snapshot = scanner.start(str(self.root))
        scanner.thread.join(30)
        self.assertEqual(nested.snapshot(snapshot)["size"], 75)
        self.assertEqual(nested.entry(snapshot, "data")["kind"], "excluded")
        self.assertEqual(nested.snapshot(snapshot)["skipped"], 1)

    def test_junction_or_symlink_is_not_followed(self):
        self.write("real/file.bin", 300)
        link = self.root / "linked"
        if os.name == "nt":
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(self.root / "real")],
                                    capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            link.symlink_to(self.root / "real", target_is_directory=True)
        snapshot = self.scan()
        self.assertEqual(self.store.snapshot(snapshot)["size"], 300)
        self.assertEqual(self.store.entry(snapshot, "linked")["kind"], "link")
        with self.assertRaises(ValueError):
            self.store.entry(snapshot, "linked/file.bin")

    def test_windows_long_path_over_260_characters(self):
        relative = "/".join([f"long_directory_{i:02d}_abcdef" for i in range(14)]) + "/deep.bin"
        full = self.root / relative
        os.makedirs(fs.native_path(full.parent), exist_ok=True)
        with open(fs.native_path(full), "wb") as output:
            output.write(b"deep")
        self.assertGreater(len(str(full)), 260)
        snapshot = self.scan()
        self.assertEqual(self.store.entry(snapshot, relative)["size"], 4)

    def test_invalid_and_network_roots(self):
        for value in ("", "relative", "\\\\server\\share", "//server/share"):
            with self.assertRaises((ValueError, OSError)):
                self.scanner.start(value)

    def test_same_snapshot_has_zero_delta(self):
        self.write("nested/file.bin", 20)
        snapshot = self.scan()
        self.assertEqual(self.view(snapshot, snapshot)["summary"]["delta"], 0)
        self.assertEqual(self.view(snapshot, snapshot, mode="files")["items"][0]["status"], "unchanged")

    def test_instance_lock_prevents_second_writer(self):
        first = InstanceLock(self.base / "lock")
        try:
            with self.assertRaises(RuntimeError):
                InstanceLock(self.base / "lock")
        finally:
            first.close()


    def test_migrates_v1_database(self):
        legacy = self.base / "legacy"
        legacy.mkdir()
        rules = json.dumps({"version": 3, "excluded": "", "reparse": "skip",
                            "hardlinks": "first-lexical-path", "depth": None}, sort_keys=True)
        connection = sqlite3.connect(str(legacy / "snapshots.sqlite3"))
        connection.executescript(V1_SCHEMA)
        connection.execute("""INSERT INTO snapshots
            (id,root,label,volume_key,rules,status,started,files,dirs,size,allocated)
            VALUES (1,?,?,?,?,?,?,?,?,?,?)""",
            (str(self.root), "old", "key", rules, "complete", "2026-01-01", 1, 2, 100, 100))
        connection.executemany("""INSERT INTO entries
            (snapshot,path,parent,name,kind,depth,size,allocated,charged,files,dirs)
            VALUES (1,?,?,?,?,?,?,?,?,?,?)""",
            [("", None, "root", "dir", 0, 100, 4096, 4096, 1, 4),
             ("a", "", "a", "dir", 1, 100, 4096, 4096, 1, 1),
             ("a (x86)", "", "a (x86)", "dir", 1, 100, 4096, 4096, 1, 1),
             ("a/b.bin", "a", "b.bin", "file", 2, 100, 4096, 4096, 1, 0),
             ("a/sub", "a", "sub", "dir", 2, 100, 4096, 4096, 1, 0)])
        connection.commit()
        connection.close()

        store = Store(legacy)
        self.assertTrue(store.pending_migration)
        self.assertFalse(store.ready)
        store.migrate()
        self.assertTrue(store.ready)
        self.assertEqual([snapshot["id"] for snapshot in store.snapshots()], [1])
        self.assertEqual(store.snapshots()[0]["starred"], 0)
        self.assertEqual(store.entry(1, "a/b.bin")["size"], 100)
        self.assertEqual(store.entry(1, "")["kind"], "dir")
        self.assertEqual(store.entry(1, "a/b.bin")["parent"], "a")
        self.assertEqual([item["path"] for item in store.view(1, mode="tree", parent="")["items"]],
                         ["a", "a (x86)"])
        self.assertEqual(store.entry(1, "a/sub")["parent"], "a")
        self.assertEqual(store.view(1)["total"], 3)
        self.assertEqual(store.view(1, mode="files")["total"], 1)
        store.migrate()
        self.assertEqual(len(store.snapshots()), 1)

    def test_starred_flag_persists(self):
        snapshot = self.scan()
        self.assertEqual(self.store.snapshot(snapshot)["starred"], 0)
        self.assertEqual(self.store.set_starred(snapshot, True)["starred"], 1)
        self.assertEqual(self.store.snapshots()[0]["starred"], 1)
        self.assertEqual(self.store.set_starred(snapshot, False)["starred"], 0)
        with self.assertRaisesRegex(ValueError, "找不到"):
            self.store.set_starred(4242, True)

    def test_delete_snapshot_removes_entries_and_orphan_paths(self):
        self.write("keep.bin", 10)
        first = self.scan("first")
        self.write("second.bin", 20)
        second = self.scan("second")
        with self.store.connect() as db:
            entries_before = db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
            paths_before = db.execute("SELECT COUNT(*) FROM paths").fetchone()[0]
        removed = self.store.delete_snapshot(second)
        self.assertGreater(removed["entries"], 0)
        self.assertEqual([snapshot["id"] for snapshot in self.store.snapshots()], [first])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM entries").fetchone()[0],
                             entries_before - removed["entries"])
            self.assertLess(db.execute("SELECT COUNT(*) FROM paths").fetchone()[0], paths_before)
        self.assertEqual(self.store.view(first, mode="files")["total"], 1)

    def test_delete_rejects_missing_and_running(self):
        with self.assertRaisesRegex(ValueError, "找不到"):
            self.store.delete_snapshot(4242)
        snapshot = self.scanner.start(str(self.root), "running")
        try:
            with self.assertRaisesRegex(ValueError, "扫描"):
                self.store.delete_snapshot(snapshot)
        finally:
            self.scanner.cancel()
            self.scanner.thread.join(30)

    def test_deleting_compared_snapshot_invalidates_view(self):
        before = self.scan("before")
        after = self.scan("after")
        self.assertEqual(self.store.view(after, before)["total"], 0)
        self.store.delete_snapshot(before)
        with self.assertRaisesRegex(ValueError, "找不到"):
            self.store.view(after, before)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="disk-api-test-")
        self.app = Application(Path(self.temporary.name) / "history")
        self.server = make_server(self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.app.close()
        self.temporary.cleanup()

    def request(self, path, data=None, token=True, **headers):
        if token:
            headers["Authorization"] = "Bearer " + self.app.token
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.url + path, data=json.dumps(data).encode() if data is not None else None,
                                         headers=headers)
        return urllib.request.urlopen(request, timeout=10)

    def test_api_requires_token(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/state", token=False)
        self.assertEqual(error.exception.code, 401)
        error.exception.close()
        self.assertEqual(json.load(self.request("/api/state"))["snapshots"], [])

    def test_cross_origin_and_rebinding_rejected(self):
        for headers in ({"Origin": "https://untrusted.invalid"}, {"Host": "untrusted.invalid"}):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request("/api/state", **headers)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()

    def test_path_traversal_has_no_file_access(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/../app.py")
        self.assertEqual(error.exception.code, 404)
        error.exception.close()

    def test_invalid_scan_is_reported(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/scans", {"root": "relative"})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()

    @unittest.skipUnless(os.name == "nt", "Windows Explorer")
    def test_open_only_selects_path_even_if_directory_became_executable(self):
        root = Path(self.temporary.name) / "source"
        root.mkdir()
        target = root / "changed.exe"
        target.mkdir()
        snapshot = self.app.scanner.start(str(root))
        self.app.scanner.thread.join(10)
        target.rmdir()
        target.write_bytes(b"not-an-executable")
        with patch("app.subprocess.Popen") as launch:
            response = json.load(self.request("/api/open", {"snapshot": snapshot, "path": "changed.exe"}))
        self.assertTrue(response["ok"])
        self.assertEqual(Path(launch.call_args.args[0][0]).name.lower(), "explorer.exe")
        self.assertTrue(launch.call_args.args[0][1].startswith("/select,"))

    def test_http_star_and_delete(self):
        root = Path(self.temporary.name) / "source"
        root.mkdir(exist_ok=True)
        (root / "a.bin").write_bytes(b"abc")
        started = json.load(self.request("/api/scans", {"root": str(root)}))
        self.app.scanner.thread.join(10)
        starred = json.load(self.request("/api/star", {"id": started["id"], "starred": True}))
        self.assertEqual(starred["snapshot"]["starred"], 1)
        self.assertEqual(json.load(self.request("/api/state"))["snapshots"][0]["starred"], 1)
        deleted = json.load(self.request("/api/delete", {"id": started["id"]}))
        self.assertTrue(deleted["ok"])
        self.assertEqual(json.load(self.request("/api/state"))["snapshots"], [])
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/delete", {"id": started["id"]})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()

    def test_http_scan_and_view(self):
        root = Path(self.temporary.name) / "source"
        root.mkdir()
        (root / "sample.bin").write_bytes(b"sample")
        started = json.load(self.request("/api/scans", {"root": str(root)}))
        self.app.scanner.thread.join(10)
        result = json.load(self.request(f"/api/view?after={started['id']}&mode=files&metric=size"))
        self.assertEqual(result["items"][0]["after"], 6)
        self.assertIsNone(result["items"][0]["delta"])
        state = json.load(self.request("/api/state"))
        self.assertEqual(state["snapshots"][0]["max_depth"], 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
