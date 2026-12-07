"""
Бот-рассылка по группам филиалов KFC (Telegram), версия 2.

Возможности:
  • рассылка любого сообщения/альбома из личного чата во все или выбранные группы
  • предпросмотр и подтверждение перед отправкой (можно отключить)
  • отложенная отправка (в заданное время)
  • выбор филиалов кнопками (с постраничной навигацией) и сохранение наборов (пресетов)
  • удаление рассылки из всех групп одной командой / кнопкой
  • правка рассылки: отредактировали сообщение у бота — исправится во всех группах
  • повтор отправки в группы, куда не дошло
  • история рассылок, статистика, проверка прав бота в группах
  • автоматическая регистрация групп, когда админ добавляет бота
  • несколько администраторов, резервные копии и восстановление данных
  • тихая отправка, закрепление, запрет пересылки (настройки)

Настройка — через переменные окружения (см. README.md):
  BOT_TOKEN   — токен бота (обязательно)
  ADMIN_IDS   — ID владельцев через запятую (необязательно)
  TIMEZONE    — часовой пояс для отложенной отправки (по умолчанию Asia/Tashkent)
  DATA_DIR    — папка для данных (на Railway — путь подключённого Volume)
"""

import asyncio
import functools
import json
import logging
import os
import re
import shutil
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyParameters,
    Update,
)
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logger = logging.getLogger("kfc-bot")

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# НАСТРОЙКИ
# ---------------------------------------------------------------------------

# Владельцы по умолчанию (можно добавить ещё через переменную ADMIN_IDS="111,222").
DEFAULT_ADMINS = {8728643214}

MAX_BROADCAST_HISTORY = 300   # сколько последних рассылок помнить
SEND_DELAY = 0.05             # пауза после каждой отправки (лимиты Telegram)
CONCURRENCY = 5               # сколько групп обслуживаем одновременно
SELECT_PAGE_SIZE = 14         # групп на странице выбора
ALBUM_WAIT = 2.0              # сколько секунд ждём остальные части альбома
PENDING_TTL = 3600            # предпросмотр живёт 1 час

TZ_NAME = os.environ.get("TIMEZONE", "Asia/Tashkent")
try:
    TZ = ZoneInfo(TZ_NAME)
except Exception:  # noqa: BLE001
    TZ = ZoneInfo("UTC")
    TZ_NAME = "UTC"

DEFAULT_PREFS = {"confirm": True, "silent": False, "pin": False, "protect": False}


def load_token() -> str:
    env = os.environ.get("BOT_TOKEN", "").strip().strip('"').strip("'")
    if env:
        return env
    token_file = BASE_DIR / "token.txt"  # только для локального запуска
    if token_file.exists():
        lines = token_file.read_text(encoding="utf-8-sig").strip().splitlines()
        if lines and lines[0].strip():
            return lines[0].strip().strip('"').strip("'")
    return ""


def load_owners() -> set:
    owners = set(DEFAULT_ADMINS)
    for part in os.environ.get("ADMIN_IDS", "").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            owners.add(int(part))
    return owners


BOT_TOKEN = load_token()
OWNERS = load_owners()


def data_dir() -> Path:
    """DATA_DIR -> Railway Volume -> /data (если есть и доступна запись) -> папка бота."""
    candidates = [
        os.environ.get("DATA_DIR"),
        os.environ.get("RAILWAY_VOLUME_MOUNT_PATH"),
        "/data" if os.name != "nt" else None,
    ]
    for c in candidates:
        if not c:
            continue
        d = Path(c)
        try:
            d.mkdir(parents=True, exist_ok=True)
            t = d / ".write_test"
            t.write_text("ok", encoding="utf-8")
            t.unlink()
            return d
        except Exception:  # noqa: BLE001
            continue
    return BASE_DIR


DATA = data_dir()
GROUPS_FILE = DATA / "groups.json"
BROADCASTS_FILE = DATA / "broadcasts.json"
SCHEDULES_FILE = DATA / "schedules.json"
SETTINGS_FILE = DATA / "settings.json"
BACKUP_NAMES = {
    "groups.json": GROUPS_FILE,
    "broadcasts.json": BROADCASTS_FILE,
    "schedules.json": SCHEDULES_FILE,
    "settings.json": SETTINGS_FILE,
}


def seed_groups() -> None:
    """Первый запуск: если в хранилище нет groups.json — берём тот, что лежит рядом с ботом."""
    bundled = BASE_DIR / "groups.json"
    if not GROUPS_FILE.exists() and bundled.exists() and bundled.resolve() != GROUPS_FILE.resolve():
        try:
            shutil.copyfile(bundled, GROUPS_FILE)
            logger.info("groups.json скопирован в хранилище %s", DATA)
        except Exception as e:  # noqa: BLE001
            logger.error("Не удалось скопировать groups.json: %s", e)


# ---------------------------------------------------------------------------
# Хранилище (JSON, атомарная запись)
# ---------------------------------------------------------------------------


def _load(path: Path) -> dict:
    try:
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось прочитать %s: %s", path, e)
    return {}


def _save(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_groups() -> dict:
    return _load(GROUPS_FILE)


def save_groups(groups: dict) -> None:
    _save(GROUPS_FILE, groups)


def load_broadcasts() -> dict:
    return _load(BROADCASTS_FILE)


def save_broadcasts(b: dict) -> None:
    if len(b) > MAX_BROADCAST_HISTORY:
        keys = sorted(b.keys(), key=lambda k: int(k))
        for old in keys[: len(b) - MAX_BROADCAST_HISTORY]:
            del b[old]
    _save(BROADCASTS_FILE, b)


def load_schedules() -> dict:
    return _load(SCHEDULES_FILE)


def save_schedules(s: dict) -> None:
    _save(SCHEDULES_FILE, s)


def load_settings() -> dict:
    s = _load(SETTINGS_FILE)
    s.setdefault("admins", [])
    s.setdefault("selections", {})
    s.setdefault("prefs", {})
    s.setdefault("presets", {})
    s.setdefault("counters", {})
    st = s.setdefault("stats", {})
    st.setdefault("broadcasts", 0)
    st.setdefault("deliveries", 0)
    st.setdefault("fails", {})
    return s


def save_settings(s: dict) -> None:
    _save(SETTINGS_FILE, s)


def next_id(kind: str) -> int:
    s = load_settings()
    n = int(s["counters"].get(kind, 0)) + 1
    s["counters"][kind] = n
    save_settings(s)
    return n


# ---------------------------------------------------------------------------
# Администраторы, настройки, выбор филиалов
# ---------------------------------------------------------------------------


def all_admins() -> set:
    return set(OWNERS) | {int(x) for x in load_settings()["admins"]}


def is_admin(user_id) -> bool:
    return user_id in all_admins()


def is_owner(user_id) -> bool:
    return user_id in OWNERS


def get_prefs(uid: int) -> dict:
    p = dict(DEFAULT_PREFS)
    p.update(load_settings()["prefs"].get(str(uid), {}))
    return p


def toggle_pref(uid: int, key: str) -> dict:
    s = load_settings()
    cur = dict(DEFAULT_PREFS)
    cur.update(s["prefs"].get(str(uid), {}))
    cur[key] = not cur[key]
    s["prefs"][str(uid)] = cur
    save_settings(s)
    return cur


def get_selection(uid: int) -> set:
    return set(load_settings()["selections"].get(str(uid), []))


def set_selection(uid: int, ids) -> None:
    s = load_settings()
    s["selections"][str(uid)] = sorted(ids)
    save_settings(s)


def resolve_targets(uid: int):
    """Возвращает (targets: {cid: title}, режим-текст). Пустые targets = ошибка."""
    groups = load_groups()
    raw = get_selection(uid)
    if raw:
        targets = {c: t for c, t in groups.items() if c in raw}
        return targets, f"выбранные филиалы ({len(targets)})"
    return dict(groups), "все группы"


# ---------------------------------------------------------------------------
# Утилиты
# ---------------------------------------------------------------------------


def _ra(e: RetryAfter) -> float:
    ra = e.retry_after
    return float(ra.total_seconds() if hasattr(ra, "total_seconds") else ra)


def fmt_dt(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")


def chunk_text(text: str, n: int = 3900):
    return [text[i:i + n] for i in range(0, len(text), n)] or [""]


KIND_EMOJI = {
    "photo": "🖼 Фото", "video": "🎬 Видео", "document": "📎 Файл", "audio": "🎵 Аудио",
    "voice": "🎤 Голосовое", "video_note": "⭕ Кружок", "animation": "🎞 GIF",
    "sticker": "💠 Стикер", "poll": "📊 Опрос", "location": "📍 Геопозиция",
    "contact": "👤 Контакт",
}


def describe(msg, count: int = 1) -> str:
    text = msg.text or msg.caption or ""
    kind = next((k for k in KIND_EMOJI if getattr(msg, k, None)), None)
    parts = []
    if count > 1:
        parts.append(f"📚 Альбом ({count} шт.)")
    elif kind:
        parts.append(KIND_EMOJI[kind])
    text = " ".join(text.split())
    if text:
        parts.append(text[:70] + ("…" if len(text) > 70 else ""))
    return " · ".join(parts) or "сообщение"


def parse_when(text: str, now: datetime):
    """«15:30», «05.11 15:30», «05.11.2026 15:30» -> datetime (в TZ) или None."""
    m = re.fullmatch(r"\s*(?:(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s+)?(\d{1,2})[:.](\d{2})\s*", text or "")
    if not m:
        return None
    d, mo, y, hh, mm = m.groups()
    try:
        hh, mm = int(hh), int(mm)
        if d is None:
            dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
            return dt
        if y is None:
            dt = datetime(now.year, int(mo), int(d), hh, mm, tzinfo=TZ)
            if dt <= now:
                dt = datetime(now.year + 1, int(mo), int(d), hh, mm, tzinfo=TZ)
            return dt
        y = int(y)
        if y < 100:
            y += 2000
        dt = datetime(y, int(mo), int(d), hh, mm, tzinfo=TZ)
        return dt if dt > now else None
    except ValueError:
        return None


def admin_only(private: bool = True):
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
            user, chat = update.effective_user, update.effective_chat
            if not user or not chat:
                return
            if not is_admin(user.id):
                if update.message and chat.type == ChatType.PRIVATE:
                    await update.message.reply_text("⛔ У вас нет прав администратора рассылки.")
                return
            if private and chat.type != ChatType.PRIVATE:
                return
            return await fn(update, context)
        return wrapper
    return deco


async def send_long(bot, chat_id: int, text: str, **kw):
    for part in chunk_text(text):
        await bot.send_message(chat_id, part, **kw)


# ---------------------------------------------------------------------------
# Ядро рассылки
# ---------------------------------------------------------------------------


async def copy_to_group(bot, cid: int, from_chat: int, ids: list, prefs: dict):
    """Копирует сообщения в группу, переживая лимиты. Возвращает (список id, новый chat_id|None)."""
    new_cid = None
    target = cid
    for _ in range(4):
        try:
            res = await bot.copy_messages(
                chat_id=target,
                from_chat_id=from_chat,
                message_ids=ids,
                disable_notification=prefs.get("silent", False),
                protect_content=prefs.get("protect", False),
            )
            out = [m.message_id for m in res]
            if not out:
                raise TelegramError("Telegram не вернул ни одного сообщения")
            return out, new_cid
        except RetryAfter as e:
            await asyncio.sleep(_ra(e) + 1)
        except ChatMigrated as e:
            target = e.new_chat_id  # группа стала супергруппой — новый ID
            new_cid = target
    raise TelegramError("Превышено число повторов")


async def send_to_targets(bot, from_chat: int, ids: list, targets: dict, prefs: dict):
    sem = asyncio.Semaphore(CONCURRENCY)
    sent, failed, migrated, pin_failed = {}, {}, {}, []

    async def one(cid: str, title: str):
        async with sem:
            try:
                new_ids, new_cid = await copy_to_group(bot, int(cid), from_chat, ids, prefs)
                key = str(new_cid) if new_cid else cid
                if new_cid:
                    migrated[cid] = key
                sent[key] = new_ids
                if prefs.get("pin"):
                    try:
                        await bot.pin_chat_message(int(key), new_ids[0], disable_notification=True)
                    except TelegramError:
                        pin_failed.append(title)
            except Forbidden:
                failed[cid] = "бот удалён из группы или нет права писать"
            except BadRequest as e:
                failed[cid] = f"ошибка Telegram: {e.message}"[:120]
            except Exception as e:  # noqa: BLE001
                logger.warning("Не удалось отправить в %s (%s): %s", title, cid, e)
                failed[cid] = str(e)[:120]
            await asyncio.sleep(SEND_DELAY)

    await asyncio.gather(*(one(c, t) for c, t in targets.items()))
    return sent, failed, migrated, pin_failed


def apply_migrations(migrated: dict) -> None:
    if not migrated:
        return
    groups = load_groups()
    for old, new in migrated.items():
        if old in groups:
            groups[new] = groups.pop(old)
    save_groups(groups)


def record_broadcast(uid, src_ids, sent, failed, preview, existing_bid=None):
    """Сохраняет рассылку в историю и обновляет статистику. Возвращает (bid, итоговые failed)."""
    b = load_broadcasts()
    if existing_bid and str(existing_bid) in b:
        bid = str(existing_bid)
        rec = b[bid]
        rec["sent"].update(sent)
        rec["failed"] = {c: r for c, r in rec.get("failed", {}).items() if c not in rec["sent"]}
        rec["failed"].update({c: r for c, r in failed.items() if c not in rec["sent"]})
    else:
        bid = str(next_id("broadcast"))
        b = load_broadcasts()  # next_id не трогает broadcasts, но перечитаем на всякий случай
        rec = {
            "owner": uid, "ts": time.time(), "src": list(src_ids), "preview": preview,
            "sent": dict(sent), "failed": dict(failed),
        }
        b[bid] = rec
    save_broadcasts(b)

    s = load_settings()
    st = s["stats"]
    st["broadcasts"] += 0 if existing_bid else 1
    st["deliveries"] += len(sent)
    for cid in failed:
        st["fails"][cid] = st["fails"].get(cid, 0) + 1
    save_settings(s)
    return bid, rec["failed"]


def report_keyboard(bid: str, has_failed: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("🗑 Удалить из всех групп", callback_data=f"del:{bid}")]]
    if has_failed:
        rows.insert(0, [InlineKeyboardButton("🔁 Повторить для недоставленных", callback_data=f"retry:{bid}")])
    return InlineKeyboardMarkup(rows)


async def run_broadcast(context, uid, src_ids, targets, prefs, mode, preview="", status_msg=None,
                        existing_bid=None):
    bot = context.bot
    sent, failed, migrated, pin_failed = await send_to_targets(bot, uid, src_ids, targets, prefs)
    apply_migrations(migrated)
    bid, all_failed = record_broadcast(uid, src_ids, sent, failed, preview, existing_bid)

    groups = load_groups()
    title_of = lambda c: targets.get(c) or groups.get(c, c)  # noqa: E731
    head = "Повтор" if existing_bid else "Рассылка"
    lines = [f"✅ {head} #{bid}: доставлено в {len(sent)} из {len(targets)} групп ({mode})."]
    if all_failed:
        lines += ["", f"⚠️ Не доставлено ({len(all_failed)}):"]
        lines += [f"— {title_of(c)}: {r}" for c, r in all_failed.items()]
    if pin_failed:
        lines += ["", f"📌 Не удалось закрепить в {len(pin_failed)} группах (боту нужно право закреплять сообщения)."]
    lines += ["", "Исправили текст в этом чате? Я обновлю его во всех группах автоматически."]
    text = "\n".join(lines)[:4000]
    kb = report_keyboard(bid, bool(all_failed))
    try:
        if status_msg:
            await status_msg.edit_text(text, reply_markup=kb)
            return
    except TelegramError:
        pass
    await bot.send_message(uid, text, reply_markup=kb)


async def delete_broadcast_by_id(bot, bid: str):
    """Удаляет рассылку из групп. Возвращает (удалено, всего, список ошибок)."""
    b = load_broadcasts()
    rec = b.get(bid)
    if not rec:
        return None
    groups = load_groups()
    deleted, errors, remaining = 0, [], {}
    for cid, ids in rec["sent"].items():
        ok = False
        for attempt in range(2):
            try:
                await bot.delete_messages(chat_id=int(cid), message_ids=ids)
                ok = True
                break
            except RetryAfter as e:
                await asyncio.sleep(_ra(e) + 1)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{groups.get(cid, cid)}: {str(e)[:80]}")
                break
        if ok:
            deleted += 1
        else:
            remaining[cid] = ids
        await asyncio.sleep(SEND_DELAY)

    b = load_broadcasts()
    if remaining:
        if bid in b:
            b[bid]["sent"] = remaining
    else:
        b.pop(bid, None)
    save_broadcasts(b)
    return deleted, len(rec["sent"]), errors


def delete_report(bid, res) -> str:
    if res is None:
        return "Рассылка не найдена в истории (она слишком старая или уже удалена)."
    deleted, total, errors = res
    text = f"🗑 Рассылка #{bid}: удалена из {deleted} из {total} групп."
    if errors:
        text += ("\n\n⚠️ Не удалось удалить (обычно — у бота нет права удалять сообщения "
                 "или сообщение слишком старое):\n" + "\n".join(f"— {e}" for e in errors))
    return text[:4000]


# ---------------------------------------------------------------------------
# Экраны (меню, выбор филиалов, пресеты, история, ...)
# ---------------------------------------------------------------------------

HELP_TEXT = (
    "👋 Бот рассылки по филиалам KFC\n\n"
    "Как рассылать: просто отправьте мне сообщение (текст, фото, видео, файл, альбом, "
    "голосовое…) — я покажу предпросмотр, и вы выберете: отправить сейчас или отложить.\n\n"
    "Команды:\n"
    "/menu — главное меню\n"
    "/select — выбрать филиалы · /select_all — слать во все\n"
    "/presets — сохранённые наборы филиалов\n"
    "/history — история рассылок (удалить / повторить)\n"
    "/delete — ответом на сообщение удалить рассылку из всех групп\n"
    "/scheduled — запланированные рассылки\n"
    "/check — проверка бота во всех группах\n"
    "/groups — список групп · /stats — статистика\n"
    "/settings — настройки (подтверждение, тихо, закрепить, запрет пересылки)\n"
    "/backup — резервная копия данных · /admins — администраторы\n"
    "/id — ваш ID\n\n"
    "В группе филиала: /addgroup и /removegroup (или просто добавьте бота — "
    "админ рассылки добавит группу автоматически)."
)


def menu_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("📍 Выбор филиалов", callback_data="menu:select"),
         InlineKeyboardButton("💾 Пресеты", callback_data="menu:presets")],
        [InlineKeyboardButton("🗂 История", callback_data="menu:hist"),
         InlineKeyboardButton("🕒 Запланированные", callback_data="menu:sched")],
        [InlineKeyboardButton("🩺 Проверка групп", callback_data="menu:check"),
         InlineKeyboardButton("📊 Статистика", callback_data="menu:stats")],
        [InlineKeyboardButton("📋 Список групп", callback_data="menu:groups"),
         InlineKeyboardButton("⚙️ Настройки", callback_data="menu:settings")],
    ]
    return InlineKeyboardMarkup(rows)


async def show_menu(context, chat_id, uid):
    targets, mode = resolve_targets(uid)
    text = f"📨 Главное меню\nСейчас рассылка пойдёт в: {mode}.\nПросто отправьте мне сообщение для рассылки."
    await context.bot.send_message(chat_id, text, reply_markup=menu_keyboard())


def build_select_kb(uid: int, page: int) -> InlineKeyboardMarkup:
    groups = load_groups()
    items = list(groups.items())
    selected = get_selection(uid)
    pages = max(1, (len(items) + SELECT_PAGE_SIZE - 1) // SELECT_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = items[page * SELECT_PAGE_SIZE:(page + 1) * SELECT_PAGE_SIZE]

    rows, row = [], []
    for cid, title in chunk:
        label = f"{'✅' if cid in selected else '⬜'} {title}"
        if len(label) > 34:
            label = label[:31] + "…"
        row.append(InlineKeyboardButton(label, callback_data=f"sel:t:{cid}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if pages > 1:
        rows.append([
            InlineKeyboardButton("⬅️" if page > 0 else "·", callback_data=f"sel:pg:{page - 1}" if page > 0 else "sel:noop"),
            InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="sel:noop"),
            InlineKeyboardButton("➡️" if page < pages - 1 else "·",
                                 callback_data=f"sel:pg:{page + 1}" if page < pages - 1 else "sel:noop"),
        ])
    rows.append([InlineKeyboardButton("☑️ Выбрать все", callback_data="sel:all"),
                 InlineKeyboardButton("⬜ Снять все", callback_data="sel:none")])
    rows.append([InlineKeyboardButton("💾 Сохранить выбор как пресет", callback_data="sel:save")])
    count = len(selected & set(groups))
    rows.append([InlineKeyboardButton(f"✅ Готово ({count} выбрано)" if count else "✅ Готово (все группы)",
                                      callback_data="sel:done")])
    return InlineKeyboardMarkup(rows)


async def show_select(context, chat_id, uid):
    if not load_groups():
        await context.bot.send_message(chat_id, "Пока нет зарегистрированных групп.")
        return
    context.user_data["sel_page"] = 0
    await context.bot.send_message(
        chat_id,
        "Отметьте филиалы для рассылки и нажмите «Готово».\n"
        "Если ничего не отмечено — сообщения идут во все группы.",
        reply_markup=build_select_kb(uid, 0),
    )


def presets_view(uid: int):
    presets = load_settings()["presets"]
    groups = load_groups()
    if not presets:
        return ("💾 Пресетов пока нет.\nВыберите филиалы в /select и нажмите «Сохранить выбор как пресет».", None)
    rows = []
    for pid, p in presets.items():
        n = len([c for c in p["ids"] if c in groups])
        rows.append([InlineKeyboardButton(f"📌 {p['name']} ({n})"[:44], callback_data=f"pre:use:{pid}"),
                     InlineKeyboardButton("🗑", callback_data=f"pre:del:{pid}")])
    rows.append([InlineKeyboardButton("🔁 Все группы (сбросить выбор)", callback_data="pre:all")])
    return ("💾 Пресеты филиалов — нажмите, чтобы применить:", InlineKeyboardMarkup(rows))


async def show_presets(context, chat_id, uid):
    text, kb = presets_view(uid)
    await context.bot.send_message(chat_id, text, reply_markup=kb)


def history_view():
    b = load_broadcasts()
    if not b:
        return "🗂 История пуста.", None
    keys = sorted(b.keys(), key=lambda k: int(k), reverse=True)[:10]
    rows = []
    for k in keys:
        r = b[k]
        label = f"#{k} · {fmt_dt(r['ts'])} · ✅{len(r['sent'])}" + (f" ⚠️{len(r['failed'])}" if r.get("failed") else "")
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"hist:{k}")])
    return "🗂 Последние рассылки:", InlineKeyboardMarkup(rows)


async def show_history(context, chat_id, uid):
    text, kb = history_view()
    await context.bot.send_message(chat_id, text, reply_markup=kb)


def schedules_view(uid: int):
    sch = {k: v for k, v in load_schedules().items() if v.get("owner") == uid}
    if not sch:
        return "🕒 Запланированных рассылок нет.", None
    lines, rows = ["🕒 Запланированные рассылки:\n"], []
    for sid, s in sorted(sch.items(), key=lambda kv: kv[1]["run_at"]):
        lines.append(f"#{sid} · {fmt_dt(s['run_at'])} ({TZ_NAME}) · {len(s['targets'])} групп\n   {s.get('preview', '')}")
        rows.append([InlineKeyboardButton(f"❌ Отменить #{sid}", callback_data=f"sch:cancel:{sid}")])
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows)


async def show_scheduled(context, chat_id, uid):
    text, kb = schedules_view(uid)
    await context.bot.send_message(chat_id, text, reply_markup=kb)


async def show_groups(context, chat_id, uid):
    groups = load_groups()
    if not groups:
        await context.bot.send_message(chat_id, "Пока нет зарегистрированных групп.")
        return
    selected = get_selection(uid)
    lines = [f"{'✅' if c in selected else '▫️'} {i + 1}. {t}" for i, (c, t) in enumerate(groups.items())]
    text = f"📋 Зарегистрировано групп: {len(groups)}"
    if selected:
        text += f" (выбрано: {len(selected & set(groups))})"
    await send_long(context.bot, chat_id, text + "\n\n" + "\n".join(lines))


def settings_view(uid: int):
    p = get_prefs(uid)
    mark = lambda v: "✅" if v else "⬜"  # noqa: E731
    rows = [
        [InlineKeyboardButton(f"{mark(p['confirm'])} Подтверждение перед отправкой", callback_data="set:confirm")],
        [InlineKeyboardButton(f"{mark(p['silent'])} Тихо (без звука уведомления)", callback_data="set:silent")],
        [InlineKeyboardButton(f"{mark(p['pin'])} Закреплять в группах", callback_data="set:pin")],
        [InlineKeyboardButton(f"{mark(p['protect'])} Запретить пересылку и сохранение", callback_data="set:protect")],
    ]
    return "⚙️ Настройки рассылки (действуют для вас):", InlineKeyboardMarkup(rows)


async def show_settings(context, chat_id, uid):
    text, kb = settings_view(uid)
    await context.bot.send_message(chat_id, text, reply_markup=kb)


async def show_stats(context, chat_id, uid):
    s = load_settings()
    st = s["stats"]
    groups = load_groups()
    lines = [
        "📊 Статистика",
        f"Групп в рассылке: {len(groups)}",
        f"Рассылок всего: {st['broadcasts']}",
        f"Доставлено сообщений в группы: {st['deliveries']}",
        f"В истории: {len(load_broadcasts())} · запланировано: {len(load_schedules())}",
        f"Администраторов: {len(all_admins())}",
        f"Часовой пояс: {TZ_NAME}",
        f"Хранилище: {DATA}",
    ]
    fails = sorted(((c, n) for c, n in st["fails"].items() if c in groups), key=lambda x: -x[1])[:5]
    if fails:
        lines += ["", "Чаще всего недоставлено:"] + [f"— {groups[c]}: {n}" for c, n in fails]
    if DATA == BASE_DIR and os.environ.get("RAILWAY_ENVIRONMENT"):
        lines += ["", "⚠️ Данные хранятся без Volume — при каждом деплое история и настройки сбрасываются. "
                      "Подключите Volume (см. README)."]
    await context.bot.send_message(chat_id, "\n".join(lines))


async def run_check(context, chat_id, uid):
    groups = load_groups()
    if not groups:
        await context.bot.send_message(chat_id, "Пока нет зарегистрированных групп.")
        return
    status = await context.bot.send_message(chat_id, f"🩺 Проверяю {len(groups)} групп…")
    pin_needed = get_prefs(uid)["pin"]
    me = context.bot.id
    ok, warn, dead = [], [], []
    for cid, title in groups.items():
        try:
            m = await context.bot.get_chat_member(int(cid), me)
            st = m.status
            if st in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
                dead.append((cid, title, "бота нет в группе"))
            elif st == ChatMemberStatus.RESTRICTED and not getattr(m, "can_send_messages", True):
                warn.append(f"{title}: боту запрещено писать")
            elif st == ChatMemberStatus.ADMINISTRATOR:
                issues = []
                if not getattr(m, "can_delete_messages", False):
                    issues.append("нет права удалять")
                if pin_needed and not getattr(m, "can_pin_messages", False):
                    issues.append("нет права закреплять")
                (warn.append(f"{title}: {', '.join(issues)}") if issues else ok.append(title))
            else:
                ok.append(title)
        except ChatMigrated as e:
            apply_migrations({cid: str(e.new_chat_id)})
            warn.append(f"{title}: группа стала супергруппой, ID обновлён")
        except RetryAfter as e:
            await asyncio.sleep(_ra(e) + 1)
            warn.append(f"{title}: не удалось проверить (лимиты), повторите позже")
        except (Forbidden, BadRequest) as e:
            dead.append((cid, title, getattr(e, "message", str(e))[:60]))
        except TelegramError as e:
            warn.append(f"{title}: {str(e)[:60]}")
        await asyncio.sleep(0.05)

    lines = [f"🩺 Проверка завершена: ✅ {len(ok)} в порядке · ⚠️ {len(warn)} с замечаниями · ❌ {len(dead)} недоступны"]
    if warn:
        lines += ["", "⚠️ Замечания:"] + [f"— {w}" for w in warn]
    if dead:
        lines += ["", "❌ Недоступны:"] + [f"— {t}: {r}" for _, t, r in dead]
    kb = None
    if dead:
        context.bot_data.setdefault("dead", {})[uid] = [c for c, _, _ in dead]
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"🧹 Убрать недоступные ({len(dead)}) из рассылки",
                                                         callback_data="chk:clean")]])
    try:
        await status.edit_text("\n".join(lines)[:4000], reply_markup=kb)
    except TelegramError:
        await context.bot.send_message(chat_id, "\n".join(lines)[:4000], reply_markup=kb)


# ---------------------------------------------------------------------------
# Команды
# ---------------------------------------------------------------------------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat, user = update.effective_chat, update.effective_user
    if chat.type == ChatType.PRIVATE:
        if is_admin(user.id):
            await update.message.reply_text(HELP_TEXT)
            await show_menu(context, chat.id, user.id)
        else:
            await update.message.reply_text(f"Этот бот только для администраторов рассылки. Ваш ID: {user.id}")
    else:
        await update.message.reply_text(
            "Бот для рассылки по филиалам. Администратор: напишите /addgroup, чтобы зарегистрировать эту группу."
        )


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat, user = update.effective_chat, update.effective_user
    text = f"Ваш Telegram ID: {user.id}"
    if chat.type != ChatType.PRIVATE:
        text += f"\nID этого чата: {chat.id}"
    await update.message.reply_text(text)


@admin_only()
async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_menu(context, update.effective_chat.id, update.effective_user.id)


async def add_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.message.reply_text("Эту команду нужно использовать внутри группы филиала.")
        return
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Только администратор рассылки может регистрировать группы.")
        return
    groups = load_groups()
    key = str(chat.id)
    existed = key in groups
    groups[key] = chat.title or key
    save_groups(groups)
    if existed:
        await update.message.reply_text(f"Группа «{chat.title}» уже зарегистрирована.")
    else:
        await update.message.reply_text(f"✅ Группа «{chat.title}» зарегистрирована (всего: {len(groups)}).")


async def remove_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Только администратор рассылки может удалять группы.")
        return
    groups = load_groups()
    key = str(chat.id)
    if key in groups:
        del groups[key]
        save_groups(groups)
        await update.message.reply_text("Группа убрана из списка рассылки.")
    else:
        await update.message.reply_text("Эта группа не была зарегистрирована.")


@admin_only()
async def cmd_groups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_groups(context, update.effective_chat.id, update.effective_user.id)


@admin_only()
async def cmd_select(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_select(context, update.effective_chat.id, update.effective_user.id)


@admin_only()
async def cmd_select_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    set_selection(update.effective_user.id, [])
    await update.message.reply_text("Готово. Теперь сообщения уходят во все зарегистрированные группы.")


@admin_only()
async def cmd_presets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_presets(context, update.effective_chat.id, update.effective_user.id)


@admin_only()
async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_history(context, update.effective_chat.id, update.effective_user.id)


@admin_only()
async def cmd_scheduled(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_scheduled(context, update.effective_chat.id, update.effective_user.id)


@admin_only()
async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_settings(context, update.effective_chat.id, update.effective_user.id)


@admin_only()
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_stats(context, update.effective_chat.id, update.effective_user.id)


@admin_only()
async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await run_check(context, update.effective_chat.id, update.effective_user.id)


@admin_only()
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("await_time", None)
    context.user_data.pop("await_preset", None)
    await update.message.reply_text("Ок, текущее действие отменено.")


@admin_only()
async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    uid = update.effective_user.id
    bid = None
    if context.args:
        arg = context.args[0].lstrip("#")
        if arg.isdigit():
            bid = arg
        elif arg.lower() in ("last", "последняя"):
            mine = [k for k, v in load_broadcasts().items() if v.get("owner") == uid]
            bid = max(mine, key=int) if mine else None
    elif msg.reply_to_message:
        mid = msg.reply_to_message.message_id
        for k, v in load_broadcasts().items():
            if v.get("owner") == uid and mid in v["src"]:
                bid = k
                break
    else:
        await msg.reply_text(
            "Как удалить рассылку из всех групп:\n"
            "• ответьте командой /delete на своё исходное сообщение\n"
            "• или /delete 12 (номер рассылки) · /delete last — последняя\n"
            "• или откройте /history."
        )
        return
    if not bid:
        await msg.reply_text("Не нашёл такую рассылку (она старая или сделана не этим ботом).")
        return
    status = await msg.reply_text("⏳ Удаляю из групп…")
    res = await delete_broadcast_by_id(context.bot, bid)
    await status.edit_text(delete_report(bid, res))


@admin_only()
async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sent = 0
    for name, path in BACKUP_NAMES.items():
        if path.exists():
            with open(path, "rb") as f:
                await update.message.reply_document(f, filename=name)
            sent += 1
    await update.message.reply_text(
        f"💾 Отправил файлов: {sent}. Чтобы восстановить — пришлите файл боту с подписью /restore."
        if sent else "Данных для копии пока нет."
    )


@admin_only()
async def cmd_restore(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    doc = msg.document
    name = (doc.file_name or "").strip()
    name = re.sub(r"^\d+_", "", name)  # на случай префиксов вида 123_groups.json
    if name not in BACKUP_NAMES:
        await msg.reply_text("Имя файла должно быть одним из: " + ", ".join(BACKUP_NAMES))
        return
    if doc.file_size and doc.file_size > 5 * 1024 * 1024:
        await msg.reply_text("Файл слишком большой.")
        return
    try:
        tg_file = await doc.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("ожидается JSON-объект")
        if name == "groups.json":
            data = {str(k): str(v) for k, v in data.items() if str(k).lstrip("-").isdigit()}
    except Exception as e:  # noqa: BLE001
        await msg.reply_text(f"❌ Не удалось прочитать файл: {e}")
        return
    _save(BACKUP_NAMES[name], data)
    extra = f" Групп: {len(data)}." if name == "groups.json" else ""
    await msg.reply_text(f"✅ {name} восстановлен.{extra}")


@admin_only()
async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = ["👥 Администраторы рассылки:"]
    for a in sorted(all_admins()):
        lines.append(f"— {a}" + (" (владелец)" if a in OWNERS else ""))
    if is_owner(update.effective_user.id):
        lines += ["", "Добавить: /addadmin ID · Убрать: /removeadmin ID", "Узнать ID человека: пусть напишет мне /id."]
    await update.message.reply_text("\n".join(lines))


@admin_only()
async def cmd_addadmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Добавлять админов может только владелец.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Использование: /addadmin 123456789")
        return
    new = int(context.args[0])
    s = load_settings()
    if new in all_admins():
        await update.message.reply_text("Он уже администратор.")
        return
    s["admins"].append(new)
    save_settings(s)
    await update.message.reply_text(f"✅ {new} добавлен в администраторы.")


@admin_only()
async def cmd_removeadmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Убирать админов может только владелец.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Использование: /removeadmin 123456789")
        return
    target = int(context.args[0])
    if target in OWNERS:
        await update.message.reply_text("Владельца убрать нельзя (он задан в настройках бота).")
        return
    s = load_settings()
    if target in [int(x) for x in s["admins"]]:
        s["admins"] = [x for x in s["admins"] if int(x) != target]
        save_settings(s)
        await update.message.reply_text(f"✅ {target} больше не администратор.")
    else:
        await update.message.reply_text("Такого администратора нет.")


# ---------------------------------------------------------------------------
# Входящие сообщения -> рассылка
# ---------------------------------------------------------------------------


def cleanup_pending(context) -> dict:
    pend = context.bot_data.setdefault("pending", {})
    now = time.time()
    for k in [k for k, v in pend.items() if now - v["ts"] > PENDING_TTL]:
        pend.pop(k, None)
    return pend


async def handle_incoming(context, uid: int, chat_id: int, ids: list, sample):
    groups = load_groups()
    if not groups:
        await context.bot.send_message(
            chat_id, "Нет зарегистрированных групп. Добавьте бота в группы и напишите /addgroup в каждой."
        )
        return
    targets, mode = resolve_targets(uid)
    if not targets:
        await context.bot.send_message(
            chat_id, "Выбранные филиалы больше не зарегистрированы. Проверьте /select или сделайте /select_all."
        )
        return
    prefs = get_prefs(uid)
    preview = describe(sample, len(ids))

    if not prefs["confirm"]:
        status = await context.bot.send_message(chat_id, f"⏳ Рассылаю в {len(targets)} групп…",
                                                reply_parameters=ReplyParameters(message_id=ids[0],
                                                                                 allow_sending_without_reply=True))
        await run_broadcast(context, uid, ids, targets, prefs, mode, preview, status_msg=status)
        return

    pend = cleanup_pending(context)
    pid = str(next_id("pending"))
    pend[pid] = {"uid": uid, "ids": ids, "targets": list(targets), "mode": mode,
                 "preview": preview, "ts": time.time()}
    flags = []
    if prefs["silent"]:
        flags.append("🔕 тихо")
    if prefs["pin"]:
        flags.append("📌 закрепить")
    if prefs["protect"]:
        flags.append("🔒 без пересылки")
    text = (f"📨 Предпросмотр рассылки\n{preview}\n\nКуда: {mode}"
            + (f"\nРежим: {', '.join(flags)}" if flags else "")
            + "\n\nОтправить?")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"✅ Отправить сейчас ({len(targets)})", callback_data=f"pend:go:{pid}")],
        [InlineKeyboardButton("🕒 Отложить", callback_data=f"pend:sch:{pid}"),
         InlineKeyboardButton("❌ Отмена", callback_data=f"pend:no:{pid}")],
    ])
    await context.bot.send_message(
        chat_id, text, reply_markup=kb,
        reply_parameters=ReplyParameters(message_id=ids[0], allow_sending_without_reply=True),
    )


async def finish_album(context: ContextTypes.DEFAULT_TYPE):
    key = context.job.data
    entry = context.bot_data.get("albums", {}).pop(key, None)
    if not entry:
        return
    ids = sorted(set(entry["ids"]))
    await handle_incoming(context, entry["uid"], entry["chat_id"], ids, entry["first"])


async def on_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user:
        return
    if not is_admin(user.id):
        await msg.reply_text(f"⛔ У вас нет прав на рассылку сообщений. Ваш ID: {user.id}")
        return

    # --- ждём от админа ввод (время / название пресета) ---
    ud = context.user_data
    if ud.get("await_time") or ud.get("await_preset"):
        if msg.text:
            if ud.get("await_time"):
                await handle_await_time(update, context, msg.text)
                return
            if ud.get("await_preset"):
                await handle_await_preset(update, context, msg.text)
                return
        ud.pop("await_time", None)
        ud.pop("await_preset", None)

    # --- альбомы: собираем все части ---
    if msg.media_group_id:
        albums = context.bot_data.setdefault("albums", {})
        key = f"{chat.id}:{msg.media_group_id}"
        entry = albums.get(key)
        if entry is None:
            entry = {"ids": [], "first": msg, "uid": user.id, "chat_id": chat.id}
            albums[key] = entry
            context.job_queue.run_once(finish_album, ALBUM_WAIT, data=key, name=f"album:{key}")
        entry["ids"].append(msg.message_id)
        return

    await handle_incoming(context, user.id, chat.id, [msg.message_id], msg)


async def handle_await_time(update: Update, context, text: str):
    pid = context.user_data.get("await_time")
    pend = cleanup_pending(context).get(pid)
    if not pend:
        context.user_data.pop("await_time", None)
        await update.message.reply_text("Эта рассылка уже неактуальна. Отправьте сообщение заново.")
        return
    when = parse_when(text, datetime.now(TZ))
    if not when:
        await update.message.reply_text(
            "Не понял время. Примеры: 15:30 · 05.11 15:30 · 05.11.2026 15:30\n(часовой пояс: "
            f"{TZ_NAME}). Отмена — /cancel"
        )
        return
    context.user_data.pop("await_time", None)
    cleanup_pending(context).pop(pid, None)
    sid = make_schedule(pend, when.timestamp())
    await update.message.reply_text(
        f"🕒 Рассылка #{sid} запланирована на {when.strftime('%d.%m.%Y %H:%M')} ({TZ_NAME}).\n"
        "Список и отмена — /scheduled.\n"
        "⚠️ Не удаляйте исходное сообщение в этом чате — бот скопирует его в нужное время."
    )


async def handle_await_preset(update: Update, context, text: str):
    uid = update.effective_user.id
    name = " ".join(text.split())[:40]
    if not name:
        await update.message.reply_text("Напишите название пресета текстом.")
        return
    context.user_data.pop("await_preset", None)
    ids = sorted(get_selection(uid) & set(load_groups()))
    if not ids:
        await update.message.reply_text("Ничего не выбрано — пресет не сохранён.")
        return
    s = load_settings()
    existing = next((pid for pid, p in s["presets"].items() if p["name"].lower() == name.lower()), None)
    pid = existing or str(next_id("preset"))
    s = load_settings()
    s["presets"][pid] = {"name": name, "ids": ids}
    save_settings(s)
    await update.message.reply_text(f"💾 Пресет «{name}» сохранён ({len(ids)} групп). Все пресеты — /presets.")


def make_schedule(pend: dict, run_at: float) -> str:
    sid = str(next_id("schedule"))
    sch = load_schedules()
    sch[sid] = {
        "owner": pend["uid"], "run_at": run_at, "ids": pend["ids"], "targets": pend["targets"],
        "mode": pend["mode"], "preview": pend["preview"], "prefs": get_prefs(pend["uid"]),
    }
    save_schedules(sch)
    return sid


async def schedule_tick(context: ContextTypes.DEFAULT_TYPE):
    while True:
        sch = load_schedules()
        now = time.time()
        due = [k for k, v in sch.items() if v["run_at"] <= now]
        if not due:
            return
        sid = min(due, key=lambda k: sch[k]["run_at"])
        s = sch.pop(sid)
        save_schedules(sch)  # убираем до отправки, чтобы не отправить дважды
        groups = load_groups()
        targets = {c: groups[c] for c in s["targets"] if c in groups}
        uid = s["owner"]
        try:
            if not targets:
                await context.bot.send_message(uid, f"⚠️ Запланированная рассылка #{sid} не отправлена: группы больше не зарегистрированы.")
                continue
            status = await context.bot.send_message(uid, f"⏰ Отправляю запланированную рассылку #{sid}…")
            await run_broadcast(context, uid, s["ids"], targets, s.get("prefs", dict(DEFAULT_PREFS)),
                                s.get("mode", "по расписанию"), s.get("preview", ""), status_msg=status)
        except Exception as e:  # noqa: BLE001
            logger.exception("Ошибка запланированной рассылки %s", sid)
            try:
                await context.bot.send_message(uid, f"❌ Ошибка запланированной рассылки #{sid}: {e}")
            except TelegramError:
                pass


async def on_edited_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админ отредактировал своё сообщение — правим рассылку во всех группах."""
    msg = update.edited_message
    user = update.effective_user
    if not msg or not user or not is_admin(user.id) or update.effective_chat.type != ChatType.PRIVATE:
        return
    b = load_broadcasts()
    found = None
    for bid, rec in b.items():
        if rec.get("owner") == user.id and msg.message_id in rec["src"]:
            found = (bid, rec, rec["src"].index(msg.message_id))
            break
    if not found:
        return
    bid, rec, idx = found
    if not (msg.text or msg.caption is not None):
        return
    ok, fail = 0, 0
    for cid, ids in rec["sent"].items():
        if idx >= len(ids):
            continue
        for attempt in range(2):
            try:
                if msg.text is not None:
                    await context.bot.edit_message_text(msg.text, chat_id=int(cid), message_id=ids[idx],
                                                        entities=msg.entities)
                else:
                    await context.bot.edit_message_caption(chat_id=int(cid), message_id=ids[idx],
                                                           caption=msg.caption, caption_entities=msg.caption_entities)
                ok += 1
                break
            except RetryAfter as e:
                await asyncio.sleep(_ra(e) + 1)
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    ok += 1
                else:
                    fail += 1
                break
            except TelegramError:
                fail += 1
                break
        await asyncio.sleep(SEND_DELAY)
    await msg.reply_text(f"✏️ Рассылка #{bid} исправлена в {ok} группах" + (f", не удалось: {fail}." if fail else "."))


# ---------------------------------------------------------------------------
# Кнопки
# ---------------------------------------------------------------------------


async def safe_edit_markup(q, kb):
    try:
        await q.edit_message_reply_markup(reply_markup=kb)
    except BadRequest:
        pass


async def safe_edit_text(q, text, kb=None):
    try:
        await q.edit_message_text(text[:4000], reply_markup=kb)
    except BadRequest:
        pass


async def cb_sel(q, context, parts):
    uid = q.from_user.id
    action = parts[1]
    page = context.user_data.get("sel_page", 0)
    groups = load_groups()
    if action == "noop":
        await q.answer()
        return
    if action == "pg":
        page = int(parts[2])
        context.user_data["sel_page"] = page
    elif action == "t":
        cid = parts[2]
        sel = get_selection(uid)
        sel.symmetric_difference_update({cid})
        set_selection(uid, sel)
    elif action == "all":
        set_selection(uid, groups.keys())
    elif action == "none":
        set_selection(uid, [])
    elif action == "save":
        if not (get_selection(uid) & set(groups)):
            await q.answer("Сначала отметьте филиалы", show_alert=True)
            return
        context.user_data["await_preset"] = True
        await q.answer()
        await context.bot.send_message(q.message.chat_id, "Напишите название пресета (например: «Ташкент» или «Регионы»). Отмена — /cancel")
        return
    elif action == "done":
        sel = get_selection(uid) & set(groups)
        if sel:
            names = [groups[c] for c in groups if c in sel]
            text = (f"Готово! Следующие сообщения уйдут только в эти филиалы ({len(names)}):\n\n"
                    + "\n".join(f"— {n}" for n in names) + "\n\nВернуться ко всем группам — /select_all.")
        else:
            set_selection(uid, [])
            text = "Готово! Ничего не выбрано — сообщения идут во все группы."
        await q.answer()
        await safe_edit_text(q, text)
        return
    await q.answer()
    await safe_edit_markup(q, build_select_kb(uid, page))


async def cb_pre(q, context, parts):
    uid = q.from_user.id
    action = parts[1]
    s = load_settings()
    if action == "all":
        set_selection(uid, [])
        await q.answer("Выбор сброшен — рассылка во все группы")
        return
    pid = parts[2] if len(parts) > 2 else ""
    p = s["presets"].get(pid)
    if not p:
        await q.answer("Пресет не найден", show_alert=True)
        return
    if action == "use":
        ids = [c for c in p["ids"] if c in load_groups()]
        set_selection(uid, ids)
        await q.answer(f"Применён: {p['name']} ({len(ids)} групп)", show_alert=True)
    elif action == "del":
        s["presets"].pop(pid, None)
        save_settings(s)
        await q.answer("Пресет удалён")
        text, kb = presets_view(uid)
        await safe_edit_text(q, text, kb)


async def cb_pend(q, context, parts):
    uid = q.from_user.id
    action, pid = parts[1], parts[2]
    pend = cleanup_pending(context)
    p = pend.get(pid)
    if not p or p["uid"] != uid:
        await q.answer("Устарело", show_alert=True)
        await safe_edit_text(q, "Эта рассылка уже неактуальна (отправлена, отменена или бот перезапускался). "
                                "Отправьте сообщение заново.")
        return
    if action == "no":
        pend.pop(pid, None)
        await q.answer("Отменено")
        await safe_edit_text(q, "❌ Рассылка отменена.")
    elif action == "go":
        pend.pop(pid, None)
        groups = load_groups()
        targets = {c: groups[c] for c in p["targets"] if c in groups}
        await q.answer()
        if not targets:
            await safe_edit_text(q, "Группы больше не зарегистрированы.")
            return
        await safe_edit_text(q, f"⏳ Рассылаю в {len(targets)} групп…")
        await run_broadcast(context, uid, p["ids"], targets, get_prefs(uid), p["mode"], p["preview"],
                            status_msg=q.message)
    elif action == "sch":
        await q.answer()
        rows = [
            [InlineKeyboardButton("через 30 минут", callback_data=f"pt:{pid}:30m"),
             InlineKeyboardButton("через 1 час", callback_data=f"pt:{pid}:1h")],
            [InlineKeyboardButton("через 3 часа", callback_data=f"pt:{pid}:3h")],
            [InlineKeyboardButton("завтра 09:00", callback_data=f"pt:{pid}:t9"),
             InlineKeyboardButton("завтра 12:00", callback_data=f"pt:{pid}:t12")],
            [InlineKeyboardButton("✍️ Своё время", callback_data=f"pt:{pid}:c")],
            [InlineKeyboardButton("⬅️ Назад", callback_data=f"pt:{pid}:back")],
        ]
        await safe_edit_text(q, f"🕒 Когда отправить?\n{p['preview']}\n\nЧасовой пояс: {TZ_NAME}",
                             InlineKeyboardMarkup(rows))


async def cb_pt(q, context, parts):
    uid = q.from_user.id
    pid, opt = parts[1], parts[2]
    pend = cleanup_pending(context)
    p = pend.get(pid)
    if not p or p["uid"] != uid:
        await q.answer("Устарело", show_alert=True)
        return
    now = datetime.now(TZ)
    if opt == "back":
        await q.answer()
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"✅ Отправить сейчас ({len(p['targets'])})", callback_data=f"pend:go:{pid}")],
            [InlineKeyboardButton("🕒 Отложить", callback_data=f"pend:sch:{pid}"),
             InlineKeyboardButton("❌ Отмена", callback_data=f"pend:no:{pid}")],
        ])
        await safe_edit_text(q, f"📨 Предпросмотр рассылки\n{p['preview']}\n\nКуда: {p['mode']}\n\nОтправить?", kb)
        return
    if opt == "c":
        context.user_data["await_time"] = pid
        await q.answer()
        await safe_edit_text(
            q,
            "✍️ Напишите дату и время отправки:\n"
            "• 15:30 — сегодня (или завтра, если время прошло)\n"
            "• 05.11 15:30\n• 05.11.2026 15:30\n\n"
            f"Часовой пояс: {TZ_NAME}. Отмена — /cancel",
        )
        return
    when = {
        "30m": now + timedelta(minutes=30),
        "1h": now + timedelta(hours=1),
        "3h": now + timedelta(hours=3),
        "t9": (now + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0),
        "t12": (now + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0),
    }.get(opt)
    if not when:
        await q.answer()
        return
    pend.pop(pid, None)
    sid = make_schedule(p, when.timestamp())
    await q.answer("Запланировано")
    await safe_edit_text(
        q,
        f"🕒 Рассылка #{sid} запланирована на {when.strftime('%d.%m.%Y %H:%M')} ({TZ_NAME}).\n"
        f"{p['preview']}\n\nСписок и отмена — /scheduled.\n"
        "⚠️ Не удаляйте исходное сообщение в этом чате — бот скопирует его в нужное время.",
    )


async def cb_hist(q, context, parts):
    bid = parts[1]
    rec = load_broadcasts().get(bid)
    if not rec:
        await q.answer("Рассылка не найдена", show_alert=True)
        return
    groups = load_groups()
    lines = [
        f"🗂 Рассылка #{bid} · {fmt_dt(rec['ts'])}",
        rec.get("preview", ""),
        f"Доставлено: {len(rec['sent'])} групп",
    ]
    if rec.get("failed"):
        lines += [f"Не доставлено: {len(rec['failed'])}"] + [f"— {groups.get(c, c)}: {r}" for c, r in rec["failed"].items()]
    rows = [[InlineKeyboardButton("🗑 Удалить из всех групп", callback_data=f"del:{bid}")]]
    if rec.get("failed"):
        rows.insert(0, [InlineKeyboardButton("🔁 Повторить для недоставленных", callback_data=f"retry:{bid}")])
    rows.append([InlineKeyboardButton("⬅️ К истории", callback_data="menu:hist_edit")])
    await q.answer()
    await safe_edit_text(q, "\n".join(lines), InlineKeyboardMarkup(rows))


async def cb_del(q, context, parts):
    bid = parts[1]
    await q.answer("Удаляю…")
    await safe_edit_text(q, "⏳ Удаляю из групп…")
    res = await delete_broadcast_by_id(context.bot, bid)
    await safe_edit_text(q, delete_report(bid, res))


async def cb_retry(q, context, parts):
    uid = q.from_user.id
    bid = parts[1]
    rec = load_broadcasts().get(bid)
    if not rec:
        await q.answer("Рассылка не найдена", show_alert=True)
        return
    groups = load_groups()
    targets = {c: groups[c] for c in rec.get("failed", {}) if c in groups}
    if not targets:
        await q.answer("Нет групп для повтора", show_alert=True)
        return
    await q.answer()
    await safe_edit_text(q, f"⏳ Повторяю отправку в {len(targets)} групп…")
    await run_broadcast(context, rec["owner"], rec["src"], targets, get_prefs(uid), "повтор", rec.get("preview", ""),
                        status_msg=q.message, existing_bid=bid)


async def cb_sch(q, context, parts):
    uid = q.from_user.id
    if parts[1] == "cancel":
        sch = load_schedules()
        s = sch.get(parts[2])
        if s and s.get("owner") == uid:
            sch.pop(parts[2])
            save_schedules(sch)
            await q.answer("Отменено")
        else:
            await q.answer("Не найдено", show_alert=True)
        text, kb = schedules_view(uid)
        await safe_edit_text(q, text, kb)


async def cb_set(q, context, parts):
    uid = q.from_user.id
    if parts[1] in DEFAULT_PREFS:
        toggle_pref(uid, parts[1])
    await q.answer()
    _, kb = settings_view(uid)
    await safe_edit_markup(q, kb)


async def cb_chk(q, context, parts):
    uid = q.from_user.id
    dead = context.bot_data.get("dead", {}).pop(uid, [])
    if not dead:
        await q.answer("Нечего убирать", show_alert=True)
        return
    groups = load_groups()
    removed = [groups.pop(c) for c in dead if c in groups]
    save_groups(groups)
    sel = get_selection(uid) - set(dead)
    set_selection(uid, sel)
    await q.answer("Готово")
    await safe_edit_text(q, f"🧹 Убрано из рассылки: {len(removed)}\n" + "\n".join(f"— {n}" for n in removed)
                         + f"\n\nОсталось групп: {len(groups)}")


async def cb_menu(q, context, parts):
    uid, chat_id = q.from_user.id, q.message.chat_id
    action = parts[1]
    await q.answer()
    if action == "hist_edit":
        text, kb = history_view()
        await safe_edit_text(q, text, kb)
        return
    fn = {
        "select": show_select, "presets": show_presets, "hist": show_history, "sched": show_scheduled,
        "check": run_check, "stats": show_stats, "groups": show_groups, "settings": show_settings,
    }.get(action)
    if fn:
        await fn(context, chat_id, uid)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return
    if not is_admin(q.from_user.id):
        await q.answer("⛔ Нет прав", show_alert=True)
        return
    parts = (q.data or "").split(":")
    router = {
        "sel": cb_sel, "pre": cb_pre, "pend": cb_pend, "pt": cb_pt, "hist": cb_hist, "del": cb_del,
        "retry": cb_retry, "sch": cb_sch, "set": cb_set, "chk": cb_chk, "menu": cb_menu,
    }
    fn = router.get(parts[0])
    if not fn:
        await q.answer()
        return
    try:
        await fn(q, context, parts)
    except TelegramError as e:
        logger.warning("Ошибка в callback %s: %s", q.data, e)
        try:
            await q.answer("Ошибка Telegram, попробуйте ещё раз")
        except TelegramError:
            pass


# ---------------------------------------------------------------------------
# События чатов
# ---------------------------------------------------------------------------


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ev = update.my_chat_member
    if not ev or ev.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    new = ev.new_chat_member.status
    key = str(ev.chat.id)
    groups = load_groups()
    if new in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR):
        if ev.from_user and is_admin(ev.from_user.id) and key not in groups:
            groups[key] = ev.chat.title or key
            save_groups(groups)
            logger.info("Группа %s добавлена автоматически", ev.chat.title)
            try:
                await context.bot.send_message(
                    ev.from_user.id,
                    f"✅ Группа «{ev.chat.title}» добавлена в рассылку автоматически (всего: {len(groups)}).\n"
                    "Не забудьте дать боту права администратора (отправка, удаление, закрепление).",
                )
            except TelegramError:
                pass
    elif new in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
        if key in groups:
            title = groups.pop(key)
            save_groups(groups)
            logger.info("Бот удалён из группы %s — убрана из рассылки", title)
            for aid in all_admins():
                try:
                    await context.bot.send_message(aid, f"⚠️ Бота удалили из группы «{title}» — она убрана из рассылки.")
                except TelegramError:
                    pass


async def on_new_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    groups = load_groups()
    key = str(chat.id)
    if key in groups and chat.title and groups[key] != chat.title:
        groups[key] = chat.title
        save_groups(groups)


async def on_migrate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg:
        return
    if msg.migrate_to_chat_id:
        old, new = str(msg.chat.id), str(msg.migrate_to_chat_id)
    elif msg.migrate_from_chat_id:
        old, new = str(msg.migrate_from_chat_id), str(msg.chat.id)
    else:
        return
    apply_migrations({old: new})


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Ошибка при обработке обновления:", exc_info=context.error)


async def post_init(app: Application):
    private_cmds = [
        BotCommand("menu", "Главное меню"), BotCommand("select", "Выбрать филиалы"),
        BotCommand("select_all", "Слать во все группы"), BotCommand("presets", "Наборы филиалов"),
        BotCommand("history", "История рассылок"), BotCommand("delete", "Удалить рассылку из групп"),
        BotCommand("scheduled", "Запланированные"), BotCommand("check", "Проверка групп"),
        BotCommand("groups", "Список групп"), BotCommand("stats", "Статистика"),
        BotCommand("settings", "Настройки"), BotCommand("backup", "Резервная копия"),
        BotCommand("admins", "Администраторы"), BotCommand("id", "Мой ID"),
    ]
    group_cmds = [BotCommand("addgroup", "Добавить группу в рассылку"),
                  BotCommand("removegroup", "Убрать группу из рассылки"), BotCommand("id", "ID чата")]
    try:
        await app.bot.set_my_commands(private_cmds, scope=BotCommandScopeAllPrivateChats())
        await app.bot.set_my_commands(group_cmds, scope=BotCommandScopeAllGroupChats())
    except TelegramError as e:
        logger.warning("Не удалось установить меню команд: %s", e)
    if app.job_queue:
        app.job_queue.run_repeating(schedule_tick, interval=20, first=5, name="schedule_tick")
    else:
        logger.error("JobQueue недоступен — отложенная отправка и альбомы не будут работать. "
                     "Установите python-telegram-bot[job-queue].")
    me = await app.bot.get_me()
    logger.info("Бот @%s запущен. Админов: %d. Данные: %s. Часовой пояс: %s",
                me.username, len(all_admins()), DATA, TZ_NAME)


# ---------------------------------------------------------------------------


def build_app() -> Application:
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )
    private = filters.ChatType.PRIVATE

    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("addgroup", add_group))
    app.add_handler(CommandHandler("removegroup", remove_group))
    app.add_handler(CommandHandler("groups", cmd_groups))
    app.add_handler(CommandHandler("select", cmd_select))
    app.add_handler(CommandHandler("select_all", cmd_select_all))
    app.add_handler(CommandHandler("presets", cmd_presets))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("scheduled", cmd_scheduled))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(CommandHandler("admins", cmd_admins))
    app.add_handler(CommandHandler("addadmin", cmd_addadmin))
    app.add_handler(CommandHandler("removeadmin", cmd_removeadmin))

    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_TITLE & ~private, on_new_title))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_migrate))

    # восстановление из файла: документ с подписью /restore
    app.add_handler(MessageHandler(private & filters.Document.ALL & filters.CaptionRegex(r"^/restore"), cmd_restore))
    # правка рассылки
    app.add_handler(MessageHandler(private & filters.UpdateType.EDITED_MESSAGE, on_edited_message))
    # любое сообщение в личке = рассылка
    app.add_handler(MessageHandler(
        private & filters.UpdateType.MESSAGE & ~filters.COMMAND & ~filters.StatusUpdate.ALL,
        on_private_message,
    ))
    app.add_error_handler(error_handler)
    return app


def main():
    if not BOT_TOKEN or ":" not in BOT_TOKEN:
        sys.exit(
            "Токен не найден или неверного вида.\n"
            "На Railway: сервис → Variables → добавьте BOT_TOKEN.\n"
            "Локально: переменная окружения BOT_TOKEN или файл token.txt рядом с bot.py."
        )
    seed_groups()
    app = build_app()
    asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
