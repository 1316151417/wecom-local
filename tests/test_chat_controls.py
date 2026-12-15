import io
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / ".agents/skills/wecom-local/scripts/wecom-tool.py"
tool = runpy.run_path(str(SCRIPT))
chat_controls = tool["chat_controls"]


def node(role, *children, **attributes):
    return {"Role": role, "Children": children, **attributes}


class ChatControlsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(chat_controls.__globals__, {
            "get": lambda element, key: element.get(key),
        }))
        self.table = node("AXTable")
        self.vertical = node("AXScrollBar", Orientation="AXVerticalOrientation")
        self.horizontal = node("AXScrollBar", Orientation="AXHorizontalOrientation")

    def controls(self, area, *, name="小陈", kind="contact"):
        panel = node("AXSplitGroup", node("AXButton", Help="发起群聊"), node("AXTextField"),
                     node("AXStaticText", Value="小陈"), node("AXButton", Help="添加群成员"),
                     node("AXSplitGroup", area))
        return chat_controls(node("AXWindow", panel), name, kind)

    def test_locked_screen_stops_before_opening_wecom_and_reports_json(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        with patch.object(tool["Quartz"], "CGSessionCopyCurrentDictionary",
                          return_value={"CGSSessionScreenIsLocked": True}), \
                patch.object(tool["subprocess"], "run") as launch, \
                patch("sys.argv", ["wecom-tool.py", "history", "--contact", "小陈", "--start",
                                   "2026-01-01", "--end", "2026-01-02", "--format", "daily-text"]), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(tool["main"](), 4)
            self.assertIn("已锁屏", json.loads(output.getvalue())["error"])
            launch.assert_not_called()

    def test_single_vertical_bar_after_opening_contact(self):
        area = node("AXScrollArea", self.table, self.vertical, VerticalScrollBar=self.vertical)
        self.assertEqual(self.controls(area), (area, self.table, self.vertical))
        self.assertIsNone(self.controls(area, name="另一个联系人"))
        self.assertIsNone(self.controls(area, kind="group"))

    def test_prefers_scroll_areas_vertical_bar(self):
        area = node("AXScrollArea", self.table, self.horizontal, self.vertical, VerticalScrollBar=self.vertical)
        self.assertEqual(self.controls(area), (area, self.table, self.vertical))

    def test_legacy_layout_with_two_bars_labeled_vertical(self):
        second = node("AXScrollBar", Orientation="AXVerticalOrientation", Enabled=False)
        area = node("AXScrollArea", self.table, self.vertical, second)
        self.assertEqual(self.controls(area), (area, self.table, self.vertical))

    def test_horizontal_only_or_composer_is_not_the_message_table(self):
        self.assertIsNone(self.controls(node("AXScrollArea", self.table, self.horizontal)))
        self.assertIsNone(self.controls(node("AXScrollArea", node("AXTextArea"), self.vertical)))

    def test_search_refreshes_only_an_unconfirmed_panel_and_respects_changed_input(self):
        field = node("AXTextField")
        panel = node("AXSplitGroup", field)
        writes = []

        def write(el, key, value):
            el[key] = value
            if key == "Value":
                writes.append(value)
            return True

        def changed(*_):
            field["Value"] = "用户输入"
            return None

        with patch.dict(chat_controls.__globals__, {
            "conversation_panel": lambda _: panel, "set_value": write,
            "wait_for": lambda check, **_: check(),
            "search_rows": Mock(side_effect=[None, None, [("小陈", "row")], [], [], []]),
        }), patch.object(tool["time"], "sleep"):
            search = tool["search_chats"]
            self.assertEqual(search(None, None, "小陈", "contact")[1], [("小陈", "row")])
            self.assertEqual(writes, ["小陈", "", "小陈"])
            writes.clear()
            field["Value"] = ""
            self.assertEqual(search(None, None, "不存在", "contact")[1], [])
            self.assertEqual(writes, ["不存在"])
            field["Value"] = ""
            with patch.dict(search.__globals__, {"search_rows": changed}):
                with self.assertRaises(tool["HistoryError"]):
                    search(None, None, "小陈", "contact")
                self.assertEqual(field["Value"], "用户输入")

    def test_contact_search_by_id_still_requires_the_full_title_before_click(self):
        name = "同事(昵称)(12345678)"
        field = node("AXTextField")
        row = node("AXRow")
        controls = ("area", "table", "bar")

        def search(app, window, query, kind):
            field["Value"] = query
            return field, [(name, row)]

        def click(application, locate):
            self.assertEqual(locate(), row)
            field["Value"] = ""

        lookup = Mock(side_effect=search)
        with patch.dict(chat_controls.__globals__, {
            "search_chats": lookup, "chat_controls": Mock(side_effect=[None, controls, None]),
            "click_row": click, "search_rows": lambda *_: [(name, row)],
        }):
            self.assertEqual(tool["open_chat"](None, None, None, name, "contact"), controls)
            lookup.assert_called_once_with(None, None, "12345678", "contact")
            lookup.side_effect = None
            lookup.return_value = field, [("另一个人(12345678)", row)]
            with self.assertRaisesRegex(tool["HistoryError"], "没有找到"):
                tool["open_chat"](None, None, None, name, "contact")
