#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyobjc-framework-ApplicationServices>=11,<13"]
# ///
"""通过 macOS 辅助功能在已登录的企业微信中查看会话、读取和搜索聊天记录。"""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from itertools import chain, count
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import ApplicationServices as AX
import Quartz
from AppKit import NSRunningApplication
from Foundation import NSMutableString, NSURL


BUNDLE_ID = "com.tencent.WeWorkMac"
FLOATING_BUTTON_HEIGHT = 54
MIN_BUBBLE_SAMPLE_HEIGHT = 20
UNSUPPORTED = "[不支持展示的内容]"
OBJECT = "\ufffc"
COMPONENT_NAMES = {"图片", "自定义表情", "卡片", "链接卡片", "文件卡片", "小程序卡片", "小程序", "名片", "文件", "视频", "语音", "位置"}
SEARCH_SECTIONS = {"group": ("群聊",), "contact": ("联系人", "外部联系人")}
SHANGHAI = ZoneInfo("Asia/Shanghai")
TIME_LABEL = re.compile(
    r"^(?:(星期[一二三四五六日天]|今天|昨天|前天)\s+"
    r"|(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})日?\s+)?"
    r"(\d{1,2}:\d{2})(?=\s|$)"
)
GROUP_NOTICE = re.compile(
    r"以上为附带的\d+条聊天记录|.+修改群名为“.+”|"
    r"(?:语音|视频)通话已退出[，,]\s*通话时长(?:\d+:)?\d+:\d{2}|"
    r"(?:语音|视频)通话已结束(?:\s+查看总结)?|.+的快速会议\s+已结束"
)


class HistoryError(RuntimeError):
    """The app could not be navigated or its message list identified."""


class ClientUnavailable(HistoryError):
    """Trying other conversations cannot fix this client-wide problem."""


@dataclass(frozen=True)
class Row:
    sender: str | None
    time_label: str | None
    text: str | None
    quoted_text: list[str]
    side: str | None = field(default=None, compare=False)
    display_text: str | None = field(default=None, compare=False)
    checked: bool = field(default=False, compare=False)
    reaction_names: tuple[str, ...] = field(default=(), compare=False)

    def identity(self):
        return self.sender, self.text, tuple(self.quoted_text)


def get(element, attribute):
    status, value = AX.AXUIElementCopyAttributeValue(element, "AX" + attribute, None)
    return value if status == AX.kAXErrorSuccess else None


def set_value(element, attribute, value):
    return AX.AXUIElementSetAttributeValue(element, "AX" + attribute, value) == AX.kAXErrorSuccess


def children(element):
    return get(element, "Children") or ()


def role(element):
    return get(element, "Role")


def walk(element):
    yield element
    if role(element) != "AXTable":
        for child in children(element):
            yield from walk(child)


def table_rows(table):
    rows = get(table, "Rows")
    if rows is not None:
        return list(rows)
    return [child for child in children(table) if role(child) == "AXRow"]


def row_contents(row):
    for cell in children(row):
        if role(cell) == "AXCell":
            yield from children(cell)


def wait_for(check, seconds=3):
    deadline = time.monotonic() + seconds
    while True:
        result = check()
        if result is not None:
            return result
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.15)


def restore_main_window(app):
    for window in get(app, "Windows") or ():
        if get(window, "Title") == "企业微信":
            if get(window, "Minimized"):
                set_value(window, "Minimized", False)
                continue
            return window
    return None


def connect():
    session = Quartz.CGSessionCopyCurrentDictionary() or {}
    if session.get("CGSSessionScreenIsLocked"):
        raise ClientUnavailable("Mac 已锁屏，无法读取企微窗口。请解锁后再同步。")
    if not AX.AXIsProcessTrusted():
        raise ClientUnavailable("运行脚本的应用没有 macOS 辅助功能权限。")
    processes = NSRunningApplication.runningApplicationsWithBundleIdentifier_(BUNDLE_ID)
    if len(processes) > 1:
        # A second process can be short-lived while the app is starting up.
        time.sleep(1)
        processes = NSRunningApplication.runningApplicationsWithBundleIdentifier_(BUNDLE_ID)
    if not processes:
        raise ClientUnavailable("请启动一个已登录的 Mac 企业微信客户端。")
    if len(processes) != 1:
        raise ClientUnavailable(f"macOS 返回了 {len(processes)} 个企微进程，暂时无法唯一确定客户端。")
    application = processes[0]
    # An already running WeCom can have no AX window until it receives a reopen event.
    try:
        subprocess.run(["/usr/bin/open", "-b", BUNDLE_ID], check=True, capture_output=True, timeout=5)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ClientUnavailable("macOS 未能唤起企业微信。请从程序坞打开企微「消息」窗口后重试。") from exc
    app = AX.AXUIElementCreateApplication(application.processIdentifier())
    window = wait_for(lambda: restore_main_window(app), seconds=6)
    if window is None:
        count = len(get(app, "Windows") or ())
        raise ClientUnavailable(f"已唤起企业微信，辅助功能返回 {count} 个窗口，仍无法定位可用的主窗口。请在企微显示「消息」页面后重试。")
    AX.AXUIElementPerformAction(window, "AXRaise")
    return application, app, window


def conversation_panel(window):
    for panel in walk(window):
        if role(panel) == "AXSplitGroup" and any(
            role(item) == "AXButton" and get(item, "Help") == "发起群聊" for item in children(panel)
        ):
            return panel
    raise ClientUnavailable("找不到会话列表，请先打开企微的「消息」页面。")


def direct_tables(panel):
    for area in children(panel):
        if role(area) == "AXScrollArea":
            yield from (item for item in children(area) if role(item) == "AXTable")


def chat_controls(window, name, kind):
    nodes = children(conversation_panel(window))
    # The first text field is the search box. Group titles are editable fields.
    # Direct chats expose metadata labels followed by the contact's display name.
    fields = [item for item in nodes if role(item) == "AXTextField"]
    if kind == "group":
        if not any(get(item, "Value") == name for item in fields[1:]):
            return None
    else:
        labels = [item for item in nodes if role(item) == "AXStaticText"]
        if len(fields) != 1 or not labels or get(labels[-1], "Value") != name:
            return None

    if not any(role(item) == "AXButton" and get(item, "Help") == "添加群成员" for item in nodes):
        return None
    for pane in (item for item in nodes if role(item) == "AXSplitGroup"):
        for area in walk(pane):
            if role(area) != "AXScrollArea":
                continue
            area_items = children(area)
            table = next((item for item in area_items if role(item) == "AXTable"), None)
            if table is None:
                continue
            bar = get(area, "VerticalScrollBar")
            if bar is None:
                # Older layouts list the working bar first, sometimes labeling both vertical.
                bar = next((item for item in area_items if role(item) == "AXScrollBar"
                            and get(item, "Orientation") == "AXVerticalOrientation"), None)
            if bar is not None:
                return area, table, bar
    return None


def search_rows(app, kind):
    for window in get(app, "Windows") or ():
        if get(window, "Title"):
            continue
        for table in (element for element in walk(window) if role(element) == "AXTable"):
            section = None
            matches = []
            for row in table_rows(table):
                items = list(row_contents(row))
                heading = next((get(item, "Value") for item in items if role(item) == "AXTextArea"), None)
                if heading:
                    section = heading
                    continue
                if len(items) == 1 and role(items[0]) == "AXGroup":
                    section = None
                labels = [item for item in items if role(item) == "AXStaticText"]
                if not labels:
                    continue
                name = get(labels[0], "Value") or ""
                # This footer distinguishes actual query results from the recent-search list.
                if section is None and name.startswith("进入全局搜索"):
                    return matches
                if section in SEARCH_SECTIONS[kind] and name:
                    matches.append((name, row))
    return None


def search_chats(app, window, query, kind):
    panel = conversation_panel(window)
    search = next((i for i in children(panel) if role(i) == "AXTextField"), None)
    if search is None or not set_value(search, "Focused", True):
        raise HistoryError("找不到可输入的企微搜索框。")
    # Refresh an unconfirmed result panel once, before any click. A changed
    # query or an explicitly empty result must not trigger another search.
    for attempt in range(2):
        value = get(search, "Value")
        if attempt and value != query:
            break
        if value:
            if not set_value(search, "Value", ""):
                raise HistoryError("未能清除上一次搜索。")
            if wait_for(lambda: True if search_rows(app, kind) is None else None) is None:
                raise HistoryError("企微仍在展示上一次的搜索结果。")
        if not set_value(search, "Value", query):
            raise HistoryError("企微搜索框无法输入关键词。")
        # WeCom searches asynchronously and can populate groups after drawing the footer.
        time.sleep(0.55)
        matches = wait_for(lambda: search_rows(app, kind))
        if matches == []:
            wait_for(lambda: search_rows(app, kind) or None, seconds=1.5)
            matches = search_rows(app, kind)
        if get(search, "Value") != query:
            break
        if matches is not None:
            return search, matches
    raise HistoryError("未能确认企微搜索结果，请检查「消息」页面。")


def row_click_position(application, row):
    if row is None or not application.isActive():
        return None
    position = get(row, "Position")
    size = get(row, "Size")
    if position is None or size is None:
        return None
    has_position, point = AX.AXValueGetValue(position, AX.kAXValueCGPointType, None)
    has_size, bounds = AX.AXValueGetValue(size, AX.kAXValueCGSizeType, None)
    if not (has_position and has_size and bounds.width > 1 and bounds.height > 1):
        return None

    location = point.x + bounds.width / 2, point.y + bounds.height / 2
    status, hit = AX.AXUIElementCopyElementAtPosition(AX.AXUIElementCreateSystemWide(), *location, None)
    if status != AX.kAXErrorSuccess or hit is None:
        return None
    if AX.AXUIElementGetPid(hit, None)[1] != application.processIdentifier():
        return None
    target = hit
    while target is not None and role(target) not in ("AXRow", "AXWindow"):
        target = get(target, "Parent")
    return location if target == row else None


def click_row(application, locate_row):
    # Search results can be replaced in place. Hit-test a fresh row before posting a single click.
    location = wait_for(lambda: row_click_position(application, locate_row()))
    if location is None:
        raise HistoryError("未能确认目标行的点击位置。请将企微「消息」窗口完整显示在前台后重试。")
    for kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
        event = Quartz.CGEventCreateMouseEvent(None, kind, location, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)


def list_chats(kind, query, limit):
    command = "groups" if kind == "group" else "contacts"
    filter_label = "群聊" if kind == "group" else "单聊"
    application, app, window = connect()
    if query is not None:
        search, matches = search_chats(app, window, query, kind)
        entries = []
        for name, row in matches:
            entry = {"name": name}
            if kind == "contact":
                emails = []
                for item in row_contents(row):
                    if role(item) != "AXStaticText":
                        continue
                    label = get(item, "Value") or ""
                    match = re.fullmatch(r"(?:邮箱\s*[:：]\s*)?([^@\s/<>]+@[^@\s/<>]+\.[^@\s/<>]+)", label.strip())
                    if match:
                        emails.append(match[1])
                if emails:
                    entry["emails"] = emails
            entries.append(entry)
        set_value(search, "Value", "")
        set_value(search, "Focused", False)
        scope = "企微搜索面板展示的" + "、".join(SEARCH_SECTIONS[kind]) + "匹配项"
    else:
        def chat_filter():
            nav = get(conversation_panel(window), "Parent")
            for table in direct_tables(nav):
                filters = {
                    get(item, "Value"): row
                    for row in table_rows(table)
                    for item in row_contents(row) if role(item) == "AXStaticText"
                }
                if "单聊" in filters and "群聊" in filters:
                    return filters[filter_label]
            raise HistoryError(f"找不到侧栏「{filter_label}」筛选。可用 {command} --query 关键词 查找会话。")

        click_row(application, chat_filter)
        # The client rebuilds the conversation table after the click event.
        time.sleep(0.5)
        panel = conversation_panel(window)
        table = next(direct_tables(panel), None)
        if table is None:
            raise HistoryError(f"找不到{filter_label}会话列表。")
        entries = []
        for row in table_rows(table):
            items = list(row_contents(row))
            if not items or role(items[0]) != "AXImage" or get(items[0], "Description") == "avatar folded group":
                continue
            labels = [item for item in items if role(item) == "AXStaticText"]
            if labels and (name := get(labels[0], "Value")):
                entry = {"name": name}
                if len(labels) >= 3:
                    entry["activity_label"] = get(labels[-1], "Value")
                entries.append(entry)
        scope = f"企微「{filter_label}」筛选中已加载的会话，不含折叠聊天内的会话"
    return {"scope": scope, "query": query, "matched": len(entries), command: entries[:limit]}


def open_chat(application, app, window, name, kind):
    controls = chat_controls(window, name, kind)
    if controls is not None:
        return controls
    # The full title can include nicknames and produce an offscreen result.
    # Narrow the search by employee ID but still require the exact full title.
    number = re.search(r"[（(]([0-9]{5,})[）)]$", name) if kind == "contact" else None
    query = number[1] if number else name
    search, matches = search_chats(app, window, query, kind)
    if number and not any(label == name for label, _ in matches):
        query = name
        search, matches = search_chats(app, window, query, kind)
    if not any(label == name for label, _ in matches):
        raise HistoryError("企微搜索中没有找到名称和类型都匹配的会话。")

    def exact_row():
        if get(search, "Value") != query:
            raise HistoryError("读取前企微搜索条件已改变，请重试。")
        results = [row for label, row in (search_rows(app, kind) or ()) if label == name]
        if len(results) > 1:
            raise HistoryError(f"找到 {len(results)} 个同名会话，请先在企微打开目标会话，再调用脚本。")
        return results[0] if results else None

    click_row(application, exact_row)
    controls = wait_for(
        lambda: chat_controls(window, name, kind) if not get(search, "Value") else None
    )
    if controls is None:
        raise HistoryError("点击搜索结果后，未能核对目标会话的类型、标题和消息区。")
    return controls


def explicit_tag(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r"\[[^\[\]\r\n]{1,32}\]", value):
        return value
    if value in COMPONENT_NAMES:
        return f"[{value}]"
    emoji = re.fullmatch(r"表情[：:]\s*([^\[\]\r\n]{1,20})", value)
    return f"[{emoji[1]}]" if emoji else None


def web_url(value):
    if isinstance(value, AX.AXUIElementRef):
        value = get(value, "URL")
    if isinstance(value, NSURL):
        value = value.absoluteString()
    if isinstance(value, str) and re.fullmatch(r"https?://[^\s]+", value, re.IGNORECASE):
        return value
    return None


def linked_caption(element, value):
    # AX and Cocoa index text in UTF-16, including emoji before a link.
    length = len(value.encode("utf-16-le")) // 2
    if not length:
        return value
    full = (0, length)
    arg = AX.AXValueCreate(AX.kAXValueCFRangeType, full)
    status, styled = AX.AXUIElementCopyParameterizedAttributeValue(element, "AXAttributedStringForRange", arg, None)
    if status != AX.kAXErrorSuccess or styled is None or styled.string() != value:
        return value
    targets = {}
    for key in ("AXLink", "NSLink"):
        index = 0
        while index < length:
            link, span = styled.attribute_atIndex_longestEffectiveRange_inRange_(key, index, None, full)
            index = span.location + span.length
            target = web_url(link)
            if target and styled.attributedSubstringFromRange_(span).string() != target:
                targets[index] = target
    if not targets:
        return value
    rendered = NSMutableString.stringWithString_(value)
    for index in sorted(targets, reverse=True):
        rendered.insertString_atIndex_(f" ({targets[index]})", index)
    return rendered.substringFromIndex_(0)


def tagged_caption(tag, captions):
    body = "\n".join(s for s in captions if explicit_tag(s) != tag).replace(OBJECT, UNSUPPORTED)
    return tag + ("\n" if tag == "[卡片]" and body else "") + body


def component_text(element):
    captions = []
    kind = role(element)
    if kind in ("AXGroup", "AXLink"):
        for child in children(element):
            if role(child) in ("AXStaticText", "AXTextArea"):
                value = get(child, "Value")
                if isinstance(value, str) and value.strip():
                    captions.append(linked_caption(child, value))
            elif kind == "AXGroup" and role(child) == "AXLink":
                captions.append(component_text(child))
    if kind == "AXLink":
        target = web_url(get(element, "URL"))
        if target:
            if not captions and (title := get(element, "Title")):
                captions.append(str(title))
            if not any(target in caption.splitlines() or f" ({target})" in caption for caption in captions):
                captions.append(target)
            return "\n".join(captions).replace(OBJECT, UNSUPPORTED)
    metadata = (get(element, key) for key in ("Description", "Title", "Help", "EmbeddedImageDescription", "Value"))
    for label in chain(metadata, captions):
        if tag := explicit_tag(label):
            return tagged_caption(tag, captions)
    return UNSUPPORTED + "\n".join(s.replace(OBJECT, UNSUPPORTED) for s in captions)


def inline_text(element, value):
    if OBJECT not in value:
        return value
    attachments = [child for child in children(element) if get(child, "Subrole") == "AXTextAttachment"]
    if len(attachments) != value.count(OBJECT):
        return value.replace(OBJECT, UNSUPPORTED)
    labels = iter(component_text(child) for child in attachments)
    return re.sub(OBJECT, lambda _: next(labels), value)


def text_size(element):
    first = AX.AXValueCreate(AX.kAXValueCFRangeType, (0, 1))
    status, style = AX.AXUIElementCopyParameterizedAttributeValue(element, "AXAttributedStringForRange", first, None)
    if status == AX.kAXErrorSuccess and style is not None and style.length():
        attrs, _ = style.attributesAtIndex_effectiveRange_(0, None)
        return (attrs.get("AXFont") or {}).get("AXFontSize", 0)
    return 0


def event_card(kind, elements, bodies, labels, sender, time_label):
    # The invitation is a separate text block above the embedded meeting card.
    invitation = next((value for _, _, value in bodies if "\n" in value), None) if len(bodies) > 1 else None
    parts = [(i, value) for i, _, value in bodies if value != invitation]
    parts.extend((i, value) for i, value in labels if value != kind and not TIME_LABEL.fullmatch(value.strip()))
    parts.extend((i, "会议记录") for i, el in enumerate(elements) if get(el, "Title") == "会议记录")
    # The AX tree can list a value before its field label. Use the visible layout.
    positioned = [(frame(elements[i]), value) for i, value in sorted(parts)]
    if all(rect is not None for rect, _ in positioned):
        positioned.sort(key=lambda p: (p[0].origin.y, p[0].origin.x))
    lines = [f"[{kind}]"]
    while positioned:
        rect, value = positioned.pop(0)
        line = [(rect.origin.x if rect else 0, value)]
        while rect and positioned and positioned[0][0] and abs(positioned[0][0].origin.y - rect.origin.y) <= 3:
            other, caption = positioned.pop(0)
            line.append((other.origin.x, caption))
        lines.append(" ".join(v for _, v in sorted(line)))
    if invitation:
        lines.insert(0, invitation)
    return Row(sender, time_label, invitation or (bodies[0][2] if bodies else None), [],
               display_text="\n".join(lines).replace(OBJECT, UNSUPPORTED))


def mixed_post_text(row, elements, body_parts, display):
    """Mark substantial unrepresented space between laid-out controls without guessing its type."""
    bounds = frame(row)
    if bounds is None or bounds.size.height < 64:
        return display
    frames = [frame(element) for element in elements]
    if any(frames[i] is None or not Quartz.CGRectContainsRect(bounds, frames[i]) for i, _, _ in body_parts):
        return display
    edge = Quartz.CGRectGetMinY(bounds)
    bottom = Quartz.CGRectGetMaxY(bounds)
    spans = sorted((Quartz.CGRectGetMinY(rect), Quartz.CGRectGetMaxY(rect)) for rect in frames if rect)
    gaps = []
    for top, end in [*spans, (bottom, bottom)]:
        if top > bottom or end < Quartz.CGRectGetMinY(bounds):
            return display  # A recycled child still has a frame from another row.
        if top - edge >= 64:
            gaps.append((edge, UNSUPPORTED))
        edge = max(edge, end)
    if not gaps:
        return display
    parts = [(Quartz.CGRectGetMinY(frames[i]), inline_text(el, value)) for i, el, value in body_parts]
    return "\n".join(value for _, value in sorted(parts + gaps))


def element_fields(element):
    attributes = ("AXRole", "AXValue", "AXTitle")
    status, values = AX.AXUIElementCopyMultipleAttributeValues(element, attributes, 0, None)
    if status != AX.kAXErrorSuccess or values is None:
        return tuple(get(element, key[2:]) for key in attributes)
    # AX puts an error value in each unsupported attribute's slot.
    return tuple(None if isinstance(v, AX.AXValueRef) and AX.AXValueGetType(v) == AX.kAXValueAXErrorType
                 else v for v in values)


def reaction_badges(elements, bodies, buttons, visible_layout):
    if not buttons or len(bodies) < 2:
        return set()
    candidates = {i for i, _, _ in bodies if i + 1 in buttons}
    if visible_layout:
        # Reaction text and its button share a baseline below the bubble.
        # Their position in the AX child list can change when cells are reused.
        bounds = [r for i in buttons if (r := frame(elements[i])) is not None]
        if bounds:
            candidates = {i for i, el, _ in bodies if (r := frame(el)) is not None and any(
                abs(Quartz.CGRectGetMidY(r) - Quartz.CGRectGetMidY(b)) <= 3 and
                abs(r.origin.x - b.origin.x) <= b.size.width + 3 for b in bounds)}
    if not candidates:
        return set()
    sizes = {i: text_size(el) for i, el, _ in bodies}
    largest = max(sizes.values())
    return {i for i in candidates if 0 < sizes[i] < largest}


def parse_row(row, *, visible_layout=False):
    sender = time_label = side = None
    bodies = []
    components = {}
    reaction_buttons = set()
    static_labels = []
    icons = set()
    elements = list(row_contents(row))
    for index, element in enumerate(elements):
        kind, value, title = element_fields(element)
        if kind == "AXButton" and not title:
            reaction_buttons.add(index)
        if kind == "AXButton" and sender is None and not bodies:
            if title and title != "按钮":
                sender = re.sub(r"\s*\(\d{5,}\)$", "", title)
        if not bodies and kind in ("AXStaticText", "AXText") and isinstance(value, str):
            # The label immediately after a play icon is elapsed media time.
            # A real message timestamp may precede that icon in the same row.
            if (index - 1 in components and re.fullmatch(r"(?:\d+:)?\d{2}:[0-5]\d", value.strip())
                    and get(elements[index - 1], "Description") == "wwsecurity play action play 40"):
                components[index] = f"[播放时长 {value.strip()}]"
                continue
            time_label = time_label or TIME_LABEL.fullmatch(value.strip())
        if kind == "AXTextArea" and isinstance(value, str) and value:
            bodies.append((index, element, value))
        elif kind in ("AXImage", "AXGroup", "AXLink"):
            components[index] = component_text(element)
            if kind == "AXImage":
                icons.add(get(element, "Description") or "")
        elif kind == "AXStaticText" and isinstance(value, str) and value:
            static_labels.append((index, value))

    time_label = time_label[0] if time_label else None
    label_values = {value for _, value in static_labels}
    if "日程" in label_values and "bubble schedule bg" in icons:
        return event_card("日程", elements, bodies, static_labels, sender, time_label)
    if "会议" in label_values and any(icon.startswith("meeting mini ") for icon in icons):
        return event_card("会议", elements, bodies, static_labels, sender, time_label)
    if any(icon.startswith("file ") for icon in icons):
        labels = [value for _, value in static_labels if not TIME_LABEL.fullmatch(value.strip())]
        if labels:
            return Row(sender, time_label, None, [], display_text=tagged_caption("[文件]", labels))

    # A small label beside the emoji reaction button lists the participants.
    reaction_names = ()
    has_quote_author = any(v.rstrip().endswith((":", "：")) for _, v in static_labels)
    badges = reaction_badges(elements, bodies, reaction_buttons, visible_layout)
    if badges:
        reaction_names = tuple(v for i, _, v in bodies if i in badges)
        bodies = [b for b in bodies if b[0] not in badges]
    if has_quote_author and visible_layout and len(bodies) > 1:
        positions = {i: frame(el) for i, el, _ in bodies}
        if all(r is not None for r in positions.values()):
            bodies.sort(key=lambda part: (positions[part[0]].origin.y, positions[part[0]].origin.x))
    text = None
    quotes = []
    if bodies:
        index, element, text = bodies[-1]
        display = inline_text(element, text)
        if has_quote_author:
            quotes = [v for _, _, v in bodies[:-1]]
            if not quotes:
                author_index = next(i for i, v in static_labels if v.rstrip().endswith((":", "：")))
                quotes = [v for i, v in static_labels if author_index < i < index and not TIME_LABEL.fullmatch(v.strip())]
        elif len(bodies) > 1:
            # Multiple text runs in a mixed-media post belong to the same body.
            text = "\n".join(v for _, _, v in bodies)
            display = "\n".join(inline_text(e, v) for _, e, v in bodies)
            if visible_layout and not sender:
                rects = [frame(el) for _, el, _ in bodies]
                if all(r is not None for r in rects) and max(r.origin.x for r in rects) - min(r.origin.x for r in rects) <= 3:
                    side = content_side(row, rects)
        if len(bodies) == 1 and not has_quote_author:
            for i, label in static_labels:
                if tag := explicit_tag(label):
                    components[i] = tag
        if len(bodies) == 1 and not has_quote_author and components:
            components[index] = display
            display = "".join(components[i] for i in sorted(components))
        if not has_quote_author and not components and "://" in text:
            hosts = {s.casefold() for s in re.findall(r"https?://([^/\s?#]+)", text, re.I)}
            preview = [v.strip() for _, v in static_labels if not TIME_LABEL.fullmatch(v.strip())]
            if any(v.casefold() in hosts for v in preview):
                display += "\n" + tagged_caption("[链接卡片]", preview)
        if visible_layout and (has_quote_author or not components):
            display = mixed_post_text(row, elements, bodies[-1:] if has_quote_author else bodies, display)
    else:
        display = "".join(components.values())
        # Flat cards sometimes expose their type and caption as sibling labels.
        labels = [(i, s) for i, s in static_labels if s.strip() and not TIME_LABEL.fullmatch(s.strip())]
        if (icons and len(components) == 1 and len(labels) == 1
                and re.fullmatch(r"通话时长\s*(?:\d+:)?\d+:\d{2}", labels[0][1].strip())):
            index, caption = labels[0]
            if visible_layout and not sender:
                icon = frame(elements[next(iter(components))])
                label = frame(elements[index])
                if icon and label and abs(Quartz.CGRectGetMidY(icon) - Quartz.CGRectGetMidY(label)) <= 3:
                    side = content_side(row, [icon, label])
            return Row(sender, time_label, None, [], side=side, display_text=caption)
        # Rendered rich cards have separate multiline body and footer labels.
        # Offscreen cells may expose only the sender and time.
        tag = next((t for _, s in labels if (t := explicit_tag(s))), None)
        if not tag and sender and len(labels) >= 2:
            if all("\n" in s.strip() for _, s in (labels[0], labels[-1])):
                tag = "[卡片]"
        # Some notifications expose their entire body as a single multiline label.
        if tag or (sender and not components and any("\n" in s.strip() for _, s in labels)):
            components.update((i, linked_caption(elements[i], s)) for i, s in labels)
            captions = [components[i] for i in sorted(components)]
            display = tagged_caption(tag, captions) if tag else "\n".join(captions).replace(OBJECT, UNSUPPORTED)
    return Row(
        sender, time_label, text, quotes, side=side,
        display_text=display if display and display != text else None,
        reaction_names=reaction_names,
    )


def frame(element):
    value = get(element, "Frame")
    if value is not None:
        ok, rect = AX.AXValueGetValue(value, AX.kAXValueCGRectType, None)
        if ok and rect.size.width > 0 and rect.size.height > 0:
            return rect
    return None


def bubble_side(row_rect, body_rect):
    # WeCom insets a message body about 26 logical points from its side.
    left = Quartz.CGRectGetMinX(body_rect) - Quartz.CGRectGetMinX(row_rect)
    right = Quartz.CGRectGetMaxX(row_rect) - Quartz.CGRectGetMaxX(body_rect)
    if 0 <= right <= 36 and left > 36 and left - right > 24:
        return "right"
    if 0 <= left <= 36 and right > 36 and right - left > 24:
        return "left"
    return None


def content_side(row, rects):
    bounds = frame(row)
    if bounds is None or not all(Quartz.CGRectContainsRect(bounds, rect) for rect in rects):
        return None
    content = rects[0]
    for rect in rects[1:]:
        content = Quartz.CGRectUnion(content, rect)
    return bubble_side(bounds, content)


def standalone_image_side(element, bounds, time_label):
    # Transparent stickers can expose a layout frame but have no visible border.
    # Ignore a timestamp, but do not use an icon inside a card as the message frame.
    items = [item for item in row_contents(element)
             if not (time_label and role(item) == "AXStaticText" and get(item, "Value") == time_label)]
    if len(items) != 1 or role(items[0]) != "AXImage":
        return None
    image = frame(items[0])
    if image is None or min(image.size.width, image.size.height) < 48 or not Quartz.CGRectContainsRect(bounds, image):
        return None
    return bubble_side(bounds, image)


def below_timestamp(element, bounds, time_label):
    if time_label:
        for item in row_contents(element):
            if role(item) not in ("AXStaticText", "AXText") or get(item, "Value") != time_label:
                continue
            label = frame(item)
            if label is not None and Quartz.CGRectContainsRect(bounds, label):
                top = Quartz.CGRectGetMaxY(label)
                return Quartz.CGRectMake(bounds.origin.x, top, bounds.size.width, Quartz.CGRectGetMaxY(bounds) - top)
    return bounds


def chat_window_id(application, window):
    if not hasattr(Quartz, "CGWindowListCreateImage") or not Quartz.CGPreflightScreenCaptureAccess():
        return None
    title = get(window, "Title")
    if not title:
        return None
    pid = application.processIdentifier()
    windows = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
    matches = [w["kCGWindowNumber"] for w in windows or () if w.get("kCGWindowOwnerPID") == pid
               and w.get("kCGWindowName") == title and w.get("kCGWindowLayer") == 0]
    return matches[0] if len(matches) == 1 else None


def media_edge_side(pixels, width, height, stride):
    # In the WeCom 5.0.9 message table, images and bubbles begin 16 logical
    # points from their edge. A vertical border persists across scanlines;
    # text, the diagonal watermark and the scrollbar do not have this profile.
    def contrast(y, a, b):
        a, b = y * stride + a * 4, y * stride + b * 4
        return max(abs(pixels[a + c] - pixels[b + c]) for c in range(4))

    def votes(edge, step):
        outside = edge + step * 13
        filled = outline = strong = 0
        for i in range(11):
            y = i * (height - 1) // 10
            if contrast(y, outside, edge + step * 15) > 4:
                continue
            rim, inner = edge + step * 16, edge + step * 17
            border = max(contrast(y, outside, rim), contrast(y, outside, inner))
            if border < 9:
                continue
            inside = contrast(y, outside, edge + step * 19)
            if inside >= 5:
                filled += 1
                if min(border, inside) >= 32:
                    strong += 1
            # Dark screenshots can match the chat background on both sides of
            # a one-pixel outline. Require that exact outline on more scanlines.
            elif (contrast(y, outside, rim) >= 12 and contrast(y, rim, inner) >= 12
                    and contrast(y, inner, edge + step * 19) <= 4):
                outline += 1
        return filled, filled + outline, strong

    def supported(edge, other):
        filled, total, strong = edge
        _, other_total, other_strong = other
        # The watermark can cross several scanlines of a short image. Allow
        # sparse, weak marks opposite a consistently high-contrast image border.
        return (((filled >= 8 or total >= 10) and other_total <= 1)
                or (strong >= 9 and other_total <= 4 and other_strong == 0))

    left, right = votes(0, 1), votes(width - 1, -1)
    if supported(left, right):
        return "left"
    if supported(right, left):
        return "right"
    return None


def rendered_media_side(window_id, bounds, viewport):
    # Exclude timestamps, adjacent rows and WeCom's floating bottom button.
    safe_bottom = Quartz.CGRectGetMaxY(viewport) - FLOATING_BUTTON_HEIGHT
    y, span = bounds.origin.y, bounds.size.height
    if span > viewport.size.height:
        # A long post can span several screens. Sample the part actually on screen.
        y = max(y, viewport.origin.y + 2)
        span = min(Quartz.CGRectGetMaxY(bounds), safe_bottom) - y
    top = int(max(y + span * 0.25, viewport.origin.y + 2)) + 1
    bottom = int(min(y + span * 0.75, safe_bottom))
    width, height = int(bounds.size.width), bottom - top
    if (height < MIN_BUBBLE_SAMPLE_HEIGHT or width < 160 or bounds.origin.x < viewport.origin.x
            or Quartz.CGRectGetMaxX(bounds) > Quartz.CGRectGetMaxX(viewport)):
        return None
    rect = Quartz.CGRectMake(bounds.origin.x, top, width, height)
    image = Quartz.CGWindowListCreateImage(rect, Quartz.kCGWindowListOptionIncludingWindow, window_id,
                                           Quartz.kCGWindowImageBoundsIgnoreFraming | Quartz.kCGWindowImageNominalResolution)
    if (not image or Quartz.CGImageGetWidth(image) != width or Quartz.CGImageGetHeight(image) != height
            or Quartz.CGImageGetBitsPerComponent(image) != 8 or Quartz.CGImageGetBitsPerPixel(image) != 32):
        return None
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(image))
    if data is not None:
        return media_edge_side(memoryview(data), width, height, Quartz.CGImageGetBytesPerRow(image))
    return None


def read_visible_sender(element, row, bounds, viewport, window_id):
    if row.sender or row.side:
        return row
    if not row.text:
        side = standalone_image_side(element, bounds, row.time_label)
        if side and frame(element) == bounds:
            return replace(row, side=side)
    for item in row_contents(element) if row.text else ():
        body_text = role(item) == "AXTextArea" and get(item, "Value") == row.text
        quote_box = role(item) == "AXButton" and get(item, "Title") == "按钮"
        if not (body_text or quote_box):
            continue
        body = frame(item)
        if body is None or not Quartz.CGRectContainsRect(bounds, body):
            continue
        side = bubble_side(bounds, body)
        if side == "right":
            return replace(row, side=side)
        if side == "left" and body_text:
            row = replace(row, side=side)
        if (body_text and abs(Quartz.CGRectGetMidX(bounds) - Quartz.CGRectGetMidX(body)) < 6
                and ("撤回了一条消息" in row.text or "加入了群聊" in row.text
                     or GROUP_NOTICE.fullmatch(row.text.strip()))):
            return replace(row, sender="系统", side=None)
    if window_id and not row.side:
        # A card caption can be inset; sample the bubble itself below any timestamp.
        body_bounds = below_timestamp(element, bounds, row.time_label)
        side = rendered_media_side(window_id, body_bounds, viewport)
        if side and frame(element) == bounds:
            return replace(row, side=side)
    return row


def read_visible_row(element, row, bounds, viewport, today, window_id, *, confirm_sender=False):
    if bounds is None or not Quartz.CGRectIntersectsRect(bounds, viewport):
        return None
    visible = parse_row(element, visible_layout=True)
    if (row.sender and visible.sender and row.sender != visible.sender) or not compatible_times(row, visible, today):
        return None
    if row.text and not visible.text:
        return None
    if confirm_sender and (row.text != visible.text or row.quoted_text != visible.quoted_text
                           or (row.display_text and row.display_text != visible.display_text)):
        return None
    result = read_visible_sender(element, visible, bounds, viewport, window_id)
    if confirm_sender and (not (result.side or result.sender) or frame(element) != bounds):
        return None
    return replace(result, time_label=row.time_label or visible.time_label, checked=True)


def read_row_details(area, bar, elements, rows, start_date, end_date, today, report=None, window_id=None,
                     retry_sender=False):
    viewport = frame(area)
    position = get(bar, "Value")
    if viewport is None:
        return
    # A short image may be wholly visible below the area safe for sampling.
    # Scroll it clear of the floating button before inspecting the bubble.
    safe_midpoint = Quartz.CGRectGetMaxY(viewport) - FLOATING_BUTTON_HEIGHT - MIN_BUBBLE_SAMPLE_HEIGHT / 2
    moved = False
    message_day = None
    try:
        for index, (element, row) in enumerate(zip(elements, rows)):
            if report and index % 64 == 0:
                report(f"正在核对已加载消息的展示内容，{index}/{len(elements)} 行")
            anchor = day_for_label(row.time_label, today)
            if anchor:
                message_day = anchor[0]
            if message_day is None or not start_date <= message_day <= end_date:
                continue
            if row.checked:
                continue
            bounds = frame(element)
            if bounds is None:
                continue
            # Offscreen AX cells can report zero-width or recycled text frames.
            top = Quartz.CGRectMake(bounds.origin.x, bounds.origin.y, bounds.size.width,
                                    min(bounds.size.height, viewport.size.height - 2))
            if (not Quartz.CGRectContainsRect(viewport, top)
                    or (window_id and not row.sender and Quartz.CGRectGetMidY(bounds) >= safe_midpoint)):
                if position is None:
                    continue
                # Reveal a viewport of adjacent rows together.
                top.size.height = viewport.size.height - 2
                target = AX.AXValueCreate(AX.kAXValueCGRectType, top)
                if not set_value(area, "MakeScreenRectVisible", target):
                    continue
                moved = True
                # The table scrolls before its recycled cells finish laying out their children.
                time.sleep(0.035)
                bounds = frame(element)
            details = read_visible_row(element, row, bounds, viewport, today, window_id)
            if retry_sender and (details is None or not (details.sender or details.side)):
                # WeCom can expose the text before laying out its bubble. Keep this
                # AXRow in view and accept only matching content with a stable frame.
                known = details or row
                confirmed = wait_for(
                    lambda: read_visible_row(element, known, frame(element), viewport, today, window_id,
                                             confirm_sender=True),
                    seconds=0.3,
                )
                details = confirmed or details
            if details is not None:
                rows[index] = details
                if anchor := day_for_label(details.time_label, today):
                    message_day = anchor[0]
    finally:
        if moved:
            set_value(bar, "Value", position)


def day_for_label(label, today):
    match = TIME_LABEL.match(label or "")
    if match is None:
        return None
    relative, year, month, day, clock = match.groups()
    if relative in ("今天", "昨天", "前天"):
        resolved = today - timedelta(days=("今天", "昨天", "前天").index(relative))
    elif relative:
        weekday = "一二三四五六日".index(relative[-1].replace("天", "日"))
        resolved = today - timedelta(days=(today.weekday() - weekday) % 7)
    elif not month:
        resolved = today
    else:
        try:
            resolved = date(int(year) if year else today.year, int(month), int(day))
            if not year and resolved > today:
                resolved = resolved.replace(year=resolved.year - 1)
        except ValueError:
            return None
    return resolved, clock


def compatible_times(left, right, today):
    if not left.time_label or not right.time_label or left.time_label == right.time_label:
        return True
    return day_for_label(left.time_label, today) == day_for_label(right.time_label, today)


def common_rows(older, newer):
    """The same AXRow references survive prepending in WeCom's cumulative table."""
    if not newer or newer[0] not in older:
        return 0
    suffix = older[older.index(newer[0]):]
    return len(suffix) if suffix == newer[:len(suffix)] else 0


def merge_older(older, newer, today):
    """Merge overlapping windows by order, retaining repeated messages."""
    left = [item.identity() for item in older]
    right = [item.identity() for item in newer]
    if not left:
        return None
    # A single row is enough only when both snapshots contain that row alone.
    minimum = 1 if len(left) == len(right) == 1 else 2
    for length in range(min(len(left), len(right)), minimum - 1, -1):
        if left[-length:] != right[:length]:
            continue
        overlap = []
        for old, new in zip(older[-length:], newer[:length]):
            if not compatible_times(old, new, today):
                break
            displays = [s for s in (old.display_text, new.display_text) if s]
            # Two fully rendered cards from the same sender can have different bodies.
            if len(displays) == 2 and all(s.startswith("[卡片]\n") for s in displays) and displays[0] != displays[1]:
                break
            display = max(displays, key=lambda s: len(s.replace(UNSUPPORTED, "")), default=None)
            base = new if new.checked or (not old.text and new.text) else old
            overlap.append(replace(base, time_label=old.time_label or new.time_label, side=base.side or new.side or old.side,
                                   display_text=base.display_text if base.checked else display))
        else:
            return older[:-length] + overlap + newer[length:]
    return None


def parse_recent_rows(elements, start_date, today, report=None):
    # A previously opened conversation may already have months of rows in memory.
    batches = []
    end = len(elements)
    while end:
        if report:
            report(f"正在从最新消息向前读取，已读 {len(elements) - end}/{len(elements)} 行")
        start = max(0, end - 64)
        batch = [parse_row(element) for element in elements[start:end]]
        batches.append(batch)
        end = start
        if any(anchor and anchor[0] < start_date for anchor in
               (day_for_label(row.time_label, today) for row in batch)):
            break
    return elements[end:], list(chain.from_iterable(reversed(batches)))


def read_history(name: str, start_date: date, end_date: date | None, *, kind: str, max_pages: int | None,
                 progress=False) -> dict:
    """Return AX-exposed message text, source labels and range verification."""
    if not name.strip() or name != name.strip():
        raise ValueError("请提供完整会话名称，且首尾不要带空格。")
    if start_date > (end_date or datetime.now(SHANGHAI).date()):
        raise ValueError("开始日期晚于结束日期（未传结束日期时为今天）。")
    application, app, window = connect()
    open_chat(application, app, window, name, kind)
    window_id = chat_window_id(application, window)

    next_report = 0

    def report(message):
        nonlocal next_report
        now = time.monotonic()
        if progress and now >= next_report:
            print(f"{name}｜{message}", file=sys.stderr, flush=True)
            next_report = now + 5

    last_position = None
    last_advance = time.monotonic()
    empty_since = None
    while True:
        controls = chat_controls(window, name, kind)
        if controls is None:
            raise HistoryError("会话窗口在读取过程中改变。")
        area, table, scrollbar = controls
        position = get(scrollbar, "Value")
        if position == 1.0 or get(scrollbar, "Enabled") is False:
            # Capture the newest snapshot, not the end of a potentially long backfill.
            checked_at = datetime.now(SHANGHAI)
            previous_elements = table_rows(table)
            if previous_elements:
                break
            # WeCom can expose the correct title before the first rows arrive.
            # Recheck both the conversation and scroll position as it settles.
            if empty_since is None:
                empty_since = time.monotonic()
            if time.monotonic() - empty_since < 1.5:
                time.sleep(0.15)
                continue
            native_rows = get(table, "Rows")
            row_count = get(table, "RowCount")
            if native_rows or row_count not in (None, 0) or (native_rows is None and row_count is None):
                raise HistoryError("无法确认企微消息表的行数。")
            break
        empty_since = None
        # Reopening a chat can restore an old viewport. Each jump may load one
        # more page towards the present, independently of the requested lookback.
        elements = table_rows(table)
        marker = (position, len(elements), elements[-1] if elements else None)
        now = time.monotonic()
        if marker != last_position:
            last_position, last_advance = marker, now
        elif now - last_advance >= 3:
            raise HistoryError("企微未继续向下加载，无法确认已滚到最新消息。")
        report(f"正在回到最新消息，窗口已加载 {len(elements)} 行")
        if not set_value(scrollbar, "Value", 1.0):
            if AX.AXUIElementPerformAction(area, "AXScrollDownByPage") != AX.kAXErrorSuccess:
                raise HistoryError("无法滚动到会话的最新消息。")
        time.sleep(0.15)

    def snapshot(previous_elements=None):
        controls = chat_controls(window, name, kind)
        if controls is None:
            raise HistoryError("会话窗口在读取过程中改变。")
        area, table, scrollbar = controls
        elements = table_rows(table)
        if elements == previous_elements:
            return None
        return area, scrollbar, elements

    today = checked_at.date()
    history_elements, rows = parse_recent_rows(previous_elements, start_date, today, report)
    read_row_details(area, scrollbar, history_elements, rows, start_date, end_date or today, today, report, window_id,
                     kind == "contact")
    status = "尚未确认起点"
    coverage_code = "partial"
    for page in count():
        oldest = min((anchor[0] for row in rows if (anchor := day_for_label(row.time_label, today))), default=None)
        report(f"已向前翻 {page} 页，累计 {len(rows)} 行，最早日期 {oldest or '待确认'}")
        if oldest and oldest < start_date:
            status = "已越过起点"
            coverage_code = "complete"
            break
        if page == max_pages:
            status = "达到翻页上限，起点未确认"
            break
        if not rows:
            status = "已核对会话，消息表持续为空，无法核实更早历史"
            coverage_code = "no_rows"
            break
        if not set_value(scrollbar, "Value", 0.0):
            if AX.AXUIElementPerformAction(area, "AXScrollUpByPage") != AX.kAXErrorSuccess:
                status = "企微未响应向上滚动，起点未确认"
                break
        updated = wait_for(lambda: snapshot(previous_elements), seconds=2)
        if updated is None:
            status = "未加载更早消息，起点未确认"
            if oldest:
                coverage_code = "history_boundary"
            break
        area, scrollbar, elements = updated
        overlap = common_rows(elements, history_elements)
        if overlap:
            # Native row references match in order. Keep their rendered content.
            added = [parse_row(element) for element in elements[:-overlap]]
            merged = added + rows
        else:
            # Some clients rebuild the AX rows. Verify overlap from message content.
            page_rows = [parse_row(element) for element in elements]
            merged = merge_older(page_rows, rows, today)
            if merged is None:
                status = "两次读取没有可验证的重叠，起点未确认"
                break
        read_row_details(area, scrollbar, elements, merged, start_date, end_date or today, today, None, window_id,
                         kind == "contact")
        if len(merged) == len(rows):
            rows = merged
            status = "未加载更早消息，起点未确认"
            if oldest:
                coverage_code = "history_boundary"
            break
        overlap = len(elements) + len(rows) - len(merged)
        history_elements = elements + history_elements[overlap:]
        previous_elements = elements
        rows = merged

    peer = None
    if kind == "contact":
        peer = re.sub(r"\s*[（(]\d{5,}[）)]$", "", name) or name
    result = []
    message_day = clock = None
    last_anchor = None
    for index, row in enumerate(rows):
        resolved = day_for_label(row.time_label, today)
        if resolved:
            message_day, clock = resolved
            if last_anchor is not None and message_day < last_anchor:
                raise HistoryError(f"客户端时间标签出现倒序（第 {index + 1} 行，{last_anchor} → {message_day}），"
                                   "无法可靠判断日期范围。")
            last_anchor = message_day
        if message_day is None or message_day < start_date or (end_date and message_day > end_date):
            continue
        sender = row.sender
        if row.side == "right":
            sender = "本人"
        elif row.side == "left" and not sender:
            sender = peer
        message = {
            "sender": sender,
            "time_label": row.time_label,
            "text": row.text,
            "quoted_text": row.quoted_text,
            "date": message_day.isoformat(),
            "time": clock,
            "time_inferred": resolved is None,
            "date_inferred": resolved is None,
        }
        # AX text may contain only the object replacement character for embedded content.
        if row.display_text:
            message["display_text"] = row.display_text
        if row.reaction_names:
            message["reaction_names"] = list(row.reaction_names)
        if not (row.text or "").replace(OBJECT, "").strip() and not (row.display_text or "").replace(UNSUPPORTED, "").strip():
            message["text_note"] = UNSUPPORTED
        result.append(message)
    return {
        kind: name, "start": start_date.isoformat(), "end": end_date.isoformat() if end_date else None,
        "checked_at": checked_at.isoformat(timespec="seconds"), "coverage_code": coverage_code,
        "complete": coverage_code == "complete", "coverage": status, "messages": result,
    }


def find_messages(history, text, context, limit):
    messages = history["messages"]
    needle = text.casefold()
    hits = {}
    for index, message in enumerate(messages):
        fields = []
        displayed = (message.get("display_text") or "").casefold().split(UNSUPPORTED)
        if needle in (message["text"] or "").casefold() or any(needle in part for part in displayed):
            fields.append("text")
        if any(needle in quote.casefold() for quote in message["quoted_text"]):
            fields.append("quoted_text")
        if fields:
            hits[index] = fields

    selected = list(hits)
    if limit is not None:
        selected = selected[-limit:]
    windows = []
    for index in selected:
        start = max(0, index - context)
        end = min(len(messages), index + context + 1)
        if windows and start <= windows[-1][1]:
            windows[-1] = windows[-1][0], end
        else:
            windows.append((start, end))

    selected = set(selected)
    excerpts = []
    for start, end in windows:
        excerpt = []
        for index in range(start, end):
            message = messages[index]
            if index in selected:
                message = {**message, "matched_in": hits[index]}
            excerpt.append(message)
        excerpts.append({"messages": excerpt})
    return {
        **{key: value for key, value in history.items() if key != "messages"},
        "query": text, "context": context, "matched": len(hits),
        "returned_matches": len(selected), "excerpts": excerpts,
    }


def transcript_block(message):
    date_label = date.fromisoformat(message["date"]).strftime("%m-%d")
    header = f"{message['sender'] or '未知发送人'} {date_label}"
    if message["time"]:
        header += " " + message["time"].zfill(5)
        if message["time_inferred"]:
            header += "（推断）"
    body = (message.get("display_text") or message["text"] or "").replace(OBJECT, UNSUPPORTED)
    lines = [header, body if body.strip() else UNSUPPORTED]
    for quote in message["quoted_text"]:
        lines.extend("> " + line for line in quote.replace(OBJECT, UNSUPPORTED).split("\n"))
    lines.extend("[表情回应] " + names for names in message.get("reaction_names", ()))
    return "\n".join(lines)


def transcript(result):
    if "messages" in result:
        sections = [result["messages"]]
        empty = "没有读到消息。"
    else:
        sections = [excerpt["messages"] for excerpt in result["excerpts"]]
        empty = "已读取的消息中没有匹配项。"
    blocks = ["\n\n".join(map(transcript_block, section)) for section in sections if section]
    content = "\n\n###########\n\n".join(blocks) or empty
    if not result["complete"]:
        content = f"[部分记录] {result['coverage']}\n\n{content}"
    return content


def daily_transcript(history):
    days = {}
    for message in history["messages"]:
        days.setdefault(message["date"], []).append(transcript_block(message))
    return {**{k: v for k, v in history.items() if k != "messages"}, "days": days}


def save_history(content: str, destination: str | Path) -> None:
    """Save a new local transcript or JSON file, keeping any existing file intact."""
    path = Path(destination).expanduser()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        print(content, file=file)


def iso_day(text):
    try:
        value = date.fromisoformat(text)
        if value.isoformat() == text:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("日期格式为 YYYY-MM-DD，例如 2026-11-23")


def positive_int(text):
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError("请输入正整数")
    return int(text)


def page_limit(text):
    return None if text == "all" else positive_int(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="默认输出 UTF-8 JSON。退出码 0 表示成功，1 为读取失败，2 为参数错误，3 为取得部分历史，4 为客户端不可用。")
    commands = parser.add_subparsers(dest="command", required=True)
    for command, summary, query_help in (
        ("groups", "浏览近期群聊或按群名搜索", "群名关键词"),
        ("contacts", "浏览近期单聊，或按工号、邮箱、邮箱前缀或姓名搜索联系人",
         "优先用工号或完整邮箱，也可用邮箱前缀（@ 前的账号）或姓名"),
    ):
        discovery = commands.add_parser(command, help=summary, description=summary)
        discovery.add_argument("--query", metavar="关键词", help=f"{query_help}。提供时搜索企微面板，省略时浏览已加载的会话侧栏")
        discovery.add_argument("--limit", type=positive_int, metavar="N", help="最多输出 N 项。浏览时取侧栏前 N 项，搜索时取面板匹配项的前 N 项")
    history = commands.add_parser("history", help="按上海日期读取群聊或单聊的消息原文")
    find = commands.add_parser("find", help="搜索消息正文和引用，返回命中及前后原文")
    for command in (history, find):
        target = command.add_mutually_exclusive_group(required=True)
        target.add_argument("--group", metavar="群名", help="企微显示的完整群名")
        target.add_argument("--contact", metavar="联系人", help="企微显示的完整联系人名称，保留括号和编号")
        command.add_argument("--start", type=iso_day, required=True, metavar="YYYY-MM-DD", help="开始日期，含当天")
        command.add_argument("--end", type=iso_day, metavar="YYYY-MM-DD", help="结束日期，含当天。省略时读到最新消息")
        formats = ("json", "text", "daily-text") if command is history else ("json", "text")
        format_help = "输出格式，默认 json。text 按发送人、时间和正文分段"
        if command is history:
            format_help += "。daily-text 返回含日期、逐条 text 原文和读取状态的 JSON，供按天归档"
        command.add_argument("--format", choices=formats, default="json", help=format_help)
        command.add_argument("--output", metavar="FILE", help="将指定格式的结果写入新文件，默认写到标准输出")
        command.add_argument("--max-pages", type=page_limit, default=80, metavar="N|all",
                             help="最多向前加载多少页，默认 80。all 持续向前读取，直到越过起点或无法验证下一页")
        command.add_argument("--progress", action="store_true", help="向标准错误输出翻页进度和最早日期")
    find.add_argument("--text", required=True, metavar="关键词", help="不区分大小写的字面匹配")
    find.add_argument("--context", type=int, default=2, metavar="N", help="每个命中前后各保留几条，默认 2，可设为 0")
    find.add_argument("--limit", type=positive_int, metavar="N", help="只返回最近 N 条命中及其上下文")
    args = parser.parse_args()
    listing = args.command in ("groups", "contacts")
    if listing and args.query is not None and not args.query.strip():
        parser.error("--query 不能为空")
    if args.command == "find" and (not args.text.strip() or args.context < 0):
        parser.error("--text 不能为空，--context 必须大于等于零")
    try:
        # The repository and installed copies navigate the same user's WeCom window.
        cache = Path.home() / "Library" / "Caches" / "wecom-local"
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (cache / "ui.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if listing:
                kind = "group" if args.command == "groups" else "contact"
                result = list_chats(kind, args.query.strip() if args.query else None, args.limit)
            else:
                kind = "group" if args.group is not None else "contact"
                result = read_history(getattr(args, kind), args.start, args.end, kind=kind,
                                      max_pages=args.max_pages, progress=args.progress)
        if args.command == "find":
            result = find_messages(result, args.text, args.context, args.limit)
        if not listing and args.format == "text":
            output = transcript(result)
        elif not listing and args.format == "daily-text":
            output = json.dumps(daily_transcript(result), ensure_ascii=False)
        else:
            output = json.dumps(result, ensure_ascii=False, indent=2)
        if not listing and args.output:
            save_history(output, args.output)
            if args.command == "history":
                result["message_count"] = len(result.pop("messages"))
            else:
                result.pop("excerpts")
            result["output"] = str(Path(args.output).expanduser().resolve())
            output = json.dumps(result, ensure_ascii=False, indent=2)
        print(output)
        return 3 if result.get("complete") is False else 0
    except ValueError as exc:
        parser.error(str(exc))
    except (HistoryError, OSError) as exc:
        # The archive consumes daily-text as JSON, while progress remains on stderr.
        stream = sys.stdout if args.command == "history" and args.format == "daily-text" else sys.stderr
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=stream)
        return 4 if isinstance(exc, ClientUnavailable) else 1


if __name__ == "__main__":
    sys.exit(main())
