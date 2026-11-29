---
name: wecom-local
description: 在 Mac 企业微信（企微）中列出或搜索群聊，按日期读取或导出用户参与的群聊消息原文。
---

# 企微群聊

从本文件所在目录执行 [scripts/wecom-tool.py](scripts/wecom-tool.py)。脚本用 `uv` 启动，自行唤起已登录的企微「消息」窗口。参数见对应子命令的 `--help`，运行错误与恢复操作见标准错误。

## 找群

- 列近期群聊用 `./scripts/wecom-tool.py groups`。结果覆盖「群聊」侧栏已加载的会话，折叠聊天里的群可再按名称搜索。
- 知道部分群名用 `./scripts/wecom-tool.py groups --query "$keyword"`。用返回的 `groups[].name` 读取记录。多个候选都符合描述时，列出完整群名让用户选。遇到同名群，请用户在企微打开目标群后再读。

## 读原文

已有完整群名时，直接执行 `./scripts/wecom-tool.py history --group "$group" --start "$start"`。日期按上海时区换算成 `YYYY-MM-DD`，缺少起点时询问开始日期。用户指定结束日期时传 `--end`，起止日期都含当天。省略 `--end` 时读到最新一条。

查阅和总结直接使用标准输出 JSON 中的 `messages`。脚本在读取时核对群标题和群聊消息区。仅在用户要求导出文件时传 `--output`，指定一个尚不存在的文件。

检查返回的 `complete`。为 `true` 且消息数为零，才可报告该时段没有消息。为 `false`（退出码 3）时，按部分记录处理，并用 `coverage` 说明原因。引用消息时保留 `text` 原文。该字段为空表示该行没有可读取的正文。
