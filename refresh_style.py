"""每周补一次「我怎么称呼同事、怎么用表情」的数据。

读所有群聊和私聊最近 N 天的消息（只用 lark-cli 接口读，不会标已读），
去掉 AI 替发的（四源索引：sends.jsonl 埋点 + Claude Code + Codex + Antigravity，
优先精确匹配 message_id，未命中时再对 text/post 走发送命令正文兜底），
统计当面称呼、表里没有的新叫法、表情包、emoji，写成一份周报。
只读不发。报告可用于定期把新称呼和常用表情补进 nicknames.md / stickers.md。

用法：
  python3 refresh_style.py [天数，默认 8] [--self-open-id ou_xxx] [--base-dir DIR]

环境变量（可选）：
  CHAT_AS_ME_SELF_OPEN_ID  当前用户的飞书 open_id（未设置时自动通过 lark-cli auth status --json 获取）
  CHAT_AS_ME_STATE_DIR     状态目录（默认 ~/.local/state/chat-as-me）
  CHAT_AS_ME_MONITOR_DIR   需排除的本地监控测试目录（默认不排除）
  LARK_CLI_BIN             lark-cli 可执行文件路径（默认 lark-cli）
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import unquote

HERE = Path(__file__).resolve().parent
DEFAULT_PATH_ENV = f"{Path.home() / '.local' / 'bin'}:/opt/homebrew/bin:/usr/bin:/bin"

STICKER_RE = re.compile(r"^(S\d+) (v3_\S+)", re.M)
NAME_RE = re.compile(
    r"(?<![A-Za-z0-9_./@-])([a-zA-Z]{2,4})(?![A-Za-z0-9_./-])"
    r"|([一-鿿]{1,2}(?:哥|姐|姊|总|老师|爷|处长|公子|神|工))"
    r"|(老[一-鿿])|(小[一-鿿]{1,2}[哥姐])"
    r"|([\U0001F300-\U0001FAFF➗][一-鿿1-9️⃣]{0,2})"
)
# 常见英文词、技术缩写和语气词，不当绰号候选
SKIP = set("""ok okk okok git ai pr so to is it in of on my no yes vs top ip id mm la ha md cn com
ts fix pro org by own set use us db io bit sel out app dev max bug www http https cd ls cat api cpu gpu
lib llm cc nb wsl svn log pdf ppt png gg lol emm hh hhh xd xdxd ssh vpn kb mb gb gib mib kib ns ps bw
glm gpt vm ui cli sdk mcp push pd core spec pc json text loop fill area type main from the code opus run
tree err done pid lint pull mem ctrl flow hi be tmp work addr data task bash hash sol resp and for lic
list diff tag uid path kill word hold lora are you not but can we will this that with have just get all
new old one two oh ah job node tool test case rd wr cnt sum avg min img rate size len fast full port
mode key none used head mask load lark rich curl fd repo me root ft time cold""".split())
VOC_RE = re.compile(r"^([^，,！!？?\s:：]{1,6})[，,！!\s]")
EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF☀-➿]")

# 真实飞书消息 ID（om_ 后至少 16 位字母数字，过滤 om_xxx / om_test / om_mock_sent_* 等占位符）
_REAL_OM_RE = re.compile(r"\bom_[A-Za-z0-9]{16,}\b")
_SENT_LINE_OM_RE = re.compile(r"SENT\s+\d{2}:\d{2}:\d{2}\s+(om_[A-Za-z0-9]{16,})\b")
_SENT_KV_OM_RE = re.compile(r'''(?:"message_id"|"id")\s*[:=]\s*"?(om_[A-Za-z0-9]{16,})"?''')

_DOC_INSPECT_PREFIX_RE = re.compile(
    r"\b(?:rg|grep|sed|awk|cat|head|tail|echo|chmod|ls|cp|ln|wc|shasum|stat|readlink|file)\b[^\n;|&]*$"
)
_NOISE_CMD_RE = re.compile(
    r"sqlite3|thread_history|conversation_summaries|SKILL\.md|test_scripts\.py|test_refresh_style\.py|test_monitor\.py|mock-lark-cli"
)
_SUBPROCESS_SEND_RE = re.compile(
    r"subprocess\.(?:run|Popen|check_output).*(?:messages-(?:send|reply)|chat-send\.sh|im/v1/messages)",
    re.S,
)
_DRY_OR_BLOCKED_MARKERS = (
    '"dry_run": true',
    '"dry_run":true',
    "DRY_RUN_OK",
    "COLLISION_BLOCKED",
    "USER_TAKEOVER_BLOCKED",
    "LOCK_TIMEOUT",
    "PRECHECK_ERROR",
    "SEND_ERROR",
)
_SEND_KEYWORDS_STR = ("messages-send", "messages-reply", "chat-send.sh", "im/v1/messages")
_SEND_KEYWORDS_BYTES = tuple(k.encode("ascii") for k in _SEND_KEYWORDS_STR)


def _lark_env() -> dict[str, str]:
    env = os.environ.copy()
    cur_path = env.get("PATH", "")
    env["PATH"] = f"{DEFAULT_PATH_ENV}:{cur_path}" if cur_path else DEFAULT_PATH_ENV
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    return env


def lark(args: list[str], tries: int = 3) -> dict[str, Any] | None:
    env = _lark_env()
    bin_cfg = os.environ.get("LARK_CLI_BIN") or "lark-cli"
    bin_path = shutil.which(bin_cfg, path=env["PATH"]) or bin_cfg
    last_err = ""
    for n in range(tries):
        try:
            r = subprocess.run([bin_path, *args], capture_output=True, text=True, env=env)
        except OSError as exc:
            last_err = str(exc)
        else:
            if r.returncode == 0:
                try:
                    return json.loads(r.stdout)
                except ValueError as exc:
                    last_err = f"invalid json: {exc}"
            else:
                last_err = (r.stderr or "")[:200]
        if n + 1 < tries:
            time.sleep(5 * (n + 1))
    print("lark-cli 失败：", " ".join(args[:4]), last_err, file=sys.stderr)
    return None


def _extract_open_id(obj: Any) -> str:
    if isinstance(obj, dict):
        for key in ("openId", "open_id", "user_open_id"):
            val = obj.get(key)
            if isinstance(val, str) and val.startswith("ou_"):
                return val.strip()
        for key in ("identities", "user", "identity", "data", "account"):
            sub = obj.get(key)
            found = _extract_open_id(sub)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _extract_open_id(item)
            if found:
                return found
    return ""


def resolve_self_open_id(cli_open_id: str | None = None) -> str:
    """按优先级解析当前用户 open_id：CLI 参数 > 环境变量 > lark-cli auth status --json。"""
    if cli_open_id and cli_open_id.strip():
        return cli_open_id.strip()
    env_oid = os.environ.get("CHAT_AS_ME_SELF_OPEN_ID", "").strip()
    if env_oid:
        return env_oid

    status = lark(["auth", "status", "--json"], tries=1)
    oid = _extract_open_id(status)
    if oid:
        return oid

    sys.exit(
        "无法确定当前用户 open_id：请传入 --self-open-id ou_xxx，"
        "或设置环境变量 CHAT_AS_ME_SELF_OPEN_ID，或先完成 `lark-cli auth login`。"
    )


def _parse_iso_ts(val: str | None) -> float | None:
    if not val:
        return None
    try:
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _parse_ledger_epoch(obj: dict[str, Any]) -> float | None:
    raw = obj.get("epoch")
    if isinstance(raw, (int, float)):
        fval = float(raw)
        if fval > 1e12:
            fval /= 1000.0
        return fval if fval > 1_600_000_000 else None
    if isinstance(raw, str) and raw.strip():
        try:
            fval = float(raw.strip())
            if fval > 1e12:
                fval /= 1000.0
            if fval > 1_600_000_000:
                return fval
        except ValueError:
            pass
    for key in ("ts", "timestamp", "sent_at", "created_at"):
        val = obj.get(key)
        if isinstance(val, (int, float)):
            fval = float(val)
            if fval > 1e12:
                fval /= 1000.0
            if fval > 1_600_000_000:
                return fval
        elif isinstance(val, str):
            ts = _parse_iso_ts(val)
            if ts is not None:
                return ts
    return None


def _find_real_send_invocations(cmd: str) -> list[str]:
    """识别真实 AI 发送命令，过滤读文档、grep、--help、--dry-run、--as bot 及测试脚本。"""
    if not cmd:
        return []
    norm = re.sub(r"\\\r?\n", " ", cmd)
    if _NOISE_CMD_RE.search(norm) and not _SUBPROCESS_SEND_RE.search(norm):
        return []

    invocations: list[str] = []

    def _is_valid_segment(start_pos: int, args_part: str) -> bool:
        if re.search(r"(?:^|\s)(?:--help|-h|--dry-run)(?:\s|$)", args_part):
            return False
        if "--as bot" in args_part:
            return False
        prefix = norm[max(0, start_pos - 80) : start_pos]
        if _DOC_INSPECT_PREFIX_RE.search(prefix):
            return False
        return True

    # 1. lark-cli im +messages-send / +messages-reply
    for m in re.finditer(
        r"""(?:^|[;\n&|(\s'"])(?:\S*/)?lark-cli\s+im\s+\+messages-(send|reply)\b([^\n;|&]*)""",
        norm,
    ):
        subcmd, args_part = m.group(1), m.group(2)
        if not _is_valid_segment(m.start(), args_part):
            continue
        if subcmd == "send" and not ("--user-id" in args_part or "--chat-id" in args_part):
            continue
        if subcmd == "reply" and "--message-id" not in args_part:
            continue
        invocations.append(m.group(0))

    # 2. chat-send.sh
    for m in re.finditer(
        r"""(?:^|[;\n&|(\s'"])(?:\S*/)?chat-send\.sh\b([^\n;|&]*)""",
        norm,
    ):
        args_part = m.group(1)
        if not _is_valid_segment(m.start(), args_part):
            continue
        if not ("--user-id" in args_part or "--chat-id" in args_part):
            continue
        prefix = norm[max(0, m.start() - 80) : m.start()]
        if re.search(r"\bpython3?\b[^\n;|&]*$", prefix):
            continue
        invocations.append(m.group(0))

    # 3. lark-cli api POST /open-apis/im/v1/messages（发贴纸或直调 POST 接口；排除 GET）
    for m in re.finditer(
        r"""(?:^|[;\n&|(\s'"])(?:\S*/)?lark-cli\s+api\s+POST\s+['"]?/open-apis/im/v1/messages(?:/[^\s'"]*)?['"]?([^\n;|&]*)""",
        norm,
    ):
        args_part = m.group(1)
        if not _is_valid_segment(m.start(), args_part):
            continue
        invocations.append(m.group(0))

    return invocations


def _extract_sent_om_ids(out_str: str) -> list[str]:
    """从发送命令 stdout 中精准提取真实发送产生的 om_...，避免误抓同命令里 chat-messages-list 的历史 ID。"""
    if not out_str:
        return []

    found: list[str] = []
    seen: set[str] = set()

    def _add(mid: str) -> None:
        if mid not in seen:
            seen.add(mid)
            found.append(mid)

    # 1. 显式多气泡发送日志：SENT HH:MM:SS om_...
    for m in _SENT_LINE_OM_RE.finditer(out_str):
        _add(m.group(1))

    # 2. 完整 JSON 对象（排除含 "messages" 数组的 chat-messages-list 响应和带 "sender" 的单条历史消息）
    dec = json.JSONDecoder()
    i = 0
    n = len(out_str)
    while i < n:
        pos = out_str.find("{", i)
        if pos < 0:
            break
        try:
            obj, end = dec.raw_decode(out_str, pos)
            i = end
        except Exception:
            i = pos + 1
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("ok") is False:
            continue
        data = obj.get("data")
        if isinstance(data, dict):
            if "messages" not in data and "items" not in data:
                for k in ("message_id", "id"):
                    mid = data.get(k)
                    if isinstance(mid, str) and _REAL_OM_RE.fullmatch(mid):
                        _add(mid)
        elif "messages" not in obj and "sender" not in obj:
            for k in ("message_id", "id"):
                mid = obj.get(k)
                if isinstance(mid, str) and _REAL_OM_RE.fullmatch(mid):
                    _add(mid)

    if found:
        return found

    # 3. 仅当输出不像 chat-messages-list 的历史消息列表时，再走键值/裸 om_ 兜底（覆盖 chat-send.sh / --jq）
    if '"messages"' not in out_str and '"sender"' not in out_str:
        for m in _SENT_KV_OM_RE.finditer(out_str):
            _add(m.group(1))
        if not found:
            for mid in _REAL_OM_RE.findall(out_str):
                _add(mid)

    return found


def _classify_send_command(
    cmd: str, out: str, exit_code: int | None
) -> tuple[bool, list[str]]:
    """判断一条 shell 命令是否为成功的 AI 发送，返回 (is_real_send, sent_om_ids)。"""
    send_invs = _find_real_send_invocations(cmd)
    if not send_invs:
        return False, []

    out_str = out or ""
    if any(marker in out_str for marker in _DRY_OR_BLOCKED_MARKERS):
        return False, []
    is_err = (
        (exit_code is not None and exit_code != 0)
        or '"ok": false' in out_str
        or '"ok":false' in out_str
    )
    if is_err:
        return False, []

    sent_ids = _extract_sent_om_ids(out_str)
    if not sent_ids:
        norm = re.sub(r"\\\r?\n", " ", cmd)
        # 条件分支未触发发送时（无 om_ 输出），不计为已发送
        if re.search(r"\bif\s+\[|\|\|\s*(?:\S*/)?(?:lark-cli|chat-send\.sh)|&&\s*(?:\S*/)?(?:lark-cli|chat-send\.sh)", norm):
            return False, []

    return True, sent_ids


# ---------------- Pure-Python Protobuf Wire Decoder (for Antigravity) ----------------


def _parse_pb_fields(data: bytes) -> list[tuple[int, int, Any]]:
    """轻量 protobuf wire 解码器，返回 [(field_num, wire_type, value)]。"""
    i = 0
    n = len(data)
    res: list[tuple[int, int, Any]] = []
    while i < n:
        key = 0
        shift = 0
        while i < n:
            b = data[i]
            i += 1
            key |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 64:
                return res
        fnum = key >> 3
        wtype = key & 7
        if wtype == 0:
            val = 0
            shift = 0
            while i < n:
                b = data[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 64:
                    return res
            res.append((fnum, wtype, val))
        elif wtype == 1:
            if i + 8 > n:
                break
            res.append((fnum, wtype, data[i : i + 8]))
            i += 8
        elif wtype == 2:
            length = 0
            shift = 0
            while i < n:
                b = data[i]
                i += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 64:
                    return res
            if i + length > n:
                break
            res.append((fnum, wtype, data[i : i + length]))
            i += length
        elif wtype == 5:
            if i + 4 > n:
                break
            res.append((fnum, wtype, data[i : i + 4]))
            i += 4
        else:
            break
    return res


def _extract_agy_ts(meta: bytes | None) -> float | None:
    if not meta:
        return None
    for fnum, wtype, val in _parse_pb_fields(meta):
        if fnum == 1 and wtype == 2:
            sec = None
            nanos = 0
            for sf, sw, sv in _parse_pb_fields(val):
                if sf == 1 and sw == 0:
                    sec = sv
                elif sf == 2 and sw == 0:
                    nanos = sv
            if sec is not None and sec > 1_600_000_000:
                return float(sec) + nanos / 1e9
        elif fnum == 1 and wtype == 0 and val > 1_600_000_000:
            return float(val)
    return None


def _decode_agy_tool_step(payload: bytes) -> tuple[str | None, dict[str, Any], str]:
    """从 Antigravity step_type=132 解出 (tool_name, args_dict, stdout_str)。"""
    tool_name: str | None = None
    args_dict: dict[str, Any] = {}
    out_parts: list[str] = []

    for fnum, wtype, val in _parse_pb_fields(payload):
        if fnum == 5 and wtype == 2:
            for _, sw, sv in _parse_pb_fields(val):
                if sw == 2:
                    sub = {
                        ssf: ssv.decode("utf-8", errors="ignore")
                        for ssf, ssw, ssv in _parse_pb_fields(sv)
                        if ssw == 2
                    }
                    if 2 in sub and 3 in sub and sub[3].startswith("{"):
                        tool_name = sub[2]
                        try:
                            args_dict = json.loads(sub[3])
                        except Exception:
                            args_dict = {}
        elif fnum == 140 and wtype == 2:
            for sf, sw, sv in _parse_pb_fields(val):
                if sf == 2 and sw == 2:
                    sub_stdout = [
                        ssv.decode("utf-8", errors="ignore")
                        for ssf, ssw, ssv in _parse_pb_fields(sv)
                        if ssf == 1 and ssw == 2
                    ]
                    if sub_stdout:
                        out_parts.extend(sub_stdout)
                    else:
                        out_parts.append(sv.decode("utf-8", errors="ignore"))
    return tool_name, args_dict, "\n".join(out_parts)


def _parse_workspace_uris(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        items = json.loads(raw)
        if isinstance(items, list):
            for uri in items:
                s = str(uri or "").strip()
                if s.startswith("file://"):
                    return unquote(s[len("file://") :])
                if s.startswith("/"):
                    return unquote(s)
    except Exception:
        pass
    return ""


# ---------------- Four-Source AI Send Collectors ----------------


def _collect_ledger_sends(cutoff: float, sends_path: Path) -> set[str]:
    ids: set[str] = set()
    if not sends_path.exists():
        return ids
    try:
        lines = sends_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ids

    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        epoch = _parse_ledger_epoch(obj)
        if epoch is None or epoch < cutoff:
            continue
        mid = str(obj.get("message_id") or obj.get("msg_id") or obj.get("om_id") or "").strip()
        if _REAL_OM_RE.fullmatch(mid):
            ids.add(mid)
    return ids


def _collect_claude_sends(
    cutoff: float, file_cutoff: float, projects_dir: Path
) -> tuple[set[str], list[str]]:
    ids: set[str] = set()
    blob_parts: list[str] = []
    if not projects_dir.exists():
        return ids, blob_parts

    candidates = sorted(
        set(projects_dir.glob("*/*.jsonl"))
        | set(projects_dir.glob("*/subagents/*.jsonl"))
        | set(projects_dir.glob("*/*/subagents/*.jsonl"))
    )

    for p in candidates:
        try:
            if p.stat().st_mtime < file_cutoff:
                continue
            raw_text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not any(k in raw_text for k in _SEND_KEYWORDS_STR):
            continue

        tool_results: dict[str, tuple[str, bool]] = {}
        parsed_objs: list[dict[str, Any]] = []
        for ln in raw_text.splitlines():
            if not ln.strip():
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            parsed_objs.append(obj)
            msg = obj.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                for blk in msg["content"]:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                        tid = str(blk.get("tool_use_id") or "")
                        content = blk.get("content")
                        if isinstance(content, list):
                            cstr = "\n".join(
                                str(x.get("text", "")) for x in content if isinstance(x, dict)
                            )
                        else:
                            cstr = str(content or "")
                        tool_results[tid] = (cstr, bool(blk.get("is_error")))

        for obj in parsed_objs:
            ts = _parse_iso_ts(obj.get("timestamp"))
            if ts is not None and ts < cutoff:
                continue
            msg = obj.get("message")
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                continue
            for blk in msg["content"]:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") != "tool_use" or blk.get("name") != "Bash":
                    continue
                inp = blk.get("input") or {}
                cmd = str(inp.get("command") or "")
                if not any(k in cmd for k in _SEND_KEYWORDS_STR):
                    continue
                tuid = str(blk.get("id") or "")
                out_str, is_err = tool_results.get(tuid, ("", False))
                ok, sent_ids = _classify_send_command(cmd, out_str, 1 if is_err else 0)
                if ok:
                    ids.update(sent_ids)
                    blob_parts.append(cmd)

    return ids, blob_parts


def _query_sqlite_ro(
    db_path: Path, sql: str, params: tuple[Any, ...] = ()
) -> list[tuple[Any, ...]]:
    """只读查询 SQLite，WAL 模式下若 mode=ro 因缺 -shm 失败则回退 immutable=1。"""
    base_uri = db_path.resolve().as_uri()
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        con = None
        try:
            con = sqlite3.connect(f"{base_uri}{suffix}", uri=True, timeout=2.0)
            return con.execute(sql, params).fetchall()
        except sqlite3.Error:
            continue
        finally:
            if con is not None:
                con.close()
    return []


def _collect_codex_sends(cutoff: float, codex_db_path: Path) -> tuple[set[str], list[str]]:
    ids: set[str] = set()
    blob_parts: list[str] = []
    if not codex_db_path.exists():
        return ids, blob_parts

    rows = _query_sqlite_ro(
        codex_db_path,
        """
        SELECT item_json
        FROM thread_items
        WHERE created_at_ms >= ?
          AND item_type = 'commandExecution'
          AND (
            item_json LIKE '%messages-send%'
            OR item_json LIKE '%messages-reply%'
            OR item_json LIKE '%chat-send.sh%'
            OR item_json LIKE '%im/v1/messages%'
          )
        """,
        (int(cutoff * 1000),),
    )

    for (ijson,) in rows:
        try:
            obj = json.loads(ijson)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        cmd = str(obj.get("command") or "")
        out = str(obj.get("aggregatedOutput") or "")
        ec = obj.get("exitCode")
        if ec is not None:
            try:
                ec = int(ec)
            except (TypeError, ValueError):
                ec = None
        ok, sent_ids = _classify_send_command(cmd, out, ec)
        if ok:
            ids.update(sent_ids)
            blob_parts.append(cmd)

    return ids, blob_parts


def _collect_agy_sends(
    cutoff: float,
    file_cutoff: float,
    conv_dir: Path,
    summaries_db_path: Path | None,
) -> tuple[set[str], list[str]]:
    ids: set[str] = set()
    blob_parts: list[str] = []
    if not conv_dir.exists():
        return ids, blob_parts

    monitor_dir_env = os.environ.get("CHAT_AS_ME_MONITOR_DIR", "").strip()
    monitor_dir = str(Path(monitor_dir_env).expanduser()).rstrip("/") if monitor_dir_env else ""
    monitor_dir_bytes = (monitor_dir + "/").encode("utf-8") if monitor_dir else b""

    # cid -> (parent_id, workspace_path)
    meta_map: dict[str, tuple[str, str]] = {}
    if summaries_db_path is not None and summaries_db_path.exists():
        for cid, parent_id, ws_uris in _query_sqlite_ro(
            summaries_db_path,
            "SELECT conversation_id, parent_conversation_id, workspace_uris FROM conversation_summaries",
        ):
            meta_map[str(cid)] = (str(parent_id or ""), _parse_workspace_uris(ws_uris))

    def _resolve_ws(cid: str) -> str:
        parent_id, ws = meta_map.get(cid, ("", ""))
        visited = {cid}
        cur = parent_id
        while cur and cur not in visited and not ws:
            visited.add(cur)
            p_parent, p_ws = meta_map.get(cur, ("", ""))
            if p_ws:
                ws = p_ws
            cur = p_parent
        return ws

    for db_path in sorted(conv_dir.glob("*.db")):
        try:
            if db_path.stat().st_mtime < file_cutoff:
                continue
        except OSError:
            continue

        cid = db_path.stem
        ws = _resolve_ws(cid)
        if monitor_dir and ws.rstrip("/") == monitor_dir:
            continue

        rows = _query_sqlite_ro(
            db_path,
            "SELECT metadata, step_payload FROM steps WHERE step_type = 132",
        )
        if not rows:
            continue

        for meta, payload in rows:
            if not payload or b"run_command" not in payload:
                continue
            if not any(k in payload for k in _SEND_KEYWORDS_BYTES):
                continue
            if monitor_dir_bytes and monitor_dir_bytes in payload and any(
                k in payload for k in (b"monitor.py", b"test_scripts.py", b"test_refresh_style.py", b"test_monitor.py")
            ):
                continue
            ts = _extract_agy_ts(meta)
            if ts is not None and ts < cutoff:
                continue
            tname, args_dict, out_str = _decode_agy_tool_step(payload)
            if tname != "run_command":
                continue
            cmd = str(args_dict.get("CommandLine") or "")
            m_ec = re.search(r"Command exited with code (\d+)", out_str)
            ec = int(m_ec.group(1)) if m_ec else None
            ok, sent_ids = _classify_send_command(cmd, out_str, ec)
            if ok:
                ids.update(sent_ids)
                blob_parts.append(cmd)

    return ids, blob_parts


def collect_ai_sends(
    since: datetime.datetime,
    *,
    sends_path: Path | None = None,
    claude_projects_dir: Path | None = None,
    codex_db_path: Path | None = None,
    agy_conversations_dir: Path | None = None,
    agy_summaries_db_path: Path | None = None,
) -> tuple[set[str], str, dict[str, int]]:
    """汇总四源 AI 代发索引，返回 (ai_ids, ai_blob, counts)。"""
    cutoff = since.timestamp()
    file_cutoff = cutoff - 86400

    if sends_path is None:
        state_dir = os.environ.get("CHAT_AS_ME_STATE_DIR")
        base_state = Path(state_dir).expanduser() if state_dir else (Path.home() / ".local" / "state" / "chat-as-me")
        sends_path = base_state / "sends.jsonl"
    if claude_projects_dir is None:
        claude_projects_dir = Path.home() / ".claude" / "projects"
    if codex_db_path is None:
        codex_db_path = Path.home() / ".codex" / "thread_history_1.sqlite"
    if agy_conversations_dir is None:
        agy_conversations_dir = Path.home() / ".gemini" / "antigravity" / "conversations"
        if agy_summaries_db_path is None:
            agy_summaries_db_path = Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"

    ledger_ids = _collect_ledger_sends(cutoff, Path(sends_path))
    claude_ids, claude_blob = _collect_claude_sends(cutoff, file_cutoff, Path(claude_projects_dir))
    codex_ids, codex_blob = _collect_codex_sends(cutoff, Path(codex_db_path))
    agy_ids, agy_blob = _collect_agy_sends(
        cutoff,
        file_cutoff,
        Path(agy_conversations_dir),
        Path(agy_summaries_db_path) if agy_summaries_db_path is not None else None,
    )

    ai_ids = ledger_ids | claude_ids | codex_ids | agy_ids
    ai_blob = "\n".join(claude_blob + codex_blob + agy_blob)
    counts = {
        "ledger": len(ledger_ids),
        "claude": len(claude_ids),
        "codex": len(codex_ids),
        "agy": len(agy_ids),
    }
    return ai_ids, ai_blob, counts


def is_ai(text: str, blob: str) -> bool:
    t = text.strip()
    if len(t) < 2 or not blob:
        return False
    return any(q in blob for q in ("'" + t + "'", '\\"' + t + '\\"', '"' + t + '"'))


def sticker_key(mid: str) -> str:
    d = lark(["api", "GET", f"/open-apis/im/v1/messages/{mid}", "--as", "user"])
    try:
        return json.loads(d["data"]["items"][0]["body"]["content"])["file_key"]
    except (TypeError, KeyError, IndexError, ValueError):
        return "?"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="refresh_style.py",
        description="只读统计最近 N 天手打飞书消息中的同事称呼、表情包与 emoji 习惯（自动过滤 AI 代发）",
    )
    p.add_argument("days", nargs="?", type=int, default=8, help="回溯天数（默认 8）")
    p.add_argument(
        "--self-open-id",
        default=None,
        help="当前用户的飞书 open_id（缺省读取 CHAT_AS_ME_SELF_OPEN_ID 或自动从 lark-cli auth status 获取）",
    )
    p.add_argument(
        "--base-dir",
        default=None,
        help="包含 nicknames.md / stickers.md 的目录（默认脚本所在目录）",
    )
    return p


def main(
    days: int | None = None,
    *,
    self_open_id: str | None = None,
    now: datetime.datetime | None = None,
    base_dir: Path | None = None,
    ai_sources: dict[str, Any] | None = None,
) -> Path:
    if days is None and base_dir is None and self_open_id is None and len(sys.argv) > 1:
        args = build_parser().parse_args()
        days = args.days
        self_open_id = args.self_open_id
        if args.base_dir:
            base_dir = Path(args.base_dir).expanduser()
    elif days is None:
        days = 8

    me = resolve_self_open_id(self_open_id)
    tz = datetime.timezone(datetime.timedelta(hours=8))
    if now is None:
        now = datetime.datetime.now(tz)
    since = now - datetime.timedelta(days=days)
    root = Path(base_dir) if base_dir is not None else HERE

    ai_ids, ai_blob, counts = collect_ai_sends(since, **(ai_sources or {}))
    nick_path = root / "nicknames.md"
    known = nick_path.read_text(encoding="utf-8") if nick_path.exists() else ""
    stick_path = root / "stickers.md"
    stick_text = stick_path.read_text(encoding="utf-8") if stick_path.exists() else ""
    stickers = {k: s for s, k in STICKER_RE.findall(stick_text)}

    lst = lark(["im", "+chat-list", "--as", "user", "--types", "p2p,group", "--sort", "active_time",
                "--page-all", "--format", "json"]) or {}
    chats = (lst.get("data") or {}).get("items") or (lst.get("data") or {}).get("chats") or []
    if not chats:
        sys.exit("列不出会话（lark-cli im +chat-list 失败或为空），没写报告")
    out = [f"# 称呼和表情周报 {since:%m-%d} ～ {now:%m-%d %H:%M}", ""]
    cand = defaultdict(list)
    cand_n = Counter()
    voc_rows, stick_rows, emo_rows = [], [], []
    n_me = n_ai = 0
    for c in chats:
        cid, name = c.get("chat_id"), c.get("name") or "?"
        p2p = (c.get("chat_mode") or c.get("chat_type")) == "p2p"
        d = lark(["im", "+chat-messages-list", "--as", "user", "--chat-id", cid,
                  "--start", since.isoformat(timespec="seconds"), "--order", "asc",
                  "--page-size", "50", "--page-all", "--page-limit", "40", "--no-reactions",
                  "--format", "json"])
        msgs = ((d or {}).get("data") or {}).get("messages") or []
        if not msgs:
            continue
        voc, emo = Counter(), Counter()
        for i, m in enumerate(msgs):
            who_me = m["sender"]["id"] == me
            mid = m.get("message_id") or ""
            body = re.sub(r"https?://\S+", "", m.get("content") or "")
            if who_me:
                if (mid and mid in ai_ids) or (m["msg_type"] in ("text", "post") and is_ai(body, ai_blob)):
                    n_ai += 1
                    continue
            if not who_me and m["sender"].get("sender_type") not in (None, "user"):
                continue  # 机器人的消息不算
            sender = "我" if who_me else (m["sender"].get("name") or "?")
            if who_me:
                n_me += 1
            if m["msg_type"] in ("text", "post"):
                if who_me:
                    v = VOC_RE.match(body.strip())
                    if p2p and v:
                        voc[v.group(1)] += 1
                    emo.update(EMOJI_RE.findall(body))
                for g in NAME_RE.findall(body):
                    t = next(x for x in g if x)
                    if t.lower() in SKIP or t in known:
                        continue
                    cand_n[t] += 1
                    if len(cand[t]) < 3:
                        cand[t].append(f"{m['create_time'][5:]}［{name[:8]}］{sender}：{body[:40]}")
            elif who_me and m["msg_type"] == "sticker":
                k = sticker_key(m["message_id"])
                prev = next((x for x in reversed(msgs[:i]) if x["msg_type"] != "sticker"), None)
                ctx = f"{'我' if prev and prev['sender']['id'] == me else (prev or {}).get('sender', {}).get('name', '')}：{(prev or {}).get('content', '')[:35]}"
                stick_rows.append(f"- {m['create_time'][5:]}［{name}］{stickers.get(k, '新 ' + k)} ← {ctx}")
        if voc:
            voc_rows.append(f"- {name}：{dict(voc.most_common(6))}")
        if emo:
            emo_rows.append(f"- {name}：{dict(emo.most_common(8))}")
    out += [
        f"我手打 {n_me} 条，认出 AI 替发 {n_ai} 条（已去掉；"
        f"AI 索引：ledger {counts['ledger']} / claude {counts['claude']} / "
        f"codex {counts['codex']} / agy {counts['agy']}）。",
        "",
        "## 私聊里我当面怎么称呼对方", "", *(voc_rows or ["- 无"]), "",
        "## 表里没有的叫法（出现 2 次以上）", "",
    ]
    out += [f"- {t}（{n} 次）：" + " | ".join(cand[t]) for t, n in cand_n.most_common() if n >= 2] or ["- 无"]
    out += ["", "## 我发的表情包", "", *(stick_rows or ["- 无"]), "", "## 我用的 emoji", "", *(emo_rows or ["- 无"])]
    rep = root / "refresh" / f"{now:%Y-%m-%d}.md"
    rep.parent.mkdir(exist_ok=True)
    rep.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(rep)
    return rep


if __name__ == "__main__":
    main()
