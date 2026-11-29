---
name: wecom-local
description: 在 Mac 企业微信客户端查找群聊或单聊，实时读取、导出聊天原文，或检索关键词及上下文。
---

# 企微聊天记录

从本文件所在目录执行 [scripts/wecom-tool.py](scripts/wecom-tool.py)。脚本用 `uv` 启动，自行唤起已登录的企微「消息」窗口。参数见子命令的 `--help`。

## 定位会话

已知完整显示名可直接读取。找联系人用 `contacts --query "$keyword"`，优先用工号或完整邮箱，也可用邮箱前缀（`@` 前的账号）或姓名。找群用 `groups --query "$keyword"`。

浏览近期单聊用 `contacts --limit 10`，按侧栏顺序取前 10 项。搜索时也可加 `--limit 10`，从企微搜索面板的匹配项中最多返回 10 项。`matched` 是当前侧栏或面板截取前的条数。

把选中结果的 `name` 原样传给 `--group` 或 `--contact`，保留联系人名称中的编号。多个候选符合描述时让用户选。若完整显示名也相同，请用户先在企微打开目标会话。

## 读取与检索

已安装 `wecom-local-file` 时，常规历史检索先由它按日期判断本地覆盖。用户指定实时读取，或由 `wecom-local-file` 转来待查日期时，直接读取客户端。

- 查某句话或某个关键词，用 `./scripts/wecom-tool.py find --contact "$name" --start "$start" --text "$keyword"`。在群里查时换用 `--group`。默认返回命中前后各两条，重叠片段合并。用户问“上次”时加 `--limit 1`。片段中 `matched_in` 标明命中正文还是引用。
- 通读或总结用 `./scripts/wecom-tool.py history --group "$name" --start "$start"`，单聊换用 `--contact`。默认直接使用标准输出的 JSON。用户要可复制的聊天实录时，给 `history` 或 `find` 加 `--format text`。需要保存时，用 `--output` 指定新文件，文件内容采用所选格式。

两种读取都按上海日期（`YYYY-MM-DD`）限定范围。缺少起点时询问开始日期。用户指定结束日期时传 `--end`，起止日期都含当天。省略结束日期则读到最新一条。

`complete: false`（退出码 3）表示只读到了部分记录，用 `coverage` 说明范围。只有完整检索且 `matched` 为零，才可报告该时段可读文字中没有命中。`display_text` 存在时包含组件的展示文字。客户端提供明确标签时保留标签和可读标题，无法识别的组件显示为 `[不支持展示的内容]`。整条没有可读正文时，`text_note` 也使用这一提示。

有 `display_text` 时优先用它展示原文，包括图文的排列、会议和日程字段、文件名及链接。脚本按日期将消息滚入可见区域读取。“详情页面”等文字单独出现时，表示只读到了链接名称。连续图片可能共用一个占位符，图片内的文字需要看原图。

`sender` 为“本人”表示自己的右侧消息气泡，“系统”表示已识别的居中通知，为空表示发言人未知。`reaction_names` 是企微显示的表情回应人。`time_inferred: true` 表示 `time` 沿用了前面最近的时间标签，引用时注明“推断”。`time_label` 保留该条消息自己的原始标签。
