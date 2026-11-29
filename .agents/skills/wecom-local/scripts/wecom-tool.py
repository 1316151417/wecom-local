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
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import ApplicationServices as AX
import Quartz
from AppKit import NSRunningApplication


BUNDLE_ID = "com.tencent.WeWorkMac"
SEARCH_SECTIONS = {"group": ("群聊",), "contact": ("联系人", "外部联系人")}
SHANGHAI = ZoneInfo("Asia/Shanghai")
TIME_LABEL = re.compile(
    r"^(?:(星期[一二三四五六日天]|今天|昨天|前天)\s+"
    r"|(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})日?\s+)?"
    r"(\d{1,2}:\d{2})(?=\s|$)"
)


class HistoryError(RuntimeError):
    """The app could not be navigated or its message list identified."""


@dataclass(frozen=True)
class Row:
    sender: str | None
    time_label: str | None
    text: str | None
    quoted_text: list[str]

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
    if not AX.AXIsProcessTrusted():
        raise HistoryError("运行脚本的应用没有 macOS 辅助功能权限。")
    processes = NSRunningApplication.runningApplicationsWithBundleIdentifier_(BUNDLE_ID)
    if len(processes) != 1:
        raise HistoryError("请启动一个已登录的 Mac 企业微信客户端。")
    application = processes[0]
    # An already running WeCom can have no AX window until it receives a reopen event.
    try:
        subprocess.run(["/usr/bin/open", "-b", BUNDLE_ID], check=True, capture_output=True, timeout=5)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise HistoryError("macOS 未能唤起企业微信。请从程序坞打开企微「消息」窗口后重试。") from exc
    app = AX.AXUIElementCreateApplication(application.processIdentifier())
    window = wait_for(lambda: restore_main_window(app), seconds=6)
    if window is None:
        count = len(get(app, "Windows") or ())
        raise HistoryError(f"已唤起企业微信，辅助功能返回 {count} 个窗口，仍无法定位可用的主窗口。请在企微显示「消息」页面后重试。")
    AX.AXUIElementPerformAction(window, "AXRaise")
    return application, app, window


def conversation_panel(window):
    for panel in walk(window):
        if role(panel) == "AXSplitGroup" and any(
            role(item) == "AXButton" and get(item, "Help") == "发起群聊" for item in children(panel)
        ):
            return panel
    raise HistoryError("找不到会话列表，请先打开企微的「消息」页面。")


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
            # WeCom 5.0.9 reports both bars as vertical.
            bars = [item for item in area_items if role(item) == "AXScrollBar"]
            if table is not None and len(bars) == 2:
                return area, table, bars[0]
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
    if get(search, "Value"):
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
    if matches is None or get(search, "Value") != query:
        raise HistoryError("未能确认企微搜索结果，请检查「消息」页面。")
    return search, matches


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
        entries = [{"name": name} for name, _ in matches]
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
    search, matches = search_chats(app, window, name, kind)
    if not any(label == name for label, _ in matches):
        raise HistoryError("企微搜索中没有找到名称和类型都匹配的会话。")

    def exact_row():
        if get(search, "Value") != name:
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


def parse_row(row):
    sender = time_label = None
    bodies = []
    for element in row_contents(row):
        kind = role(element)
        value = get(element, "Value")
        if kind == "AXButton" and sender is None and not bodies:
            title = get(element, "Title")
            if title and title != "按钮":
                sender = re.sub(r"\s*\(\d{5,}\)$", "", title)
        if not bodies and kind in ("AXStaticText", "AXText") and isinstance(value, str):
            time_label = time_label or TIME_LABEL.match(value.strip())
        if kind == "AXTextArea" and isinstance(value, str) and value:
            bodies.append(value)

    # The client's quote layout places the quoted body before the new message.
    return Row(sender, time_label[0] if time_label else None, bodies[-1] if bodies else None, bodies[:-1])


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


def merge_older(older, newer):
    """Merge overlapping windows by order, retaining repeated messages."""
    left = [item.identity() for item in older]
    right = [item.identity() for item in newer]
    if not left:
        return None
    for length in range(min(len(left), len(right)), 1, -1):
        if left[-length:] == right[:length]:
            overlap = [
                old if old.time_label else new
                for old, new in zip(older[-length:], newer[:length])
            ]
            return older[:-length] + overlap + newer[length:]
    # A cumulative table may finish at the same latest message as the last read.
    if left == right:
        return older
    return None


def read_history(name: str, start_date: date, end_date: date | None, *, kind: str, max_pages: int) -> dict:
    """Return AX-exposed message text, source labels and range verification."""
    if not name.strip() or name != name.strip():
        raise ValueError("请提供完整会话名称，且首尾不要带空格。")
    if start_date > (end_date or datetime.now(SHANGHAI).date()):
        raise ValueError("开始日期晚于结束日期（未传结束日期时为今天）。")
    application, app, window = connect()
    open_chat(application, app, window, name, kind)

    for _ in range(max_pages + 1):
        controls = chat_controls(window, name, kind)
        if controls is None:
            raise HistoryError("会话窗口在读取过程中改变。")
        area, _, bar = controls
        if get(bar, "Value") == 1.0 or get(bar, "Enabled") is False:
            break
        if not set_value(bar, "Value", 1.0):
            if AX.AXUIElementPerformAction(area, "AXScrollDownByPage") != AX.kAXErrorSuccess:
                raise HistoryError("无法滚动到会话的最新消息。")
        time.sleep(0.6)
    else:
        raise HistoryError("达到翻页上限，无法确认会话已滚到最新消息。")

    def snapshot():
        controls = chat_controls(window, name, kind)
        if controls is None:
            raise HistoryError("会话窗口在读取过程中改变。")
        area, table, scrollbar = controls
        return area, scrollbar, [parse_row(row) for row in table_rows(table)]

    area, scrollbar, rows = snapshot()
    previous_snapshot = rows
    today = datetime.now(SHANGHAI).date()
    status = "尚未确认起点"
    for _ in range(max_pages + 1):
        anchors = [day_for_label(row.time_label, today) for row in rows if row.time_label]
        if any(anchor is not None and anchor[0] < start_date for anchor in anchors):
            status = "已越过起点"
            break
        if _ == max_pages:
            status = "达到翻页上限，起点未确认"
            break
        if not rows:
            status = "企微未提供可读消息行"
            break
        if not set_value(scrollbar, "Value", 0.0):
            if AX.AXUIElementPerformAction(area, "AXScrollUpByPage") != AX.kAXErrorSuccess:
                status = "企微未响应向上滚动，起点未确认"
                break
        time.sleep(0.35)

        def changed_snapshot():
            observed = snapshot()
            return observed if observed[2] != previous_snapshot else None

        updated = wait_for(changed_snapshot, seconds=2)
        if updated is None:
            status = "未加载更早消息，起点未确认"
            break
        area, scrollbar, newer_snapshot = updated
        merged = merge_older(newer_snapshot, rows)
        if merged is None:
            status = "两次读取没有可验证的重叠，起点未确认"
            break
        if merged == rows:
            status = "未加载更早消息，起点未确认"
            break
        previous_snapshot = newer_snapshot
        rows = merged

    result = []
    message_day = None
    last_anchor = None
    for row in rows:
        resolved = day_for_label(row.time_label, today)
        if resolved:
            message_day, clock = resolved
            if last_anchor is not None and message_day < last_anchor:
                raise HistoryError("客户端时间标签出现倒序，无法可靠判断日期范围。")
            last_anchor = message_day
        if message_day is None or message_day < start_date or (end_date and message_day > end_date):
            continue
        result.append(
            {
                **asdict(row),
                "date": message_day.isoformat(),
                "time": clock if resolved else None,
                "date_inferred": resolved is None,
            }
        )
    return {
        kind: name, "start": start_date.isoformat(), "end": end_date.isoformat() if end_date else None,
        "complete": status == "已越过起点", "coverage": status, "messages": result,
    }


def find_messages(history, text, context, limit):
    messages = history["messages"]
    needle = text.casefold()
    hits = {}
    for index, message in enumerate(messages):
        fields = []
        if needle in (message["text"] or "").casefold():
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


def save_history(result: dict, destination: str | Path) -> None:
    """Save a new local JSON file, keeping any existing file intact."""
    path = Path(destination).expanduser()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, indent=2)
        file.write("\n")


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


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="输出 UTF-8 JSON。退出码 0 表示成功，1 为读取失败，2 为参数错误，3 为取得部分历史。")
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
        command.add_argument("--output", metavar="FILE", help="将结果写入新 JSON 文件，默认写到标准输出")
        command.add_argument("--max-pages", type=positive_int, default=80, metavar="N", help="最多向前加载多少页，默认 80")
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
        # Concurrent invocations share one UI. Serialize their navigation without a lock file.
        with open(__file__, "rb") as script:
            fcntl.flock(script, fcntl.LOCK_EX)
            if listing:
                kind = "group" if args.command == "groups" else "contact"
                result = list_chats(kind, args.query.strip() if args.query else None, args.limit)
            else:
                kind = "group" if args.group is not None else "contact"
                result = read_history(getattr(args, kind), args.start, args.end, kind=kind, max_pages=args.max_pages)
        if args.command == "find":
            result = find_messages(result, args.text, args.context, args.limit)
        if not listing and args.output:
            save_history(result, args.output)
            if args.command == "history":
                result["message_count"] = len(result.pop("messages"))
            else:
                result.pop("excerpts")
            result["output"] = str(Path(args.output).expanduser().resolve())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3 if result.get("complete") is False else 0
    except ValueError as exc:
        parser.error(str(exc))
    except (HistoryError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
