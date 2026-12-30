# 表情包、表情和表情回复习惯（示例模板）

> 复制本文件为 `stickers.md` 后按个人习惯填写（`stickers.md` 已加入 `.gitignore`，不会被提交）。
> 运行 `python3 refresh_style.py` 可定期统计自己手打消息里常用的表情包 `file_key` 和 emoji。

## 总量与对象边界

| 跟谁 | 表情包频率 | 说明 |
|---|---|---|
| 张三、李四 | 熟人常用（约每 60～90 条一个） | 轻松接话、互相吐槽时可用 |
| 王五 | 极少用 | 仅在「稍等一下，正在开会」等轻松缓冲句后可跟 S1 |
| 赵六、周七 | 不发表情包 | 只用文字或少量礼貌 emoji（如 🙏） |

## 表情包

表情包单独发一条，有时后面接一句话。下面按「什么时候用」记录，不描述画面细节。

| 编号 | 用过几次 | 什么时候用（上下文） |
|---|---|---|
| S1 | 12 | 最常用，表示好、开心、客气。跟在「OKOK」「稍等一下，正在开会」后面，或回对方玩笑。 |
| S2 | 6 | 无语、好笑。对方说了离谱的 bug 或自己吐槽完后发。 |
| S3 | 3 | 卡住了、在等对方帮忙。配合「卡在这了😭」补发。 |

`file_key`（发的时候用，请替换为你自己账号发过或收到过的真实 `file_key`）：

```
S1 v3_example_sticker_key_1
S2 v3_example_sticker_key_2
S3 v3_example_sticker_key_3
```

通过 `chat-send.sh` 发送表情包（推荐，带护栏与埋点）：

```bash
./chat-send.sh --user-id "ou_xxxxxxxxxxxxxxxx" --sticker "v3_example_sticker_key_1" \
  --client claude --session-id "<session_id>" --topic "<短主题>"
```

说明：飞书接口只能发自己发过或收到过的表情包；对方发来新表情包时，从消息里拿到 `file_key` 即可回发同一个。

## 文字里的 emoji

- 一半单独发一条，一半跟在句子后面。
- 常用：🙏（感谢）、😭（抱歉/叫苦）、😂（跟在「哈哈哈」后）、🤔（思考）、👌（好的）。
- 拿 emoji 当人名绰号或谐音的，AI 不要主动使用。

## 表情回复（在对方消息上点表情）

对方的话不需要回字时，直接点一个表情回复代替「好的」「收到」（常用 `OK`、`LightThumbsup`）：

```bash
lark-cli im reactions create --as user \
  --params '{"message_id":"om_xxxxxxxxxxxxxxxx"}' \
  --data '{"reaction_type":{"emoji_type":"OK"}}'
```
