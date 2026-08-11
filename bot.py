import asyncio
import functools
import json
import msvcrt
import os
import re
import shutil
import sqlite3
import sys
import time
import traceback

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import task_manager

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# 优先 OPENCODE_CMD，未设置时自动从 PATH 查找 opencode
OPENCODE_CMD = os.getenv("OPENCODE_CMD", "").strip() or shutil.which("opencode") or ""
OPENCODE_MODEL = os.getenv("OPENCODE_MODEL", "").strip()
DEFAULT_WORKDIR = os.getenv("OPENCODE_WORKDIR", "").strip()
OPENCODE_TIMEOUT = int(os.getenv("OPENCODE_TIMEOUT", "600"))
ALLOWED_USER_IDS = {
    int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip().isdigit()
}
ADMIN_USER_IDS = (
    {int(x) for x in os.getenv("ADMIN_USER_IDS", "").split(",") if x.strip().isdigit()}
    or ALLOWED_USER_IDS
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "state.json")
LOCK_FILE = os.path.join(BASE_DIR, "bot.lock")
PID_FILE = os.path.join(BASE_DIR, "bot.pid")
DB_PATH = os.path.join(
    os.path.expanduser("~"), ".local", "share", "opencode", "opencode.db"
)
MAX_REPLY_LEN = 4000

task_lock = asyncio.Lock()
state_lock = asyncio.Lock()
current_proc: asyncio.subprocess.Process | None = None
cancel_requested = False

tm = task_manager.TaskManager()

if not BOT_TOKEN:
    raise SystemExit("未配置 BOT_TOKEN，请先在 .env 文件中填入你的 Bot Token")
if not OPENCODE_CMD:
    raise SystemExit("未配置 OPENCODE_CMD，请检查 .env")


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        try:
            backup = STATE_FILE + f".corrupt.{int(time.time())}"
            shutil.copy2(STATE_FILE, backup)
            print(f"[state corrupt] {e} 已备份到 {backup}", file=sys.stderr)
        except Exception:
            pass
        return {}


def session_owner(state: dict, session_id: str) -> str | None:
    """返回拥有该会话的用户 ID 字符串；无归属（电脑会话）返回 None"""
    for uid, us in state.items():
        if session_id in us.get("bot_sessions", []):
            return uid
    return None


def can_access_session(state: dict, user_id: int, session_id: str) -> bool:
    owner = session_owner(state, session_id)
    if owner is None:
        return user_id in ADMIN_USER_IDS
    return owner == str(user_id)


def query_sessions(limit: int = 10, user_id: int | None = None) -> list[dict]:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        cur = con.execute(
            "SELECT s.id, s.title, s.time_created, "
            "(SELECT COUNT(*) FROM message m WHERE m.session_id = s.id) AS msg_count "
            "FROM session s ORDER BY s.time_created DESC LIMIT ?",
            (limit,),
        )
        rows = cur.fetchall()
    finally:
        con.close()
    items = [
        {
            "id": r[0],
            "title": r[1] or "(无标题)",
            "time": r[2] / 1000 if r[2] else 0,
            "msg_count": r[3] or 0,
        }
        for r in rows
    ]
    if user_id is not None:
        state = load_state()
        items = [s for s in items if can_access_session(state, user_id, s["id"])]
    return items


def session_exists(session_id: str) -> bool:
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            cur = con.execute("SELECT 1 FROM session WHERE id = ?", (session_id,))
            return cur.fetchone() is not None
        finally:
            con.close()
    except Exception:
        return False


def resolve_session(part: str) -> str | None:
    """支持完整 ID 或短前缀匹配，唯一匹配才返回"""
    if session_exists(part):
        return part
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT id FROM session WHERE id LIKE ?", (part + "%",)
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return None
    if len(rows) == 1:
        return rows[0][0]
    if len(rows) > 1:
        return f"__AMBIGUOUS:{len(rows)}__"
    return None


def query_history(session_id: str, limit: int = 10) -> list[dict]:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        cur = con.execute(
            "SELECT m.data, p.data FROM message m "
            "JOIN part p ON p.message_id = m.id "
            "WHERE m.session_id = ? AND json_extract(p.data, '$.type') = 'text' "
            "ORDER BY m.time_created DESC LIMIT ?",
            (session_id, limit),
        )
        rows = cur.fetchall()
    finally:
        con.close()
    items = []
    for m_data, p_data in rows:
        try:
            role = json.loads(m_data).get("role", "?")
            text = json.loads(p_data).get("text", "")
        except Exception:
            continue
        if text:
            items.append({"role": role, "text": text})
    items.reverse()
    return items


def _write_state(state: dict) -> bool:
    """原子写 state；成功返回 True，失败返回 False（不 raise，旧调用兼容）"""
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False


async def save_state(state: dict) -> None:
    async with state_lock:
        _write_state(state)


def get_user_state(user_id: int) -> dict:
    state = load_state()
    key = str(user_id)
    return state.setdefault(key, {})


async def persist_user(user_id: int, data: dict) -> None:
    async with state_lock:
        state = load_state()
        state[str(user_id)] = data
        _write_state(state)


ALLOWED_USER_FIELDS = frozenset({"workdir", "model", "session_id"})


async def update_user_fields(user_id: int, fields: dict) -> bool:
    """字段级更新普通用户配置（白名单限定），锁内重读最新 state，禁止整体覆盖。
    返回写入是否成功（True/False）"""
    unknown = set(fields) - ALLOWED_USER_FIELDS
    if unknown:
        raise ValueError(f"不允许更新字段: {sorted(unknown)}")
    async with state_lock:
        state = load_state()
        us = state.setdefault(str(user_id), {})
        us.update(fields)
        return _write_state(state)


async def update_user_session(user_id: int, new_session: str) -> None:
    """锁内重读最新 state，仅更新 session_id 与 bot_sessions（不覆盖 model/workdir 等）"""
    async with state_lock:
        state = load_state()
        us = state.setdefault(str(user_id), {})
        us["session_id"] = new_session
        bot_sids = list(us.get("bot_sessions", []))
        if new_session not in bot_sids:
            bot_sids.insert(0, new_session)
        us["bot_sessions"] = bot_sids[:50]
        ok = _write_state(state)
        if not ok:
            print(f"[state write fail] update_user_session user={user_id}", file=sys.stderr)


async def safe_send(update: Update, text: str) -> None:
    try:
        await update.message.reply_text(text)
    except Exception as e:
        print(f"[send fail] {e}", file=sys.stderr)


def parse_ascii_int(value: str, default=None):
    """只接受 ASCII 纯数字；非法输入（²/１２/abc/-1）安全返回 default"""
    v = value.strip()
    if v and v.isascii() and v.isdigit():
        return int(v)
    return default


MODELS_CACHE_TTL = 60
MODELS_CACHE_TIMEOUT = 30
models_cache = {"ts": 0.0, "data": None}
models_lock = asyncio.Lock()


def _split_model(full: str) -> tuple[str, str] | None:
    parts = full.split("/")
    if len(parts) != 2:
        return None
    provider, model = parts
    if not provider or not model:
        return None
    return provider, model


def _model_group(provider: str) -> str:
    if provider == "opencode":
        return "免费组"
    if provider == "opencode-go":
        return "Go组"
    return "其它"


GROUP_ORDER = ("免费组", "Go组", "其它")


def build_numbered_models(items: list[dict]) -> list[dict]:
    """统一分组+排序+编号（免费组→Go组→其它，连续编号）。
    /models 展示与 /model <编号> 选择必须共用此函数，禁止各自排序。"""
    numbered = []
    for gname in GROUP_ORDER:
        for it in items:
            if it["group"] == gname:
                numbered.append(
                    {"index": len(numbered) + 1, "full": it["full"], "group": gname}
                )
    return numbered


async def get_models(force: bool = False) -> list[dict] | None:
    """获取可用模型列表（opencode models 动态查询 + 60s 缓存）。
    返回 None 表示获取失败（不覆盖已有缓存）。"""
    now = time.time()
    if not force and models_cache["data"] and now - models_cache["ts"] < MODELS_CACHE_TTL:
        return models_cache["data"]
    async with models_lock:
        now = time.time()
        if not force and models_cache["data"] and now - models_cache["ts"] < MODELS_CACHE_TTL:
            return models_cache["data"]
        try:
            proc = await asyncio.create_subprocess_exec(
                OPENCODE_CMD,
                "models",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception:
            return None
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=MODELS_CACHE_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await asyncio.wait_for(proc.communicate(), timeout=5)
            except Exception:
                pass
            return None
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        out = stdout.decode("utf-8", errors="replace")
        items = []
        for line in out.splitlines():
            full = line.strip()
            if not full or full.startswith("["):
                continue
            parts = _split_model(full)
            if not parts:
                continue
            provider, model = parts
            items.append(
                {"provider": provider, "model": model, "full": full, "group": _model_group(provider)}
            )
        if not items:
            return None
        models_cache["ts"] = time.time()
        models_cache["data"] = items
        return items


async def safe_edit(message, text: str) -> None:
    try:
        await message.edit_text(text)
    except Exception as e:
        print(f"[edit fail] {e}", file=sys.stderr)


async def safe_delete(message) -> None:
    try:
        await message.delete()
    except Exception as e:
        print(f"[delete fail] {e}", file=sys.stderr)


async def is_allowed(update: Update) -> bool:
    if update.effective_chat.type != "private":
        return False
    if not ALLOWED_USER_IDS:
        return False
    return update.effective_user.id in ALLOWED_USER_IDS


def require_auth(func):
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await is_allowed(update):
            if update.message:
                try:
                    await update.message.reply_text("未授权的用户。")
                except Exception as e:
                    print(f"[send fail] {e}", file=sys.stderr)
            return
        return await func(update, context)

    return wrapper


async def run_opencode(
    prompt: str, session_id: str | None, model: str, workdir: str
) -> tuple[str, str | None]:
    global current_proc, cancel_requested
    cancel_requested = False

    cmd = [OPENCODE_CMD, "run", "--format", "json"]
    if model:
        cmd += ["-m", model]
    if session_id:
        cmd += ["-s", session_id]
    cmd.append(prompt)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=workdir or None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    current_proc = proc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=OPENCODE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return "[超时] opencode 执行超过 {} 秒，已终止".format(OPENCODE_TIMEOUT), None
    finally:
        current_proc = None

    if cancel_requested:
        return "[已取消] 任务已终止。", None

    out_text = stdout.decode("utf-8", errors="replace")
    err_text = stderr.decode("utf-8", errors="replace").strip()

    new_session = None
    texts = []
    for line in out_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except Exception:
            continue
        if evt.get("sessionID"):
            new_session = evt["sessionID"]
        if evt.get("type") == "text" and isinstance(evt.get("part"), dict):
            t = evt["part"].get("text")
            if t:
                texts.append(t)

    if texts:
        return "\n".join(texts).strip(), new_session
    if proc.returncode != 0:
        return f"[执行失败] 退出码 {proc.returncode}\n{err_text[-1500:]}", None
    return "[无输出]", new_session


def split_reply(text: str) -> list[str]:
    if len(text) <= MAX_REPLY_LEN:
        return [text]
    parts = []
    while len(text) > MAX_REPLY_LEN:
        parts.append(text[:MAX_REPLY_LEN])
        text = text[MAX_REPLY_LEN:]
    if text:
        parts.append(text)
    return parts


@require_auth
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "私人 Coding Agent 已就绪。\n"
        "直接发送消息，我会交给 opencode 执行并返回结果（自动续接上次会话）。\n"
        "/help 查看全部命令"
    )


@require_auth
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "可用命令：\n"
        "/help - 本帮助\n"
        "/status - 查看当前配置\n"
        "/new - 重置会话（开启新任务）\n"
        "/sessions [数量|--all] - 列出会话（📱手机/💻电脑）\n"
        "/attach <会话ID> - 续接指定会话\n"
        "/history [N] - 回看当前会话最近对话\n"
        "/cancel <任务ID或编号> - 取消任务（无参显示当前任务）\n"
        "/tasks [N] - 查看我的任务列表\n"
        "/stats - token 用量统计\n"
        "/workdir [路径] - 查看或切换工作目录\n"
        "/model [名称|编号] - 查看或切换模型（/models 看列表）\n"
        "/session - 查看当前会话 ID\n\n"
        "直接发消息或文件 = 交给 opencode 执行（自动续接上次会话）"
    )


@require_auth
async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    us = get_user_state(uid)
    pid = "未知"
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            pid = f.read().strip()
    except Exception:
        pass
    await update.message.reply_text(
        f"模型: {us.get('model') or OPENCODE_MODEL or '(默认)'}\n"
        f"工作目录: {us.get('workdir') or DEFAULT_WORKDIR or '(当前目录)'}\n"
        f"会话: {us.get('session_id') or '(无，下次将新建)'}\n"
        f"超时: {OPENCODE_TIMEOUT}s\n"
        f"进程 PID: {pid}\n"
        f"allow list: {sorted(ALLOWED_USER_IDS) if ALLOWED_USER_IDS else '拒绝所有（未配置）'}"
    )


@require_auth
async def new_session(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    await update_user_fields(uid, {"session_id": None})
    await update.message.reply_text("已重置会话，下一条消息将开启全新会话。")


@require_auth
async def session_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    us = get_user_state(uid)
    sid = us.get("session_id")
    await update.message.reply_text(sid or "暂无会话（下一条消息将新建）")


@require_auth
async def workdir_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    us = get_user_state(uid)
    args = context.args
    if not args:
        cur = us.get("workdir") or DEFAULT_WORKDIR or os.getcwd()
        await update.message.reply_text(f"当前工作目录: {cur}")
        return
    path = " ".join(args).strip()
    path = os.path.expandvars(os.path.expanduser(path))
    if not os.path.isdir(path):
        await update.message.reply_text(f"目录不存在: {path}")
        return
    await update_user_fields(uid, {"workdir": path})
    await update.message.reply_text(f"工作目录已切换: {path}")


@require_auth
async def models_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    us = get_user_state(uid)
    current = us.get("model") or OPENCODE_MODEL or ""
    items = await get_models()
    if not items:
        await safe_send(update, "获取模型列表失败，请稍后重试（/models 再试一次）。")
        return

    numbered = build_numbered_models(items)
    lines = [f"📌 当前模型: {current or '(未设置)'}", ""]
    cur_group = None
    for m in numbered:
        if m["group"] != cur_group:
            cur_group = m["group"]
            lines.append(f"{cur_group}:")
        mark = "  ← 当前" if m["full"] == current else ""
        lines.append(f"#{m['index']}  {m['full']}{mark}")
    lines += ["", "用法: /model <编号> 或 /model provider/模型名"]
    await safe_send(update, "\n".join(lines))


@require_auth
async def model_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    us = get_user_state(uid)
    args = context.args
    if not args:
        cur = us.get("model") or OPENCODE_MODEL or "(未设置，使用默认)"
        await safe_send(update, f"当前模型: {cur}\n/models 查看可选模型列表")
        return

    ref = " ".join(args).strip()
    target = None

    num = parse_ascii_int(ref)
    if num is not None:
        items = await get_models()
        if not items:
            await safe_send(update, "获取模型列表失败，无法按编号切换，请稍后重试。")
            return
        numbered = build_numbered_models(items)
        if num < 1 or num > len(numbered):
            await safe_send(update, f"编号 {num} 超出范围（可用 /models 查看）。")
            return
        target = numbered[num - 1]["full"]
    else:
        parts = _split_model(ref)
        if not parts:
            await safe_send(
                update,
                "模型格式无效。用法: /model <编号> 或 /model provider/模型名\n"
                "例如: /model opencode-go/glm-5.2",
            )
            return
        target = ref

    ok = await update_user_fields(uid, {"model": target})
    if ok:
        await safe_send(update, f"模型已切换: {target}")
    else:
        await safe_send(update, "保存失败，请重试。")


@require_auth
async def sessions_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    us = get_user_state(uid)
    bot_sids = set(us.get("bot_sessions", []))

    args = context.args or []
    show_all = "--all" in args
    limit = 10
    for a in args:
        v = parse_ascii_int(a)
        if v is not None:
            limit = min(v, 50)
            break

    try:
        rows = query_sessions(max(limit, 1), user_id=uid)
    except Exception:
        await safe_send(update, "无法读取会话数据库。")
        return
    if not rows:
        await safe_send(update, "暂无会话。")
        return

    lines = []
    idx = 1
    for s in rows:
        title = s["title"].replace("\n", " ")[:28]
        if not show_all and title.startswith("New session -"):
            continue
        src = "📱" if s["id"] in bot_sids else "💻"
        ts = ""
        if s["time"]:
            ts = "  " + time.strftime("%m-%d %H:%M", time.localtime(s["time"]))
        lines.append(
            f"{idx}. {src} {title}  [{s['msg_count']}条]{ts}\n"
            f"     ID: {s['id'][:10]}…"
        )
        idx += 1
    if not lines:
        await safe_send(update, "没有可显示的会话（可用 /sessions --all 查看全部）。")
        return
    text = "📱手机端 💻电脑端（/attach <ID> 续接）：\n" + "\n".join(lines)
    for part in split_reply(text):
        await safe_send(update, part)


@require_auth
async def attach_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    us = get_user_state(uid)
    args = context.args
    if not args:
        cur = us.get("session_id")
        await update.message.reply_text(
            f"当前挂载会话: {cur or '(无，下条消息将新建)'}\n"
            "用法: /attach <会话ID>"
        )
        return
    sid = args[0].strip()
    resolved = resolve_session(sid)
    if resolved is None:
        await update.message.reply_text(f"会话不存在: {sid}")
        return
    if resolved.startswith("__AMBIGUOUS__"):
        await update.message.reply_text(
            f"前缀 {sid} 匹配 {resolved.split(':')[1]} 个会话，请用更长的前缀。"
        )
        return
    if not can_access_session(load_state(), uid, resolved):
        await update.message.reply_text("无权访问该会话。")
        return
    await update_user_fields(uid, {"session_id": resolved})
    await update.message.reply_text(
        f"已挂载会话 {resolved[:10]}…（完整 {resolved}）\n下条消息将续接该会话。"
    )


@require_auth
async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    args = context.args
    if not args:
        cur = tm.running
        if cur and cur.user_id == uid:
            await safe_send(
                update,
                f"当前运行任务: {cur.task_id}（{cur.describe()}，已运行 {int(cur.elapsed())}s）\n"
                "用法: /cancel <task_id 或 编号>",
            )
        else:
            await safe_send(
                update, "当前没有你的任务在运行。\n用法: /cancel <task_id 或 编号>"
            )
        return
    task = tm.resolve_task_ref(uid, args[0].strip())
    if task is None:
        await safe_send(update, "任务不存在或无权取消。")
        return
    msg = await tm.cancel(task.task_id, uid)
    await safe_send(update, msg)


STATUS_ICON = {
    task_manager.STATUS_QUEUED: "⏳",
    task_manager.STATUS_RUNNING: "🔄",
    task_manager.STATUS_COMPLETED: "✅",
    task_manager.STATUS_FAILED: "❌",
    task_manager.STATUS_CANCELLED: "⛔",
}


@require_auth
async def tasks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    limit = 20
    for a in (context.args or []):
        v = parse_ascii_int(a)
        if v is not None:
            limit = min(v, 50)
            break
    items = tm.list_tasks(uid, limit)
    if not items:
        await safe_send(update, "暂无任务。发送消息或文件即可提交任务。")
        return
    lines = []
    for idx, t in enumerate(items, 1):
        icon = STATUS_ICON.get(t.status, "•")
        dur = ""
        if t.status == task_manager.STATUS_QUEUED:
            dur = "  等待中"
        elif t.status == task_manager.STATUS_RUNNING:
            dur = f"  {int(t.elapsed())}s"
        elif t.end_time:
            dur = f"  {int(t.elapsed())}s"
        lines.append(f"#{idx} {icon} {t.describe()}{dur}")
    await safe_send(
        update,
        f"我的任务（最近 {len(items)} 条）：\n" + "\n".join(lines)
        + "\n\n任务编号会随列表刷新变化，取消前请先执行 /tasks。",
    )


@require_auth
async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    us = get_user_state(uid)
    sid = us.get("session_id")
    if not sid:
        await safe_send(update, "当前没有会话，先发一条消息开启会话。")
        return
    if not can_access_session(load_state(), uid, sid):
        await safe_send(update, "无权访问该会话。")
        return

    n = 10
    for a in (context.args or []):
        v = parse_ascii_int(a)
        if v is not None:
            n = min(v, 30)
            break

    try:
        items = query_history(sid, n)
    except Exception:
        await safe_send(update, "无法读取会话历史。")
        return
    if not items:
        await safe_send(update, "该会话还没有文本对话。")
        return

    role_map = {"user": "👤 我", "assistant": "🤖 Agent"}
    lines = []
    for it in items:
        role = role_map.get(it["role"], it["role"])
        text = it["text"].replace("\n", " ")[:120]
        lines.append(f"{role}: {text}")
    text = f"会话 {sid[:12]}… 最近 {len(items)} 条：\n" + "\n".join(lines)
    for part in split_reply(text):
        await safe_send(update, part)


@require_auth
async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        proc = await asyncio.create_subprocess_exec(
            OPENCODE_CMD,
            "stats",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as e:
        await safe_send(update, f"stats 执行失败：{e}")
        return
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:
            pass
        await safe_send(update, "stats 查询超时。")
        return
    except Exception as e:
        await safe_send(update, f"stats 执行失败：{e}")
        return
    out = stdout.decode("utf-8", errors="replace")
    out = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out).strip()
    await safe_send(update, out[:3800] or "[无数据]")


async def run_task(update: Update, prompt: str) -> None:
    uid = update.effective_user.id
    us = get_user_state(uid)
    model = us.get("model") or OPENCODE_MODEL or None
    workdir = us.get("workdir") or DEFAULT_WORKDIR or None
    session_id = us.get("session_id") or None

    status_msg = await update.message.reply_text("⏳ 排队中，请稍候…")

    async def on_update(task: task_manager.Task) -> None:
        if task.status == task_manager.STATUS_RUNNING:
            await safe_edit(status_msg, "⏳ 正在执行，请稍候…")
        elif task.status in (
            task_manager.STATUS_COMPLETED,
            task_manager.STATUS_FAILED,
            task_manager.STATUS_CANCELLED,
        ):
            await safe_delete(status_msg)
            if task.new_session:
                await update_user_session(uid, task.new_session)
            text = task.result or "[无结果]"
            for part in split_reply(text):
                await safe_send(update, part)
                await asyncio.sleep(0.3)

    try:
        task = tm.submit(
            user_id=uid,
            prompt=prompt,
            opencode_cmd=OPENCODE_CMD,
            session_id=session_id,
            model=model,
            workdir=workdir,
            timeout=OPENCODE_TIMEOUT,
            on_update=on_update,
        )
    except RuntimeError as e:
        await safe_delete(status_msg)
        await safe_send(update, str(e))
        return

    busy = tm.running is not None or not tm.queue.empty()
    suffix = "（有任务在执行，已排队）" if busy else ""
    await safe_send(
        update, f"📥 任务已提交 ID: {task.task_id}{suffix}\n/tasks 查看状态"
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_allowed(update):
        await safe_send(update, "未授权的用户。")
        return

    prompt = update.message.text.strip()
    if not prompt:
        return

    await run_task(update, prompt)


TG_FILES_DIR = os.path.join(BASE_DIR, "tg_files")
MAX_FILE_SIZE = 20 * 1024 * 1024


def safe_filename(name: str) -> str:
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if not name or name in (".", ".."):
        name = f"file_{int(time.time())}"
    return name


def confine_path(base_dir: str, path: str) -> bool:
    try:
        return os.path.commonpath([os.path.realpath(base_dir), os.path.realpath(path)]) == os.path.realpath(base_dir)
    except ValueError:
        return False


@require_auth
async def handle_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if msg.document:
        f = msg.document
        raw_name = f.file_name or f"doc_{msg.message_id}"
    elif msg.photo:
        f = max(msg.photo, key=lambda p: p.file_size or 0)
        raw_name = f"photo_{msg.message_id}.jpg"
    else:
        return

    if getattr(f, "file_size", 0) and f.file_size > MAX_FILE_SIZE:
        await safe_send(
            update,
            f"文件太大（{f.file_size // 1024 // 1024}MB），超过 20MB 下载上限。",
        )
        return

    name = safe_filename(raw_name)
    os.makedirs(TG_FILES_DIR, exist_ok=True)
    path = os.path.join(TG_FILES_DIR, f"{int(time.time())}_{name}")
    if not confine_path(TG_FILES_DIR, path):
        await safe_send(update, "非法文件名，已拒绝。")
        return
    try:
        tf = await context.bot.get_file(f.file_id)
        await tf.download_to_drive(path)
    except Exception as e:
        await safe_send(update, f"文件下载失败：{e}")
        return

    if os.path.getsize(path) > MAX_FILE_SIZE:
        try:
            os.remove(path)
        except Exception:
            pass
        await safe_send(update, "文件实际超过 20MB 下载上限，已删除。")
        return

    size_kb = os.path.getsize(path) // 1024
    prompt = (
        f"用户发送了一个文件：{path}（大小 {size_kb}KB，文件名 {name}）。\n"
        "请分析这个文件：如果是代码/文档/配置，解读内容和要点；"
        "如果是二进制或压缩包，先判断文件类型再分析。"
    )
    await run_task(update, prompt)


def acquire_single_instance() -> None:
    global lock_handle
    lock_handle = open(LOCK_FILE, "a+")
    lock_handle.seek(0)
    try:
        msvcrt.locking(lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        print("另一个 Bot 实例已在运行（锁被占用），退出。")
        sys.exit(1)
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))


async def post_init(app) -> None:
    tm.start()


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    traceback.print_exc(file=sys.stderr)
    try:
        chat = getattr(update, "effective_chat", None)
        if chat is not None:
            await context.bot.send_message(chat.id, "⚠️ 内部错误，请稍后重试。")
    except Exception:
        pass


async def post_shutdown(app) -> None:
    await tm.stop()


def main() -> None:
    acquire_single_instance()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_error_handler(error_handler)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("new", new_session))
    app.add_handler(CommandHandler("session", session_cmd))
    app.add_handler(CommandHandler("workdir", workdir_cmd))
    app.add_handler(CommandHandler("model", model_cmd))
    app.add_handler(CommandHandler("models", models_cmd))
    app.add_handler(CommandHandler("sessions", sessions_cmd))
    app.add_handler(CommandHandler("attach", attach_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("tasks", tasks_cmd))
    app.add_handler(CommandHandler("history", history_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, handle_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    print("Bot gateway 已启动... (Ctrl+C 停止)")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
