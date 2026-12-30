# chat-as-me

一个面向 **Claude Code / Codex / Antigravity** 的飞书（Lark）私聊 Agent Skill。它通过 [`lark-cli`](https://github.com/larksuite/cli)（`--as user`）以你本人的口吻向同事一对一问事、对齐、催进度，并内置多层防撞车、防抢话与去 AI 味护栏。

## 为什么做这个

让 Agent 代发工作私聊最容易翻车的通常不是「发不出去」，而是四件事：

1. **本人已在飞书客户端接话，Agent 还在按旧草稿续发**，导致一人精分出两套口径。
2. **多端/多会话并发撞车**（Claude Code、Codex、Antigravity 同时跟同一位同事发消息）。
3. **浓重的 AI 味**：长篇大论、1/2/3 工单体、堆砌「证明我查过」的术语与反引号、秒回、拿定义同义反复。
4. **越权与泄密**：误发群聊/外部人员、替本人做承诺、带出敏感信息。

`chat-as-me` 把这些踩坑经验沉淀为可执行脚本 + 行为规范，而不是只靠一句「请说得自然一点」。

## 核心设计与安全机制

| 组件 | 作用 |
|---|---|
| [`SKILL.md`](./SKILL.md) | 完整行为规范：本人接话优先、授权边界、发前自查、两步口语洗稿、气泡字数与节奏延迟、图片/语音处理、表情策略 |
| [`chat-send.sh`](./chat-send.sh) | 结构化代发护栏：按对方 `open_id` 原子加锁、跨会话 180 秒同人碰撞拦截（`exit 10`）、发前双向消息检查本人接话拦截（`exit 11`）、`~/.local/state/chat-as-me/sends.jsonl` 埋点、支持 `--dry-run` |
| [`wait-reply.sh`](./wait-reply.sh) | 只读等回复器：同时识别对方回复（`REPLY`）和本人在客户端亲自接话（`SELF_TAKEOVER`），支持自适应长驻轮询与 `--once` 单次检查（失败必返回非 0 退出码 `WAIT_ERROR`） |
| [`refresh_style.py`](./refresh_style.py) | 风格增量刷新器：只读扫描最近 N 天飞书消息，自动从四源索引（`sends.jsonl` + Claude Code + Codex + Antigravity）排除 AI 代发消息，仅统计本人手打的称呼、表情包与 emoji 习惯 |
| [`nicknames.example.md`](./nicknames.example.md) / [`stickers.example.md`](./stickers.example.md) | 个人称呼表与表情包映射表模板（实际使用的 `nicknames.md` / `stickers.md` 已被 `.gitignore` 忽略） |

## 快速开始

### 1. 前置条件

- macOS / Linux，`zsh`、`python3`（3.9+）
- 已安装并完成用户态登录的 `lark-cli`（建议安装到 `~/.local/bin/lark-cli`）：

```bash
lark-cli auth login
lark-cli auth status --json
```

### 2. 安装到你的 Agent 客户端

将本仓库克隆或软链到对应客户端的 skills 目录：

```bash
# 克隆仓库
git clone <your-repo-url> ~/App/chat-as-me
cd ~/App/chat-as-me
chmod +x chat-send.sh wait-reply.sh

# Claude Code
ln -s ~/App/chat-as-me ~/.claude/skills/chat-as-me

# Codex / 通用 .agents 目录
ln -s ~/App/chat-as-me ~/.agents/skills/chat-as-me

# Antigravity（若作为插件目录加载）
# 将本目录软链至 ~/.gemini/config/plugins/chat-as-me/skills/chat-as-me
```

### 3. 初始化个人风格配置

```bash
cp nicknames.example.md nicknames.md
cp stickers.example.md stickers.md
```

然后编辑 `nicknames.md`、`stickers.md`，并在 `SKILL.md` 中把 `<你的姓名>` 和 `<技能目录>` 替换为你的实际信息。

### 4. 配置 `refresh_style.py`（可选，每周增量更新个人风格）

`refresh_style.py` 会按以下顺序自动解析你的飞书 `open_id`：

1. 命令行参数 `--self-open-id ou_xxxxxxxxxxxxxxxx`
2. 环境变量 `CHAT_AS_ME_SELF_OPEN_ID`
3. 自动调用 `lark-cli auth status --json` 提取当前登录用户的 `open_id`

运行示例（只读，不会标记已读，也不会发任何消息）：

```bash
# 默认回溯最近 8 天，生成 refresh/YYYY-MM-DD.md
python3 refresh_style.py

# 指定回溯天数与 open_id
CHAT_AS_ME_SELF_OPEN_ID="ou_xxxxxxxxxxxxxxxx" python3 refresh_style.py 14
```

### 5. 发送前护栏演练（`--dry-run`）

```bash
./chat-send.sh \
  --user-id "ou_xxxxxxxxxxxxxxxx" \
  --text "测试护栏，不会真发" \
  --client claude \
  --session-id "demo-session" \
  --dry-run
```

## 伦理与安全边界

本工具设计用于**提升内部 1v1 工作沟通效率**，使用与二次开发时建议严格守住以下底线：

- **仅限 1v1 内部同事私聊**：不用于群聊广播、外部客户/合作方联系或批量触达。
- **本人永远拥有最高优先级**：一旦本人在飞书客户端接手对话，Agent 必须立刻停稿让路，严禁绕过 `USER_TAKEOVER_BLOCKED` 强发。
- **不越权承诺**：替本人答应排期、表态同意/拒绝、跨会话转述授权，均须先回到本人确认。
- **不冒充真人**：被问及「是不是 AI」时不撒谎否认，直接回到正事或交还本人处理。
- **敏感信息隔离**：凭证、Secret、未公开数据及合作方机密不得自动外发；个人 `nicknames.md`、`stickers.md` 与 `refresh/*.md` 仅留本地，绝不提交到仓库。

## 欢迎共建

如果你也在用 Coding Agent 处理飞书日常协作，欢迎提 Issue / PR 一起完善：

- 更多安全边界与防误发规则（例如关键词风控、更细粒度的授权策略）
- 其他 IM 工具或 Agent 客户端的适配器（Slack / 企微 / 钉钉等）
- 自动化测试与 mock 套件

## License

[MIT](./LICENSE)
