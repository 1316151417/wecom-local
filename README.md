# wecom-local

macOS 上的企业微信聊天记录工具，支持按日期读取单聊和群聊、按关键词查找原文及上下文，也可将指定会话按天同步到本地，供后续离线检索。

- **高效检索** · 通过 macOS 辅助功能直接读取文本，省去视觉型 Computer Use 逐屏截图识别的步骤。关键词搜索在本机完成，只返回命中消息及上下文。
- **安全与合规** · 沿用已登录账号的会话权限，只读取企微界面可见的消息，无需数据库密钥。可按会话和日期限定交给 AI 或导出的内容，便于遵循组织的数据使用规定。

## 安装

1. 在 Mac 上登录企业微信，安装 Node.js（提供 `npx`）和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。
2. 在「系统设置 → 隐私与安全性 → 辅助功能」中，为运行脚本的应用或终端开启权限。
3. 在终端运行以下命令，按提示选择要安装此 skill 的 agent。

```sh
npx skills add 1316151417/wecom-local --skill wecom-local -g
```

需要复用聊天记录时，加装本地归档 skill。两个 skill 请选择同一个 agent。

```sh
npx skills add 1316151417/wecom-local --skill wecom-local-history -g
```

## 使用

在安装了此 skill 的 agent 中直接提问。

> 查一下「项目群」本周最后一次提到“回滚”的消息，带上前后各两条原文。

安装 `wecom-local-history` 后，普通检索在后台读取本地档案。需要从企微补查时，会先说明缺少哪些日期，征得同意后再操作客户端。要保存记录，可以说“把「项目群」11 月 23 日到 27 日的消息同步到本地”。每个会话的每日文本和同步状态文件 `_sync.json` 都在 `~/.wecom-local/history/` 的 `groups/` 或 `contacts/` 下。

也可以从仓库根目录运行脚本。

```sh
cd .agents/skills/wecom-local
./scripts/wecom-tool.py contacts --limit 10
./scripts/wecom-tool.py find --group '项目群' --start 2026-11-23 --text '回滚' --limit 1
```

`history` 和 `find` 默认返回 JSON。加 `--format text` 可按“发送人、时间、换行正文”的格式显示聊天记录，加 `--output 聊天记录.txt` 可保存为新文件。

## 查看同步进度和批量更新

在仓库根目录运行。第一条命令只查本地，第二条会操作企微窗口，逐个更新所有已建档的群聊和单聊。

```sh
.agents/skills/wecom-local-history/scripts/archive.py status
.agents/skills/wecom-local-history/scripts/archive.py sync --all
```

例如，最后一条消息在 10 月 10 日，12 月 14 日 21:00 查到最新且没有新消息，`last_message_date` 仍是 10 月 10 日，`synced_through` 会推进到 12 月 14 日 21:00。更早的缺口看 `missing`。当天再次更新会重读当天，`message_count_delta` 表示档案条数净变化。

若客户端消息表持续为空，工具会记录 `last_checked_at`，保留已有记录和已核实的截止时间，本轮不再尝试。若只能确认最早可见日期之后的记录，首日原文会单独保存在 `earliest-unverified-日期.json`，可通过 `lookup` 的 `partial_files` 查找。详见[本地归档说明](.agents/skills/wecom-local-history/SKILL.md)。
