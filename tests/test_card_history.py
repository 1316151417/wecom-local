import runpy
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from Foundation import NSMutableAttributedString, NSURL


SCRIPT = Path(__file__).resolve().parents[1] / ".agents/skills/wecom-local/scripts/wecom-tool.py"
tool = runpy.run_path(str(SCRIPT))


class CardHistoryTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(tool["parse_row"].__globals__, {
            "row_contents": lambda row: row,
            "get": lambda element, name: element.get(name),
        }))
        self.enterContext(patch.object(
            tool["AX"], "AXUIElementCopyParameterizedAttributeValue",
            side_effect=lambda element, *_: (0, element.get("styled")),
        ))

    def test_card_layouts_render_the_same_transcript(self):
        title = {"Role": "AXStaticText", "Value": "发布通知"}
        flat = tool["parse_row"]([{"Role": "AXStaticText", "Value": "卡片"}, title])
        grouped = tool["parse_row"]([{"Role": "AXGroup", "Description": "卡片", "Children": [title]}])
        self.assertEqual(flat.display_text, "[卡片]\n发布通知")
        self.assertEqual(grouped.display_text, flat.display_text)

    def test_multiline_notification_starting_with_a_time_is_a_body(self):
        body = "09:00 开始巡检\n结果正常"
        row = tool["parse_row"]([{"Role": "AXButton", "Title": "助手"}, {"Role": "AXStaticText", "Value": body}])
        self.assertIsNone(row.time_label)
        self.assertEqual(row.display_text, body)

    def test_rich_caption_with_same_control_url_prints_the_target_once(self):
        url = "https://example.com/detail"
        styled = NSMutableAttributedString.alloc().initWithString_("详情")
        styled.addAttribute_value_range_("NSLink", NSURL.URLWithString_(url), (0, 2))
        link = {"Role": "AXLink", "URL": url, "Children": [{"Role": "AXStaticText", "Value": "详情", "styled": styled}]}
        self.assertEqual(tool["component_text"](link), f"详情 ({url})")

    def test_paginated_cards_cannot_overlap_across_conflicting_times(self):
        row = tool["Row"]
        today = date(2026, 11, 29)
        older = [row("助手", t, None, []) for t in ("12:00", "12:01")]
        newer = [row("助手", t, None, []) for t in ("12:02", "12:03")]
        self.assertIsNone(tool["merge_older"](older, newer, today))
        rendered = row("助手", "今天 12:01", None, [], display_text="[卡片]\n通知")
        merged = tool["merge_older"](older, [older[0], rendered], today)
        self.assertEqual(merged[1].display_text, rendered.display_text)

    def test_same_native_row_can_expand_from_a_title_to_a_full_invitation(self):
        row = tool["Row"]
        first = row("同事", "09:00", "旧消息", [])
        compact = row("同事", "09:01", "周会", [])
        full = row("同事", "09:01", "周会邀请与地址", [], display_text="[会议]\n周会", checked=True)
        overlap = tool["common_rows"](["a", "b"], ["b"])
        self.assertEqual(overlap, 1)
        result = tool["merge_older"]([first, compact], [full], date(2026, 11, 29), overlap)
        self.assertEqual(result, [first, full])
        self.assertEqual(tool["common_rows"](["a", "b", "c"], ["b", "different"]), 0)

    def test_a_static_quote_stays_separate_from_the_reply(self):
        row = tool["parse_row"]([
            {"Role": "AXStaticText", "Value": "同事："},
            {"Role": "AXStaticText", "Value": "[图片]请看这里"},
            {"Role": "AXTextArea", "Value": "收到"},
        ])
        self.assertEqual(row.quoted_text, ["[图片]请看这里"])
        self.assertEqual(row.text, "收到")

    def test_mixed_post_marks_a_gap_between_body_paragraphs(self):
        rect = tool["Quartz"].CGRectMake
        row = {"rect": rect(0, 0, 600, 300)}
        parts = [{"Role": "AXTextArea", "Value": value, "rect": rect(10, y, 300, 22)}
                 for value, y in [("图前", 20), ("图后", 263)]]
        with patch.dict(tool["parse_row"].__globals__, {"frame": lambda e: e["rect"], "row_contents": lambda _: parts}):
            parsed = tool["parse_row"](row, visible_layout=True)
        self.assertEqual(parsed.text, "图前\n图后")
        self.assertEqual(parsed.display_text, "图前\n[不支持展示的内容]\n图后")
        self.assertEqual(parsed.quoted_text, [])

    def test_native_file_icon_preserves_name_and_size(self):
        row = tool["parse_row"]([
            {"Role": "AXImage", "Description": "file excel emphasized"},
            {"Role": "AXStaticText", "Value": "清单.xlsx"},
            {"Role": "AXStaticText", "Value": "6K"},
        ])
        self.assertEqual(row.display_text, "[文件]清单.xlsx\n6K")

    def test_daily_export_preserves_transcripts_and_their_full_dates(self):
        message = {"sender": "小陈", "date": "2025-12-31", "time": "9:00", "time_inferred": False,
                   "text": "多行正文\n\n小陈 01-01 10:00\n仍属于正文", "quoted_text": ["原话"]}
        messages = [message, {**message, "date": "2026-01-01", "time_inferred": True, "display_text": "[卡片]\n通知"}]
        history = {"start": "2025-12-31", "complete": True, "messages": messages}
        days = tool["daily_transcript"](history)["days"]
        self.assertEqual(list(days), ["2025-12-31", "2026-01-01"])
        for msg in messages:
            self.assertEqual(days[msg["date"]], [tool["transcript"]({**history, "messages": [msg]})])


if __name__ == "__main__":
    unittest.main()
