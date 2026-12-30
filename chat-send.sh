#!/usr/bin/env zsh
# 结构化代发封装：按对方 open_id 原子加锁、跨会话同人碰撞检查、发前本人飞书接话检测、发送埋点。
#
# 用法：
#   chat-send.sh --user-id <oid> --text "<msg>" \
#     [--session-id <sid>] [--client <agy|codex|claude>] [--topic "<短主题>"] \
#     [--cooldown 180] [--skip-precheck] [--force] [--dry-run]
#
# 其他载荷形式（与 --text 互斥）：
#   --markdown "<md>" | --image <path_or_key> | --file <path_or_key>
#   --content '<json>' [--msg-type <type>] | --sticker <file_key>
#
# 退出码：
#   0  发送成功（标准输出为 message_id `om_...`；--dry-run 输出 DRY_RUN_OK）
#   2  参数错误
#   10 COLLISION_BLOCKED（冷却期内有其他会话刚向此人发过消息）
#   11 USER_TAKEOVER_BLOCKED（检测到本人在飞书客户端刚亲自接话）
#   12 LOCK_TIMEOUT（获取该同事发送锁超时）
#   13 PRECHECK_ERROR（发前复读双向记录失败）
#   1  发送调用失败

export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:${PATH:-}"
export LARKSUITE_CLI_NO_UPDATE_NOTIFIER=1
export LARKSUITE_CLI_NO_SKILLS_NOTIFIER=1
export LC_ALL=en_US.UTF-8

exec python3 - "$@" <<'PY'
import argparse
import atexit
import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time


LOCAL_TZ = dt.datetime.now().astimezone().tzinfo


def parse_timestamp(value):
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

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", s):
        d = dt.datetime.strptime(s.replace("T", " "), "%Y-%m-%d %H:%M").replace(tzinfo=LOCAL_TZ)
        return d.timestamp(), True

    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", s):
        d = dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=LOCAL_TZ)
        return d.timestamp(), False

    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        d = dt.datetime.fromisoformat(iso)
        if d.tzinfo is None:
            d = d.replace(tzinfo=LOCAL_TZ)
        return d.timestamp(), False
    except ValueError:
        return None, False


def resolve_binary(bin_name):
    if "/" in bin_name:
        return os.path.abspath(bin_name)
    found = shutil.which(bin_name)
    return found or bin_name


def sanitize_topic(topic):
    if not topic:
        return ""
    cleaned = re.sub(r"\s+", " ", topic).strip()
    return cleaned[:60]


class PeerLock:
    """Atomic mkdir lock per peer_oid with stale-lock reclamation."""

    def __init__(self, locks_dir, peer_oid, stale_sec=60.0, wait_sec=30.0):
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", peer_oid)
        self.locks_dir = locks_dir
        self.lock_dir = os.path.join(locks_dir, f"{safe}.lock")
        self.stale_sec = stale_sec
        self.wait_sec = wait_sec
        self.acquired = False
        self.token = f"{os.getpid()}-{time.time_ns()}"

    def acquire(self):
        os.makedirs(self.locks_dir, exist_ok=True)
        deadline = time.time() + self.wait_sec

        while True:
            try:
                os.mkdir(self.lock_dir)
                owner_path = os.path.join(self.lock_dir, "owner")
                with open(owner_path, "w", encoding="utf-8") as f:
                    f.write(self.token + "\n")
                self.acquired = True
                return True
            except FileExistsError:
                now = time.time()
                try:
                    st = os.stat(self.lock_dir)
                    age = now - st.st_mtime
                except FileNotFoundError:
                    continue

                if age > self.stale_sec:
                    stale_tmp = f"{self.lock_dir}.stale.{os.getpid()}.{time.time_ns()}"
                    try:
                        os.rename(self.lock_dir, stale_tmp)
                        shutil.rmtree(stale_tmp, ignore_errors=True)
                        continue
                    except FileNotFoundError:
                        continue
                    except OSError:
                        pass

                if now >= deadline:
                    return False
                time.sleep(0.05)

    def release(self):
        if not self.acquired:
            return
        self.acquired = False
        try:
            owner_path = os.path.join(self.lock_dir, "owner")
            if os.path.exists(owner_path):
                with open(owner_path, "r", encoding="utf-8") as f:
                    if f.read().strip() != self.token:
                        return
            shutil.rmtree(self.lock_dir, ignore_errors=True)
        except OSError:
            pass


def load_send_records(sends_path):
    records = []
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
                if isinstance(rec, dict):
                    records.append(rec)
    except FileNotFoundError:
        pass
    return records


def append_send_record(sends_path, record):
    os.makedirs(os.path.dirname(sends_path), exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with open(sends_path, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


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


def run_lark_json(cmd, cwd=None):
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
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

    return payload, None


def build_parser():
    p = argparse.ArgumentParser(
        prog="chat-send.sh",
        description="结构化飞书私聊代发脚本（带跨会话碰撞与本人接话拦截）",
    )
    p.add_argument("--user-id", required=True, help="对方 open_id (ou_...)")
    p.add_argument("--text", help="纯文本消息内容")
    p.add_argument("--markdown", help="Markdown 消息内容")
    p.add_argument("--image", help="图片 key、URL 或相对路径")
    p.add_argument("--file", help="文件 key、URL 或相对路径")
    p.add_argument("--content", help="原始 JSON 消息体（配合 --msg-type）")
    p.add_argument("--msg-type", default="text", help="配合 --content 的消息类型")
    p.add_argument("--sticker", help="表情包 file_key")
    p.add_argument("--idempotency-key", help="透传幂等键（可选）")
    p.add_argument("--session-id", default=os.environ.get("CHAT_AS_ME_SESSION_ID", ""), help="当前会话 ID")
    p.add_argument("--client", default=os.environ.get("CHAT_AS_ME_CLIENT", "unknown"), help="调用端 agy|codex|claude")
    p.add_argument("--topic", default="", help="脱敏短主题（不写敏感正文）")
    p.add_argument("--cooldown", type=int, default=180, help="跨会话同人冷却秒数（默认 180）")
    p.add_argument("--skip-precheck", action="store_true", help="跳过发前双向消息检查")
    p.add_argument("--force", action="store_true", help="确认无冲突后强制发送")
    p.add_argument("--dry-run", action="store_true", help="只跑护栏检查，不真实发送也不写埋点")
    return p


def main():
    parser = build_parser()
    args = parser.parse_args()

    payload_kinds = [
        k for k, v in (
            ("text", args.text),
            ("markdown", args.markdown),
            ("image", args.image),
            ("file", args.file),
            ("content", args.content),
            ("sticker", args.sticker),
        )
        if v is not None
    ]
    if len(payload_kinds) != 1:
        parser.error("必须且只能指定以下载荷之一：--text / --markdown / --image / --file / --content / --sticker")

    if args.cooldown < 0:
        parser.error("--cooldown 不能为负数")

    oid = args.user_id.strip()
    if not oid:
        parser.error("--user-id 不能为空")

    session_id = (args.session_id or "").strip()
    client = (args.client or "unknown").strip() or "unknown"
    topic = sanitize_topic(args.topic)

    state_dir = os.environ.get("CHAT_AS_ME_STATE_DIR") or os.path.join(
        os.path.expanduser("~"), ".local", "state", "chat-as-me"
    )
    locks_dir = os.path.join(state_dir, "locks")
    sends_path = os.path.join(state_dir, "sends.jsonl")
    lark_cmd = resolve_binary(os.environ.get("LARK_CLI_BIN") or "lark-cli")

    stale_sec = float(os.environ.get("CHAT_AS_ME_LOCK_STALE_SEC", "60"))
    wait_sec = float(os.environ.get("CHAT_AS_ME_LOCK_WAIT_SEC", "30"))
    lock = PeerLock(locks_dir, oid, stale_sec=stale_sec, wait_sec=wait_sec)

    if not lock.acquire():
        print(f"LOCK_TIMEOUT: 获取 {oid} 发送锁超时（>{wait_sec:.0f}s），请稍后重试", flush=True)
        sys.exit(12)

    atexit.register(lock.release)

    def _handle_signal(signum, _frame):
        lock.release()
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        now = time.time()
        records = load_send_records(sends_path)
        known_ai_ids = set()
        last_session_send_epoch = None
        latest_collision = None

        for rec in records:
            mid = rec.get("message_id")
            if isinstance(mid, str) and mid:
                known_ai_ids.add(mid)

            if rec.get("peer_oid") != oid:
                continue

            rec_epoch = rec.get("epoch")
            if not isinstance(rec_epoch, (int, float)):
                rec_epoch, _ = parse_timestamp(rec.get("ts"))
            if rec_epoch is None:
                continue

            rec_sid = str(rec.get("session_id") or "").strip()

            if session_id and rec_sid == session_id:
                if last_session_send_epoch is None or rec_epoch > last_session_send_epoch:
                    last_session_send_epoch = rec_epoch
                continue

            # Collision candidate: another session (or any recent send if current session_id omitted)
            delta = now - float(rec_epoch)
            if args.cooldown > 0 and delta <= args.cooldown:
                if latest_collision is None or float(rec_epoch) > latest_collision[0]:
                    latest_collision = (float(rec_epoch), rec)

        # Step 2: Cross-session same-peer collision guard
        if not args.force and latest_collision is not None:
            rec_epoch, rec = latest_collision
            ago = max(0, int(round(now - rec_epoch)))
            other_client = str(rec.get("client") or "unknown")
            other_sid = str(rec.get("session_id") or "unknown")
            other_mid = str(rec.get("message_id") or "unknown")
            print(
                f"COLLISION_BLOCKED: 其他会话({other_client}:{other_sid})于 {ago} 秒前刚向 {oid} 发过消息 (id {other_mid})；请先读双向记录确认是否重复，确认无冲突后再带 --force 发送",
                flush=True,
            )
            sys.exit(10)

        # Step 3: Pre-send bidirectional check for human takeover in Feishu client
        if not args.skip_precheck and not args.force:
            list_cmd = [
                lark_cmd,
                "im",
                "+chat-messages-list",
                "--as",
                "user",
                "--user-id",
                oid,
                "--order",
                "desc",
                "--page-size",
                "10",
                "--no-reactions",
                "--json",
            ]
            payload, err = run_lark_json(list_cmd, cwd="/tmp")
            if err is not None:
                print(f"PRECHECK_ERROR: 发前复读双向记录失败：{err}", flush=True)
                sys.exit(13)

            msgs = (payload.get("data") or {}).get("messages") or []
            window_start = now - args.cooldown if args.cooldown > 0 else now
            if last_session_send_epoch is not None:
                window_start = min(window_start, last_session_send_epoch)

            for m in msgs:
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("message_id") or "").strip()
                if not mid or mid in known_ai_ids:
                    continue
                sender = m.get("sender")
                if not isinstance(sender, dict):
                    sender = {}
                sid = str(sender.get("id") or "").strip()
                stype = str(sender.get("sender_type") or "").strip()
                if not sid or sid == oid or stype not in ("", "user"):
                    continue

                raw_time = m.get("create_time")
                msg_epoch, msg_is_min = parse_timestamp(raw_time)
                if msg_epoch is not None:
                    effective_upper = msg_epoch + 59 if msg_is_min else msg_epoch
                    if effective_upper < window_start:
                        continue

                t_display = str(raw_time or "").strip()
                print(
                    f"USER_TAKEOVER_BLOCKED: 检测到本人于 {t_display} 在飞书客户端接话 (id {mid})，请立即停稿并按「本人接话优先」重读对话",
                    flush=True,
                )
                sys.exit(11)

        # Step 4: Send + append-only tracking
        if args.dry_run:
            print(
                f"DRY_RUN_OK: 护栏通过，未发送（peer={oid}, client={client}, session_id={session_id or 'none'}）",
                flush=True,
            )
            sys.exit(0)

        payload_kind = payload_kinds[0]
        send_cwd = None if payload_kind in ("image", "file") else "/tmp"

        if payload_kind == "sticker":
            send_cmd = [
                lark_cmd,
                "api",
                "POST",
                "/open-apis/im/v1/messages",
                "--as",
                "user",
                "--params",
                json.dumps({"receive_id_type": "open_id"}),
                "--data",
                json.dumps(
                    {
                        "receive_id": oid,
                        "msg_type": "sticker",
                        "content": json.dumps({"file_key": args.sticker}),
                    },
                    ensure_ascii=False,
                ),
            ]
        else:
            send_cmd = [
                lark_cmd,
                "im",
                "+messages-send",
                "--as",
                "user",
                "--user-id",
                oid,
                "--json",
            ]
            if payload_kind == "text":
                send_cmd.extend(["--text", args.text])
            elif payload_kind == "markdown":
                send_cmd.extend(["--markdown", args.markdown])
            elif payload_kind == "image":
                send_cmd.extend(["--image", args.image])
            elif payload_kind == "file":
                send_cmd.extend(["--file", args.file])
            elif payload_kind == "content":
                send_cmd.extend(["--msg-type", args.msg_type, "--content", args.content])
            if args.idempotency_key:
                send_cmd.extend(["--idempotency-key", args.idempotency_key])

        resp, err = run_lark_json(send_cmd, cwd=send_cwd)
        if err is not None:
            print(f"SEND_ERROR: 发送失败：{err}", flush=True)
            sys.exit(1)

        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        sent_mid = str(data.get("message_id") or resp.get("message_id") or "").strip()
        if not sent_mid:
            print("SEND_ERROR: 发送返回缺少 message_id", flush=True)
            sys.exit(1)

        sent_epoch = time.time()
        record = {
            "ts": dt.datetime.fromtimestamp(sent_epoch, tz=LOCAL_TZ).isoformat(timespec="seconds"),
            "epoch": round(sent_epoch, 3),
            "client": client,
            "session_id": session_id,
            "peer_oid": oid,
            "message_id": sent_mid,
            "topic": topic,
        }
        append_send_record(sends_path, record)
        print(sent_mid, flush=True)
        sys.exit(0)
    finally:
        lock.release()


if __name__ == "__main__":
    main()
PY
