import runpy
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / ".agents/skills/wecom-local/scripts/wecom-tool.py"
chat_controls = runpy.run_path(str(SCRIPT))["chat_controls"]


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
