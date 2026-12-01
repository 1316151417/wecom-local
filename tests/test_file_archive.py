import json
import os
import runpy
import subprocess
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch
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

    def sync(self, start=None, end=None, **options):
        return archive["sync"](self.root, "group", self.name, start, end, self.now, self.read, **options)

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

    def test_incremental_refresh_leaves_historical_gaps_for_explicit_backfill(self):
        july = date(2026, 7, 1)
        self.partial = True
        self.sync(july, july)
        self.partial = False
        self.sync(self.start, self.start)
        self.sync(self.now.date(), self.now.date())
        self.calls.clear()
        self.now = self.now.replace(day=27)
        self.assertEqual(self.sync()["refreshed"], [["2026-11-25", "2026-11-27"]])
        self.assertEqual(self.sync(end=self.start)["refreshed"], [])
        self.assertEqual(self.calls, [("2026-11-25", "2026-11-27")])
        lookup = archive["lookup"](self.root, "group", self.name, None, None, self.now.date())
        self.assertEqual(lookup["missing"], [["2026-07-01", "2026-11-22"], ["2026-11-24", "2026-11-24"]])
        self.sync(july, july)
        self.assertEqual(self.calls[-1], ("2026-07-01", "2026-07-01"))

    def test_no_successful_sync_needs_a_start_before_reopening_the_client(self):
        self.partial = True
        self.sync(self.start)
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "尚无成功同步的日期"):
            self.sync()
        self.assertEqual(self.calls, [])
        self.partial = False
        self.sync(self.now.date())
        self.assertEqual(self.calls, [("2026-11-25", "2026-11-25")])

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

    def test_sync_scopes_with_and_without_force(self):
        first, last = date(2026, 11, 20), self.start
        only_21 = ["2026-11-21", "2026-11-21"]
        only_24 = ["2026-11-24", "2026-11-24"]
        new_days = ["2026-11-26", "2026-11-27"]
        cases = [
            ({}, [new_days]),
            ({"force": True}, [["2026-11-25", "2026-11-27"]]),
            ({"start": first, "end": last}, [only_21]),
            ({"start": first, "end": last, "force": True}, [["2026-11-20", "2026-11-23"]]),
            ({"full": True}, [only_21, only_24, new_days]),
            ({"full": True, "force": True}, [["2026-11-20", "2026-11-27"]]),
        ]
        for index, (options, expected) in enumerate(cases):
            with self.subTest(options=options):
                self.name = f"项目群{index}"
                self.now = self.now.replace(day=26)
                self.data["2026-11-23"] = ["未知发送人 11-23 09:00\n答复"]
                self.sync(first, first)
                self.sync(date(2026, 11, 22), last)
                folder = Path(self.sync(date(2026, 11, 25), date(2026, 11, 25))["folder"])
                self.data["2026-11-23"] = ["小陈 11-23 09:00\n答复"]
                self.now = self.now.replace(day=27)
                self.calls.clear()

                result = self.sync(**options)
                self.assertEqual(result["refreshed"], expected)
                self.assertEqual(self.calls, list(map(tuple, expected)))
                reread = any(lo <= last.isoformat() <= hi for lo, hi in expected)
                sender = "小陈" if reread else "未知发送人"
                self.assertEqual((folder / "2026-11-23.txt").read_text(), f"{sender} 11-23 09:00\n答复\n")

    def test_partial_forced_read_preserves_sealed_days_and_can_be_retried(self):
        folder = Path(self.sync(self.start)["folder"])
        path = folder / "2026-11-23.txt"
        before = path.read_bytes()
        state = (folder / "_sync.json").read_bytes()
        self.data.clear()
        self.partial = True
        result = self.sync(full=True, force=True)
        self.assertEqual(result["refreshed"], [])
        self.assertEqual(result["retry"][0]["start"], self.start.isoformat())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((folder / "_sync.json").read_bytes(), state)
        self.partial = False
        self.sync(self.start, self.start, force=True)
        self.assertFalse(path.exists())
        self.assertEqual(self.lookup()["empty"], [["2026-11-23", "2026-11-24"]])

    def test_full_requires_an_archive_and_uses_its_earliest_requested_date(self):
        with self.assertRaisesRegex(ValueError, "首次同步"):
            self.sync(full=True)
        self.partial = True
        self.sync(self.start)
        self.partial = False
        self.now = self.now.replace(day=27)
        self.calls.clear()
        self.sync(full=True)
        self.assertEqual(self.calls, [("2026-11-23", "2026-11-27")])

    def test_interrupted_rewrite_leaves_changed_counts_recoverable(self):
        folder = Path(self.sync(self.start)["folder"])
        self.data["2026-11-23"].append("补回的第二条")
        self.data["2026-11-24"] = ["补回的第一条"]
        end = date(2026, 11, 24)

        def interrupted_write(path, content):
            if path == folder / "2026-11-24.txt":
                raise OSError("模拟写入中断")
            archive["atomic_write"](path, content)

        with patch.dict(archive["sync"].__globals__, {"atomic_write": interrupted_write}):
            with self.assertRaises(OSError):
                self.sync(self.start, end, force=True)
        self.assertEqual(self.lookup()["missing"], [["2026-11-23", "2026-11-24"]])
        self.sync(self.start, end)
        self.assertEqual(self.lookup()["missing"], [])
        days = json.loads((folder / "_sync.json").read_text())["days"]
        self.assertEqual([days[d]["count"] for d in ("2026-11-23", "2026-11-24")], [2, 1])

    def test_full_rejects_dates_before_opening_wecom(self):
        for lo, hi in ((self.start, None), (None, self.start)):
            with self.assertRaisesRegex(ValueError, "--full"):
                archive["sync"](self.root, "contact", "12345", lo, hi, self.now, self.read, full=True)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.root.exists())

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
