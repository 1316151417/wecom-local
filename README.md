# wecom-local

在 Mac 上，让 Codex 帮你查自己参与的企业微信单聊和群聊。例如，问一句“项目群上次怎么说回滚条件的？”，就能拿到命中的消息和前后原文。工具使用你已登录的企业微信客户端，也可以作为独立脚本运行。

## 工作方式

**检索效率。** 相比逐屏截图、由模型识别文字并决定下一步的 Computer Use，`wecom-local` 通过 macOS 辅助功能直接定位会话和消息列表，用脚本连续翻页，在本机筛选原文。查最近一次命中时，`find --limit 1 --context 2` 最多向 Codex 返回 5 条消息。读取较早的记录仍需等待企微加载历史。

**权限与合规。** 脚本沿用手动查消息的流程，在企微里搜索联系人或群、打开会话并翻页。与提取密钥、解密本地数据库的做法相比，这条路径直接读取客户端向当前账号展示的内容。查询默认通过标准输出返回 JSON，显式指定 `--output` 才会生成导出文件。将聊天内容交给 AI 或保存副本时，请遵循所在组织的数据使用规定。

## 在 Codex 中使用

在 Mac 上登录企业微信，安装 `uv`，并在「系统设置 → 隐私与安全性 → 辅助功能」中允许运行脚本的应用（如 Codex 或终端）控制界面。已在 Mac 企业微信 5.0.9 上验证。[uv 安装说明](https://docs.astral.sh/uv/getting-started/installation/)

使用 `npx` 为 Codex 安装 skill。

```sh
npx skills add 1316151417/wecom-local --skill wecom-local -a codex -g
```

安装后，可以直接在 Codex 里提问。

> 用 wecom-local 查一下「项目群」从 11 月 23 日起最后一次提到“回滚”的消息，带上前后各两条原文。

## 直接运行脚本

克隆仓库后，在仓库根目录执行。示例中的群名和邮箱请换成自己的查询目标。

```sh
tool=./.agents/skills/wecom-local/scripts/wecom-tool.py

# 找群或联系人。联系人支持工号、完整邮箱、邮箱前缀和姓名
"$tool" groups --query '项目'
"$tool" contacts --query 'chen@example.com'

# 只看最近一次命中及上下文
"$tool" find --group '项目群' --start 2026-11-23 --text '回滚' --limit 1

# 按日期读取原文。查单聊时，把 --group 换成 --contact 并传入联系人完整显示名
"$tool" history --group '项目群' --start 2026-11-23 --end 2026-11-27
```

`--start` 必填，起止日期均按上海时区计算，包含当天。省略 `--end` 会读到最新一条。结果中的 `complete: false` 表示只能确认部分记录，具体原因见 `coverage`。消息原文和时间取自客户端，界面省略的时分在结果中保留为空。
