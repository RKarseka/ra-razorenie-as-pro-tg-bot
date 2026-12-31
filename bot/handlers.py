"""Telegram bot handlers."""

import asyncio
import json
import logging
import os
import subprocess
import time
import secrets
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from functools import wraps
from types import SimpleNamespace

from aiogram import Router, types, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from .android_vm import AndroidVM
from .config import config
from .device import AlreadyVisited, Device, DeviceError, CheckinCancelled
from .storage import PlaceStore
from .visit_schedule import EVERY_DAY, MINSK as _TZ3, WEEKDAYS, first_matching_day, local_day

log = logging.getLogger(__name__)

router = Router()
store = PlaceStore(config.db_path)
device = Device(
    config.device_serial, config.allsports_pkg, config.device_pin,
    profile=os.getenv("DEVICE_PROFILE", "phone"),
)
android_vm = AndroidVM()

# Pending venue picks per user: names discovered by /addplace.
_pending_venues: dict[int, dict] = {}
# Place names shown by /places, so delete callbacks fit 64-byte callback_data.
# Last «Объекты» listing per user (Place rows, for nested actions).
_pending_places: dict[int, list] = {}
# Venue whose services were offered for the visit, per user.
_pending_svc: dict[int, dict] = {}
_schedule_places: dict[int, dict] = {}
_schedule_drafts: dict[int, dict] = {}
# Service multi-select at venue registration, per user.
_pending_svc_pick: dict[int, dict] = {}
# Users asked to type a venue name (from «Добавить объект»).
_awaiting_place_name: set[int] = set()
_awaiting_name_for: dict[int, int] = {}
_balance_comment_drafts: dict[int, dict] = {}
_balance_comment_sending: set[str] = set()
_awaiting_balance: dict[int, tuple[str, str]] = {}  # uid -> (venue, op)
_awaiting_alias: dict[int, str] = {}  # uid -> venue name


def _visit_name(venue: str) -> str:
    """Owner-facing visit label. Keep the original venue key for routing."""
    place = store.get(venue)
    alias = (place.alias or "").strip() if place else ""
    if alias and alias.casefold() != venue.strip().casefold():
        return f"{alias} (All Sports: {venue})"
    return venue


def _pname(place) -> str:
    """Display name: the owner's alias when set, else the canonical name."""
    return (getattr(place, "alias", "") or place.name)


def _fmt_min(minutes: int) -> str:
    sign = "−" if minutes < 0 else ""
    h, mm = divmod(abs(minutes), 60)
    if h and mm:
        return f"{sign}{h} ч {mm} мин"
    return f"{sign}{h} ч" if h else f"{sign}{mm} мин"


def _service_minutes(service: str | None) -> int:
    if service:
        import re as _re
        mm = _re.search(r"(\d+)\s*мин", service)
        if mm:
            return int(mm.group(1))
    return 60


def _parse_hours(text: str) -> int | None:
    """'1.5'/'2'/'1,5' → hours; '45 мин' → minutes. Returns minutes."""
    s = text.strip().lower().replace(",", ".")
    try:
        if s.endswith("мин"):
            return int(round(float(s[:-3].strip())))
        return int(round(float(s) * 60))
    except ValueError:
        return None
# Geocoding candidates offered to each user.
_pending_geo: dict[int, tuple[str, str, list]] = {}
# Live visit requests awaiting the admin decision, keyed by request id.
_pending_req: dict[str, dict] = {}
_checkin_lock = asyncio.Lock()
_active_visit = False
_visit_generation = 0
_warmup_task = None
# Admin restart picks when several requests are open.
_pending_restart: dict[int, list] = {}

BTN_CHECKIN = "Запросить визит"
BTN_SCHEDULE = "Запланировать визит"
BTN_PLACES = "Объекты"
BTN_ADD_PLACE = "Добавить объект"
BTN_SHOT = "Скриншот"
BTN_STATUS = "Статус"
BTN_STOP = "Остановить визит"
BTN_DUMP = "Дамп UI"
BTN_UPDATE = "Обновить бота"
BTN_SETTINGS = "Настройки"
BTN_ANDROID = "Android"
BTN_FORCE = "▶️ Запустить сразу"
BTN_ADM_RESTART = "Перезапустить запрос"


def main_menu() -> ReplyKeyboardMarkup:
    row1 = []
    req = store.current_request()
    if req:
        _p = store.get(req['venue'])
        row1.append(KeyboardButton(text=f"⏳ {_pname(_p) if _p else req['venue']}"))
        pend = _pending_req.get(req["id"])
        if req["state"] == "waiting" and pend and pend["result"] is None:
            row1.append(KeyboardButton(text=BTN_FORCE))
    row1.extend([KeyboardButton(text=BTN_CHECKIN), KeyboardButton(text=BTN_SCHEDULE)])
    return ReplyKeyboardMarkup(
        keyboard=[
            row1,
            [KeyboardButton(text=BTN_STOP), KeyboardButton(text=BTN_PLACES),
             KeyboardButton(text=BTN_ANDROID)],
            [
                KeyboardButton(text=BTN_SHOT),
                KeyboardButton(text=BTN_UPDATE),
                KeyboardButton(text=BTN_SETTINGS),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
        one_time_keyboard=False,
    )


def admin_menu() -> ReplyKeyboardRemove:
    return ReplyKeyboardRemove()


def _secs_until_close() -> float:
    """Seconds until today’s configured deadline in Minsk."""
    now = datetime.now(_TZ3)
    deadline = datetime.combine(now.date(), config.visit_deadline, _TZ3)
    return max(0.0, (deadline - now).total_seconds())


async def _display_name(bot, tg_id: int) -> str:
    """Owner-defined alias first, then the Telegram profile name."""
    alias = store.name_of(tg_id)
    if alias:
        return alias
    try:
        ch = await bot.get_chat(tg_id)
        return ("@" + ch.username) if ch.username else (ch.full_name or str(tg_id))
    except Exception:
        return str(tg_id)


async def _broadcast(bot, venue: str, owner_uid: int, text: str,
                     exclude: set[int] | None = None,
                     reply_markup=None,
                     notify_admins: bool = True,
                     keep: bool = False, owner_markup=None, owner_text: str | None = None) -> list[types.Message]:
    """Log an event to the request owner AND every venue admin at once.

    notify_admins=False keeps the copy owner-only — for progress noise
    admins should never see. keep=True keeps the message out of cleanup."""
    targets = {owner_uid} | (
        set(store.admins_for(venue)) if notify_admins else set())
    targets -= (exclude or set())
    sent = []
    for uid in targets:
        try:
            msg = await bot.send_message(uid, owner_text if uid == owner_uid and owner_text else text,
                                         reply_markup=owner_markup if uid == owner_uid and owner_markup else reply_markup)
            sent.append(msg)
            if keep:
                _unlist(uid, "auto", msg.message_id)
            elif uid != owner_uid:  # admin chats self-clean after 20 min
                _autodelete(msg, 1200)
        except Exception:
            log.exception("broadcast to %s failed", uid)
    return sent


def place_menu(uid: int) -> InlineKeyboardMarkup | None:
    places = store.list()
    if not places:
        return None
    _pending_places[uid] = places
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=_pname(p), callback_data=f"checkin:{i}")]
            for i, p in enumerate(places)
        ]
    )


def norm_name(s: str) -> str:
    """The normalized form checkin matches against venue rows (same as device)."""
    import re as _re
    return _re.sub(r"\s+", " ", _re.sub(r"[^\w\s]", " ", s).lower().replace("ё", "е")).strip()


def owner_only(handler):
    @wraps(handler)
    async def wrapper(m: types.Message, *args, **kwargs):
        if m.from_user.id not in config.allowed_users:
            return  # silently ignore — strangers see a dead bot
        return await handler(m, *args, **kwargs)
    return wrapper


def android_session(handler):
    @wraps(handler)
    async def wrapper(*args, **kwargs):
        with android_vm.session():
            return await handler(*args, **kwargs)
    return wrapper


def android_job(handler):
    """Pause when the last Android operation finishes, even on failure."""
    @wraps(handler)
    async def wrapper(*args, **kwargs):
        with android_vm.session():
            try:
                return await handler(*args, **kwargs)
            finally:
                android_vm.pause_after_session()
    return wrapper


def exclusive_device_ui(handler):
    @wraps(handler)
    async def wrapper(*args, **kwargs):
        async with _checkin_lock:
            return await handler(*args, **kwargs)
    return wrapper


def warm_android():
    global _warmup_task
    if _active_visit or not android_vm.url or (_warmup_task and not _warmup_task.done()):
        return

    async def warmup():
        with android_vm.session():
            try:
                await run_in_thread(connect_device)
            except DeviceError as error:
                log.warning("Android prewarm failed: %s", error)

    _warmup_task = asyncio.create_task(warmup())


def connect_device():
    try:
        changed = android_vm.wake()
    except Exception as error:
        raise DeviceError(f"Proxmox VM unavailable: {error}") from error

    deadline = time.monotonic() + (65 if android_vm.url else 0)
    while True:
        try:
            result = device.connect()
            if (device.profile != "redroid" and not changed) or device.boot_completed():
                return result
            error = DeviceError("Android is still booting")
        except (DeviceError, OSError, subprocess.TimeoutExpired) as exc:
            error = exc
        if time.monotonic() >= deadline:
            raise DeviceError(str(error))
        time.sleep(2)


def run_in_thread(fn, *a, **kw):
    def call():
        if fn is connect_device or getattr(fn, "__self__", None) is device:
            # Keep the VM awake if a cancelled coroutine leaves a worker running.
            with android_vm.session():
                return fn(*a, **kw)
        return fn(*a, **kw)

    loop = asyncio.get_running_loop()
    return loop.run_in_executor(None, call)


def _is_keyboard_anchor(chat_id: int, message_id: int) -> bool:
    return store.get_setting(f"keyboard_anchor:{chat_id}", "") == str(message_id)


async def _drop(msg) -> None:
    """Delete a transient bot message, ignoring failures."""
    try:
        if not _is_keyboard_anchor(msg.chat.id, msg.message_id):
            await msg.delete()
    except Exception:
        pass


def _autodelete(m: types.Message, secs: int = 20) -> None:
    """Queue a message for deletion in `secs` — persisted in the DB, so
    it survives bot restarts (the deleter loop does the actual delete)."""
    store.schedule_delete(m.chat.id, m.message_id, secs)


async def _deleter_loop(bot) -> None:
    """Delete messages whose scheduled time has come, every 30 s."""
    while True:
        try:
            for chat_id, mid in store.due_deletes():
                try:
                    if not _is_keyboard_anchor(chat_id, mid):
                        await bot.delete_message(chat_id, mid)
                except Exception:
                    pass
                store.pop_delete(chat_id, mid)
        except Exception:
            log.exception("deleter loop tick failed")
        await asyncio.sleep(30)


_deleter_task = None


def start_deleter(bot) -> None:
    global _deleter_task
    _deleter_task = asyncio.create_task(_deleter_loop(bot))


async def _send_menu(m: types.Message, uid: int) -> None:
    """Re-anchor the reply keyboard: deleting the message that last
    carried reply_markup hides the keyboard, so keep it on one
    persistent 'menu' message — resend it fresh, track, untrack old."""
    r = await m.answer("Выбери действие кнопкой ниже.",
                       reply_markup=main_menu())
    await _untrack(m.bot, uid, "menu")
    _track(uid, "menu", r.message_id)


def _unlist(uid: int, kind: str, *ids: int) -> None:
    """Drop ids from a tracked kind — used to move auto-tracked ids
    under an explicit kind so kind-skip sweeps (e.g. skip={'menu'})
    keep them alive."""
    raw = store.get_setting(f"trk:{uid}:{kind}", "")
    if not raw:
        return
    drop = {str(i) for i in ids}
    store.set_setting(
        f"trk:{uid}:{kind}",
        ",".join(s for s in raw.split(",") if s and s not in drop))


def _track(uid: int, kind: str, *ids: int) -> None:
    """Persist transient message ids so they can be deleted later,
    including after a restart."""
    _unlist(uid, "auto", *ids)
    store.set_setting(f"trk:{uid}:{kind}", ",".join(str(i) for i in ids if i))


def _track_more(uid: int, kind: str, *ids: int) -> None:
    """Append to the tracked transient ids of a kind (unlike _track)."""
    _unlist(uid, "auto", *ids)
    raw = store.get_setting(f"trk:{uid}:{kind}", "")
    cur = [s for s in raw.split(",") if s]
    store.set_setting(f"trk:{uid}:{kind}", ",".join(cur + [str(i) for i in ids if i]))


def wrap_sends(bot) -> None:
    """Auto-track every message the bot sends under 'auto' — send sites
    can't forget to mark a transient message anymore. Explicit _track
    calls move ids under their own kind (and out of 'auto').

    m.answer() doesn't call bot.send_message — it builds a SendMessage
    method object executed through bot.session.make_request, so the
    reliable interception point is the session request middleware."""
    def record_keyboard_anchor(message, markup):
        if not isinstance(message, types.Message) or not isinstance(markup, ReplyKeyboardMarkup):
            return
        chat_id, message_id = message.chat.id, message.message_id
        key = f"keyboard_anchor:{chat_id}"
        previous = store.get_setting(key, "")
        if not previous or message_id > int(previous):
            store.set_setting(key, str(message_id))

    async def _track_outgoing(make_request, bot, method):
        response = await make_request(bot, method)
        try:
            result = getattr(response, "result", None)
            if isinstance(result, types.Message):
                _track_more(result.chat.id, "auto", result.message_id)
            message = response if isinstance(response, types.Message) else result
            record_keyboard_anchor(message, getattr(method, "reply_markup", None))
        except Exception:
            pass
        return response

    mw_manager = getattr(bot.session, "middleware", None)
    if mw_manager is not None and hasattr(mw_manager, "register"):
        mw_manager.register(_track_outgoing)
        return
    # Fallback for aiogram versions without session middleware.
    for name in ("send_message", "send_photo", "send_document",
                 "send_video", "send_animation", "send_audio", "send_voice"):
        orig = getattr(bot, name, None)
        if orig is None:
            continue

        async def send(*args, _orig=orig, **kwargs):
            msg = await _orig(*args, **kwargs)
            try:
                if isinstance(msg, types.Message):
                    record_keyboard_anchor(msg, kwargs.get("reply_markup"))
                    _track_more(msg.chat.id, "auto", msg.message_id)
            except Exception:
                pass
            return msg

        setattr(bot, name, send)


async def _untrack(bot, uid: int, kind: str) -> None:
    """Delete the stored transient messages of a kind and clear the list."""
    raw = store.get_setting(f"trk:{uid}:{kind}", "")
    if not raw:
        return
    for item in raw.split(","):
        try:
            mid = int(item)
            if _is_keyboard_anchor(uid, mid):
                continue
            await bot.delete_message(uid, mid)
            _unlist(uid, kind, mid)
        except Exception:
            try:
                _unlist(uid, kind, int(item))
            except ValueError:
                pass


async def _untrack_all(bot, uid: int, skip: frozenset = frozenset()) -> None:
    """Delete every tracked transient message of a user — one bucket:
    kinds are just labels, sweeps no longer enumerate them by hand."""
    for key in store.settings_keys(f"trk:{uid}:"):
        kind = key.rsplit(":", 1)[-1]
        if kind in skip:
            continue
        await _untrack(bot, uid, kind)


@router.message(Command("start", "help"))
async def cmd_help(m: types.Message, command: CommandObject):
    await _drop(m)
    uid = m.from_user.id
    if command.args and command.args.startswith("adm_"):
        await _accept_invite(m, command.args[4:])
        return
    if uid not in config.allowed_users:
        if store.is_admin(uid):
            venues = ", ".join(store.venues_of(uid))
            await _untrack(m.bot, uid, "menu")
            r = await m.answer(f"Привет, администратор {venues}!",
                               reply_markup=admin_menu())
            _track(uid, "menu", r.message_id)
        return  # silently ignore strangers
    await _send_menu(m, uid)


async def _accept_invite(m: types.Message, token: str) -> None:
    row = store.take_invite(token)
    if not row:
        return await m.answer("Ссылка недействительна или уже использована.")
    venue, invited_by = row
    store.add_admin(venue, m.from_user.id)
    who = await _display_name(m.bot, m.from_user.id)
    r = await m.answer(f"Ты принял приглашение — теперь ты администратор "
                       f"«{venue}».\nЗапросы на визит будут приходить сюда.",
                       reply_markup=main_menu() if m.from_user.id in config.allowed_users else admin_menu())
    _autodelete(r, 1200)
    try:
        r = await m.bot.send_message(invited_by,
                                     f"✅ {who} принял приглашение и стал "
                                     f"администратором «{venue}».")
        _track_more(invited_by, "settings", r.message_id)
        _autodelete(r, 1200)
    except Exception:
        pass


@router.message(Command("places"))
@owner_only
async def cmd_places(m: types.Message):
    await _drop(m)
    places = store.list()
    if not places:
        return await m.answer(
            "Объектов пока нет.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="➕ Добавить объект",
                                     callback_data="addplc")]]))
    lines = [
        f"• {p.name}: {p.lat}, {p.lon}" + (f" — {p.address}" if p.address else "")
        for p in places
    ]
    _pending_places[m.from_user.id] = places
    buttons = [
        [InlineKeyboardButton(text=p.name, callback_data=f"plc:{i}")]
        for i, p in enumerate(places)
    ]
    buttons.append([InlineKeyboardButton(text="➕ Добавить объект",
                                         callback_data="addplc")])
    await m.answer(
        "\n".join(lines) + "\n\nНажми на объект — откроются действия.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


def _start_venue_draft(uid):
    _pending_geo.pop(uid, None)
    previous = _pending_venues.pop(uid, None)
    if previous:
        waiting = previous.get("selection")
        if waiting and not waiting.done():
            waiting.set_result(None)
    _pending_svc_pick.pop(uid, None)
    _awaiting_place_name.add(uid)


def _draft_index(value, token, length):
    actual, index = value.split(":", 1)
    index = int(index)
    if actual != token or not 0 <= index < length:
        raise ValueError("Stale draft")
    return index


def rank_venues(venues, query):
    wanted = norm_name(query)
    if not wanted:
        return venues
    words = wanted.split()

    def score(venue):
        title = norm_name(venue[0])
        if title == wanted:
            return 3, 1.0
        parts = title.split()
        phrases = [" ".join(parts[i:i + len(words)])
                   for i in range(len(parts) - len(words) + 1)]
        if wanted in phrases:
            return 2, 1.0
        if len(wanted) < 4:
            return 0, 0.0
        similarity = max(
            (SequenceMatcher(None, wanted, phrase, autojunk=False).ratio()
             for phrase in [title, *phrases]),
            default=0.0,
        )
        return (1, similarity) if similarity >= 0.75 else (0, 0.0)

    return sorted(venues, key=score, reverse=True)


def geocode(query: str, limit: int = 5) -> list[tuple[float, float, str]]:
    """Resolve a place name to candidate (lat, lon, display_name) tuples
    via OSM Nominatim, biased to Belarus."""
    import json as _json
    import urllib.parse, urllib.request

    q = urllib.parse.urlencode({
        "q": query,
        "format": "json",
        "countrycodes": "by",
        "limit": str(limit),
    })
    req = urllib.request.Request(
        f"https://nominatim.openstreetmap.org/search?{q}",
        headers={"User-Agent": "as-checkin-bot/1.0"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        data = _json.load(r)
    return [(float(d["lat"]), float(d["lon"]), d["display_name"]) for d in data]


def coords_from_link(text: str) -> tuple[float, float] | None:
    """Pull (lat, lon) out of a Yandex/Google maps share link, resolving
    short URLs (yandex.ru/maps/-/… → full URL with ll=)."""
    import re as _re
    import urllib.request

    m = _re.search(r"https?://\S+", text)
    if not m:
        return None
    url = m.group(0)
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "as-checkin-bot/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            url = r.geturl()
    except Exception:
        pass
    # Yandex: ll=lon,lat or pt=lon,lat
    m = _re.search(r"(?:ll|pt)=([-\d.]+)%?[2C]?[cC]?([-\d.]+)", url)
    if not m:
        m = _re.search(r"(?:ll|pt)=([-\d.]+),([-\d.]+)", url)
    if m:
        return float(m.group(2)), float(m.group(1))
    # Google: @lat,lon or q=lat,lon
    m = _re.search(r"@([-\d.]+),([-\d.]+)", url)
    if not m:
        m = _re.search(r"[?&](?:q|query|destination)=([-\d.]+),([-\d.]+)", url)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


@router.message(Command("addplace"))
@owner_only
async def cmd_addplace(m: types.Message, command: CommandObject):
    await _drop(m)
    name = ""
    try:
        parts = command.args.replace(",", " ").split()
        latitude, longitude = float(parts[-2]), float(parts[-1])
        name = " ".join(parts[:-2])
    except (ValueError, AttributeError, IndexError):
        query = (command.args or "").strip()
        if not query:
            return await m.answer(
                "Usage: /addplace [name] lat lon — или просто название:\n"
                "/addplace Dance Cafe — найду координаты сам"
            )
        try:
            found = await run_in_thread(geocode, query, 1)
        except Exception as e:
            log.exception("geocode failed")
            return await m.answer(f"Геокодер недоступен: {e}", reply_markup=main_menu())
        if not found:
            return await m.answer(
                f"Не нашёл «{query}» на карте. Пришли координаты из Яндекс Карт.",
                reply_markup=main_menu(),
            )
        latitude, longitude, disp = found[0]
        name = query
        await m.answer(
            f"Нашёл: {disp}\nКоординаты: {latitude}, {longitude}",
            reply_markup=main_menu(),
        )
    await discover_venues(m, m.from_user.id, name, latitude, longitude)


@exclusive_device_ui
@android_job
async def discover_venues(m: types.Message, uid: int, name: str,
                          latitude: float, longitude: float) -> None:
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        _awaiting_place_name.add(uid)
        return await m.answer("Координаты вне допустимого диапазона. Пришли другую точку.")
    _pending_geo.pop(uid, None)
    _pending_svc_pick.pop(uid, None)
    token = secrets.token_hex(4)
    draft = {"token": token, "lat": latitude, "lon": longitude, "names": [], "query": name}
    _pending_venues[uid] = draft
    retry = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Повторить поиск", callback_data=f"venue_retry:{token}"),
    ]])
    progress = await m.answer("Смотрю, какие заведения рядом с этой точкой…")
    session = device.venue_discovery(latitude, longitude)
    opened = False
    stage = "открыть список"
    try:
        await run_in_thread(connect_device)
        xml = await run_in_thread(session.__enter__)
        opened = True
        names = rank_venues(await run_in_thread(device.read_nearby_venues, xml), name)
        if _pending_venues.get(uid) is not draft:
            return await progress.edit_text("Этот поиск заменён новым.")
        if not names:
            return await progress.edit_text(
                "Рядом с этой точкой не нашлось заведений.", reply_markup=retry
            )
        selection = draft["selection"] = asyncio.get_running_loop().create_future()
        draft["names"] = names
        buttons = [
            [InlineKeyboardButton(text=f"{title[:48]} · {detail[:29]}", callback_data=f"save:{token}:{i}")]
            for i, (title, detail) in enumerate(names)
        ]
        buttons.append([InlineKeyboardButton(text="Отмена", callback_data=f"venue_cancel:{token}")])
        hint = "Сначала показаны близкие совпадения. Сверь название и адрес.\n" if name else ""
        await progress.edit_text(
            hint + "Выбери заведение. Список на Android останется открытым 75 секунд.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
        try:
            index = await asyncio.wait_for(selection, timeout=75)
        except asyncio.TimeoutError:
            return await progress.edit_text("Время выбора истекло.", reply_markup=retry)
        if index is None or _pending_venues.get(uid) is not draft:
            return await progress.edit_text("Поиск отменён.")
        name, detail = names[index]
        stage = "собрать услуги"
        await progress.edit_text(f"Собираю услуги «{name}»…")
        await run_in_thread(connect_device)
        services = await run_in_thread(device.read_venue_services, name, detail, reverse=True)
        if _pending_venues.get(uid) is not draft:
            return await progress.edit_text("Этот поиск заменён новым.")
        if not services:
            return await progress.edit_text("На экране не нашёл услуг.", reply_markup=retry)
        _pending_venues.pop(uid)
        pick = _pending_svc_pick[uid] = {
            "token": secrets.token_hex(4),
            "place": (name, latitude, longitude, detail),
            "services": list(services),
            "service_types": services,
            "chosen": set(),
        }
        await _render_service_pick(progress, pick)
    except Exception as error:
        log.exception("Venue discovery failed at %s", stage)
        await progress.edit_text(f"Не удалось {stage}: {error}", reply_markup=retry)
    finally:
        if opened:
            try:
                await run_in_thread(connect_device)
            finally:
                await run_in_thread(session.__exit__, None, None, None)


@router.callback_query(F.data.startswith("venue_cancel:"))
async def callback_cancel_venue(c: types.CallbackQuery):
    uid = c.from_user.id
    if uid not in config.allowed_users:
        return await c.answer()
    draft = _pending_venues.get(uid)
    if not draft or c.data != f"venue_cancel:{draft['token']}":
        return await c.answer("Поиск устарел.", show_alert=True)
    selection = draft.get("selection")
    if not selection or selection.done():
        return await c.answer("Выбор уже обработан.")
    _pending_venues.pop(uid)
    selection.set_result(None)
    await c.answer("Поиск отменён.")


@router.callback_query(F.data.startswith("venue_retry:"))
async def callback_retry_venue(c: types.CallbackQuery):
    uid = c.from_user.id
    if uid not in config.allowed_users:
        return await c.answer()
    draft = _pending_venues.get(uid)
    if not draft or c.data != f"venue_retry:{draft['token']}":
        return await c.answer("Поиск устарел.", show_alert=True)
    _pending_venues.pop(uid, None)
    await c.answer()
    await _drop(c.message)
    await discover_venues(c.message, uid, draft["query"], draft["lat"], draft["lon"])


def _service_label(name: str, kind: str | None, *, picker=False) -> str:
    if kind == "plus":
        return ("➕ ПЛЮС · " if picker else "➕ ") + name
    if kind is None:
        return f"❔ {name}"
    return name


def _service_rows(services, kinds, token, plus, *, item_action, page_action, chosen=()):
    plus_count = sum(kinds.get(s) == "plus" for s in services)
    buttons = [
        [InlineKeyboardButton(
            text=("✅ " if i in chosen else "") + _service_label(s, kinds.get(s), picker=True),
            callback_data=f"{item_action}:{token}:{i}",
        )]
        for i, s in enumerate(services)
        if (kinds.get(s) == "plus") == plus
    ]
    if plus:
        buttons.append([InlineKeyboardButton(text="← Остальные услуги",
                                             callback_data=f"{page_action}:{token}:main")])
    elif plus_count:
        picked = sum(kinds.get(services[i]) == "plus" for i in chosen)
        label = f"➕ Услуги с плюсом ({plus_count})"
        if picked:
            label += f" · ✅ {picked}"
        buttons.append([InlineKeyboardButton(text=label,
                                             callback_data=f"{page_action}:{token}:plus")])
    return buttons


def _menu_page(data, draft, action):
    if not draft:
        return None
    for page in ("main", "plus"):
        if data == f"{action}:{draft['token']}:{page}":
            return page == "plus"
    return None


def _place_card(place) -> tuple[str, InlineKeyboardMarkup, int]:
    places = store.list()
    idx = next((i for i, p in enumerate(places) if p.name == place.name), -1)
    services = "\n".join(f"  • {_service_label(x, place.service_types.get(x))}" for x in place.services) or "  —"
    bal = (f"💳 Баланс: {_fmt_min(place.balance_min)}\n"
           if place.balance_track else "")
    canonical = (f"В Allsports: {place.name}\n" if place.alias else "")
    text = (f"{_pname(place)}\n{canonical}Адрес: {place.address or '—'}\n"
            f"Координаты: {place.lat}, {place.lon}\n{bal}Услуги:\n{services}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Услуги", callback_data=f"svcedit:{idx}"),
         InlineKeyboardButton(text="🏷 Псевдоним", callback_data=f"palias:{idx}"),
         InlineKeyboardButton(text="🗑 Удалить", callback_data=f"del:{idx}")],
        [InlineKeyboardButton(text="🏃 Запросить визит", callback_data=f"vis:{idx}")],
        [InlineKeyboardButton(text="⏱ Баланс часов", callback_data=f"bal:{idx}"),
         InlineKeyboardButton(text="👥 Администраторы", callback_data=f"admlist:{idx}")],
        [InlineKeyboardButton(text="← Назад к объектам", callback_data="plcback")],
    ])
    return text, kb, idx


def _balance_card(place) -> tuple[str, InlineKeyboardMarkup]:
    places = store.list()
    idx = next((i for i, p in enumerate(places) if p.name == place.name), -1)
    text = (f"⏱ Баланс «{_pname(place)}»: {_fmt_min(place.balance_min)}\n"
            f"Учёт часов: {'вкл' if place.balance_track else 'выкл'}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Пополнить",
                              callback_data=f"balop:{idx}:add"),
         InlineKeyboardButton(text="➖ Списать",
                              callback_data=f"balop:{idx}:sub")],
        [InlineKeyboardButton(text="✏️ Установить значение",
                              callback_data=f"balop:{idx}:set")],
        [InlineKeyboardButton(text="📢 Сообщить баланс админам",
                              callback_data=f"baltell:{idx}")],
        [InlineKeyboardButton(
            text="🔕 Выключить учёт" if place.balance_track
            else "🔔 Включить учёт",
            callback_data=f"baltoggle:{idx}")],
        [InlineKeyboardButton(text="← Назад к объекту",
                              callback_data=f"plc:{idx}")],
    ])
    return text, kb


def _resolve_place(c: types.CallbackQuery, prefix: str):
    try:
        return _pending_places[c.from_user.id][int(prefix)]
    except (KeyError, IndexError, ValueError):
        return None


def _balance_event(event_id):
    return json.loads(store.get_setting(f"balance_notice:{event_id}", "null"))


def _save_balance_event(event_id, event):
    store.set_setting(f"balance_notice:{event_id}", json.dumps(event, ensure_ascii=False))


async def _notify_balance_change(bot, venue, uid, text, comment):
    if comment:
        await _broadcast(bot, venue, uid, text + f"\n💬 Комментарий: {comment}", keep=True)
        return
    event_id = secrets.token_hex(8)
    event = {"owner": uid, "venue": venue, "text": text, "created": time.time(),
             "copies": {}, "comment": "", "done": []}
    _save_balance_event(event_id, event)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="💬 Добавить комментарий", callback_data=f"balnote:{event_id}",
    )]])
    for notice in await _broadcast(bot, venue, uid, text, keep=True, owner_markup=keyboard):
        event["copies"][str(notice.chat.id)] = notice.message_id
    _save_balance_event(event_id, event)


def _balance_note_keyboard(draft, ready):
    rows = []
    if ready:
        rows.append([InlineKeyboardButton(text="Отправить", callback_data=f"balnotesend:{draft['token']}")])
    rows.append([InlineKeyboardButton(text="Отмена", callback_data=f"balnotecancel:{draft['token']}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("balnote:"))
async def callback_balance_note(c: types.CallbackQuery):
    uid = c.from_user.id
    if uid not in config.allowed_users or not isinstance(c.message, types.Message):
        return await c.answer()
    event_id = c.data.removeprefix("balnote:")
    event = _balance_event(event_id)
    if not event or event["owner"] != uid or event.get("complete"):
        return await c.answer("Для этого уведомления комментарий недоступен.", show_alert=True)
    if event_id in _balance_comment_sending:
        return await c.answer("Комментарий уже отправляется.")
    if not event["copies"]:
        return await c.answer("Уведомление ещё отправляется. Попробуйте чуть позже.")
    _awaiting_balance.pop(uid, None)
    draft = {"event": event_id, "token": secrets.token_hex(8), "text": event["comment"]}
    _balance_comment_drafts[uid] = draft
    await c.answer()
    if draft["text"]:
        await c.message.answer("Повторить отправку комментария?\n\n" + draft["text"],
                               reply_markup=_balance_note_keyboard(draft, True))
    else:
        await c.message.answer("Введи комментарий к изменению баланса.",
                               reply_markup=_balance_note_keyboard(draft, False))


@router.callback_query(F.data.startswith("balnotecancel:"))
async def callback_balance_note_cancel(c: types.CallbackQuery):
    uid = c.from_user.id
    draft = _balance_comment_drafts.get(uid)
    if uid not in config.allowed_users or not draft or c.data != f"balnotecancel:{draft['token']}":
        return await c.answer("Черновик устарел.")
    if draft["event"] in _balance_comment_sending:
        return await c.answer("Комментарий уже отправляется.")
    _balance_comment_drafts.pop(uid)
    await c.answer("Отменено.")
    await _drop(c.message)


async def _edit_balance_notice(bot, chat_id, message_id, text):
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise


async def _replace_balance_notice(bot, chat_id, old_id, text, created):
    if time.time() - created >= 47 * 3600:
        await _edit_balance_notice(bot, chat_id, old_id, text)
        return old_id
    msg = await bot.send_message(chat_id, text)
    _unlist(chat_id, "auto", msg.message_id)
    try:
        await bot.delete_message(chat_id, old_id)
    except TelegramBadRequest as error:
        if "message to delete not found" not in str(error).lower():
            try:
                await _edit_balance_notice(bot, chat_id, old_id, text)
            except Exception:
                await bot.delete_message(chat_id, msg.message_id)
                raise
            await bot.delete_message(chat_id, msg.message_id)
            return old_id
    except Exception:
        await bot.delete_message(chat_id, msg.message_id)
        raise
    return msg.message_id


@router.callback_query(F.data.startswith("balnotesend:"))
async def callback_balance_note_send(c: types.CallbackQuery):
    uid = c.from_user.id
    draft = _balance_comment_drafts.get(uid)
    if uid not in config.allowed_users or not draft or not draft["text"] or c.data != f"balnotesend:{draft['token']}":
        return await c.answer("Черновик устарел.")
    event_id = draft["event"]
    event = _balance_event(event_id)
    if not event or event["owner"] != uid or event.get("complete"):
        return await c.answer("Комментарий уже отправлен или уведомление недоступно.")
    if event_id in _balance_comment_sending:
        return await c.answer("Комментарий уже отправляется.")
    _balance_comment_sending.add(event_id)
    try:
        await c.answer()
        comment = event["comment"] or draft["text"]
        event["comment"] = comment
        _save_balance_event(event_id, event)
        text = event["text"] + f"\n💬 Комментарий: {comment}"
        admins = set(store.admins_for(event["venue"])) - {uid}
        failed = 0
        for chat, mid in event["copies"].items():
            chat_id = int(chat)
            if chat in event["done"] or (chat_id != uid and chat_id not in admins):
                continue
            try:
                if chat_id == uid:
                    await _edit_balance_notice(c.bot, uid, mid, text)
                else:
                    event["copies"][chat] = await _replace_balance_notice(
                        c.bot, chat_id, mid, text, event["created"],
                    )
            except Exception:
                failed += 1
                log.exception("Could not update balance notification %s", event_id)
                continue
            event["done"].append(chat)
            _save_balance_event(event_id, event)
        if failed:
            await c.message.edit_text(
                f"Не удалось обновить {failed} уведомлений. Повторить отправку?",
                reply_markup=_balance_note_keyboard(draft, True),
            )
        else:
            event["complete"] = True
            _save_balance_event(event_id, event)
            if _balance_comment_drafts.get(uid) is draft:
                _balance_comment_drafts.pop(uid)
            await c.message.edit_text("Комментарий добавлен. Баланс не изменился.")
    finally:
        _balance_comment_sending.discard(event_id)


async def _apply_balance(bot, uid: int, venue: str, op: str,
                         minutes: int, comment: str = "") -> str:
    place = store.get(venue)
    if not place:
        return f"Объект «{venue}» не найден."
    if not place.balance_track:
        return f"Учёт часов для «{venue}» выключен — включи его в «Баланс часов»."
    if op == "add":
        nb = store.add_balance(venue, minutes)
        store.log_balance(venue, minutes, "manual")
        await _notify_balance_change(
            bot, venue, uid, f"⏱ Пополнение по «{venue}»: +{_fmt_min(minutes)}. "
            f"Баланс: {_fmt_min(nb)}.", comment)
        return f"💳 +{_fmt_min(minutes)} → баланс «{venue}»: {_fmt_min(nb)}"
    if op == "sub":
        nb = store.add_balance(venue, -minutes)
        store.log_balance(venue, -minutes, "manual")
        await _notify_balance_change(
            bot, venue, uid, f"⏱ Списание по «{venue}»: −{_fmt_min(minutes)}. "
            f"Остаток: {_fmt_min(nb)}.", comment)
        return (f"💳 −{_fmt_min(minutes)} → баланс «{venue}»: "
                f"{_fmt_min(nb)}\nАдминистраторы уведомлены.")
    prev = place.balance_min
    store.set_balance(venue, minutes)
    store.log_balance(venue, minutes - prev, "correct")
    await _notify_balance_change(
        bot, venue, uid, f"⏱ Коррекция баланса «{venue}»: {_fmt_min(prev)} → "
        f"{_fmt_min(minutes)}.", comment)
    return f"💳 Баланс «{venue}» установлен: {_fmt_min(minutes)}"


@router.callback_query(F.data.startswith("bal:"))
async def callback_balance(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    place = _resolve_place(c, c.data.removeprefix("bal:"))
    if place is None:
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    place = store.get(place.name) or place
    text, kb = _balance_card(place)
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@router.callback_query(F.data.startswith("baltoggle:"))
async def callback_balance_toggle(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    place = _resolve_place(c, c.data.removeprefix("baltoggle:"))
    if place is None:
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    cur = store.get(place.name) or place
    store.set_balance_track(place.name, not cur.balance_track)
    place = store.get(place.name) or cur
    text, kb = _balance_card(place)
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer(
        "Учёт включён" if place.balance_track else "Учёт выключен")


@router.callback_query(F.data.startswith("palias:"))
async def callback_place_alias(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    place = _resolve_place(c, c.data.removeprefix("palias:"))
    if place is None:
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    place = store.get(place.name) or place
    _awaiting_alias[c.from_user.id] = place.name
    cur = f"\nСейчас: {place.alias}" if place.alias else ""
    await c.message.edit_text(
        f"Псевдоним для «{place.name}».{cur}\n\n"
        "Напиши псевдоним — он будет показываться вместо названия\n"
        "(в Allsports и у админов останется настоящее).\n"
        "«-» — убрать псевдоним.")
    await c.answer()


@router.callback_query(F.data.startswith("baltell:"))
async def callback_balance_tell(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    place = _resolve_place(c, c.data.removeprefix("baltell:"))
    if place is None:
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    place = store.get(place.name) or place
    if not store.admins_for(place.name):
        return await c.answer("У объекта нет администраторов.",
                              show_alert=True)
    await _broadcast(
        c.bot, place.name, c.from_user.id,
        f"⏱ Текущий баланс «{place.name}»: {_fmt_min(place.balance_min)}.",
        exclude={c.from_user.id})
    text, kb = _balance_card(place)
    await c.message.edit_text(f"{text}\n\n📢 Отправлено админам.",
                              reply_markup=kb)
    await c.answer()


_BAL_OPS = {"add": "Пополнение", "sub": "Списание", "set": "Установка баланса"}


@router.callback_query(F.data.startswith("balop:"))
async def callback_balance_op(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        _p, idx_s, op = c.data.split(":")
        place = _pending_places[c.from_user.id][int(idx_s)]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    if op not in _BAL_OPS:
        return await c.answer()
    rows = [[InlineKeyboardButton(
        text=f"{label} ч", callback_data=f"baldo:{idx_s}:{op}:{mins}")]
        for label, mins in (("0.5", 30), ("1", 60), ("1.5", 90), ("2", 120))]
    rows.append([InlineKeyboardButton(text="⌨️ Своё значение",
                                      callback_data=f"balcust:{idx_s}:{op}")])
    rows.append([InlineKeyboardButton(text="← Назад",
                                      callback_data=f"bal:{idx_s}")])
    await c.message.edit_text(
        f"{_BAL_OPS[op]} — «{place.name}».\nСколько часов?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


@router.callback_query(F.data.startswith("baldo:"))
async def callback_balance_do(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        _p, idx_s, op, min_s = c.data.split(":")
        place = _pending_places[c.from_user.id][int(idx_s)]
        minutes = int(min_s)
    except (KeyError, IndexError, ValueError):
        return await c.answer("Данные устарели — открой «Объекты» заново.",
                              show_alert=True)
    text = await _apply_balance(c.bot, c.from_user.id, place.name, op, minutes)
    place = store.get(place.name) or place
    card, kb = _balance_card(place)
    await c.message.edit_text(f"{text}\n\n{card}", reply_markup=kb)
    await c.answer()


@router.callback_query(F.data.startswith("balcust:"))
async def callback_balance_custom(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        _p, idx_s, op = c.data.split(":")
        place = _pending_places[c.from_user.id][int(idx_s)]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    _awaiting_balance[c.from_user.id] = (place.name, op)
    await c.message.edit_text(
        f"{_BAL_OPS.get(op, 'Сумма')} — «{place.name}».\n"
        "Напиши сумму, например: 1.5 или 45 мин.\n"
        "Чтобы добавить комментарий для администраторов, напиши через |:\n"
        "1.5 | За групповое занятие")
    await c.answer()


@router.callback_query(F.data.startswith("plc:"))
async def callback_place_card(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        place = _pending_places[c.from_user.id][int(c.data.removeprefix("plc:"))]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    place = store.get(place.name) or place  # fresh copy, services may differ
    text, kb, _ = _place_card(place)
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@router.callback_query(F.data == "plcback")
async def callback_places_back(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    places = store.list()
    _pending_places[c.from_user.id] = places
    lines = [
        f"• {_pname(p)}: {p.lat}, {p.lon}"
        + (f" — {p.address}" if p.address else "")
        for p in places
    ]
    buttons = [
        [InlineKeyboardButton(text=_pname(p), callback_data=f"plc:{i}")]
        for i, p in enumerate(places)
    ]
    buttons.append([InlineKeyboardButton(text="➕ Добавить объект",
                                         callback_data="addplc")])
    await c.message.edit_text(
        "\n".join(lines) + "\n\nНажми на объект — откроются действия.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await c.answer()


@router.callback_query(F.data == "addplc")
async def callback_add_place(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    _start_venue_draft(c.from_user.id)
    await c.answer()
    await c.message.answer(
        "Напиши название заведения — найду его на карте и предложу варианты.\n"
        "Можно ссылкой «Поделиться» из Яндекс/Google Карт "
        "или координатами: 53.915323, 27.571478",
        reply_markup=main_menu(),
    )


@router.callback_query(F.data.startswith("admlist:"))
async def callback_admins(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        place = _pending_places[c.from_user.id][int(c.data.removeprefix("admlist:"))]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    idx = int(c.data.removeprefix("admlist:"))
    admins = store.admins_for(place.name)
    rows = []
    kb = []
    for i, aid in enumerate(admins):
        name = await _display_name(c.bot, aid)
        rows.append(f"• {name}")
        kb.append([InlineKeyboardButton(
            text=f"✏️ {name}", callback_data=f"admname:{idx}:{i}"),
            InlineKeyboardButton(
            text="🗑", callback_data=f"admdel:{idx}:{i}")])
    kb.append([InlineKeyboardButton(text="➕ Пригласить админа",
                                    callback_data=f"adminv:{idx}")])
    kb.append([InlineKeyboardButton(text="← Назад к объекту",
                                    callback_data=f"plc:{idx}")])
    _pending_places[c.from_user.id] = store.list()
    text = (f"👥 Администраторы «{place.name}»:\n"
            + ("\n".join(rows) if rows else "—"))
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    await c.answer()


@router.callback_query(F.data.startswith("adminv:"))
async def callback_admin_invite(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        place = _pending_places[c.from_user.id][int(c.data.removeprefix("adminv:"))]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    token = secrets.token_hex(4)
    store.add_invite(token, place.name, c.from_user.id)
    me = await c.bot.get_me()
    link = f"https://t.me/{me.username}?start=adm_{token}"
    await c.message.edit_text(
        f"Привет! Приглашаю тебя быть администратором «{place.name}».\n\n"
        f"Перейди по [ссылке]({link}) и нажми «Старт» — бот будет присылать "
        "запросы на отметку посещения, а тебе останется только подтвердить "
        "их в приложении.\n\n"
        "Ссылка одноразовая — перешли это сообщение админу целиком",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="← Назад", callback_data=f"admlist:{int(c.data.removeprefix('adminv:'))}")]]))
    _track_more(c.message.chat.id, "settings", c.message.message_id)
    await c.answer("Приглашение отправлено — перешли ссылку админу.")


@router.callback_query(F.data.startswith("admname:"))
async def callback_admin_rename(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        _idx_s, aid_i = c.data.removeprefix("admname:").split(":", 1)
        place = _pending_places[c.from_user.id][int(_idx_s)]
        aid = store.admins_for(place.name)[int(aid_i)]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    _awaiting_name_for[c.from_user.id] = aid
    cur = store.name_of(aid)
    await c.message.answer(
        f"Напиши псевдоним для {await _display_name(c.bot, aid)}"
        + (f" (сейчас: {cur})" if cur else "") + ":")
    await c.answer()


@router.callback_query(F.data == "setname")
async def callback_set_own_name(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    _awaiting_name_for[c.from_user.id] = c.from_user.id
    cur = store.name_of(c.from_user.id)
    await c.message.answer(
        "Напиши свой псевдоним — его будут видеть администраторы"
        + (f" (сейчас: {cur})" if cur else "") + ":")
    await c.answer()


@router.callback_query(F.data.startswith("admdel:"))
async def callback_admin_del(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        _idx_s, aid_i = c.data.removeprefix("admdel:").split(":", 1)
        idx, aid_i = int(_idx_s), int(aid_i)
        place = _pending_places[c.from_user.id][idx]
        aid = store.admins_for(place.name)[aid_i]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    store.del_admin(place.name, aid)
    await c.answer("Администратор удалён.")
    c.data = f"admlist:{idx}"
    await callback_admins(c)


@router.callback_query(F.data.startswith("vis:"))
async def callback_visit(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        place = _pending_places[c.from_user.id][int(c.data.removeprefix("vis:"))]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    place = store.get(place.name) or place
    await c.answer()
    await _drop(c.message)
    await offer_services(c.message, c.from_user.id, place)


@router.callback_query(F.data.startswith("svcedit:"))
@exclusive_device_ui
@android_job
async def callback_edit_services(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        place = _pending_places[c.from_user.id][int(c.data.removeprefix("svcedit:"))]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.",
                              show_alert=True)
    await c.answer()
    prog = await c.message.edit_text(f"Собираю услуги «{place.name}»…")
    try:
        await run_in_thread(connect_device)
        services = await run_in_thread(
            device.services_of_venue, place.name, place.lat, place.lon,
            store.jitter_on())
    except Exception as e:
        log.exception("services_of_venue failed")
        return await prog.edit_text(f"Не удалось собрать услуги: {e}")
    if not services:
        return await prog.edit_text("Услуги не распарсились.")
    store.refresh_service_types(place.name, services)
    draft = _pending_svc_pick[c.from_user.id] = {
        "token": secrets.token_hex(4),
        "editing": True,
        "place": (place.name, place.lat, place.lon, place.address),
        "services": list(services),
        "service_types": services,
        "chosen": {i for i, s in enumerate(services) if s in place.services},
    }
    await _render_service_pick(prog, draft)


@router.callback_query(F.data.startswith("del:"))
async def callback_del_place(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        place = _pending_places[c.from_user.id][int(c.data.removeprefix("del:"))]
        name = place.name
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — открой «Объекты» заново.", show_alert=True)
    if store.remove(name):
        await c.answer(f"Удалено: {name}")
        await _drop(c.message)
        await c.message.answer(f"Removed {name}", reply_markup=main_menu())
    else:
        await c.answer("Уже удалён.", show_alert=True)


@router.callback_query(F.data.startswith("save:"))
async def callback_save_place(c: types.CallbackQuery):
    uid = c.from_user.id
    if uid not in config.allowed_users:
        return await c.answer()
    draft = _pending_venues.get(uid)
    if not draft:
        return await c.answer("Список устарел — начни поиск заново.", show_alert=True)
    try:
        i = _draft_index(c.data.removeprefix("save:"), draft["token"], len(draft["names"]))
    except (ValueError, KeyError):
        return await c.answer("Список устарел — начни поиск заново.", show_alert=True)
    selection = draft.get("selection")
    if not selection or selection.done():
        return await c.answer("Выбор уже обработан или время истекло.", show_alert=True)
    if store.get(draft["names"][i][0]) is not None:
        return await c.answer("Объект уже сохранён. Услуги можно изменить из карточки объекта.",
                              show_alert=True)
    selection.set_result(i)
    await c.answer()


async def _render_service_pick(prog, draft):
    venue = draft["place"][0]
    services, chosen, token = draft["services"], draft["chosen"], draft["token"]
    plus = draft.get("plus", False)
    buttons = _service_rows(services, draft["service_types"], token, plus, item_action="svcpick",
                            page_action="svcpage", chosen=chosen)
    buttons.append([InlineKeyboardButton(text="Готово", callback_data=f"svcdone:{token}"),
                    InlineKeyboardButton(text="Отмена", callback_data=f"svccancel:{token}")])
    await prog.edit_text(
        f"{'➕ Услуги с плюсом' if plus else 'Услуги'} «{venue}» — "
        f"отметь нужные и жми «Готово». Выбрано всего: {len(chosen)}.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data.startswith("svcpage:"))
async def callback_svc_page(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    draft = _pending_svc_pick.get(c.from_user.id)
    plus = _menu_page(c.data, draft, "svcpage")
    if plus is None:
        return await c.answer("Список устарел.", show_alert=True)
    await c.answer()
    if draft.get("plus", False) != plus:
        draft["plus"] = plus
        await _render_service_pick(c.message, draft)


@router.callback_query(F.data.startswith("svcpick:"))
async def callback_svc_pick(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    pend = _pending_svc_pick.get(c.from_user.id)
    try:
        i = _draft_index(c.data.removeprefix("svcpick:"), pend["token"], len(pend["services"]))
    except (TypeError, KeyError, IndexError, ValueError):
        return await c.answer("Список устарел.", show_alert=True)
    pend["chosen"].symmetric_difference_update({i})
    await _render_service_pick(c.message, pend)
    await c.answer()


@router.callback_query(F.data.startswith("svcdone:"))
async def callback_svc_done(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    uid = c.from_user.id
    pend = _pending_svc_pick.get(uid)
    if not pend or c.data != f"svcdone:{pend['token']}":
        return await c.answer("Список устарел.", show_alert=True)
    name, lat, lon, detail = pend["place"]
    current = store.get(name)
    if bool(current) != bool(pend.get("editing")):
        return await c.answer("Список объектов изменился. Начни заново.", show_alert=True)
    chosen = [s for i, s in enumerate(pend["services"]) if i in pend["chosen"]]
    if current:
        lat, lon, detail = current.lat, current.lon, current.address
    store.add(name, lat, lon, address=detail, services=chosen, service_types=pend["service_types"])
    _pending_svc_pick.pop(uid)
    listing = "\n".join(f"• {_service_label(s, pend['service_types'].get(s))}" for s in chosen) or "— не выбраны"
    await c.message.edit_text(f"Объект «{name}» сохранён. Услуги:\n" + listing)
    await c.answer("Сохранено")


@router.callback_query(F.data.startswith("svccancel:"))
async def callback_svc_cancel(c: types.CallbackQuery):
    uid = c.from_user.id
    if uid not in config.allowed_users:
        return await c.answer()
    pend = _pending_svc_pick.get(uid)
    if not pend or c.data != f"svccancel:{pend['token']}":
        return await c.answer("Список устарел.", show_alert=True)
    _pending_svc_pick.pop(uid)
    name = pend["place"][0]
    text = (f"Отменено — услуги «{name}» остались без изменений."
            if pend.get("editing") else f"Отменено — объект «{name}» не сохранён.")
    await c.message.edit_text(text)
    await c.answer("Отменено")


@router.message(Command("delplace"))
@owner_only
async def cmd_delplace(m: types.Message, command: CommandObject):
    await _drop(m)
    if not command.args or not store.remove(command.args.strip()):
        return await m.answer("Not found. /places to list", reply_markup=main_menu())
    await m.answer("Removed", reply_markup=main_menu())


@router.message(Command("checkin"))
@owner_only
async def cmd_checkin(m: types.Message, command: CommandObject):
    await _drop(m)
    if not command.args:
        return await m.answer("Usage: /checkin name", reply_markup=main_menu())
    place = store.get(command.args.strip())
    if not place:
        return await m.answer("Unknown place. /places to list", reply_markup=main_menu())

    await offer_services(m, m.from_user.id, place)


def _visit_service_panel(draft):
    place = draft["place"]
    rows = [
        [InlineKeyboardButton(
            text=_service_label(service, place.service_types.get(service)),
            callback_data=f"svc:{draft['token']}:{i}",
        )]
        for i, service in enumerate(place.services)
    ]
    text = f"«{place.name}»: выбери услугу"
    if any(name not in place.service_types for name in place.services):
        text += "\n❔ Тип не проверен. Его можно обновить в карточке объекта."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def offer_services(m: types.Message, uid: int, place, *, scheduled=False) -> None:
    if scheduled and not place.services:
        return await _offer_schedule_time(m, uid, place.name, None)
    if not scheduled:
        warm_android()
    if not place.services:
        return await perform_checkin(m, place)
    draft = _pending_svc[uid] = {"place": place, "token": secrets.token_hex(4), "scheduled": scheduled}
    text, keyboard = _visit_service_panel(draft)
    if scheduled:
        await m.edit_text(text, reply_markup=keyboard)
    else:
        await m.answer(text, reply_markup=keyboard)


@router.callback_query(F.data.startswith("svc:"))
async def callback_service(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    draft = _pending_svc.get(c.from_user.id)
    try:
        place = draft["place"]
        index = _draft_index(c.data.removeprefix("svc:"), draft["token"], len(place.services))
        service = place.services[index]
    except (TypeError, KeyError, ValueError):
        return await c.answer("Список устарел — выбери объект заново.", show_alert=True)
    _pending_svc.pop(c.from_user.id, None)
    await c.answer(service)
    if draft.get("scheduled"):
        return await _offer_schedule_time(c.message, c.from_user.id, place.name, service)
    await _drop(c.message)
    await perform_checkin(c.message, place, service)


async def perform_checkin(m: types.Message, place, service: str | None = None):
    await _run_checkin(m, place, service, admins=store.admins_for(place.name))


def _req_kb(req_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Готов", callback_data=f"reqok:{req_id}"),
        InlineKeyboardButton(text="✋ Не могу", callback_data=f"reqno:{req_id}"),
    ]])


def _save_invitation(req_id, pending):
    store.set_setting("invitation:" + req_id, json.dumps({
        "deadline": pending["deadline"], "messages": pending["messages"],
        "declined": list(pending["declined"]), "owner_mid": pending["owner_mid"],
    }))


def _make_invitation(owner, deadline):
    return {"event": asyncio.Event(), "result": None, "declined": set(),
            "owner": owner, "messages": {}, "owner_mid": None, "deadline": deadline}


async def _remove_invitation(bot, aid, mid):
    try:
        await bot.delete_message(aid, mid)
    except Exception:
        try:
            await bot.edit_message_reply_markup(chat_id=aid, message_id=mid, reply_markup=None)
        except Exception:
            log.warning("Could not clear closed invitation buttons")
            store.schedule_delete(aid, mid, 60)
            return
    store.pop_delete(aid, mid)
    _unlist(aid, "auto", mid)


async def _finish_invitation(bot, req_id, pending):
    for aid, mid in list(pending["messages"].items()):
        await _remove_invitation(bot, aid, mid)
    if pending["owner_mid"] and not _is_keyboard_anchor(pending["owner"], pending["owner_mid"]):
        await _remove_invitation(bot, pending["owner"], pending["owner_mid"])
    store.db.execute("DELETE FROM settings WHERE key=?", ("invitation:" + req_id,))
    store.db.commit()


async def _wait_invitation(pending):
    remaining = pending["deadline"] - time.time()
    if remaining > 0 and pending["result"] is None:
        try:
            await asyncio.wait_for(pending["event"].wait(), timeout=remaining)
        except asyncio.TimeoutError:
            pass
    if pending["result"] is None:
        pending["result"] = "timeout"
    return pending["result"]


async def _request_admin_ready(m, place, service, admins, req_id, notified) -> tuple[bool, asyncio.Task | None]:
    uid = m.chat.id
    svc = f" · {service}" if service else ""
    deadline_label = config.visit_deadline.strftime("%H:%M")
    seconds = _secs_until_close()
    if seconds <= 0:
        raise DeviceError(f"Приём запросов на сегодня завершён в {deadline_label} по Минску.")
    if _pending_req:
        raise DeviceError("Сначала закройте предыдущий запрос.")
    store.close_open_requests()
    store.put_request(req_id, place.name, service or "", uid, "waiting")
    pending = _make_invitation(uid, time.time() + seconds)
    _pending_req[req_id] = pending
    _save_invitation(req_id, pending)

    kb = _req_kb(req_id)
    try:
        owner_name = await _display_name(m.bot, uid)
        what = service or place.name
        text = (f"Привет. Давай отметим «{what}» от {owner_name}.\n"
                f"Заведение: «{place.name}» — готов подтвердить?\n"
                f"Ответить можно до {deadline_label} по Минску.")
        pending["sending"] = True
        for aid in set(admins):
            if pending["result"] is not None or time.time() >= pending["deadline"]:
                break
            try:
                notice = await m.bot.send_message(aid, text, reply_markup=kb)
            except Exception:
                log.exception("Could not deliver venue invitation")
                continue
            notified.add(aid)
            pending["messages"][aid] = notice.message_id
            _unlist(aid, "auto", notice.message_id)
            store.pop_delete(aid, notice.message_id)
            _save_invitation(req_id, pending)
        pending["sending"] = False
        if not notified and pending["result"] is None:
            raise DeviceError("Не удалось отправить запрос готовности администраторам.")
        if notified and pending["declined"] >= notified and pending["result"] is None:
            pending["result"] = "declined"
        if pending["result"] is None:
            try:
                await _untrack(m.bot, uid, "req")
                r = await m.answer(
                    f"📨 Запрос отправлен администраторам «{_visit_name(place.name)}»{svc}.\n"
                    f"⏳ Жду готовности до {deadline_label} по Минску.",
                    reply_markup=main_menu())
            except Exception:
                log.exception("Could not display waiting status to the request owner")
            else:
                pending["owner_mid"] = r.message_id
                _track_more(uid, "req", r.message_id)
                _save_invitation(req_id, pending)
        result = await _wait_invitation(pending)
    except asyncio.CancelledError:
        raise
    except Exception:
        store.set_request_state(req_id, "closed")
        await _finish_invitation(m.bot, req_id, pending)
        raise
    finally:
        _pending_req.pop(req_id, None)

    async def finish_messages():
        await _finish_invitation(m.bot, req_id, pending)

        if result in ("ready", "force"):
            if result == "ready":
                rr = await m.answer(f"✅ Администратор готов — запускаю "
                                    f"«{_visit_name(place.name)}»{svc}.")
                _track_more(uid, "req", rr.message_id)
                await _broadcast(m.bot, place.name, uid,
                                 f"✅ Администратор готов — запускаю "
                                 f"«{_visit_name(place.name)}»{svc}.", exclude={uid},
                                 notify_admins=False)
            else:
                await _broadcast(m.bot, place.name, uid,
                                 f"▶️ Запуск без подтверждения администратора "
                                 f"— «{_visit_name(place.name)}»{svc}.", exclude={uid},
                                 notify_admins=False)

    if result in ("ready", "force"):
        return True, asyncio.create_task(finish_messages())
    await finish_messages()

    try:
        store.set_request_state(req_id, "closed")
    except Exception:
        log.exception("set_request_state failed")
    if result == "cancelled":
        sent = await _broadcast(m.bot, place.name, uid,
                                f"⛔ Запрос в «{place.name}»{svc} отменён.",
                                exclude={uid})
        for msg in sent:
            _autodelete(msg, 120)
    elif result == "declined":
        rr = await m.answer(f"Администраторы «{_visit_name(place.name)}» не могут принять "
                            "запрос сейчас.", reply_markup=main_menu())
        _track_more(uid, "req", rr.message_id)
    else:
        rr = await m.answer(f"⏱ Не дождался готовности администратора "
                            f"«{_visit_name(place.name)}» до {deadline_label} — запрос закрыт.",
                            reply_markup=main_menu())
        _track_more(uid, "req", rr.message_id)
        await _broadcast(m.bot, place.name, uid,
                         f"⏱ Запрос в «{_visit_name(place.name)}»{svc} истёк "
                         "без подтверждения.", exclude={uid},
                         notify_admins=False)
    return False, None


def _valid_invitation(c, req_id):
    req = store.get_request(req_id)
    pending = _pending_req.get(req_id)
    aid = c.from_user.id
    if (not req or req["state"] != "waiting" or not pending
            or pending["result"] is not None or time.time() >= pending["deadline"]
            or aid in pending["declined"] or aid not in store.admins_for(req["venue"])
            or not c.message or c.message.chat.id != aid
            or pending["messages"].get(aid) != c.message.message_id):
        return None
    return req, pending


@router.callback_query(F.data.startswith("reqok:"))
async def callback_req_ready(c: types.CallbackQuery):
    req_id = c.data.removeprefix("reqok:")
    active = _valid_invitation(c, req_id)
    if not active:
        return await c.answer("Запрос уже закрыт или устарел.", show_alert=True)
    req, pending = active
    store.set_request_state(req_id, "ready")
    pending["result"] = "ready"
    pending["event"].set()
    await c.answer("Готовность подтверждена.")


@router.callback_query(F.data.startswith("reqno:"))
async def callback_req_decline(c: types.CallbackQuery):
    req_id = c.data.removeprefix("reqno:")
    active = _valid_invitation(c, req_id)
    if not active:
        return await c.answer("Запрос уже закрыт или устарел.", show_alert=True)
    req, pending = active
    aid = c.from_user.id
    pending["declined"].add(aid)
    _save_invitation(req_id, pending)
    remaining = set(pending["messages"]) & set(store.admins_for(req["venue"]))
    if not pending.get("sending") and remaining <= pending["declined"]:
        pending["result"] = "declined"
        pending["event"].set()
    await c.answer("Ответ принят.")
    await _remove_invitation(c.bot, aid, c.message.message_id)
    await _broadcast(c.bot, req["venue"], req["owner"],
                     f"✋ Администратор {await _display_name(c.bot, aid)} "
                     f"не может принять «{_visit_name(req['venue'])}».", notify_admins=False)


@router.message(F.text == BTN_FORCE)
@owner_only
async def menu_force(m: types.Message):
    await _drop(m)
    for pend in _pending_req.values():
        if pend["owner"] == m.from_user.id and pend["result"] is None and time.time() < pend["deadline"]:
            pend["result"] = "force"
            pend["event"].set()
            return


@router.callback_query(F.data.startswith("reqgo:"))
async def callback_req_force(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    req_id = c.data.removeprefix("reqgo:")
    pend = _pending_req.get(req_id)
    if not pend or pend["result"] is not None or pend["owner"] != c.from_user.id or time.time() >= pend["deadline"]:
        return await c.answer("Запрос устарел.", show_alert=True)
    pend["result"] = "force"
    pend["event"].set()
    await c.answer("Запускаю без подтверждения.")
    await _drop(c.message)


def _retry_kb(req_id: str | None, state: str):
    """Inline «Повторить запрос» for admins on expired/failed outcomes."""
    if req_id and state in ("expired", "failed"):
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔁 Повторить запрос",
                                 callback_data=f"retry:{req_id}")]])
    return None


@router.callback_query(F.data.startswith("retry:"))
async def callback_req_retry(c: types.CallbackQuery):
    req_id = c.data.removeprefix("retry:")
    req = store.get_request(req_id)
    if (not req or req["state"] not in ("expired", "failed")
            or c.from_user.id not in store.admins_for(req["venue"])):
        return await c.answer("Запрос устарел.", show_alert=True)
    place = store.get(req["venue"])
    if not place:
        return await c.answer("Объект удалён из списка.", show_alert=True)
    await c.answer("Повторяю запрос.")
    await _admin_restart(c.message, req)


async def _notify_request_sent(bot, venue: str, owner: int) -> list[types.Message]:
    return await _broadcast(
        bot, venue, owner,
        f"📲 Запрос в «{venue}» отправлен — подтверди его в приложении.",
        owner_text=f"📲 Запрос в «{_visit_name(venue)}» отправлен.")


async def _remind_admin(bot, req_id: str) -> None:
    """One re-ping 10 min after an expired/failed request — only once;
    a new reminder is scheduled only by the next run's outcome."""
    await asyncio.sleep(600)
    req = store.get_request(req_id)
    if not req or req["state"] not in ("expired", "failed"):
        return
    for aid in store.admins_for(req["venue"]):
        try:
            await _untrack(bot, aid, "admreq")
            r = await bot.send_message(
                aid,
                f"⏰ Напоминание: визит в «{req['venue']}» не принят — "
                "подтверди его в приложении или сообщи владельцу.",
                reply_markup=admin_menu())
            _track(aid, "admreq", r.message_id)
            _autodelete(r, 1200)
        except Exception:
            pass


def _cancel_active_visit():
    global _visit_generation
    _visit_generation += 1
    device.cancel()
    for pending in _pending_req.values():
        if pending["result"] is None:
            pending["result"] = "cancelled"
            pending["event"].set()


@android_job
async def _run_checkin(m: types.Message, place, service: str | None = None,
                       req_id: str | None = None, *, admins=(), supersede=True, scheduled_day=None):
    global _active_visit
    if _pending_req:
        return await m.answer("Уже есть запрос на визит. Чтобы заменить его, нажми «Остановить визит».",
                              reply_markup=main_menu())
    generation = _visit_generation
    if supersede:
        for draft in _pending_venues.values():
            waiting = draft.get("selection")
            if waiting and not waiting.done():
                waiting.set_result(None)
        _cancel_active_visit()
        generation = _visit_generation
        if _active_visit:
            r = await m.answer("⏳ Прерываю текущий заезд — запускаю новый…",
                               reply_markup=main_menu())
            _track_more(m.chat.id, "req", r.message_id)
    async with _checkin_lock:
        if generation != _visit_generation:
            return
        _active_visit = True
        device.begin_checkin()
        try:
            await _checkin_locked(m, place, service, req_id, admins, scheduled_day=scheduled_day)
        finally:
            _active_visit = False


async def _checkin_locked(m: types.Message, place, service: str | None = None,
                          req_id: str | None = None, admins=(), *, scheduled_day=None):
    uid = m.chat.id
    if scheduled_day is not None:
        today = datetime.now(_TZ3).date()
        if scheduled_day != today:
            return await m.answer("Дата запланированного визита прошла.")
        if store.get_setting("last_confirmed_visit_day") == today.isoformat():
            return await m.answer(_VISIT_ALREADY_COMPLETED)
    # New run = new screen: sweep all tracked leftovers except the
    # keyboard anchor (deleting it would hide the reply keyboard).
    await _untrack_all(m.bot, uid, skip={"menu"})
    progress = await m.answer(f"Connecting to device at {config.device_serial}…",
                              reply_markup=main_menu())
    _track(uid, "checkin", progress.message_id)
    loop = asyncio.get_running_loop()
    visit_label = _visit_name(place.name)
    last_step = ["connect"]
    request_sent_notices = None

    async def _set_progress(text: str) -> None:
        try:
            await progress.edit_text(text)
        except Exception:
            pass

    def on_step(name: str) -> None:
        nonlocal request_sent_notices
        last_step[0] = name
        if name.startswith("restart_app"):
            # Surface the app restart in chat, not only in the log.
            n = name.rsplit("_", 1)[-1]
            label = f"перезапускаю приложение ({n}/3)"

            async def _note():
                r = await m.answer(
                    f"⚠️ «{place.name}»: список пуст или объект не найден "
                    f"— {label}")
                _track_more(uid, "req", r.message_id)
            asyncio.run_coroutine_threadsafe(_note(), loop)
        else:
            label = name
        asyncio.run_coroutine_threadsafe(
            _set_progress(f"{visit_label}: {label}…"), loop
        )
        if name == "await_outcome" and request_sent_notices is None:
            request_sent_notices = asyncio.run_coroutine_threadsafe(
                _notify_request_sent(m.bot, place.name, uid), loop
            )

    needs_cleanup = False
    device_ready = False
    approval_messages = None
    notified_admins: set[int] = set()
    retry_prepared = False
    try:
        log.info("checkin: connecting to device")
        await asyncio.wait_for(run_in_thread(connect_device), timeout=120)
        device_ready = True
        device.ensure_checkin_active()
        await _set_progress(f"Готовлю Android для «{_visit_name(place.name)}»…")
        needs_cleanup = True
        prepared = await run_in_thread(
            device.prepare_checkin, place.name, place.lat, place.lon,
            on_step=on_step, service=service, jitter=store.jitter_on(),
        )
        device.ensure_checkin_active()
        retry_prepared = req_id is not None and prepared[0] is not None
        if prepared[0] is not None and admins:
            req_id = secrets.token_hex(4)
            last_step[0] = "admin_ready"
            approved, approval_messages = await _request_admin_ready(
                m, place, service, admins, req_id, notified_admins
            )
            if not approved:
                await _drop(progress)
                return
            await run_in_thread(connect_device)
            device.ensure_checkin_active()
        if scheduled_day is not None and scheduled_day != datetime.now(_TZ3).date():
            await m.answer("Дата запланированного визита прошла.")
            return
        steps = await run_in_thread(device.submit_checkin, prepared,
                                    on_step=on_step, service=service)
        needs_cleanup = False
        log.info("checkin: flow finished")
        sp = device.last_spoof
        if sp:
            geo = (f"📍 {sp[0]},{sp[1]} → {sp[2]:.6f},{sp[3]:.6f} "
                   f"(смещение {sp[4]:.0f} м)")
        else:
            geo = f"📍 {place.lat},{place.lon}"
        outcome = next(
            (s.name for s in reversed(steps) if s.name.startswith("outcome_")),
            "",
        )
        if outcome == "outcome_confirmed":
            store.set_setting("last_confirmed_visit_day", datetime.now(_TZ3).date().isoformat())
            android_vm.pause_after_session("confirmed visit")
            final = f"✅ Визит подтверждён администратором.\n{geo}"
            state = "confirmed"
            if place.balance_track:
                mins = _service_minutes(service)
                nb = store.add_balance(place.name, mins)
                store.log_balance(place.name, mins, "visit")
                final += f"\n💳 +{_fmt_min(mins)} → баланс: {_fmt_min(nb)}"
                await _broadcast(
                    m.bot, place.name, uid,
                    f"⏱ +{_fmt_min(mins)} за подтверждённый визит по "
                    f"«{place.name}». Баланс: {_fmt_min(nb)}.",
                    owner_text=f"⏱ +{_fmt_min(mins)} за подтверждённый визит по "
                               f"«{_visit_name(place.name)}». Баланс: {_fmt_min(nb)}.",
                    keep=True)
        elif outcome == "outcome_expired":
            final = ("⏱ Время ожидания истекло — администратор не успел "
                     f"подтвердить. Попробуй ещё раз.\n{geo}")
            state = "expired"
        else:
            final = f"Запрос отправлен, но подтверждение не появилось за время ожидания.\n{geo}"
            state = "sent"
        final += f"\nЗаведение: «{_visit_name(place.name)}»"
        await _set_progress(final)
        if req_id:
            store.set_request_state(req_id, state)
        # Persistent result doubles as the keyboard anchor.
        rr = await m.answer(final, reply_markup=main_menu())
        _track_more(uid, "req", rr.message_id)
        # The admin copy drops the geo internals and goes out only for
        # the outcomes admins care about (success / expired → retry).
        if state in ("confirmed", "expired"):
            await _broadcast(m.bot, place.name, uid,
                             f"{place.name}: {final.splitlines()[0]}",
                             exclude={uid},
                             reply_markup=_retry_kb(req_id, state))
        if state == "confirmed" and request_sent_notices is not None:
            try:
                notices = await asyncio.wrap_future(request_sent_notices)
                for notice in notices:
                    try:
                        await m.bot.delete_message(notice.chat.id, notice.message_id)
                        store.pop_delete(notice.chat.id, notice.message_id)
                        _unlist(notice.chat.id, "auto", notice.message_id)
                    except Exception:
                        log.warning("Could not remove the pre-confirmation visit notice")
            except Exception:
                log.exception("Could not collect the sent visit notices")
        if state == "expired" and req_id:
            asyncio.create_task(_remind_admin(m.bot, req_id))
    except CheckinCancelled:
        log.info("checkin: superseded by a newer request")
        await _set_progress("🚫 Заезд отменён.")
        r = await m.answer("🚫 Заезд отменён.",
                           reply_markup=main_menu())
        _track_more(uid, "req", r.message_id)
    except AlreadyVisited:
        store.set_setting("last_confirmed_visit_day", datetime.now(_TZ3).date().isoformat())
        await _drop(progress)
        await m.answer(_VISIT_ALREADY_COMPLETED, reply_markup=main_menu())
        if req_id:
            store.set_request_state(req_id, "closed")
    except Exception as e:
        log.exception("checkin failed")
        android_vm.pause_after_session("visit failed")
        sp = device.last_spoof
        geo = ""
        if sp:
            geo = (f"\n📍 {sp[0]},{sp[1]} → {sp[2]:.6f},{sp[3]:.6f} "
                   f"(смещение {sp[4]:.0f} м)")
        stage = last_step[0]
        labels = {
            "connect": "подключение к Android",
            "wake_and_unlock": "подготовка Android",
            "set_location": "установка геопозиции",
            "open_allsports": "открытие All Sports",
            "new_checkin_tab": "открытие вкладки «Новый визит»",
            "select_venue": "поиск заведения",
            "verify_ready": "проверка экрана перед приглашением администратора",
            "admin_ready": "связь с администраторами",
            "select_service": "выбор услуги",
        }
        label = "повторное открытие All Sports" if stage.startswith("restart_app_") else labels.get(stage, stage)
        detail = str(e).strip() or type(e).__name__
        if retry_prepared or notified_admins:
            header = "Не удалось завершить запрос на визит."
        else:
            header = "Не удалось подготовить визит. Приглашение администраторам не отправлено."
        error_text = f"⚠️ {header}\nШаг: {label}.\nПричина: {detail[:1800]}{geo}"
        await _set_progress(error_text)
        await m.answer(error_text, reply_markup=main_menu())
        if req_id:
            store.set_request_state(req_id, "failed")
        if notified_admins or retry_prepared:
            if req_id:
                asyncio.create_task(_remind_admin(m.bot, req_id))
            other_admins = set(store.admins_for(place.name)) - notified_admins if not retry_prepared else set()
            await _broadcast(m.bot, place.name, uid,
                             f"⚠️ «{place.name}»: возникла ошибка — "
                             "запрос можно повторить.", exclude={uid} | other_admins,
                             reply_markup=_retry_kb(req_id, "failed"))
        try:
            # Diagnostic screenshots must not turn a failed visit into a new wakeup.
            if not device_ready or not await run_in_thread(device._connected):
                return
            shot = await run_in_thread(device.screenshot)
            ph = await m.answer_photo(
                BufferedInputFile(shot, filename="screen.png"),
                reply_markup=main_menu())
            _track(uid, "checkin", progress.message_id, ph.message_id)
        except Exception:
            _track(uid, "checkin", progress.message_id)
    finally:
        if needs_cleanup:
            try:
                await run_in_thread(connect_device)
                await run_in_thread(device.cleanup)
            except Exception:
                log.exception("Visit cleanup failed")
        if approval_messages is not None:
            try:
                await approval_messages
            except Exception:
                log.exception("Could not update Telegram after approval")


_SCHEDULE_GRACE = 15 * 60
_VISIT_ALREADY_COMPLETED = "Сегодня визит уже совершён. Второй визит за сутки невозможен."


def _schedule_time(text, now=None):
    now = now or datetime.now(_TZ3)
    words = text.strip().split()
    if len(words) == 1:
        clock = datetime.strptime(words[0], "%H:%M")
        return now.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
    if len(words) == 2:
        date, clock = words
        if date.count(".") == 1:
            date += f".{now.year}"
        return datetime.strptime(f"{date} {clock}", "%d.%m.%Y %H:%M").replace(tzinfo=_TZ3)
    raise ValueError("Invalid date and time")


def _scheduled_title(job, *, compact=False):
    due = datetime.fromtimestamp(job["due"], _TZ3).strftime("%d.%m %H:%M")
    place = store.get(job["venue"]) if compact else None
    venue = _pname(place) if place else _visit_name(job["venue"])
    return f"{due} · {venue}" + (f" · {job['service']}" if job["service"] else "")


def _schedule_menu(uid):
    places = store.list()
    jobs = store.scheduled_visits(owner=uid)
    token = secrets.token_hex(5)
    _schedule_places[uid] = {"token": token, "names": [p.name for p in places]}
    buttons = [
        [InlineKeyboardButton(text=f"Отменить · {_scheduled_title(job, compact=True)}"[:64],
                              callback_data=f"schcancel:{job['id']}")]
        for job in jobs
    ]
    buttons.extend([InlineKeyboardButton(text=_pname(place),
                                        callback_data=f"schplace:{token}:{i}")]
                   for i, place in enumerate(places[:70]))
    text = "Выбери объект для нового визита." if places else "Сначала добавь объект."
    if jobs:
        text += "\nПланы по времени Минска можно отменить кнопкой ниже."
        for job in jobs:
            end = date.fromisoformat(job["until_day"]) if job["until_day"] else None
            line = f"\n• {_scheduled_title(job)}" + _repeat_label(job["weekdays"], end)
            if len(text) + len(line) > 4000:
                break
            text += line
    return text, InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None


@router.message(F.text == BTN_SCHEDULE)
@router.message(Command("schedule"))
@owner_only
async def menu_schedule(m: types.Message):
    uid = m.from_user.id
    _schedule_drafts.pop(uid, None)
    _pending_svc.pop(uid, None)
    text, keyboard = _schedule_menu(uid)
    await _drop(m)
    await m.answer(text, reply_markup=keyboard or main_menu())


@router.callback_query(F.data.startswith("schplace:"))
async def callback_schedule_place(c: types.CallbackQuery):
    uid = c.from_user.id
    if uid not in config.allowed_users or not isinstance(c.message, types.Message):
        return await c.answer()
    draft = _schedule_places.get(uid)
    try:
        index = _draft_index(c.data.removeprefix("schplace:"), draft["token"], len(draft["names"]))
        place = store.get(draft["names"][index])
    except (TypeError, ValueError, KeyError):
        return await c.answer("Список устарел — открой «Запланировать визит» заново.", show_alert=True)
    if not place:
        return await c.answer("Объект не найден.", show_alert=True)
    _schedule_places.pop(uid)
    await c.answer()
    await offer_services(c.message, uid, place, scheduled=True)


def _schedule_picker(draft):
    now = datetime.now(_TZ3)
    today = now.date()
    day = draft["day"]
    token = draft["token"]

    def button(text, action):
        return InlineKeyboardButton(text=text, callback_data=f"schpick:{token}:{action}")

    dates = [today + timedelta(days=i) for i in range(3)]
    date_row = [button(("✅ " if day == date else "") + label, "d" + date.isoformat())
                for label, date in zip(("Сегодня", "Завтра", "Послезавтра"), dates)]
    rows = []
    hour = draft.get("hour")
    if hour is not None:
        rows.append([button(f"{hour:02}:{minute:02}", f"c{hour:02}{minute:02}")
                     for minute in (0, 15, 30, 45)])
        rows.append([button("← Другой час", "hours"), button("← К выбору времени", "quick")])
    elif draft.get("hours"):
        for base in range(0, 24, 6):
            rows.append([button(f"{hour:02}", f"h{hour}") for hour in range(base, base + 6)])
        rows.append([button("← К выбору времени", "quick")])
    else:
        rows.append([button("🕒 Выбрать час", "hours")])
        if day == today:
            rows.append([button(f"+{minutes} мин", f"r{minutes}") for minutes in (15, 30, 60)])
        rows.append(date_row)
        clocks = list(dict.fromkeys(
            datetime.fromtimestamp(due, _TZ3).strftime("%H:%M")
            for due in draft["recent"]
        ))
        if len(clocks) == 1:
            rows.append([button(f"Как в прошлый раз · {clocks[0]}", "c" + clocks[0].replace(":", ""))])
        elif len(clocks) == 2:
            rows.append([
                button(f"{label} · {clock}", "c" + clock.replace(":", ""))
                for label, clock in zip(("Прошлый", "Позапрошлый"), clocks)
            ])
    rows.append([InlineKeyboardButton(text="Отмена", callback_data=f"schdraftcancel:{token}")])
    service = f" · {draft['service']}" if draft["service"] else ""
    text = (f"«{_visit_name(draft['venue'])}»{service}\n"
            f"Выбери время на {day.strftime('%d.%m')} (Минск).\n"
            "Можно написать 18:25 или 24.12 18:25.")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _offer_schedule_time(m, uid, venue, service):
    draft = _schedule_drafts[uid] = {
        "token": secrets.token_hex(5), "venue": venue, "service": service,
        "day": datetime.now(_TZ3).date(), "awaiting_time": True,
        "recent": store.recent_visit_times(uid, venue, service),
    }
    text, keyboard = _schedule_picker(draft)
    draft["message_id"] = m.message_id
    _touch_schedule_draft(uid, draft)
    await m.edit_text(text, reply_markup=keyboard)


def _touch_schedule_draft(uid, draft):
    draft["expires"] = time.time() + 15 * 60
    store.schedule_delete(uid, draft["message_id"], 15 * 60)


def _schedule_draft(uid):
    draft = _schedule_drafts.get(uid)
    if draft and draft["expires"] <= time.time():
        _schedule_drafts.pop(uid, None)
        return None
    return draft


def _schedule_time_error(draft, due):
    if due.timestamp() <= time.time():
        return "Это время уже прошло. Выбери другое время или день."
    if store.admins_for(draft["venue"]) and due.time() >= config.visit_deadline:
        return f"Для объекта с администраторами выбери время раньше {config.visit_deadline:%H:%M} по Минску."
    return None


def _schedule_repeat_picker(draft):
    token = draft["token"]
    weekdays = draft.get("weekdays", 0)

    def button(text, action):
        return InlineKeyboardButton(text=text, callback_data=f"schrepeat:{token}:{action}")

    rows = [
        [button("Один раз", "once"), button("По дням недели", "weekly"),
         button("Дни подряд", "daily")],
    ]
    if draft.get("repeat") == "weekly":
        rows.append([button(("✓ " if weekdays & (1 << day) else "") + label, f"w{day}")
                     for day, label in enumerate(WEEKDAYS)])
    rows.append([button("Готово", "done"),
                 InlineKeyboardButton(text="Отмена", callback_data=f"schdraftcancel:{token}")])
    text = "Выбери повтор визита."
    if draft.get("repeat") == "weekly":
        text = "Выбери дни недели. Расписание будет действовать до отмены."
    elif draft.get("repeat") == "daily":
        text = "Введи число дней подряд, включая первый день. Например, 4."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("schrepeat:"))
async def callback_schedule_repeat(c: types.CallbackQuery):
    uid = c.from_user.id
    draft = _schedule_draft(uid)
    _, token, action = c.data.split(":", 2)
    if (uid not in config.allowed_users or not draft or token != draft["token"]
            or "due" not in draft or c.message.message_id != draft["message_id"]):
        return await c.answer("Выбор устарел.")
    due = datetime.fromtimestamp(draft["due"], _TZ3)
    if action == "open":
        draft["picking_repeat"] = True
    elif not draft.get("picking_repeat"):
        return await c.answer("Выбор устарел.")
    elif action == "once":
        draft.update(repeat=None, weekdays=0, days=None)
    elif action == "weekly":
        draft.update(repeat="weekly", weekdays=draft.get("weekdays") or 1 << due.weekday(), days=None)
    elif action == "daily":
        draft.update(repeat="daily", weekdays=0, days=None)
    elif action in {f"w{day}" for day in range(7)} and draft.get("repeat") == "weekly":
        draft["weekdays"] ^= 1 << int(action[1:])
    elif action == "done":
        if draft.get("repeat") == "weekly" and not draft["weekdays"]:
            return await c.answer("Выбери хотя бы один день недели.", show_alert=True)
        if draft.get("repeat") == "daily" and draft["days"] is None:
            return await c.answer("Введи число дней подряд.", show_alert=True)
        text, keyboard = _schedule_preview(draft, due)
        await c.answer()
        _touch_schedule_draft(uid, draft)
        return await c.message.edit_text(text, reply_markup=keyboard)
    else:
        return await c.answer("Выбор устарел.")
    text, keyboard = _schedule_repeat_picker(draft)
    await c.answer()
    _touch_schedule_draft(uid, draft)
    await c.message.edit_text(text, reply_markup=keyboard)


def _schedule_recurrence(draft, due):
    if draft.get("repeat") == "weekly":
        start = first_matching_day(due.date(), draft["weekdays"], None)
        if start is None:
            raise ValueError("Нет доступной даты для выбранных дней недели.")
        return datetime.combine(start, due.time(), _TZ3), draft["weekdays"], None
    if draft.get("repeat") == "daily":
        return due, EVERY_DAY, due.date() + timedelta(days=draft["days"] - 1)
    return due, 0, None


def _repeat_label(weekdays, end):
    if not weekdays:
        return ""
    if end:
        return f" · ежедневно до {end:%d.%m.%Y} включительно"
    days = ", ".join(label for day, label in enumerate(WEEKDAYS) if weekdays & (1 << day))
    return f" · каждую неделю ({days})"


def _schedule_preview(draft, due):
    draft["day"] = due.date()
    draft["due"] = due.timestamp()
    draft["awaiting_time"] = False
    draft["picking_repeat"] = False
    actual_due, weekdays, end = _schedule_recurrence(draft, due)
    planned = {**draft, "due": actual_due.timestamp()}
    draft["token"] = secrets.token_hex(5)
    token = draft["token"]
    return (
        f"Запланировать на {_scheduled_title(planned)} (Минск)"
        + _repeat_label(weekdays, end) + "?",
        InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Подтвердить", callback_data=f"schsave:{token}"),
            InlineKeyboardButton(text="Другое время", callback_data=f"schtime:{token}"),
            InlineKeyboardButton(text="Отмена", callback_data=f"schdraftcancel:{token}"),
        ], [InlineKeyboardButton(text="Настроить повтор", callback_data=f"schrepeat:{token}:open")]]),
    )


@router.callback_query(F.data.startswith("schpick:"))
async def callback_schedule_picker(c: types.CallbackQuery):
    uid = c.from_user.id
    draft = _schedule_draft(uid)
    if (uid not in config.allowed_users or not draft
            or c.message.message_id != draft["message_id"]):
        return await c.answer("Выбор устарел.")
    _, token, action = c.data.split(":", 2)
    if token != draft["token"] or not draft["awaiting_time"]:
        return await c.answer("Выбор устарел.")
    now = datetime.now(_TZ3)
    if action.startswith("c") or action in {"r15", "r30", "r60"}:
        try:
            if action.startswith("c"):
                clock = datetime.strptime(action[1:], "%H%M").time()
                due = datetime.combine(draft["day"], clock, tzinfo=_TZ3)
            else:
                if draft["day"] != now.date():
                    return await c.answer("Быстрые интервалы доступны только на сегодня.", show_alert=True)
                due = now.replace(second=0, microsecond=0) + timedelta(minutes=int(action[1:]))
        except ValueError:
            return await c.answer("Неверное время.", show_alert=True)
        error = _schedule_time_error(draft, due)
        if error:
            return await c.answer(error, show_alert=True)
        text, keyboard = _schedule_preview(draft, due)
    else:
        if action.startswith("d"):
            dates = [now.date() + timedelta(days=i) for i in range(3)]
            day = next((date for date in dates if action == "d" + date.isoformat()), None)
            if day is None:
                return await c.answer("Этот день больше недоступен.", show_alert=True)
            if day == draft["day"]:
                return await c.answer()
            draft["day"] = day
            draft["hour"] = None
        elif action == "hours":
            draft.update(hours=True, hour=None)
        elif action == "quick":
            draft.update(hours=False, hour=None)
        elif action.startswith("h") and action[1:].isdigit() and 0 <= int(action[1:]) < 24:
            draft["hour"] = int(action[1:])
        else:
            return await c.answer("Выбор устарел.")
        text, keyboard = _schedule_picker(draft)
    await c.answer()
    _touch_schedule_draft(uid, draft)
    await c.message.edit_text(text, reply_markup=keyboard)


@router.callback_query(F.data.startswith("schtime:"))
async def callback_schedule_time(c: types.CallbackQuery):
    uid = c.from_user.id
    draft = _schedule_draft(uid)
    if (uid not in config.allowed_users or not draft or c.data != f"schtime:{draft['token']}" or c.message.message_id != draft["message_id"]):
        return await c.answer("Выбор устарел.")
    draft.update(token=secrets.token_hex(5), awaiting_time=True, hours=False, hour=None)
    draft.pop("due", None)
    if draft["day"] < datetime.now(_TZ3).date():
        draft["day"] = datetime.now(_TZ3).date()
    text, keyboard = _schedule_picker(draft)
    await c.answer()
    _touch_schedule_draft(uid, draft)
    await c.message.edit_text(text, reply_markup=keyboard)


@router.callback_query(F.data.startswith("schdraftcancel:"))
async def callback_schedule_draft_cancel(c: types.CallbackQuery):
    uid = c.from_user.id
    draft = _schedule_draft(uid)
    if (uid not in config.allowed_users or not draft or c.data != f"schdraftcancel:{draft['token']}"
            or c.message.message_id != draft["message_id"]):
        return await c.answer("Выбор устарел.")
    _schedule_drafts.pop(uid)
    store.pop_delete(uid, draft["message_id"])
    await c.answer("Отменено.")
    await _drop(c.message)


@router.callback_query(F.data.startswith("schsave:"))
async def callback_schedule_save(c: types.CallbackQuery):
    uid = c.from_user.id
    draft = _schedule_draft(uid)
    if (uid not in config.allowed_users or not draft or c.data != f"schsave:{draft['token']}"
            or "due" not in draft or draft.get("picking_repeat")
            or c.message.message_id != draft["message_id"]):
        return await c.answer("Выбор устарел.")
    actual_due, weekdays, end = _schedule_recurrence(draft, datetime.fromtimestamp(draft["due"], _TZ3))
    error = _schedule_time_error(draft, actual_due)
    if error:
        return await c.answer(error, show_alert=True)
    job = {**draft, "id": secrets.token_hex(6), "due": actual_due.timestamp()}
    conflict = store.add_scheduled_visit(
        job["id"], uid, job["venue"], job["service"], job["due"], weekdays, end,
    )
    if conflict is not None:
        return await c.answer(f"На {conflict:%d.%m.%Y} уже запланирован визит.", show_alert=True)
    _schedule_drafts.pop(uid)
    store.pop_delete(uid, draft["message_id"])
    await c.answer("Визит запланирован.")
    await c.message.edit_text(
        f"🗓 Запланировано · {_scheduled_title(job)} (Минск)"
        + _repeat_label(weekdays, end) + ".\n"
        "В это время бот начнёт подготовку и, если у объекта есть администраторы, спросит их готовность.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Отменить расписание" if weekdays else "Отменить визит",
                                 callback_data=f"schcancel:{job['id']}"),
        ]]),
    )


@router.callback_query(F.data.startswith("schcancel:"))
async def callback_schedule_cancel(c: types.CallbackQuery):
    uid = c.from_user.id
    if uid not in config.allowed_users:
        return await c.answer()
    if not store.cancel_scheduled_visit(c.data.removeprefix("schcancel:"), uid):
        return await c.answer("Визит уже отменён или запущен.", show_alert=True)
    await c.answer("План отменён.")
    text, keyboard = _schedule_menu(uid)
    await c.message.edit_text(text, reply_markup=keyboard)


@router.message(F.text == BTN_CHECKIN)
@owner_only
async def menu_checkin(m: types.Message):
    await _drop(m)
    keyboard = place_menu(m.from_user.id)
    if not keyboard:
        return await m.answer(
            "Объектов пока нет. Нажми «Добавить объект».",
            reply_markup=main_menu(),
        )
    warm_android()
    await m.answer("Выбери объект:", reply_markup=keyboard)


@router.callback_query(F.data.startswith("checkin:"))
async def callback_checkin(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        place = _pending_places[c.from_user.id][int(c.data.removeprefix("checkin:"))]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — нажми «Запросить визит» ещё раз.",
                              show_alert=True)
    place = store.get(place.name)
    if not place:
        return await c.answer("Объект не найден.", show_alert=True)
    await c.answer()
    await _drop(c.message)
    await offer_services(c.message, c.from_user.id, place)


@router.message(F.text == BTN_PLACES)
@owner_only
async def menu_places(m: types.Message):
    await cmd_places(m)


@router.message(F.text == BTN_ADD_PLACE)
@owner_only
async def menu_add_place(m: types.Message):
    await _drop(m)
    _start_venue_draft(m.from_user.id)
    await m.answer(
        "Напиши название заведения — найду его на карте и предложу варианты.\n"
        "Можно ссылкой «Поделиться» из Яндекс/Google Карт "
        "или координатами: 53.915323, 27.571478",
        reply_markup=main_menu(),
    )


@router.message(Command("update"))
@router.message(F.text == BTN_UPDATE)
@owner_only
async def cmd_update(m: types.Message, uid: int | None = None):
    """Self-update: git pull in the repo dir + restart the systemd unit."""
    import os

    uid = uid or m.from_user.id
    await _drop(m)
    # Sweep old transient messages before updating — the boot-time
    # cleanup would only run after the restart.
    await _untrack_all(m.bot, uid)

    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", repo_dir, "pull", "--ff-only",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    if proc.returncode:
        reason = "Git не смог загрузить изменения. Проверьте доступ к репозиторию и ветку."
        if b"would be overwritten" in out:
            reason = "Обновление затронет локальные изменения на сервере."
        elif b"fast-forward" in out.lower():
            reason = "История ветки на сервере разошлась с GitHub."
        notice = await m.answer(f"⚠️ Обновление не выполнено. {reason} Бот продолжает работу.",
                                reply_markup=main_menu())
        _track(uid, "update", notice.message_id)
        return
    text = out.decode(errors="replace").strip()[:3500]
    m1 = await m.answer(text or "Git завершил обновление.", parse_mode=None)
    m2 = await m.answer(
        "Перезапускаю бота… (если он молчит пару минут — проверь journalctl)",
        reply_markup=main_menu())
    _track(uid, "update", m1.message_id, m2.message_id)
    await asyncio.create_subprocess_exec("systemctl", "restart", "asbot")


@router.message(Command("stop"))
@owner_only
@android_job
async def cmd_stop(m: types.Message):
    await _drop(m)
    _cancel_active_visit()
    store.close_open_requests()
    stopped_search = False
    for draft in _pending_venues.values():
        waiting = draft.get("selection")
        if waiting and not waiting.done():
            waiting.set_result(None)
            stopped_search = True
    if stopped_search and not _active_visit:
        await m.answer("Поиск остановлен. Закрываю All Sports.", reply_markup=main_menu())
        return
    if _active_visit:
        await m.answer("Останавливаю визит и закрываю All Sports.",
                       reply_markup=main_menu())
        return
    async with _checkin_lock:
        try:
            await run_in_thread(connect_device)
            await run_in_thread(device.stop_visit)
            rr = await m.answer("Визит остановлен: геопозиция снята, Allsports закрыт",
                                reply_markup=main_menu())
            _track_more(m.from_user.id, "req", rr.message_id)
        except DeviceError as e:
            await m.answer(f"Failed: {e}")


@router.message(Command("shot"))
@owner_only
@android_session
async def cmd_shot(m: types.Message):
    await _drop(m)
    await _untrack(m.bot, m.from_user.id, "shot")
    try:
        await run_in_thread(connect_device)
        png = await run_in_thread(device.screenshot)
        r = await m.answer_photo(BufferedInputFile(png, filename="screen.png"))
        _track(m.from_user.id, "shot", r.message_id)
    except DeviceError as e:
        await m.answer(f"Failed: {e}")


@router.message(Command("dump"))
@owner_only
@android_session
async def cmd_dump(m: types.Message, uid: int | None = None):
    uid = uid or m.from_user.id
    await _drop(m)
    await _untrack(m.bot, uid, "dump")
    try:
        await run_in_thread(connect_device)
        xml = await run_in_thread(device.dump_ui)
        r = await m.answer_document(
            BufferedInputFile(xml.encode(), filename="hierarchy.xml"),
            caption="UI hierarchy",
        )
        _track(uid, "dump", r.message_id)
    except Exception as e:
        log.exception("dump failed")
        await m.answer(f"Failed: {e}")


@router.message(Command("status"))
@owner_only
@android_session
async def cmd_status(m: types.Message, uid: int | None = None):
    uid = uid or m.from_user.id
    await _drop(m)
    await _untrack(m.bot, uid, "status")
    req = store.current_request()
    if req:
        svc = f" · {req['service']}" if req["service"] else ""
        req_line = f"Текущий запрос: «{_visit_name(req['venue'])}»{svc} — {req['state']}"
    else:
        req_line = "Активных запросов нет."
    try:
        await run_in_thread(connect_device)
        app = await run_in_thread(device.current_app)
        allsports = await run_in_thread(device.package_installed, config.allsports_pkg)
        fakegps = await run_in_thread(device.package_installed, config.fakegps_pkg)
        r = await m.answer(f"Device OK: {config.device_serial}\nForeground: {app}\n"
                           f"All Sports: {'OK' if allsports else 'missing'} · "
                           f"FakeGPS: {'OK' if fakegps else 'missing'}\n{req_line}",
                           reply_markup=main_menu())
    except DeviceError as e:
        r = await m.answer(f"Device unreachable: {e}\n{req_line}",
                           reply_markup=main_menu())
    _track(uid, "status", r.message_id)


@router.message(F.text == BTN_SHOT)
@owner_only
async def menu_shot(m: types.Message):
    await cmd_shot(m)


@router.message(F.text == BTN_STATUS)
@owner_only
async def menu_status(m: types.Message):
    await cmd_status(m)


@router.message(F.text == BTN_STOP)
@owner_only
async def menu_stop(m: types.Message):
    await cmd_stop(m)


def _android_panel(state, busy):
    labels = {
        "running": "работает",
        "paused": "на паузе",
        "suspended": "на паузе",
        "stopped": "выключен",
        "disabled": "управление не настроено",
    }
    text = "Android · v105\nСостояние: " + labels.get(state, state)
    if busy:
        text += "\nБот выполняет операцию с Android."
    buttons = []
    if not busy and state == "running":
        buttons.append(InlineKeyboardButton(text="Пауза", callback_data="android:pause"))
    if not busy and state in {"paused", "suspended", "stopped"}:
        buttons.append(InlineKeyboardButton(text="Запустить", callback_data="android:start"))
    buttons.append(InlineKeyboardButton(text="Обновить", callback_data="android:refresh"))
    return text, InlineKeyboardMarkup(inline_keyboard=[buttons])


async def _android_view():
    try:
        return _android_panel(*await run_in_thread(android_vm.status))
    except Exception:
        log.exception("Could not read Android VM status")
        return _android_panel("Proxmox недоступен", False)


@router.message(F.text == BTN_ANDROID)
@router.message(Command("android"))
@owner_only
async def menu_android(m: types.Message):
    await _drop(m)
    uid = m.from_user.id
    await _untrack(m.bot, uid, "android")
    text, keyboard = await _android_view()
    r = await m.answer(text, reply_markup=keyboard)
    _track(uid, "android", r.message_id)


@router.callback_query(F.data.in_({"android:start", "android:pause", "android:refresh"}))
async def callback_android(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users or not isinstance(c.message, types.Message):
        return await c.answer()
    await c.answer()
    action = c.data.split(":", 1)[1]
    result = ""
    if action != "refresh":
        try:
            result = await run_in_thread(android_vm.manual_action, action)
        except Exception:
            log.exception("Android VM action failed")
            result = "Proxmox не выполнил команду."
    text, keyboard = await _android_view()
    if result:
        text += "\n" + result
    if text != c.message.text or keyboard != c.message.reply_markup:
        await c.message.edit_text(text, reply_markup=keyboard)


def _settings_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="Смещение координат: "
                 + ("вкл (10-30 м)" if store.jitter_on() else "выкл (точная точка)"),
            callback_data="setjitter")],
        [InlineKeyboardButton(
            text="✏️ Мой псевдоним",
            callback_data="setname")],
        [InlineKeyboardButton(text="🖥 Статус устройства",
                              callback_data="setstatus")],
        [InlineKeyboardButton(text="🧩 Дамп UI", callback_data="setdump")],
        [InlineKeyboardButton(text="🔄 Обновить бота", callback_data="setupdate")],
        [InlineKeyboardButton(text="✕ Закрыть", callback_data="setclose")],
    ])


@router.message(F.text == BTN_SETTINGS)
@router.message(Command("settings"))
@owner_only
async def menu_settings(m: types.Message):
    await _drop(m)
    await _untrack(m.bot, m.from_user.id, "settings")
    r = await m.answer("Настройки:", reply_markup=_settings_kb())
    _track(m.from_user.id, "settings", r.message_id)


@router.callback_query(F.data == "setjitter")
async def callback_set_jitter(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    on = store.jitter_on()
    store.set_setting("jitter", "0" if on else "1")
    await c.message.edit_text("Настройки:", reply_markup=_settings_kb())
    await c.answer("Смещение: " + ("выкл" if on else "вкл"))


@router.callback_query(F.data == "setstatus")
async def callback_set_status(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    await c.answer()
    await cmd_status(c.message, c.from_user.id)


@router.callback_query(F.data == "setdump")
async def callback_set_dump(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    await c.answer()
    await cmd_dump(c.message, c.from_user.id)


@router.callback_query(F.data == "setupdate")
async def callback_set_update(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    await c.answer()
    await cmd_update(c.message, c.from_user.id)


@router.message(F.text.startswith("⏳"))
@owner_only
async def menu_current_req(m: types.Message):
    await _drop(m)
    req = store.current_request()
    if not req:
        r = await m.answer("Активных запросов нет.",
                           reply_markup=main_menu())
    else:
        svc = f" · {req['service']}" if req["service"] else ""
        r = await m.answer(
            f"Текущий запрос: «{_visit_name(req['venue'])}»{svc} — {req['state']}",
            reply_markup=main_menu())
    _track_more(m.from_user.id, "req", r.message_id)


@router.callback_query(F.data == "setclose")
async def callback_set_close(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    await _drop(c.message)
    await c.answer()


@router.message(F.text == BTN_DUMP)
@owner_only
async def menu_dump(m: types.Message):
    await cmd_dump(m)


@router.callback_query(F.data.startswith("geo:"))
async def callback_geo_pick(c: types.CallbackQuery):
    if c.from_user.id not in config.allowed_users:
        return await c.answer()
    try:
        token, query, results = _pending_geo[c.from_user.id]
        idx = _draft_index(c.data.removeprefix("geo:"), token, len(results))
        lat, lon, disp = results[idx]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел — нажми «Добавить объект» заново.",
                              show_alert=True)
    _pending_geo.pop(c.from_user.id)
    _awaiting_place_name.discard(c.from_user.id)
    await c.answer(disp.split(",")[0])
    await _drop(c.message)
    await discover_venues(c.message, c.from_user.id, query, lat, lon)


@router.message(F.text == BTN_ADM_RESTART)
async def menu_adm_restart(m: types.Message):
    uid = m.from_user.id
    if not store.is_admin(uid):
        return
    await _drop(m)
    reqs = store.open_requests_for_admin(uid)
    if not reqs:
        return await m.answer("Нет открытых запросов.")
    if len(reqs) == 1:
        return await _admin_restart(m, reqs[0])
    _pending_restart[uid] = reqs
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{r['venue']} ({r['state']})",
                              callback_data=f"restrt:{i}")]
        for i, r in enumerate(reqs)])
    await m.answer("Какой запрос перезапустить?", reply_markup=kb)


@router.callback_query(F.data.startswith("restrt:"))
async def callback_restart_pick(c: types.CallbackQuery):
    try:
        req = _pending_restart[c.from_user.id][
            int(c.data.removeprefix("restrt:"))]
    except (KeyError, IndexError, ValueError):
        return await c.answer("Список устарел.", show_alert=True)
    await c.answer()
    await _drop(c.message)
    await _admin_restart(c.message, req)


async def _admin_restart(m: types.Message, req: dict) -> None:
    place = store.get(req["venue"])
    if not place:
        return await m.answer("Объект удалён из списка.")
    await _drop(m)
    await _broadcast(m.bot, place.name, req["owner"],
                     f"🔁 Администратор {await _display_name(m.bot, m.chat.id)} "
                     f"просит повторить "
                     f"«{_visit_name(place.name)}» — запускаю.",
                     notify_admins=False)
    store.set_request_state(req["id"], "ready")
    await _untrack(m.bot, m.chat.id, "admreq")
    await _run_checkin(_OwnerChan(m.bot, req["owner"]), place,
                       req["service"] or None, req["id"])


_restored_invitations = set()


async def _resume_invitation(bot, req, pending):
    req_id, uid = req["id"], req["owner"]
    try:
        result = await _wait_invitation(pending)
        _pending_req.pop(req_id, None)
        if result in ("ready", "force"):
            store.set_request_state(req_id, "ready")
        else:
            store.set_request_state(req_id, "closed")
        await _finish_invitation(bot, req_id, pending)
        if result in ("ready", "force"):
            place = store.get(req["venue"])
            if not place or uid not in config.allowed_users or _checkin_lock.locked() or _pending_req:
                await _schedule_notice(bot, uid, "Запрос закрыт: объект недоступен или Android занят.")
                store.set_request_state(req_id, "closed")
                return
            await _run_checkin(_OwnerChan(bot, uid), place, req["service"] or None,
                               req_id, supersede=False)
        else:
            deadline_label = datetime.fromtimestamp(pending["deadline"], _TZ3).strftime("%H:%M")
            label = {"timeout": f"Срок ожидания истёк в {deadline_label}", "declined": "Администраторы отказались",
                     "cancelled": "Запрос отменён"}.get(result, "Запрос закрыт")
            await _schedule_notice(bot, uid, f"«{_visit_name(req['venue'])}» · {label}.")
    except Exception:
        log.exception("Could not finish a restored invitation")
    finally:
        _pending_req.pop(req_id, None)


async def restore_invitations(bot):
    for key in store.settings_keys("invitation:"):
        req_id = key.split(":", 1)[1]
        req = store.get_request(req_id)
        data = json.loads(store.get_setting(key))
        if not req:
            continue
        pending = _make_invitation(req["owner"], data["deadline"])
        pending["messages"] = {int(k): v for k, v in data["messages"].items()}
        pending["declined"] = set(data["declined"])
        pending["owner_mid"] = data["owner_mid"]
        if req["state"] != "waiting" or not pending["messages"]:
            await _finish_invitation(bot, req_id, pending)
            if req["state"] == "waiting":
                store.set_request_state(req_id, "closed")
            continue
        for aid, mid in pending["messages"].items():
            _unlist(aid, "auto", mid)
            store.pop_delete(aid, mid)
        if pending["owner_mid"]:
            _unlist(req["owner"], "req", pending["owner_mid"])
        if set(pending["messages"]) <= pending["declined"]:
            pending["result"] = "declined"
        _pending_req[req_id] = pending
        task = asyncio.create_task(_resume_invitation(bot, req, pending))
        _restored_invitations.add(task)
        task.add_done_callback(_restored_invitations.discard)
    store.db.execute("UPDATE requests SET state='closed' WHERE state='waiting' AND "
                     "id NOT IN (SELECT substr(key,12) FROM settings WHERE key LIKE 'invitation:%')")
    store.db.commit()


class _OwnerChan:
    """Message-like shim routing a check-in's progress to the OWNER's
    chat — used by the admin-side restart where `m` is the admin's own
    message, so answers must not land in the admin's chat."""

    def __init__(self, bot, uid: int):
        self.bot = bot
        self.chat = SimpleNamespace(id=uid)

    async def answer(self, text, **kw):
        return await self.bot.send_message(self.chat.id, text, **kw)

    async def answer_photo(self, photo, **kw):
        return await self.bot.send_photo(self.chat.id, photo, **kw)

async def _schedule_notice(bot, uid, text):
    try:
        await bot.send_message(uid, text)
    except Exception:
        log.exception("Could not send schedule notification")


async def _dispatch_scheduled_visit(bot, job):
    job_id, uid = job["id"], job["owner"]
    place = store.get(job["venue"])
    service = job["service"]
    admins = store.admins_for(job["venue"])
    error = None
    if uid not in config.allowed_users:
        store.change_schedule_state(job_id, uid, "pending", "cancelled")
        return
    now = time.time()
    scheduled_day = local_day(job["due"])
    if scheduled_day != local_day(now) or now - job["due"] > _SCHEDULE_GRACE:
        error = "время запуска пропущено"
    elif store.get_setting("last_confirmed_visit_day") == scheduled_day.isoformat():
        if store.advance_scheduled_visit(job, "missed", now):
            await _schedule_notice(bot, uid, _VISIT_ALREADY_COMPLETED)
        return
    elif store.scheduled_visit_already_started(job["due"]):
        error = "другой запланированный визит сегодня уже был запущен"
    elif _checkin_lock.locked() or _pending_req:
        error = "другой визит или операция с Android ещё выполняется"
    elif not place:
        error = "объект удалён"
    elif service and service not in place.services:
        error = "услуга больше недоступна"
    elif not service and place.services:
        error = "у объекта появились услуги — выбери одну и запланируй заново"
    elif admins and _secs_until_close() <= 0:
        error = f"время ожидания администратора закончилось в {config.visit_deadline:%H:%M}"
    if error:
        if store.advance_scheduled_visit(job, "missed", now):
            await _schedule_notice(bot, uid, f"⏱ {_scheduled_title(job)} — визит не запущен: {error}.")
        return
    if not store.advance_scheduled_visit(job, "running", now):
        return
    try:
        await _run_checkin(_OwnerChan(bot, uid), place, service, admins=admins, supersede=False,
                           scheduled_day=scheduled_day)
    except asyncio.CancelledError:
        # Keep 'running' on disk. A restart reports interruption, rather than replaying a visit.
        raise
    except Exception:
        store.change_schedule_state(job_id, uid, "running", "failed")
        log.exception("Scheduled visit failed: %s", job_id)
        await _schedule_notice(bot, uid, f"Не удалось выполнить запланированный визит: {_scheduled_title(job)}.")
    else:
        store.change_schedule_state(job_id, uid, "running", "finished")


async def _scheduled_visit_loop(bot):
    for job in store.scheduled_visits(state="running", limit=100):
        if store.change_schedule_state(job["id"], job["owner"], "running", "interrupted"):
            if job["owner"] in config.allowed_users:
                await _schedule_notice(bot, job["owner"],
                    f"Визит «{_scheduled_title(job)}» прервался при перезапуске бота. "
                    "Проверь результат в All Sports перед повторным запуском.")
    while True:
        try:
            jobs = store.scheduled_visits(due_by=time.time(), limit=1)
            if jobs:
                await _dispatch_scheduled_visit(bot, jobs[0])
                continue
        except Exception:
            log.exception("Schedule worker failed")
        await asyncio.sleep(5)


_schedule_worker = None


async def start_scheduled_visits(bot):
    global _schedule_worker
    _schedule_worker = asyncio.create_task(_scheduled_visit_loop(bot))


async def stop_scheduled_visits():
    if _schedule_worker is None:
        return
    _schedule_worker.cancel()
    try:
        await _schedule_worker
    except asyncio.CancelledError:
        pass


@router.message(F.text)
async def free_text(m: types.Message):
    uid = m.from_user.id
    plan = _schedule_draft(uid)
    if (uid in config.allowed_users and plan and plan.get("picking_repeat")
            and plan.get("repeat") == "daily"):
        due = datetime.fromtimestamp(plan["due"], _TZ3)
        try:
            days = int(m.text.strip())
            if days < 2:
                raise ValueError
            due.date() + timedelta(days=days - 1)
        except (ValueError, OverflowError):
            await m.bot.edit_message_text(
                "Нужно указать не менее двух дней. Например, 4.",
                chat_id=m.chat.id, message_id=plan["message_id"],
                reply_markup=_schedule_repeat_picker(plan)[1],
            )
            return await _drop(m)
        plan["days"] = days
        text, keyboard = _schedule_preview(plan, due)
        _touch_schedule_draft(uid, plan)
        await m.bot.edit_message_text(text, chat_id=m.chat.id, message_id=plan["message_id"],
                                      reply_markup=keyboard)
        return await _drop(m)
    if uid in config.allowed_users and plan and plan.get("awaiting_time"):
        try:
            due = _schedule_time(m.text, datetime.combine(
                plan["day"], datetime.min.time(), tzinfo=_TZ3,
            )) if len(m.text.split()) == 1 else _schedule_time(m.text)
        except ValueError:
            return await m.answer("Укажи время: 18:30 или 24.12 18:30.")
        error = _schedule_time_error(plan, due)
        if error:
            return await m.answer(error)
        text, keyboard = _schedule_preview(plan, due)
        _touch_schedule_draft(uid, plan)
        await m.bot.edit_message_text(text, chat_id=m.chat.id, message_id=plan["message_id"],
                                      reply_markup=keyboard)
        return await _drop(m)
    draft = _balance_comment_drafts.get(uid)
    if uid in config.allowed_users and draft and not draft["text"]:
        comment = m.text.strip()
        if not comment or len(comment) > 500:
            return await m.answer("Введи комментарий длиной до 500 символов.")
        draft["text"] = comment
        return await m.answer("Комментарий к балансу:\n\n" + comment,
                              reply_markup=_balance_note_keyboard(draft, True))
    if uid in _awaiting_balance and m.from_user.id in config.allowed_users:
        venue, op = _awaiting_balance.pop(uid)
        amount, _, comment = m.text.partition("|")
        comment = comment.strip()
        minutes = _parse_hours(amount)
        if minutes is None or (minutes <= 0 and op != "set"):
            _awaiting_balance[uid] = (venue, op)
            return await m.answer(
                "Укажи сумму: 1.5 или 45 мин. "
                "С комментарием: 1.5 | За групповое занятие.")
        if len(comment) > 500:
            _awaiting_balance[uid] = (venue, op)
            return await m.answer("Комментарий длиннее 500 символов. Пришли сумму и комментарий покороче.")
        text = await _apply_balance(m.bot, uid, venue, op, minutes, comment)
        return await m.answer(text, reply_markup=main_menu())
    if uid in _awaiting_alias and m.from_user.id in config.allowed_users:
        venue = _awaiting_alias.pop(uid)
        alias = m.text.strip()[:64]
        store.set_alias(venue, "" if alias == "-" else alias)
        place = store.get(venue)
        if place:
            text, kb, _ = _place_card(place)
            return await m.answer(
                (f"Псевдоним сохранён: {alias}" if alias != "-"
                 else "Псевдоним убран.") + f"\n\n{text}",
                reply_markup=kb)
        return await m.answer("Объект удалён.", reply_markup=main_menu())
    if uid in _awaiting_name_for and m.from_user.id in config.allowed_users:
        target = _awaiting_name_for.pop(uid)
        store.set_name(target, m.text.strip()[:64])
        return await m.answer(
            f"Псевдоним сохранён: {m.text.strip()[:64]}",
            reply_markup=main_menu())
    if uid not in _awaiting_place_name or m.from_user.id not in config.allowed_users:
        return
    _pending_geo.pop(uid, None)
    query = m.text.strip()
    parts = query.replace(",", " ").split()
    try:
        lat, lon = float(parts[-2]), float(parts[-1])
        _awaiting_place_name.discard(uid)
        return await discover_venues(m, uid, " ".join(parts[:-2]), lat, lon)
    except (ValueError, IndexError):
        pass
    if "http" in query:
        wait = await m.answer("Вытаскиваю координаты из ссылки…")
        found_ll = await run_in_thread(coords_from_link, query)
        if found_ll:
            _awaiting_place_name.discard(uid)
            lat, lon = found_ll
            await wait.edit_text(f"Координаты из ссылки: {lat}, {lon}")
            return await discover_venues(m, uid, "", lat, lon)
        return await wait.edit_text(
            "Не вытащил координаты из ссылки. Попробуй название или "
            "координаты текстом.")
    wait = await m.answer(f"Ищу «{query}» на карте…")
    try:
        found = await run_in_thread(geocode, query)
        if not found and "," not in query:
            found = await run_in_thread(geocode, f"{query}, Минск")
    except Exception as e:
        log.exception("geocode failed")
        return await wait.edit_text(f"Геокодер недоступен: {e}")
    if not found:
        return await wait.edit_text(
            f"Не нашёл «{query}» на карте.\n"
            "Попробуй другое название, пришли ссылку «Поделиться» "
            "из Яндекс/Google Карт или координаты текстом."
        )
    token = secrets.token_hex(4)
    _pending_geo[uid] = (token, query, found)
    buttons = [
        [InlineKeyboardButton(text=disp[:64], callback_data=f"geo:{token}:{i}")]
        for i, (_lat, _lon, disp) in enumerate(found)
    ]
    await wait.edit_text(
        "Выбери нужный вариант — или напиши другое название:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
