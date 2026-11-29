import json
import os
import runpy
import subprocess
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".agents/skills/wecom-local-history/scripts/archive.py"
archive = runpy.run_path(str(SCRIPT))
TZ = ZoneInfo("Asia/Shanghai")


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "history"
        self.now = datetime(2026, 11, 25, 15, tzinfo=TZ)
        self.start = date(2026, 11, 23)
        self.name = "项目群"
        self.calls = []
        self.data = {"2026-11-23": ["小陈 11-23 09:00\n\n多行原文"], "2026-11-25": ["周三上午"]}
        self.partial = False

    def read(self, command, target, _, first, __, last, ___, fmt):
        self.assertEqual((command, fmt), ("history", "daily-text"))
        kind, name = target[2:].split("=", 1)
        self.calls.append((first, last))
        return {kind: name, "start": first, "end": last, "complete": not self.partial, "coverage": "测试范围",
                "days": {d: v for d, v in self.data.items() if first <= d <= last}}

    def sync(self, start=None, end=None):
        return archive["sync"](self.root, "group", self.name, start, end, self.now, self.read)

    def lookup(self):
        return archive["lookup"](self.root, "group", self.name, self.start, None, self.now.date())

    def test_disjoint_sync_ranges_route_only_gaps_and_open_days_to_live_search(self):
        first = date(2026, 11, 20)
        self.sync(first, first)
        folder = Path(self.sync(self.start)["folder"])
        manifest = json.loads((folder / "_sync.json").read_text())
        synced = [["2026-11-20", "2026-11-20"], ["2026-11-23", "2026-11-24"]]
        self.assertEqual(manifest["synced_ranges"], synced)
        self.assertEqual(manifest["provisional"], {"2026-11-25": self.now.isoformat(timespec="seconds")})

        result = archive["lookup"](self.root, "group", self.name, first, None, self.now.date())
        self.assertEqual(result["synced_ranges"], synced)
        self.assertEqual(result["name"], self.name)
        self.assertEqual(result["live_ranges"], [["2026-11-21", "2026-11-22"], ["2026-11-25", "2026-11-25"]])
        self.assertEqual(result["empty"], [["2026-11-20", "2026-11-20"], ["2026-11-24", "2026-11-24"]])
        self.assertEqual([Path(p).stem for p in result["files"]], ["2026-11-23", "2026-11-25"])

    def test_legacy_manifest_and_lost_file_route_correctly_without_writing_on_lookup(self):
        folder = Path(self.sync(self.start)["folder"])
        path = folder / "_sync.json"
        manifest = json.loads(path.read_text())
        for key in ("synced_ranges", "provisional"):
            del manifest[key]
        path.write_text(json.dumps(manifest))
        before = path.stat().st_mtime_ns
        (folder / "2026-11-23.txt").unlink()
        result = self.lookup()
        self.assertEqual(result["synced_ranges"], [["2026-11-24", "2026-11-24"]])
        self.assertEqual(result["live_ranges"], [["2026-11-23", "2026-11-23"], ["2026-11-25", "2026-11-25"]])
        self.assertEqual(before, path.stat().st_mtime_ns)
        unknown = archive["lookup"](self.root, "group", "另一个群", self.start, None, self.now.date())
        self.assertEqual(unknown["live_ranges"], [["2026-11-23", "2026-11-25"]])

    def test_midweek_resume_seals_open_day_and_preserves_original_layout(self):
        folder = Path(self.sync(self.start)["folder"])
        first_file = folder / "2026-11-23.txt"
        self.assertEqual(first_file.read_text(), self.data["2026-11-23"][0] + "\n")
        stat = first_file.stat()
        self.assertEqual(stat.st_mode & 0o777, 0o600)
        self.assertFalse((folder / "2026-11-24.txt").exists())
        self.assertEqual(self.lookup()["empty"], [["2026-11-24", "2026-11-24"]])
        self.data["2026-11-25"].append("周三晚上")
        self.sync()
        self.assertEqual((folder / "2026-11-25.txt").read_text(), "周三上午\n\n周三晚上\n")
        self.now = self.now.replace(day=27)
        self.sync()
        self.assertEqual(self.calls, [("2026-11-23", "2026-11-25"), ("2026-11-25", "2026-11-25"), ("2026-11-25", "2026-11-27")])
        self.assertEqual(first_file.stat().st_mtime_ns, stat.st_mtime_ns)
        self.assertEqual(list(self.lookup()["provisional"]), ["2026-11-27"])
        self.assertEqual(self.lookup()["missing"], [])

    def test_partial_read_keeps_prior_file_and_gaps_are_retried(self):
        folder = Path(self.sync(self.start)["folder"])
        self.now = self.now.replace(day=27)
        self.partial = True
        self.data["2026-11-25"] = []
        self.assertEqual(self.sync()["retry"][0]["start"], "2026-11-25")
        self.assertEqual((folder / "2026-11-25.txt").read_text(), "周三上午\n")
        self.assertEqual(self.lookup()["missing"], [["2026-11-26", "2026-11-27"]])
        self.partial = False
        self.sync()
        self.assertFalse((folder / "2026-11-25.txt").exists())
        self.assertEqual(self.lookup()["missing"], [])

    def test_backfill_and_deleted_file_read_only_missing_spans(self):
        self.now = self.now.replace(day=29)
        self.sync(date(2026, 11, 25), date(2026, 11, 26))
        self.calls.clear()
        self.sync(self.start, date(2026, 11, 28))
        self.assertEqual(self.calls, [("2026-11-23", "2026-11-24"), ("2026-11-27", "2026-11-28")])
        self.calls.clear()
        self.sync(self.start, date(2026, 11, 28))
        self.assertEqual(self.calls, [])
        day_file = Path(self.lookup()["files"][0])
        day_file.unlink()
        self.sync(self.start, date(2026, 11, 28))
        self.assertEqual(self.calls, [("2026-11-23", "2026-11-23")])
        self.assertTrue(day_file.is_file())

    def test_contact_aliases_only_reattach_to_the_resolved_person(self):
        def reader(*args):
            if args[0] == "contacts":
                name = "小陈(10001)" if "other" not in args[1] else "小陈(10002)"
                return {"contacts": [{"name": name}]}
            return self.read(*args)

        def store(contact, start=None):
            return archive["sync"](self.root, "contact", contact, start, self.start, self.now, reader)
        self.assertEqual(Path(store("chen@example.org", self.start)["folder"]).name, "10001")
        for alias in ("小陈", "10001", "chen", "chen@example.org"):
            result = archive["lookup"](self.root, "contact", alias, self.start, self.start, self.now.date())
            self.assertEqual(Path(result["folder"]).name, "10001")
        self.assertEqual(Path(store("other@example.org", self.start)["folder"]).name, "10002")
        with self.assertRaisesRegex(ValueError, "多个本地档案"):
            store("小陈")
        missing = archive["lookup"](self.root, "contact", "chen@other.org", self.start, self.start, self.now.date())
        self.assertFalse(missing["archived"])

    def test_lookup_is_offline_and_source_errors_do_not_create_archives(self):
        lookup = subprocess.run([str(SCRIPT), "lookup", "--group", self.name], capture_output=True,
                                env={**os.environ, "HOME": self.temp.name}, text=True, check=True)
        self.assertFalse(json.loads(lookup.stdout)["archived"])
        self.assertFalse((Path(self.temp.name) / ".wecom-local").exists())
        with self.assertRaisesRegex(ValueError, "首次同步"):
            self.sync()
        with self.assertRaisesRegex(ValueError, "没有匹配"):
            archive["sync"](self.root, "group", "不存在", self.start, None, self.now, Mock(side_effect=ValueError("没有匹配")))
        with self.assertRaisesRegex(ValueError, "唯一联系人"):
            archive["sync"](self.root, "contact", "小陈", self.start, None, self.now,
                            Mock(return_value={"contacts": [{"name": "小陈(101)"}, {"name": "小陈(102)"}]}))
        self.assertEqual(list(self.root.rglob("_sync.json")), [])

    def test_first_sync_by_number_indexes_visible_and_confirmed_email_aliases(self):
        def reader(*args):
            if args[0] == "contacts":
                return {"contacts": [{"name": "小陈(10001)", "emails": ["chen@example.org"]}]}
            return self.read(*args)

        archive["sync"](self.root, "contact", "10001", self.start, self.start, self.now,
                        reader, confirmed_aliases=["work@example.org"])
        for alias in ("chen", "work", "chen@example.org", "work@example.org"):
            self.assertTrue(archive["lookup"](self.root, "contact", alias, self.start, self.start, self.now.date())["archived"])

    def test_special_group_names_cannot_escape_or_collide(self):
        self.name = "../研发/讨论"
        first = Path(self.sync(self.start)["folder"])
        self.assertEqual(first.parent, self.root / "groups")
        self.assertTrue(self.lookup()["archived"])
        self.name = first.name
        second = Path(self.sync(self.start)["folder"])
        self.assertNotEqual(first, second)
