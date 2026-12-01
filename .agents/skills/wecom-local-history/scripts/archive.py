#!/usr/bin/env python3
"""同步和定位按上海日期保存的企微聊天档案。"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


DAY = timedelta(days=1)
ROOT = Path.home() / ".wecom-local" / "history"
KINDS = {"group": "groups", "contact": "contacts"}


def read_wecom(*args):
    locations = [p.parents[2] / "wecom-local" for p in (Path(__file__).absolute(), Path(__file__).resolve())]
    locations.append(Path.home() / ".agents/skills/wecom-local")
    for location in locations:
        script = location / "scripts/wecom-tool.py"
        if script.is_file():
            break
    else:
        raise ValueError("同步需要配套安装 wecom-local skill。")
    command = [str(script), *args]
    if args[0] == "history":
        command.extend(("--progress", "--max-pages", "all"))
    call = subprocess.run(command, text=True, stdout=subprocess.PIPE)
    if call.returncode not in (0, 3):
        raise ValueError(f"wecom-local 退出码 {call.returncode}")
    result = json.loads(call.stdout)
    if call.returncode == 3 and result.get("complete") is not False:
        raise ValueError("wecom-local 返回了不一致的读取状态。")
    return result


def atomic_write(path, content):
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def save_state(folder, state):
    manifest = dict(state)
    days = manifest.pop("days")
    summary = coverage(folder, state, sorted(days))
    manifest.update(synced_ranges=summary["synced_ranges"], provisional=summary["provisional"], days=days)
    atomic_write(folder / "_sync.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")


def folder_name(name):
    # Preserve readable names, escaping path separators and the escape character itself.
    safe = "".join(f"%{ord(c):02X}" if c in "/%:" or ord(c) < 32 else c for c in name)
    if safe.startswith("."):
        safe = "%2E" + safe[1:]
    if len(safe.encode()) > 220:
        safe = safe.encode()[:200].decode(errors="ignore") + "~" + hashlib.sha256(name.encode()).hexdigest()[:16]
    return safe


def employee_id(display_name):
    match = re.search(r"[（(]([0-9]+)[）)]$", display_name)
    return match[1] if match else None


def aliases(name, query):
    values = {name, query}
    number = employee_id(name)
    if number:
        values.add(number)
    short = re.split(r"[（(]", name, maxsplit=1)[0].strip()
    if short:
        values.add(short)
    if re.fullmatch(r"[^@\s]+@[^@\s]+", query):
        values.add(query.split("@", 1)[0])
    return values


def archives(parent):
    return [(p.parent, json.loads(p.read_text(encoding="utf-8"))) for p in sorted(parent.glob("*/_sync.json"))]


def select_archive(entries, kind, query):
    def key(value):
        value = unicodedata.normalize("NFC", value)
        return value if kind == "group" else value.casefold()

    result = [(folder, state) for folder, state in entries
              if key(query) in {key(alias) for alias in state["aliases"]}]
    if len(result) > 1:
        raise ValueError("有多个本地档案匹配，请指定工号或完整显示名：" + "、".join(s["name"] for _, s in result))
    return result[0] if result else (None, None)


def resolve_contact(read, query):
    matches = read("contacts", "--query=" + query)["contacts"]
    exact = [item for item in matches if item["name"] == query or employee_id(item["name"]) == query
             or query.casefold() in {email.casefold() for email in item.get("emails", [])}]
    candidates = exact or matches
    if len(candidates) != 1:
        raise ValueError("请用 wecom-local 确认唯一联系人：" + ("、".join(item["name"] for item in candidates) or "没有匹配项"))
    return candidates[0]


def allocate_folder(parent, key):
    path = parent / folder_name(key)
    if path.exists():
        # Case-insensitive volumes and existing unmanaged directories may occupy this spelling.
        path = path.with_name(path.name + "~" + hashlib.sha256(key.encode()).hexdigest()[:12])
    path.mkdir(mode=0o700, parents=True)
    return path


def date_span(start, end):
    return [(start + DAY * i).isoformat() for i in range((end - start).days + 1)]


def ranges(days):
    result = []
    for day in days:
        if result and date.fromisoformat(day) - date.fromisoformat(result[-1][1]) == DAY:
            result[-1][1] = day
        else:
            result.append([day, day])
    return result


def window(start, end, state, today, *, resume=False):
    if start is None:
        if state is None:
            raise ValueError("首次同步请提供 --start YYYY-MM-DD。")
        start = date.fromisoformat(state["since"])
    end = end or today
    if start > end or end > today:
        raise ValueError("请使用起点不晚于终点、终点不晚于上海今天的日期范围。")
    if resume:
        latest = max(state["days"], default=None)
        if latest is None:
            raise ValueError("档案尚无成功同步的日期，请提供 --start YYYY-MM-DD。")
        start = date.fromisoformat(latest)
    return date_span(start, end)


def coverage(folder, state, days):
    files, synced, missing, empty, provisional = [], [], [], [], {}
    for day in days:
        record = state["days"].get(day)
        path = folder / (day + ".txt")
        if record is None or (record["count"] and not path.is_file()):
            missing.append(day)
            continue
        if record["count"]:
            files.append(str(path))
        else:
            empty.append(day)
        if record["sealed"]:
            synced.append(day)
        else:
            provisional[day] = record["as_of"]
    return {"synced_ranges": ranges(synced), "live_ranges": ranges(sorted([*missing, *provisional])),
            "files": files, "missing": ranges(missing), "empty": ranges(empty), "provisional": provisional}


def read_days(read, kind, name, span):
    first, last = span[0], span[-1]
    history = read("history", "--" + kind + "=" + name, "--start", first, "--end", last, "--format", "daily-text")
    if (history.get(kind), history.get("start"), history.get("end")) != (name, first, last):
        raise ValueError("读取结果的会话或日期范围与同步请求不一致。")
    if history.get("complete") is False:
        return None, history["coverage"]
    batches = history.get("days")
    if history.get("complete") is not True or not isinstance(batches, dict):
        raise ValueError("无法确认读取完整性，请将 wecom-local 和 wecom-local-history 更新到配套版本。")
    if not set(batches).issubset(span) or not all(
        isinstance(blocks, list) and all(isinstance(text, str) and text for text in blocks)
        for blocks in batches.values()
    ):
        raise ValueError("每日原文格式或日期超出预期。")
    return batches, None


def sync(root, kind, query, start, end, now, read=read_wecom, confirmed_aliases=(), *, full=False, force=False):
    if full and (start is not None or end is not None):
        raise ValueError("--full 使用档案最早请求日至今天的范围，不能与 --start 或 --end 合用。")
    today = now.date()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep lookup, alias registration and checkpoint updates consistent across sync processes.
    with (root / ".sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        parent = root / KINDS[kind]
        entries = archives(parent)
        folder, state = select_archive(entries, kind, query)
        name = state["name"] if state else query
        emails = []
        if state is None and kind == "contact":
            if not entries and start is None:
                raise ValueError("首次同步请提供 --start YYYY-MM-DD。")
            contact = resolve_contact(read, query)
            name = contact["name"]
            emails = contact.get("emails", [])
            # Reattach a newly resolved alias only to a verified identity.
            number = employee_id(name)
            for existing_folder, existing in entries:
                if existing["name"] == name or (number and employee_id(existing["name"]) == number):
                    folder, state = existing_folder, existing
                    break
        days = window(start, end, state, today, resume=start is None and not full)
        if state is None:
            state = {"name": name, "aliases": [], "since": days[0], "days": {}}
        state["name"] = name
        verified = aliases(name, query) if kind == "contact" else {name}
        for email in emails:
            verified.update(aliases(name, email))
        for alias in confirmed_aliases:
            alias = alias.strip()
            if kind != "contact" or not alias:
                raise ValueError("--alias 只接受已确认属于该联系人的非空标识。")
            other, _ = select_archive(entries, kind, alias)
            if other is not None and other != folder:
                raise ValueError(f"别名 {alias} 已关联其他联系人。")
            verified.update(aliases(name, alias))
        state["aliases"] = sorted(set(state["aliases"]) | verified)
        if start is not None:
            state["since"] = min(state["since"], start.isoformat())

        spans = ranges(days) if force or folder is None else coverage(folder, state, days)["live_ranges"]
        refreshed, retry = [], []
        count = 0
        for first, last in spans:
            span = date_span(date.fromisoformat(first), date.fromisoformat(last))
            batches, reason = read_days(read, kind, name, span)
            if folder is None:
                key = (employee_id(name) or name) if kind == "contact" else name
                folder = allocate_folder(parent, key)
                save_state(folder, state)
            if batches is None:
                retry.append({"start": first, "end": last, "reason": reason})
                continue
            # A crash between replacing day files and saving the new counts must
            # leave a detectable gap instead of a sealed day with a stale count.
            changed_counts = {day for day in span if day in state["days"]
                              and state["days"][day]["count"] != len(batches.get(day, []))}
            if changed_counts:
                checkpoint = {day: record for day, record in state["days"].items() if day not in changed_counts}
                save_state(folder, {**state, "days": checkpoint})
            for day in span:
                blocks = batches.get(day, [])
                path = folder / (day + ".txt")
                if blocks:
                    atomic_write(path, "\n\n".join(blocks) + "\n")
                else:
                    path.unlink(missing_ok=True)
                state["days"][day] = {"count": len(blocks), "sealed": day < today.isoformat(), "as_of": now.isoformat(timespec="seconds")}
                count += len(blocks)
            save_state(folder, state)
            refreshed.append([first, last])
        if retry or not spans:
            save_state(folder, state)
        return {"folder": str(folder), "refreshed": refreshed, "messages_written": count, "retry": retry}


def lookup(root, kind, query, start, end, today):
    lock_path = root / ".sync.lock"
    reader_lock = lock_path.open("rb") if lock_path.exists() else nullcontext()
    with reader_lock as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_SH)
        folder, state = select_archive(archives(root / KINDS[kind]), kind, query)
        if state is not None:
            days = window(start, end, state, today)
            return {"archived": True, "name": state["name"], "folder": str(folder), "start": days[0], "end": days[-1],
                    **coverage(folder, state, days)}
    result = {"archived": False, "query": query, "synced_ranges": []}
    if start is not None:
        days = window(start, end, None, today)
        result["missing"] = result["live_ranges"] = [[days[0], days[-1]]]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode, help_text in (("sync", "默认增量更新，可指定日期区间或全量补缺"),
                            ("lookup", "只读本地，列出文件与日期覆盖范围")):
        cmd = sub.add_parser(mode, help=help_text, description=help_text)
        target = cmd.add_mutually_exclusive_group(required=True)
        target.add_argument("--group", help="完整群名")
        target.add_argument("--contact", help="姓名、工号、邮箱前缀或完整邮箱")
        start_help = ("区间更新的起点，含当天。首次建档必填。默认增量从最近成功归档的日期续更"
                      if mode == "sync" else "含当天，已有档案默认从最早请求日查询")
        cmd.add_argument("--start", type=date.fromisoformat, metavar="YYYY-MM-DD", help=start_help)
        cmd.add_argument("--end", type=date.fromisoformat, metavar="YYYY-MM-DD", help="含当天，默认上海今天")
        if mode == "sync":
            cmd.add_argument("--full", action="store_true",
                             help="全量补缺，从档案最早请求日至今天检查缺口和未封存日期，与日期参数互斥")
            cmd.add_argument("--force", action="store_true",
                             help="强制重读所选范围内的每一天，包括已封存日期。可用于增量、区间或全量")
            cmd.add_argument("--alias", action="append", default=[], help="同时登记用户已确认的联系人别名，可重复")
    args = parser.parse_args()
    kind = "group" if args.group is not None else "contact"
    query = getattr(args, kind).strip()
    if not query:
        parser.error("会话名不能为空。")
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    try:
        if args.mode == "sync":
            result = sync(ROOT, kind, query, args.start, args.end, now, confirmed_aliases=args.alias,
                          full=args.full, force=args.force)
        else:
            result = lookup(ROOT, kind, query, args.start, args.end, now.date())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3 if result.get("retry") else 0
    except (ValueError, OSError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
