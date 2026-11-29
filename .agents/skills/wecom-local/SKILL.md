---
name: wecom-local
description: 在 Mac 企业微信（企微）中查找群聊或单聊，按日期读取、导出聊天原文，或按关键词检索消息及上下文。
---

# 企微聊天记录

从本文件所在目录执行 [scripts/wecom-tool.py](scripts/wecom-tool.py)。脚本用 `uv` 启动，自行唤起已登录的企微「消息」窗口。参数见子命令的 `--help`。

## 定位会话

已知完整显示名可直接读取。找联系人用 `contacts --query "$keyword"`，优先用工号或完整邮箱，也可用邮箱前缀（`@` 前的账号）或姓名。找群用 `groups --query "$keyword"`。

浏览近期单聊用 `contacts --limit 10`，按侧栏顺序取前 10 项。搜索时也可加 `--limit 10`，从企微搜索面板的匹配项中最多返回 10 项。`matched` 是当前侧栏或面板截取前的条数。

把选中结果的 `name` 原样传给 `--group` 或 `--contact`，保留联系人名称中的编号。多个候选符合描述时让用户选。若完整显示名也相同，请用户先在企微打开目标会话。

## 读取与检索

- 查某句话或某个关键词，用 `./scripts/wecom-tool.py find --contact "$name" --start "$start" --text "$keyword"`。在群里查时换用 `--group`。默认返回命中前后各两条，重叠片段合并。用户问“上次”时加 `--limit 1`。片段中 `matched_in` 标明命中正文还是引用。
- 通读或总结用 `./scripts/wecom-tool.py history --group "$name" --start "$start"`，单聊换用 `--contact`。直接使用标准输出的 JSON。用户要求导出时，用 `--output` 指定尚不存在的文件。

两种读取都按上海日期（`YYYY-MM-DD`）限定范围。缺少起点时询问开始日期。用户指定结束日期时传 `--end`，起止日期都含当天。省略结束日期则读到最新一条。

`complete: false`（退出码 3）表示只读到了部分记录，用 `coverage` 说明范围。只有完整检索且 `matched` 为零，才可报告该时段可读文字中没有命中。保留消息原文，`text` 为空表示客户端未提供可读正文，`sender` 为空表示发言人未知。引用时间时保留企微显示的时分，`time` 为空的消息只标日期。
