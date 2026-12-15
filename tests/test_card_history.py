import runpy
import unittest
from dataclasses import replace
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
            "element_fields": lambda element: (element["Role"], element.get("Value"), element.get("Title")),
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

    def test_playback_duration_does_not_move_yesterdays_messages_to_today(self):
        sender = {"Role": "AXButton", "Title": "同事"}
        play = {"Role": "AXImage", "Description": "wwsecurity play action play 40"}
        for duration in ("01:16", "00:30"):
            label = {"Role": "AXStaticText", "Value": duration}
            row = tool["parse_row"]([sender, play, label])
            self.assertIsNone(row.time_label)
            self.assertIn(f"[播放时长 {duration}]", row.display_text)
            time = {"Role": "AXStaticText", "Value": "昨天 11:05"}
            self.assertEqual(tool["parse_row"]([sender, time, play, label]).time_label, "昨天 11:05")
            self.assertEqual(tool["parse_row"]([sender, label, play]).time_label, duration)
            self.assertEqual(tool["parse_row"]([sender, {"Role": "AXImage"}, label]).time_label, duration)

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

    def test_a_static_quote_stays_separate_from_the_reply(self):
        row = tool["parse_row"]([
            {"Role": "AXStaticText", "Value": "同事："},
            {"Role": "AXStaticText", "Value": "[图片]请看这里"},
            {"Role": "AXTextArea", "Value": "收到"},
        ])
        self.assertEqual(row.quoted_text, ["[图片]请看这里"])
        self.assertEqual(row.text, "收到")

    def test_reordered_reply_with_a_reaction_keeps_three_distinct_fields(self):
        rect = tool["Quartz"].CGRectMake
        body = {"Role": "AXTextArea", "Value": "答复", "rect": rect(26, 90, 110, 24), "size": 14}
        badge = {"Role": "AXTextArea", "Value": "小陈", "rect": rect(24, 133, 90, 16), "size": 13}
        button = {"Role": "AXButton", "rect": rect(23, 131, 20, 20)}
        quote = {"Role": "AXTextArea", "Value": "引用", "rect": rect(41, 59, 164, 20), "size": 13}
        author = {"Role": "AXStaticText", "Value": "同事："}
        with patch.dict(tool["parse_row"].__globals__, {
            "frame": lambda e: e.get("rect"), "text_size": lambda e: e["size"],
            "mixed_post_text": lambda _row, _els, _parts, display: display,
        }):
            for elements in ([badge, button, author, quote, body], [author, body, button, quote, badge]):
                parsed = tool["parse_row"](elements, visible_layout=True)
                self.assertEqual((parsed.text, parsed.quoted_text, parsed.reaction_names), ("答复", ["引用"], ("小陈",)))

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

    def test_call_duration_card_uses_its_label_and_icon_on_either_side(self):
        rect = tool["Quartz"].CGRectMake
        row = {"rect": rect(0, 0, 1000, 48)}
        icon = {"Role": "AXImage", "rect": rect(23, 15, 18, 18)}
        label = {"Role": "AXStaticText", "Value": "通话时长03:04", "rect": rect(46, 14, 92, 20)}
        with patch.dict(tool["parse_row"].__globals__, {
            "frame": lambda e: e["rect"], "row_contents": lambda _: [icon, label],
        }):
            def check(expected):
                parsed = tool["parse_row"](row, visible_layout=True)
                self.assertEqual(parsed.display_text, "通话时长03:04")
                self.assertEqual(parsed.side, expected)
            check("left")
            icon["rect"], label["rect"] = rect(959, 15, 18, 18), rect(862, 14, 92, 20)
            check("right")
            icon["rect"] = rect(959, 90, 18, 18)
            check(None)

    def test_identical_multiscreen_post_has_a_different_sender_side_in_each_chat(self):
        rect = tool["Quartz"].CGRectMake
        row = {"rect": rect(0, 0, 1000, 1974)}
        parts = [{"Role": "AXTextArea", "Value": value} for value in ("问题说明", "补充说明")]
        with patch.dict(tool["parse_row"].__globals__, {
            "frame": lambda e: e["rect"], "row_contents": lambda _: parts,
        }):
            for x, expected in ((24, "left"), (104, "right"), (60, None)):
                parts[0]["rect"], parts[1]["rect"] = rect(x, 16, 287, 44), rect(x, 1243, 869, 44)
                parsed = tool["parse_row"](row, visible_layout=True)
                self.assertEqual(parsed.side, expected)
                self.assertEqual(parsed.text, "问题说明\n补充说明")

    def test_daily_export_preserves_transcripts_and_their_full_dates(self):
        message = {"sender": "小陈", "date": "2025-12-31", "time": "9:00", "time_inferred": False,
                   "text": "多行正文\n\n小陈 01-01 10:00\n仍属于正文", "quoted_text": ["原话"]}
        messages = [message, {**message, "date": "2026-01-01", "time_inferred": True, "display_text": "[卡片]\n通知"}]
        history = {"start": "2025-12-31", "complete": True, "messages": messages}
        days = tool["daily_transcript"](history)["days"]
        self.assertEqual(list(days), ["2025-12-31", "2026-01-01"])
        for msg in messages:
            self.assertEqual(days[msg["date"]], [tool["transcript"]({**history, "messages": [msg]})])


class HistoryPagingTest(unittest.TestCase):
    def test_standalone_sticker_uses_its_layout_frame_without_a_visible_border(self):
        rect = tool["Quartz"].CGRectMake
        bounds = rect(492, 467, 1000, 136)
        stamp = ("AXStaticText", "09-24 19:36", None)
        left = ("AXImage", "", rect(507, 474, 122, 122))
        right = ("AXImage", "", rect(1355, 474, 122, 122))
        with patch.dict(tool["standalone_image_side"].__globals__, {
            "row_contents": lambda items: items, "role": lambda item: item[0],
            "get": lambda item, _: item[1], "frame": lambda item: item[2],
        }):
            for items, expected in [
                ([left], "left"), ([stamp, right], "right"), ([left, right], None),
                ([left, ("AXStaticText", "卡片标题", None)], None),
                ([("AXImage", "", rect(507, 474, 18, 18))], None),
                ([("AXImage", "", rect(507, 274, 122, 122))], None),
                ([("AXImage", "", rect(900, 474, 122, 122))], None),
            ]:
                with self.subTest(items=items):
                    self.assertEqual(tool["standalone_image_side"](items, bounds, stamp[1]), expected)

    def test_media_requires_a_sustained_border_on_just_one_side(self):
        width, height, stride = 240, 55, 1024

        def side(edges, rows=range(height), inside=130, offsets=range(16, 35)):
            data = bytearray([40]) * (stride * height)
            for edge in edges:
                for y in rows:
                    for offset in offsets:
                        x = offset if edge == "left" else width - 1 - offset
                        i = stride * y + 4 * x
                        data[i:i + 3] = bytes([inside]) * 3
            return tool["media_edge_side"](data, width, height, stride)

        self.assertEqual(side(["right"]), "right")
        self.assertEqual(side(["left"], inside=20), "left")
        self.assertIsNone(side(["left", "right"]))
        self.assertIsNone(side([]))
        self.assertIsNone(side(["right"], range(12)))
        self.assertIsNone(side(["left"], inside=42))
        for edge in ("left", "right"):
            self.assertEqual(side([edge], inside=60, offsets=[16]), edge)
            self.assertIsNone(side([edge], inside=60, offsets=[15]))
            self.assertIsNone(side([edge], range(32), inside=60, offsets=[16]))
        self.assertIsNone(side(["left", "right"], inside=60, offsets=[16]))

    def test_short_image_opposite_faint_watermark_strokes(self):
        width, height = 320, 25
        pixels = bytearray([32]) * (width * height * 4)
        for y in range(height):
            for x in range(16, 48):
                pixels[(y * width + x) * 4] = 210
        def mark(y, value):
            for offset in range(16, 20):
                pixels[(y * width + width - 1 - offset) * 4] = value
        def side():
            return tool["media_edge_side"](pixels, width, height, width * 4)
        for y in (7, 9, 16):
            mark(y, 48)
        self.assertEqual(side(), "left")
        mark(9, 180)
        self.assertIsNone(side())
        for y in range(height):
            mark(y, 48)
        self.assertIsNone(side())

    def test_short_call_bubble_can_be_sampled_but_clipped_rows_are_skipped(self):
        quartz = tool["Quartz"]
        viewport = quartz.CGRectMake(100, 100, 600, 450)
        with patch.object(quartz, "CGWindowListCreateImage", return_value=None) as capture:
            tool["rendered_media_side"](17, quartz.CGRectMake(100, 180, 600, 48), viewport)
            sample = capture.call_args.args[0]
            self.assertEqual(sample.size.height, 23)
            capture.reset_mock()
            tool["rendered_media_side"](17, quartz.CGRectMake(100, 85, 600, 32), viewport)
            capture.assert_not_called()

    def test_multiscreen_image_samples_only_the_visible_message_area(self):
        quartz = tool["Quartz"]
        viewport = quartz.CGRectMake(0, 100, 1000, 513)
        with patch.object(quartz, "CGWindowListCreateImage", return_value=None) as capture:
            for y in (120, -800):
                tool["rendered_media_side"](17, quartz.CGRectMake(0, y, 1000, 1974), viewport)
                sample = capture.call_args.args[0]
                self.assertGreaterEqual(sample.size.height, 20)
                self.assertGreaterEqual(sample.origin.y, max(y, 102))
                self.assertLessEqual(quartz.CGRectGetMaxY(sample), 559)
                capture.reset_mock()
            tool["rendered_media_side"](17, quartz.CGRectMake(0, -1870, 1000, 1974), viewport)
            capture.assert_not_called()

    def test_timestamp_above_short_image_is_excluded_only_when_its_frame_is_in_the_row(self):
        quartz = tool["Quartz"]
        rect = quartz.CGRectMake
        row = rect(492, 200, 1000, 84)
        stamp = "09-03 17:59"
        frames = {"stamp": rect(950, 207, 85, 18)}
        with patch.dict(tool["below_timestamp"].__globals__, {
            "row_contents": lambda _: ["stamp"], "role": lambda _: "AXStaticText",
            "get": lambda *_: stamp, "frame": frames.get,
        }):
            self.assertEqual(tool["below_timestamp"]("row", row, stamp), rect(492, 225, 1000, 59))
            self.assertEqual(tool["below_timestamp"]("row", row, None), row)
            frames["stamp"] = rect(950, 107, 85, 18)
            self.assertEqual(tool["below_timestamp"]("row", row, stamp), row)

    def test_short_image_at_the_viewport_bottom_is_revealed_before_sampling(self):
        rect = tool["Quartz"].CGRectMake
        frames = {"area": rect(0, 100, 1000, 530), "image-row": rect(0, 570, 1000, 52)}
        row = tool["Row"](None, "2026-09-03 17:59", None, [])
        rows = [row]
        moves = []

        def scroll(element, attr, value):
            moves.append((element, attr))
            if attr == "MakeScreenRectVisible":
                frames["image-row"] = rect(0, 110, 1000, 52)
            return True

        with patch.dict(tool["read_row_details"].__globals__, {
            "frame": frames.get, "get": lambda *_: 0.5, "row_contents": lambda _: [],
            "set_value": scroll, "parse_row": lambda *_, **kw: row,
            "rendered_media_side": lambda _, bounds, viewport: "left" if bounds.origin.y == 110 else None,
        }), patch.object(tool["time"], "sleep"):
            day = date(2026, 9, 3)
            tool["read_row_details"]("area", "bar", ["image-row"], rows, day, day, day, window_id=17)
        self.assertEqual(rows[0].side, "left")
        self.assertEqual(moves, [("area", "MakeScreenRectVisible"), ("bar", "Value")])

    def test_visible_message_side_identifies_only_the_direct_chat_peer(self):
        rect = tool["Quartz"].CGRectMake
        row = tool["Row"]
        name = "同事(昵称)(123456)"
        bounds = rect(100, 100, 600, 40)
        source = {"before": row(None, "2026-08-25 10:00", "之前", []),
                  "own": row(None, "2026-08-26 11:01", "提问", []),
                  "peer": row(None, None, "答复", []),
                  "center": row(None, None, "撤回了一条消息", []),
                  "wide": row(None, None, "方向不明确", []),
                  "card": row(None, None, "链接", [], display_text="链接\n[链接卡片]说明"),
                  "media": row(None, None, None, [])}
        frames = {"area": rect(100, 100, 600, 450), **dict.fromkeys(source, bounds),
                  "card": rect(100, 150, 600, 150), "body-card": rect(530, 161, 100, 25),
                  "media": rect(100, 300, 600, 200),
                  "body-own": rect(574, 105, 100, 25), "body-peer": rect(126, 105, 100, 25),
                  "body-center": rect(350, 105, 100, 25), "body-wide": rect(126, 105, 548, 25)}
        with patch.dict(tool["read_history"].__globals__, {
            "connect": lambda: (None, None, None), "open_chat": lambda *_: None,
            "chat_window_id": lambda *_: None,
            "chat_controls": lambda *_: ("area", "table", "bar"), "table_rows": lambda _: list(source),
            "parse_row": lambda el, **_: source[el], "frame": frames.get,
            "row_contents": lambda el: ["body-" + el], "role": lambda _: "AXTextArea",
            "get": lambda el, _: 1.0 if el == "bar" else source[el.removeprefix("body-")].text,
        }):
            for kind, peer in (("contact", "同事(昵称)"), ("group", None)):
                result = tool["read_history"](name, date(2026, 8, 26), date(2026, 8, 26), kind=kind, max_pages=1)
                self.assertEqual([m["sender"] for m in result["messages"]], ["本人", peer, "系统", None, None, None])
                self.assertTrue(result["messages"][1]["time_inferred"])
            with patch.dict(tool["read_history"].__globals__, {
                "chat_window_id": lambda *_: 17,
                "rendered_media_side": lambda win, row_rect, viewport: "right" if row_rect != bounds else None,
            }):
                for kind in ("contact", "group"):
                    result = tool["read_history"](name, date(2026, 8, 26), date(2026, 8, 26), kind=kind, max_pages=1)
                    self.assertEqual([m["sender"] for m in result["messages"][-3:]], [None, "本人", "本人"])
                with patch.dict(tool["read_history"].__globals__, {"rendered_media_side": lambda *_: "left"}):
                    result = tool["read_history"](name, date(2026, 8, 26), date(2026, 8, 26), kind="group", max_pages=1)
                    self.assertIsNone(result["messages"][-1]["sender"])

    def test_direct_chat_waits_for_the_same_text_bubble_to_acquire_a_frame(self):
        rect = tool["Quartz"].CGRectMake
        day = date(2026, 11, 26)
        original = tool["Row"](None, "2026-11-26 12:32", "答复", [])
        bounds = rect(100, 110, 870, 52)
        for left_inset, side in ((26, "left"), (644, "right")):
            with self.subTest(side=side):
                body_frames = iter([None, rect(100 + left_inset, 125, 200, 22)])
                rows = [original]

                def layout(element):
                    if element == "body":
                        return next(body_frames)
                    return bounds if element == "row" else rect(100, 100, 870, 419)

                with patch.dict(tool["read_row_details"].__globals__, {
                    "parse_row": lambda *args, **kwargs: original, "frame": layout,
                    "get": lambda el, key: 1.0 if el == "bar" else original.text,
                    "role": lambda _: "AXTextArea", "row_contents": lambda _: ["body"],
                }):
                    tool["read_row_details"]("area", "bar", ["row"], rows, day, day, day, retry_sender=True)
                self.assertEqual(rows[0].side, side)
                self.assertEqual(rows[0].text, original.text)

    def test_sender_retry_rejects_recycled_content_and_moving_frames(self):
        rect = tool["Quartz"].CGRectMake
        day = date(2026, 11, 26)
        original = tool["Row"](None, "12:32", "同一行", ["引用"])
        bounds = rect(100, 110, 870, 52)
        viewport = rect(100, 100, 870, 419)
        for visible, final_bounds in (
            (replace(original, text="另一条"), bounds),
            (replace(original, quoted_text=[]), bounds),
            (replace(original, time_label="13:01"), bounds),
            (original, rect(100, 160, 870, 52)),
        ):
            with self.subTest(visible=visible, final_bounds=final_bounds):
                with patch.dict(tool["read_visible_row"].__globals__, {
                    "parse_row": lambda *args, **kwargs: replace(visible, side="left"),
                    "frame": lambda _: final_bounds,
                }):
                    self.assertIsNone(tool["read_visible_row"](
                        "row", original, bounds, viewport, day, None, confirm_sender=True))

    def test_group_notices_require_centered_text_without_a_named_sender(self):
        rect = tool["Quartz"].CGRectMake
        notices = ["以上为附带的28条聊天记录", "小王修改群名为“研发讨论”", "语音通话已退出，通话时长14:59",
                   "小王的快速会议 已结束", "语音通话已结束 查看总结"]
        bodies = notices + [notices[0], notices[1], "这是一条普通消息"]
        elements = list(range(len(bodies)))
        day = date(2026, 9, 2)
        rows = [tool["Row"]("小王" if i == 6 else None, "2026-09-02 10:00", text, [])
                for i, text in enumerate(bodies)]
        bounds = rect(0, 100, 800, 60)
        frames = {"area": rect(0, 100, 800, 500), **dict.fromkeys(elements, bounds)}
        frames.update({("body", i): rect(574 if i == 5 else 300, 108, 200, 22) for i in elements})
        with patch.dict(tool["read_row_details"].__globals__, {
            "frame": frames.get, "get": lambda el, attr: 1 if el == "bar" else bodies[el[1]],
            "parse_row": lambda el, **_: rows[el], "role": lambda _: "AXTextArea",
            "row_contents": lambda el: [("body", el)],
        }):
            tool["read_row_details"]("area", "bar", elements, rows, day, day, day)
        self.assertEqual([row.sender for row in rows], ["系统"] * 5 + [None, "小王", None])
        self.assertEqual(rows[5].side, "right")

    def history(self, pages, source, max_pages=8, newer_pages=0):
        pages = iter(pages)
        parsed = []

        def parse(element):
            parsed.append(element)
            return source[element]

        def scroll(_element, _attribute, value):
            nonlocal newer_pages
            if value == 1.0:
                newer_pages -= 1
            return True

        def visible(_area, _bar, elements, rows, *_dates):
            for i, element in enumerate(elements):
                if element == "meeting" and not rows[i].checked:
                    rows[i] = replace(rows[i], text="周会邀请与地址", display_text="[会议]\n周会", checked=True)

        with patch.dict(tool["read_history"].__globals__, {
            "connect": lambda: (None, None, None), "open_chat": lambda *_: None,
            "chat_window_id": lambda *_: None,
            "chat_controls": lambda *_: ("area", "table", "bar"),
            "get": lambda _, attr: True if attr == "Enabled" else (0.8 if newer_pages else 1.0),
            "table_rows": lambda _: [newer_pages] if newer_pages else next(pages), "set_value": scroll,
            "parse_row": parse, "read_row_details": visible,
        }), patch.object(tool["time"], "sleep"):
            result = tool["read_history"]("群", date(2026, 9, 1), date(2026, 9, 2), kind="group", max_pages=max_pages)
        return result, parsed

    def test_cumulative_pages_parse_each_native_row_once_and_keep_duplicates_and_rendered_cards(self):
        row = tool["Row"]
        source = {"boundary": row("同事", "2026-08-31 23:59", "之前", []),
                  "first": row("同事", "2026-09-01 12:00", "相同", []),
                  "repeat": row("同事", None, "相同", []),
                  "meeting": row("同事", "2026-09-02 12:00", "周会", [])}
        pages = [["meeting"], ["repeat", "meeting"], ["first", "repeat", "meeting"], list(source)]
        result, parsed = self.history(pages, source)
        self.assertTrue(result["complete"])
        self.assertCountEqual(parsed, source.keys())
        messages = result["messages"]
        self.assertEqual([m["text"] for m in messages], ["相同", "相同", "周会邀请与地址"])
        self.assertTrue(messages[1]["time_inferred"])
        self.assertEqual(messages[-1]["display_text"], "[会议]\n周会")

    def test_recreated_rows_require_verified_content_overlap(self):
        row = tool["Row"]
        source = {k: row("同事", "2026-09-02 10:00", k, []) for k in ("a", "b", "c", "x")}
        source.update(A=source["a"], B=source["b"], boundary=row("同事", "2026-08-31 12:00", "之前", []))
        result, _ = self.history([["a", "b", "c"], ["boundary", "A", "B"]], source)
        self.assertTrue(result["complete"])
        self.assertEqual([m["text"] for m in result["messages"]], ["a", "b", "c"])
        result, _ = self.history([["a", "b", "c"], ["boundary", "x"]], source)
        self.assertFalse(result["complete"])
        self.assertEqual(result["coverage_code"], "partial")

    def test_initial_blank_table_waits_for_rows_before_classifying_a_quiet_range(self):
        source = {"old": tool["Row"]("同事", "2026-07-31 12:00", "两个月前", [])}
        result, parsed = self.history([[], ["old"]], source)
        self.assertEqual(parsed, ["old"])
        self.assertEqual(result["coverage_code"], "complete")
        self.assertEqual(result["messages"], [])
        self.assertTrue(result["checked_at"].endswith("+08:00"))

    def test_real_reverse_dates_still_reject_the_read(self):
        rows = {i: tool["Row"]("同事", t, "消息", []) for i, t in enumerate(
            ["2026-08-31 09:00", "2026-09-02 11:00", "2026-09-01 10:00"])}
        with self.assertRaisesRegex(tool["HistoryError"], "时间标签出现倒序"):
            self.history([list(rows)], rows)

    def test_stable_empty_table_is_distinct_from_unreadable_ax_attributes(self):
        for count in (0, None, 3):
            with self.subTest(count=count), patch.dict(tool["read_history"].__globals__, {
                "connect": lambda: (None, None, None), "open_chat": lambda *_: None,
                "chat_window_id": lambda *_: None, "chat_controls": lambda *_: ("area", "table", "bar"),
                "get": lambda _, attr: {"Value": 1.0, "RowCount": count}.get(attr),
                "read_row_details": lambda *_: None,
            }), patch.object(tool["time"], "monotonic", side_effect=range(20)), patch.object(tool["time"], "sleep"):
                def read():
                    return tool["read_history"]("群", date(2026, 9, 1), date(2026, 9, 2), kind="group", max_pages=8)
                if count != 0:
                    with self.assertRaisesRegex(tool["HistoryError"], "行数"):
                        read()
                    continue
                result = read()
                self.assertFalse(result["complete"])
                self.assertEqual(result["coverage_code"], "no_rows")
                daily = tool["daily_transcript"](result)
                self.assertEqual(daily["days"], {})
                self.assertEqual(daily["coverage_code"], "no_rows")
                self.assertEqual(daily["checked_at"], result["checked_at"])

    def test_only_a_dated_boundary_is_usable_for_a_partial_archive(self):
        with patch.dict(tool["read_history"].__globals__, {"wait_for": lambda *_a, **_kw: None}):
            for label, code in [("2026-09-01 11:00", "history_boundary"), (None, "partial")]:
                result, _ = self.history([["first"]], {"first": tool["Row"]("同事", label, "消息", [])})
                self.assertFalse(result["complete"])
                self.assertEqual(result["coverage_code"], code)

    def test_short_range_in_a_preloaded_table_only_parses_the_needed_tail(self):
        row = tool["Row"]
        source = {i: row("同事", "2026-08-31 12:00", str(i), []) for i in range(500)}
        source[498] = row("同事", "2026-09-01 09:15", "开始", [])
        source[499] = row("同事", None, "回复", [])
        result, parsed = self.history([list(source)], source)
        self.assertTrue(result["complete"])
        self.assertLessEqual(len(parsed), 64)
        self.assertEqual([m["time"] for m in result["messages"]], ["09:15", "09:15"])

    def test_archive_can_cross_80_verified_pages_and_a_bounded_read_stops(self):
        row = tool["Row"]
        source = {i: row("同事", "2026-09-01 12:00", str(i), []) for i in range(82)}
        source[0] = row("同事", "2026-08-31 23:59", "起点之前", [])
        pages = [list(range(i, 82)) for i in reversed(range(82))]
        result, _ = self.history(pages, source, max_pages=80)
        self.assertFalse(result["complete"])
        result, parsed = self.history(pages, source, max_pages=tool["page_limit"]("all"))
        self.assertTrue(result["complete"])
        self.assertCountEqual(parsed, source.keys())

    def test_reaching_latest_does_not_spend_the_older_page_budget(self):
        row = tool["Row"]
        source = {"new": row("同事", "2026-09-01 12:00", "消息", []),
                  "boundary": row("同事", "2026-08-31 23:59", "之前", [])}
        result, parsed = self.history([["new"], ["boundary", "new"]], source, max_pages=1, newer_pages=85)
        self.assertTrue(result["complete"])
        self.assertCountEqual(parsed, source.keys())


if __name__ == "__main__":
    unittest.main()
