#!/usr/bin/env zsh
# 等同事在私聊里回话。
# - 对方每发一条新消息，打一行 `REPLY 时间 [类型] 内容 (id ...)`。
# - 检测到本人（或未登记的同账号会话）发的新消息，打一行 `SELF_TAKEOVER 时间 [类型] 内容 (id ...)`。
# - `--once` 模式下只要读接口失败，立刻打 `WAIT_ERROR ...` 并返回非 0 退出码（绝不静默吞错退出 0）。
#
# 用法：wait-reply.sh <对方 open_id> <开始时间，如 2026-01-15T10:30:00+08:00> [--once]
#
# 查的间隔看对话停了多久（双方最后一条消息算起）：
#   10 分钟内 → 30 秒；10 分钟～1 小时 → 5 分钟；1 小时以上 → 15 分钟；12 小时以上 → 打 IDLE 后退出。
# 只读，不发消息。

export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:${PATH:-}"
export LARKSUITE_CLI_NO_UPDATE_NOTIFIER=1
export LARKSUITE_CLI_NO_SKILLS_NOTIFIER=1
export LC_ALL=en_US.UTF-8

oid="${1:-}"
start="${2:-}"
mode="${3:-}"

if [ -z "$oid" ] || [ -z "$start" ]; then
  echo "用法：wait-reply.sh <对方 open_id> <开始时间> [--once]"
  exit 2
fi

if [ -n "$mode" ] && [ "$mode" != "--once" ]; then
  echo "用法：wait-reply.sh <对方 open_id> <开始时间> [--once]"
  exit 2
fi

tmp_base="${TMPDIR:-/tmp}"
tmp_base="${tmp_base%/}"
seen="${tmp_base}/chat-as-me-seen-${oid}-${start//[^0-9]/}"
mkdir -p "$tmp_base"
touch "$seen"

lark_bin="${LARK_CLI_BIN:-lark-cli}"
state_dir="${CHAT_AS_ME_STATE_DIR:-${HOME}/.local/state/chat-as-me}"

exec python3 - "$oid" "$start" "$mode" "$seen" "$lark_bin" "$state_dir" <<'PY'
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time


LOCAL_TZ = dt.datetime.now().astimezone().tzinfo


def parse_timestamp(value):
    """Parse Feishu or ISO timestamps into (epoch_seconds, is_minute_precision)."""
    if value is None:
        return None, False
    if isinstance(value, (int, float)):
        num = float(value)
        if num > 1e11:
            num /= 1000.0
        return num, False

    s = str(value).strip()
    if not s:
        return None, False

    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        num = float(s)
        if num > 1e11:
            num /= 1000.0
        return num, False

    # Minute-precision local time returned by lark-cli: "YYYY-MM-DD HH:MM"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", s):
        d = dt.datetime.strptime(s.replace("T", " "), "%Y-%m-%d %H:%M").replace(tzinfo=LOCAL_TZ)
        return d.timestamp(), True

    # Second-precision naive local time: "YYYY-MM-DD HH:MM:SS"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", s):
        d = dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=LOCAL_TZ)
        return d.timestamp(), False

    # ISO-8601 (with Z or ±HH:MM or naive)
    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        d = dt.datetime.fromisoformat(iso)
        if d.tzinfo is None:
            d = d.replace(tzinfo=LOCAL_TZ)
        return d.timestamp(), False
    except ValueError:
        return None, False


def format_iso_local(epoch_sec):
    return dt.datetime.fromtimestamp(epoch_sec, tz=LOCAL_TZ).isoformat(timespec="seconds")


def load_seen(path):
    ids = set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                mid = line.strip()
                if mid:
                    ids.add(mid)
    except FileNotFoundError:
        pass
    return ids


def append_seen(path, mid):
    with open(path, "a", encoding="utf-8") as f:
        f.write(mid + "\n")
        f.flush()


def load_known_ai_ids(state_dir):
    ids = set()
    sends_path = os.path.join(state_dir, "sends.jsonl")
    try:
        with open(sends_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                mid = rec.get("message_id")
                if isinstance(mid, str) and mid:
                    ids.add(mid)
    except FileNotFoundError:
        pass
    return ids


def format_content(raw):
    if raw is None:
        text = ""
    elif isinstance(raw, (dict, list)):
        text = json.dumps(raw, ensure_ascii=False)
    else:
        text = str(raw)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ⏎ ")
    if len(text) > 200:
        text = text[:200] + "……（太长，全文按 id 读）"
    return text


def resolve_binary(bin_name):
    if "/" in bin_name:
        return os.path.abspath(bin_name)
    found = shutil.which(bin_name)
    return found or bin_name


def extract_cli_error(proc):
    for stream in (proc.stdout, proc.stderr):
        raw = (stream or "").strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            err_obj = obj.get("error")
            if isinstance(err_obj, dict):
                code = err_obj.get("code")
                msg = err_obj.get("message") or err_obj.get("msg") or json.dumps(err_obj, ensure_ascii=False)
                return f"[{code}] {msg}" if code is not None else str(msg)
            if err_obj:
                return str(err_obj)
            if obj.get("msg") or obj.get("message"):
                return str(obj.get("msg") or obj.get("message"))
    err_lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
    return err_lines[-1] if err_lines else f"exit code {proc.returncode}"


def fetch_messages(lark_cmd, oid, query_start):
    cmd = [
        lark_cmd,
        "im",
        "+chat-messages-list",
        "--as",
        "user",
        "--user-id",
        oid,
        "--start",
        query_start,
        "--order",
        "desc",
        "--page-size",
        "50",
        "--no-reactions",
        "--json",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd="/tmp",
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return None, str(exc)

    if proc.returncode != 0:
        return None, extract_cli_error(proc)

    try:
        payload = json.loads(proc.stdout or "")
    except json.JSONDecodeError as exc:
        snippet = (proc.stdout or "").strip().splitlines()
        hint = snippet[-1][:160] if snippet else "empty output"
        return None, f"invalid JSON ({exc}): {hint}"

    if not isinstance(payload, dict):
        return None, "unexpected JSON root type"

    if payload.get("ok") is False:
        err_obj = payload.get("error") or payload.get("msg") or payload.get("message") or payload
        return None, str(err_obj)

    data = payload.get("data")
    if data is None:
        return [], None
    if not isinstance(data, dict):
        return None, "unexpected JSON data field"

    msgs = data.get("messages")
    if msgs is None:
        return [], None
    if not isinstance(msgs, list):
        return None, "unexpected JSON messages field"

    return msgs, None


def main():
    oid, start_str, mode, seen_path, lark_bin, state_dir = sys.argv[1:7]
    once = mode == "--once"

    start_epoch, start_is_min = parse_timestamp(start_str)
    if start_epoch is None:
        print(f"WAIT_ERROR 无法解析开始时间：{start_str}", flush=True)
        sys.exit(2)

    # Subtract 60s safety margin when querying Feishu API so minute-truncation or
    # small clock skew never drops boundary messages; filter precisely locally.
    query_start = format_iso_local(start_epoch - 60)
    lark_cmd = resolve_binary(lark_bin)
    seen_ids = load_seen(seen_path)
    err_path = seen_path + ".err"
    fails = 0

    while True:
        msgs, err = fetch_messages(lark_cmd, oid, query_start)
        if err is not None:
            try:
                with open(err_path, "w", encoding="utf-8") as ef:
                    ef.write(err + "\n")
            except OSError:
                pass
            fails += 1
            if once:
                print(f"WAIT_ERROR 读私聊失败：{err}", flush=True)
                sys.exit(1)
            if fails == 3:
                print(f"WAIT_ERROR 连续 3 次读私聊失败：{err}", flush=True)
            gap = 60
        else:
            fails = 0
            known_ai_ids = load_known_ai_ids(state_dir)
            kept = []
            latest_epoch = None

            # msgs come in desc order; iterate oldest -> newest for chronological output
            for m in reversed(msgs):
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("message_id") or "").strip()
                if not mid:
                    continue

                raw_time = m.get("create_time")
                msg_epoch, msg_is_min = parse_timestamp(raw_time)
                if msg_epoch is not None:
                    effective_upper = msg_epoch + 59 if msg_is_min else msg_epoch
                    if effective_upper < start_epoch:
                        continue
                    if latest_epoch is None or msg_epoch > latest_epoch:
                        latest_epoch = msg_epoch

                kept.append(m)

                if mid in seen_ids:
                    continue

                sender = m.get("sender")
                if not isinstance(sender, dict):
                    sender = {}
                sid = str(sender.get("id") or "").strip()
                stype = str(sender.get("sender_type") or "").strip()
                t_display = str(raw_time or "").strip()
                typ = str(m.get("msg_type") or "").strip()
                content = format_content(m.get("content"))

                if sid == oid:
                    append_seen(seen_path, mid)
                    seen_ids.add(mid)
                    print(f"REPLY {t_display} [{typ}] {content} (id {mid})", flush=True)
                elif sid and sid != oid and stype in ("", "user"):
                    if mid not in known_ai_ids:
                        append_seen(seen_path, mid)
                        seen_ids.add(mid)
                        print(f"SELF_TAKEOVER {t_display} [{typ}] {content} (id {mid})", flush=True)

            ref_epoch = latest_epoch if latest_epoch is not None else start_epoch
            age = max(0.0, time.time() - ref_epoch)
            if age < 600:
                gap = 30
            elif age < 3600:
                gap = 300
            elif age < 43200:
                gap = 900
            else:
                print("IDLE 双方 12 小时没说话，停止等待", flush=True)
                sys.exit(0)

        if once:
            print(f"ONCE 下次间隔 {gap} 秒", flush=True)
            sys.exit(0)
        time.sleep(gap)


if __name__ == "__main__":
    main()
PY
