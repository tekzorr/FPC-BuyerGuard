# ============================================================================
#  BuyerGuard — антифрод по покупателям + реакция/промокод за отзыв FunPay
#  Author: @tekzorr (https://t.me/tekzorr | https://t.me/tekzorr_hub)
#  Version: 1.0.0
#  Open-source, без обфускации и скрытых запросов.
# ============================================================================

from __future__ import annotations

import html as _html
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

from telebot.types import InlineKeyboardButton as B
from telebot.types import InlineKeyboardMarkup as K

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

try:
    from FunPayAPI.common.enums import MessageTypes
except ImportError:
    from FunPayAPI import enums as _fp_enums
    MessageTypes = _fp_enums.MessageTypes

from FunPayAPI.updater.events import NewMessageEvent, NewOrderEvent
from tg_bot import CBT

if TYPE_CHECKING:
    from cardinal import Cardinal

NAME = "BuyerGuard"
VERSION = "1.0.0"
DESCRIPTION = "Антифрод-проверка покупателей при заказе (ЧС/новореги) + автоответ и выдача промокодов за отзыв (@tekzorr / @tekzorr_hub)"
CREDITS = "@tekzorr"
UUID = "f1a2b3c4-7105-4e2a-9a15-7e4b0c9a1005"
SETTINGS_PAGE = True

logger = logging.getLogger("FPC.buyerguard")
LP = "[BuyerGuard @tekzorr]"
P = "bgrd"

PLUGIN_DIR = "storage/plugins/buyerguard"
os.makedirs(PLUGIN_DIR, exist_ok=True)
CONFIG_FILE = os.path.join(PLUGIN_DIR, "config.json")
STATE_FILE = os.path.join(PLUGIN_DIR, "state.json")

DEFAULT_CONFIG: dict[str, Any] = {
    "antifraud_enabled": True,
    "check_all_orders": False,
    "risky_keywords": ["gemini", "gpt", "нейро", "подписк", "аренд", "аккаунт", "claude", "cursor"],
    "min_reviews": 3,
    "min_age_days": 14,
    "auto_refund_blacklist": False,
    "auto_refund_risky": False,
    "refund_buyer_text": "Здравствуйте! К сожалению, мы не можем выполнить этот заказ по внутренним правилам безопасности. Средства возвращены на ваш баланс FunPay.",
    "blacklist": [],
    "whitelist": [],
    "review_enabled": True,
    "review_min_stars": 5,
    "review_pos_text": "Спасибо большое за положительный отзыв! 💚 Ждём вас снова!",
    "review_pos_promo_text": "Спасибо за отзыв! 💚 Ваш бонусный промокод на следующую покупку: {promo}",
    "review_neg_alert": True,
    "review_neg_text": "",
    "promo_pool": [],
    "static_promo": "",
}

CONFIG: dict[str, Any] = {}
STATE: dict[str, Any] = {"processed_reviews": [], "checked_orders": []}
cardinal_instance: "Cardinal | None" = None
tg = None
bot = None

_storage_lock = threading.RLock()
_stop_event = threading.Event()
_pending_refunds: dict[str, dict[str, Any]] = {}
_refunded_orders: set[str] = set()

_RU_MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
    "січ": 1, "лют": 2, "берез": 3, "квіт": 4, "трав": 5, "черв": 6,
    "лип": 7, "серп": 8, "верес": 9, "жовт": 10, "листоп": 11, "груд": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_RX_REVIEW_SYS = re.compile(
    r"(?:покупатель|the buyer).+(?:оставил|написал|изменил|left|given|changed).+(?:отзыв|feedback|review)",
    re.I | re.S,
)
_RX_ORDER_ID = re.compile(r"#([A-Z0-9]{6,12})")
_RX_STARS = re.compile(r"([1-5])\s*(?:из\s*5|/\s*5|зв[её]зд|зірк|star|★|⭐)", re.I)
_LINK_RE = re.compile(r"(?:https?://\S+|\bwww\.\S+|\bt\.me/\S+)", re.I)


# ============================================================================
#  АТОМАРНОЕ ХРАНИЛИЩЕ JSON
# ============================================================================

def _load_json(path: str, default: Any) -> Any:
    with _storage_lock:
        if not os.path.exists(path):
            return default
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"{LP} ошибка чтения {path}: {e}")
            try:
                shutil.copy2(path, f"{path}.broken-{int(time.time())}")
            except Exception:
                pass
            return default


def _save_json(path: str, data: Any) -> bool:
    with _storage_lock:
        tmp_path = None
        try:
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=parent, prefix=".tmp_", delete=False
            ) as tmp:
                tmp_path = tmp.name
                json.dump(data, tmp, indent=2, ensure_ascii=False)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, path)
            return True
        except Exception as e:
            logger.error(f"{LP} ошибка записи {path}: {e}")
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            return False


def load_all():
    global CONFIG, STATE
    with _storage_lock:
        raw_cfg = _load_json(CONFIG_FILE, {})
        if not isinstance(raw_cfg, dict):
            raw_cfg = {}
        CONFIG = {**DEFAULT_CONFIG, **raw_cfg}
        for lk in ("risky_keywords", "blacklist", "whitelist", "promo_pool"):
            if not isinstance(CONFIG.get(lk), list):
                CONFIG[lk] = list(DEFAULT_CONFIG[lk])

        raw_st = _load_json(STATE_FILE, {})
        if not isinstance(raw_st, dict):
            raw_st = {}
        STATE = {
            "processed_reviews": list(raw_st.get("processed_reviews") or [])[-2000:],
            "checked_orders": list(raw_st.get("checked_orders") or [])[-2000:],
            "review_delivery": dict(raw_st.get("review_delivery") or {}),
        }


def save_config():
    with _storage_lock:
        return _save_json(CONFIG_FILE, CONFIG)


def save_state():
    with _storage_lock:
        STATE["processed_reviews"] = list(STATE.get("processed_reviews") or [])[-2000:]
        STATE["checked_orders"] = list(STATE.get("checked_orders") or [])[-2000:]
        return _save_json(STATE_FILE, STATE)


# ============================================================================
#  САНИТАЙЗЕР И ОТПРАВКА СООБЩЕНИЙ
# ============================================================================

def scrub_outgoing(text: str) -> str:
    """Убирает внешние ссылки из исходящих шаблонов покупателю, чтобы не словить бан ФП."""
    if not text:
        return ""
    cleaned = _LINK_RE.sub("", str(text))
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _send_buyer(chat_id: Any, text: str) -> bool:
    if not cardinal_instance or not chat_id or not text:
        return False
    clean = scrub_outgoing(text)
    if not clean:
        return False
    try:
        # Cardinal 0.1.17.17 returns sent Message list, [] on failure, None for empty.
        return bool(cardinal_instance.send_message(chat_id, clean, watermark=False))
    except Exception as e:
        logger.error(f"{LP} send_message error: {e}")
        return False


def _admins() -> list:
    if cardinal_instance and getattr(cardinal_instance, "telegram", None):
        return list(cardinal_instance.telegram.authorized_users)
    return []


def _send_admins(text: str, kb=None):
    if not bot:
        return
    for uid in _admins():
        try:
            bot.send_message(uid, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        except Exception:
            pass


# ============================================================================
#  ЛОГИКА АНТИФРОДА ПО ПОКУПАТЕЛЯМ
# ============================================================================

def _utf8_trunc(text: str, max_bytes: int) -> str:
    raw = str(text or "")
    out = raw.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return out


def _parse_user_profile_html(html_text: str) -> tuple[Optional[int], Optional[int]]:
    """Извлекает (reviews_count, age_days) из HTML страницы пользователя FunPay."""
    if not html_text or BeautifulSoup is None:
        return None, None
    reviews_cnt: Optional[int] = None
    age_days: Optional[int] = None
    try:
        try:
            soup = BeautifulSoup(html_text, "lxml")
        except Exception:
            soup = BeautifulSoup(html_text, "html.parser")

        for sel in (".rating-full-count", ".rating-mini-count"):
            el = soup.select_one(sel)
            if el:
                txt = el.get_text(" ", strip=True).lower()
                if any(k in txt for k in ("нет отзыв", "no review", "немає відгук")):
                    reviews_cnt = 0
                    break
                digits = re.sub(r"\D", "", txt)
                if digits:
                    reviews_cnt = int(digits)
                    break

        if reviews_cnt is None:
            header = soup.select_one(".profile-header") or soup
            htxt = header.get_text(" ", strip=True).lower()
            if any(k in htxt for k in ("нет отзывов", "no reviews", "немає відгуків")):
                reviews_cnt = 0
            else:
                m_rev = re.search(r"(\d[\d\s]*)\s*(?:отзыв|review|відгук)", htxt, re.I)
                if m_rev:
                    digits = re.sub(r"\D", "", m_rev.group(1))
                    if digits:
                        reviews_cnt = int(digits)

        for item in soup.select(".param-item"):
            h5 = item.find("h5")
            if not h5:
                continue
            label = h5.get_text(" ", strip=True).lower()
            if any(k in label for k in ("дата регистрации", "registration date", "дата реєстрації")):
                val_div = item.find("div")
                val_txt = val_div.get_text(" ", strip=True) if val_div else ""
                age_days = parse_account_age_days(val_txt)
                break
    except Exception as e:
        logger.debug(f"{LP} _parse_user_profile_html error: {e}")
    return reviews_cnt, age_days


def parse_account_age_days(reg_raw: Any, now: Optional[datetime] = None) -> Optional[int]:
    """Определяет возраст аккаунта FunPay в днях по дате регистрации или относительной строке."""
    if isinstance(reg_raw, datetime):
        ref = (now or datetime.now()).replace(tzinfo=None)
        return max(0, (ref - reg_raw.replace(tzinfo=None)).days)
    s = str(reg_raw or "").strip().lower()
    if not s:
        return None
    ref = (now or datetime.now()).replace(tzinfo=None)

    if any(k in s for k in ("сегодня", "сьогодні", "today", "минут", "хвилин", "minute", "час", "годин", "hour")):
        return 0
    if any(k in s for k in ("вчера", "вчора", "yesterday")):
        return 1

    m_date = re.search(r"(\d{1,2})\s+([а-яёіїєґa-z]+)\s+(\d{4})", s)
    if m_date:
        day, mon_w, yr = int(m_date.group(1)), m_date.group(2), int(m_date.group(3))
        for pref, m_num in _RU_MONTHS.items():
            if mon_w.startswith(pref):
                try:
                    return max(0, (ref - datetime(yr, m_num, day)).days)
                except ValueError:
                    break

    m_rel = re.search(r"(\d+)\s*(дн|день|day|недел|тиж|week|месяц|місяц|month|год|лет|рік|рок|year)", s)
    if m_rel:
        n = int(m_rel.group(1))
        unit = m_rel.group(2)
        if unit.startswith(("дн", "ден", "day")):
            return n
        if unit.startswith(("недел", "тиж", "week")):
            return n * 7
        if unit.startswith(("месяц", "місяц", "month")):
            return n * 30
        return n * 365

    return None


def evaluate_buyer_risk(
    buyer_username: str,
    buyer_id: Any,
    reviews_count: Optional[int],
    age_days: Optional[int],
    order_desc: str,
    cfg: Optional[dict] = None,
) -> dict[str, Any]:
    """
    Возвращает {"risky": bool, "level": "ok"|"blacklist"|"risky", "reasons": list[str], "lot_is_risky": bool}.
    """
    c = cfg if cfg is not None else CONFIG
    uname_l = str(buyer_username or "").strip().lower()
    uid_s = str(buyer_id or "").strip()

    wl = {str(x).strip().lower() for x in (c.get("whitelist") or []) if str(x).strip()}
    if (uname_l and uname_l in wl) or (uid_s and uid_s in wl):
        return {"risky": False, "level": "ok", "reasons": [], "lot_is_risky": False}

    bl = {str(x).strip().lower() for x in (c.get("blacklist") or []) if str(x).strip()}
    if (uname_l and uname_l in bl) or (uid_s and uid_s in bl):
        return {"risky": True, "level": "blacklist", "reasons": ["покупатель в вашем ЧС"], "lot_is_risky": True}

    desc_l = str(order_desc or "").lower()
    risky_kws = [str(k).strip().lower() for k in (c.get("risky_keywords") or []) if str(k).strip()]
    lot_is_risky = bool(c.get("check_all_orders", False)) or any(k in desc_l for k in risky_kws)
    if not lot_is_risky:
        return {"risky": False, "level": "ok", "reasons": [], "lot_is_risky": False}

    reasons: list[str] = []
    min_rev = int(c.get("min_reviews", 3) or 0)
    min_age = int(c.get("min_age_days", 14) or 0)

    if reviews_count is not None and min_rev > 0 and reviews_count < min_rev:
        reasons.append(f"мало отзывов: {reviews_count} (порог {min_rev})")
    if age_days is not None and min_age > 0 and age_days < min_age:
        reasons.append(f"свежий аккаунт: {age_days} дн. (порог {min_age} дн.)")

    return {
        "risky": bool(reasons),
        "level": "risky" if reasons else "ok",
        "reasons": reasons,
        "lot_is_risky": lot_is_risky,
    }


def _check_order_antifraud(cardinal: "Cardinal", order):
    oid = str(getattr(order, "id", "") or "").strip().lstrip("#")
    if not oid:
        return
    with _storage_lock:
        if oid in STATE["checked_orders"]:
            return
        STATE["checked_orders"].append(oid)
        save_state()

    buyer_name = str(getattr(order, "buyer_username", "") or "")
    buyer_id = getattr(order, "buyer_id", None)
    desc = str(getattr(order, "description", "") or "")
    price = float(getattr(order, "price", 0) or 0)
    chat_id = getattr(order, "chat_id", None)

    acc = getattr(cardinal, "account", None)
    if not acc:
        return
    if not buyer_id or not chat_id:
        try:
            full_ord = acc.get_order(oid)
            buyer_id = buyer_id or getattr(full_ord, "buyer_id", None)
            buyer_name = buyer_name or str(getattr(full_ord, "buyer_username", "") or "")
            chat_id = chat_id or getattr(full_ord, "chat_id", None)
        except Exception:
            pass

    reviews_cnt: Optional[int] = None
    age_days: Optional[int] = None
    if buyer_id:
        try:
            prof = acc.get_user(int(buyer_id))
            rev_val = getattr(prof, "reviews_count", None)
            if rev_val is None:
                rev_val = getattr(prof, "reviews", None)
                if isinstance(rev_val, list):
                    rev_val = len(rev_val)
            if rev_val is not None:
                reviews_cnt = int(rev_val)
            reg_raw = getattr(prof, "registration_date", None) or getattr(prof, "reg_date", None)
            age_days = parse_account_age_days(reg_raw)
            if reviews_cnt is None or age_days is None:
                html_rev, html_age = _parse_user_profile_html(str(getattr(prof, "html", "") or ""))
                if reviews_cnt is None:
                    reviews_cnt = html_rev
                if age_days is None:
                    age_days = html_age
        except Exception as e:
            logger.debug(f"{LP} get_user({buyer_id}) failed: {e}")

    verdict = evaluate_buyer_risk(buyer_name, buyer_id, reviews_cnt, age_days, desc)
    if not verdict["risky"]:
        return

    do_auto_refund = (
        (verdict["level"] == "blacklist" and bool(CONFIG.get("auto_refund_blacklist", False)))
        or (verdict["level"] == "risky" and bool(CONFIG.get("auto_refund_risky", False)))
    )

    refunded_ok = False
    if do_auto_refund:
        try:
            acc.refund(oid)
            refunded_ok = True
            with _storage_lock:
                _refunded_orders.add(oid)
            if chat_id:
                _send_buyer(chat_id, str(CONFIG.get("refund_buyer_text") or ""))
        except Exception as e:
            logger.error(f"{LP} auto_refund #{oid} failed: {e}")

    with _storage_lock:
        _pending_refunds[oid] = {"buyer": buyer_name, "chat_id": chat_id}
        if len(_pending_refunds) > 200:
            for k in list(_pending_refunds)[:100]:
                _pending_refunds.pop(k, None)

    title = "⛔️ ПОКУПАТЕЛЬ ИЗ ЧС" if verdict["level"] == "blacklist" else "⚠️ ПОДОЗРИТЕЛЬНЫЙ ПОКУПАТЕЛЬ"
    reasons_str = "; ".join(verdict["reasons"])
    txt = (
        f"<b>{LP} {title}</b>\n\n"
        f"Заказ: <code>#{_html.escape(oid)}</code> ({price} ₽)\n"
        f"Лот: {_html.escape(desc[:70])}\n"
        f"Покупатель: <b>{_html.escape(buyer_name or '?')}</b> (ID: <code>{buyer_id or '?'}</code>)\n"
        f"Отзывы: <b>{reviews_cnt if reviews_cnt is not None else '?'}</b> · "
        f"Возраст акка: <b>{str(age_days) + ' дн.' if age_days is not None else '?'}</b>\n"
        f"Причина: <b>{_html.escape(reasons_str)}</b>\n"
        + ("💸 <b>Выполнен автовозврат!</b>" if refunded_ok else "Режим: только уведомление (решение за вами).")
    )
    kb = K()
    kb.row(B("🔗 Открыть заказ", url=f"https://funpay.com/orders/{oid}/"))
    if not refunded_ok:
        kb.row(B("💸 Вернуть деньги", callback_data=f"{P}_refund:{oid}"))
    if buyer_name:
        safe_buyer_cb = _utf8_trunc(buyer_name, 50)
        kb.row(
            B("🚫 В ЧС", callback_data=f"{P}_addbl:{safe_buyer_cb}"),
            B("✅ В белый список", callback_data=f"{P}_addwl:{safe_buyer_cb}"),
        )
    _send_admins(txt, kb=kb)


# ============================================================================
#  РЕАКЦИЯ НА ОТЗЫВ И ВЫДАЧА ПРОМОКОДА (ТОЛЬКО СИСТЕМНЫЕ СООБЩЕНИЯ)
# ============================================================================

def is_system_message(msg) -> bool:
    if msg is None:
        return False
    if getattr(msg, "author_id", None) == 0:
        return True
    mtype = getattr(msg, "type", None)
    if mtype is not None and mtype != MessageTypes.NON_SYSTEM:
        return True
    return False


def _pop_promo_code() -> str:
    with _storage_lock:
        pool = CONFIG.get("promo_pool") or []
        if pool:
            code = str(pool.pop(0)).strip()
            CONFIG["promo_pool"] = pool
            save_config()
            if code:
                return code
        return str(CONFIG.get("static_promo") or "").strip()


def _handle_review_message(cardinal: "Cardinal", msg):
    if not CONFIG.get("review_enabled", True):
        return
    if not is_system_message(msg):
        return

    text = str(getattr(msg, "text", "") or "")
    mtype = getattr(msg, "type", None)
    review_types = tuple(
        t for t in (getattr(MessageTypes, "NEW_FEEDBACK", None), getattr(MessageTypes, "FEEDBACK_CHANGED", None))
        if t is not None
    )
    if mtype is not None and review_types:
        if mtype not in review_types:
            return
    elif not _RX_REVIEW_SYS.search(text) and "★" not in text:
        return

    m_oid = _RX_ORDER_ID.search(text)
    if not m_oid:
        return
    oid = m_oid.group(1).strip()

    # Historical processed IDs are retained conservatively: no reissuing old codes.
    with _storage_lock:
        if oid in STATE["processed_reviews"]:
            return

    stars: Optional[int] = None
    m_st = _RX_STARS.search(text)
    if m_st:
        stars = int(m_st.group(1))
    else:
        cnt_s = text.count("★") + text.count("⭐")
        if 1 <= cnt_s <= 5:
            stars = cnt_s

    # Перепроверяем оценку через get_order, если доступно
    review_text = ""
    if getattr(cardinal, "account", None):
        try:
            full_ord = cardinal.account.get_order(oid)
            rev = getattr(full_ord, "review", None)
            if rev is not None:
                r_stars = getattr(rev, "stars", None) or getattr(rev, "rating", None)
                if r_stars is not None and 1 <= int(r_stars) <= 5:
                    stars = int(r_stars)
                review_text = str(getattr(rev, "text", "") or "")
        except Exception:
            pass

    if stars is None:
        return

    chat_id = getattr(msg, "chat_id", None)
    if not chat_id and getattr(cardinal, "account", None):
        try:
            chat_id = getattr(cardinal.account.get_order(oid), "chat_id", None)
        except Exception:
            pass
    min_pos = int(CONFIG.get("review_min_stars", 5) or 5)

    if stars >= min_pos:
        with _storage_lock:
            deliveries = STATE.setdefault("review_delivery", {})
            entry = deliveries.get(oid, {})
            if entry.get("positive") in ("sending", "manual", "delivered"):
                return
            if not chat_id:
                # A later event may supply the chat. No code has been reserved.
                return
            # Reserve the exact pool code durably before consumption or I/O.
            # Even a crash between state/config writes cannot cause reuse.
            reserved = {e.get("pool_code") for e in deliveries.values() if isinstance(e, dict)}
            pool = CONFIG.get("promo_pool") or []
            promo = next((str(c).strip() for c in pool
                          if str(c).strip() and str(c).strip() not in reserved), "")
            from_pool = bool(promo)
            if not promo:
                promo = str(CONFIG.get("static_promo") or "").strip()
            if promo:
                tpl = str(CONFIG.get("review_pos_promo_text") or DEFAULT_CONFIG["review_pos_promo_text"])
                reply = tpl.replace("{promo}", promo)
            else:
                reply = str(CONFIG.get("review_pos_text") or DEFAULT_CONFIG["review_pos_text"])
            if not scrub_outgoing(reply):
                return
            updated = dict(entry, positive="sending")
            if from_pool:
                updated["pool_code"] = promo
            deliveries[oid] = updated
            if not save_state():
                if entry:
                    deliveries[oid] = entry
                else:
                    deliveries.pop(oid, None)
                return
            if from_pool:
                CONFIG["promo_pool"] = [c for c in pool if str(c).strip() != promo]
                save_config()
        # A missing/ambiguous acknowledgement must never trigger automatic resend
        # or return a potentially delivered code to the pool.
        delivered = _send_buyer(chat_id, reply)
        with _storage_lock:
            deliveries[oid]["positive"] = "delivered" if delivered else "manual"
            if delivered:
                STATE["processed_reviews"].append(oid)
            save_state()
        if not delivered:
            _send_admins(f"⚠️ <b>{LP}</b>: выдача за отзыв по заказу <code>#{_html.escape(oid)}</code> не подтверждена. Проверьте чат и зарезервированный промокод вручную; автоповтора нет.")
    elif stars <= 3:
        with _storage_lock:
            deliveries = STATE.setdefault("review_delivery", {})
            entry = deliveries.get(oid, {})
            if entry.get("negative"):
                return
            deliveries[oid] = dict(entry, negative=True)
            if not save_state():
                if entry:
                    deliveries[oid] = entry
                else:
                    deliveries.pop(oid, None)
                return
        if CONFIG.get("review_neg_alert", True):
            kb = K()
            kb.row(B("🔗 Открыть заказ", url=f"https://funpay.com/orders/{oid}/"))
            _send_admins(
                f"🚨 <b>{LP} НЕГАТИВНЫЙ ОТЗЫВ ({stars}★)</b>\n\n"
                f"Заказ: <code>#{_html.escape(oid)}</code>\n"
                + (f"Текст отзыва: <i>{_html.escape(review_text[:300])}</i>" if review_text else ""),
                kb=kb,
            )
        neg_reply = str(CONFIG.get("review_neg_text") or "").strip()
        if chat_id and neg_reply and not _send_buyer(chat_id, neg_reply):
            logger.warning(f"{LP} negative review response not confirmed for #{oid}")


def on_new_order(cardinal: "Cardinal", event: NewOrderEvent, *args):
    if not CONFIG.get("antifraud_enabled", True):
        return
    order = event.order
    threading.Thread(target=_check_order_antifraud, args=(cardinal, order), daemon=True).start()


def on_new_message(cardinal: "Cardinal", event: NewMessageEvent, *args):
    msg = getattr(event, "message", None)
    if not msg or not is_system_message(msg):
        return
    threading.Thread(target=_handle_review_message, args=(cardinal, msg), daemon=True).start()


def on_delete(*args, **kwargs):
    _stop_event.set()
    logger.info(f"{LP} остановлен.")


# ============================================================================
#  TELEGRAM ИНТЕРФЕЙС
# ============================================================================

def _edit(call, text: str, kb):
    try:
        bot.edit_message_text(
            text, call.message.chat.id, call.message.id,
            reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True,
        )
    except Exception as e:
        if "not modified" not in str(e).lower():
            try:
                bot.send_message(
                    call.message.chat.id, text,
                    reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True,
                )
            except Exception:
                pass
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass


def _render_main() -> tuple[str, K]:
    af = bool(CONFIG.get("antifraud_enabled", True))
    rv = bool(CONFIG.get("review_enabled", True))
    promos_cnt = len(CONFIG.get("promo_pool") or [])
    static_p = str(CONFIG.get("static_promo") or "").strip()
    promo_info = f"{promos_cnt} в пуле" + (f" (+ статич. {static_p})" if static_p else "")

    txt = (
        f"<b>🛡 BuyerGuard v{VERSION}</b> · <i>{CREDITS}</i>\n\n"
        f"Антифрод покупателей: <b>{'🟢 ВКЛ' if af else '🔴 ВЫКЛ'}</b>\n"
        f"Пороги: отзывы <b>&lt;{CONFIG.get('min_reviews', 3)}</b> · возраст <b>&lt;{CONFIG.get('min_age_days', 14)} дн.</b>\n"
        f"Охват: <b>{'Все заказы' if CONFIG.get('check_all_orders') else 'Только рисковые лоты (' + str(len(CONFIG.get('risky_keywords') or [])) + ' слов)'}</b>\n"
        f"Автовозврат (ЧС / Риск): <b>{'✅' if CONFIG.get('auto_refund_blacklist') else '❌'} / {'✅' if CONFIG.get('auto_refund_risky') else '❌'}</b>\n"
        f"ЧС: <b>{len(CONFIG.get('blacklist') or [])}</b> · Белый список: <b>{len(CONFIG.get('whitelist') or [])}</b>\n\n"
        f"Реакция на отзывы: <b>{'🟢 ВКЛ' if rv else '🔴 ВЫКЛ'}</b> (от {CONFIG.get('review_min_stars', 5)}★)\n"
        f"Промокоды: <b>{_html.escape(promo_info)}</b>"
    )
    kb = K()
    kb.row(
        B(f"{'🟢' if af else '🔴'} Антифрод", callback_data=f"{P}_tgl:antifraud_enabled"),
        B(f"{'🟢' if rv else '🔴'} Ответы на отзывы", callback_data=f"{P}_tgl:review_enabled"),
    )
    kb.row(
        B(f"⭐ Мин. отзывов ({CONFIG.get('min_reviews', 3)})", callback_data=f"{P}_set:min_reviews"),
        B(f"📅 Мин. возраст ({CONFIG.get('min_age_days', 14)}д)", callback_data=f"{P}_set:min_age_days"),
    )
    kb.row(
        B(f"{'🟢' if CONFIG.get('check_all_orders') else '🎯'} {'Все заказы' if CONFIG.get('check_all_orders') else 'По ключевым словам'}", callback_data=f"{P}_tgl:check_all_orders"),
        B("🏷 Рисковые слова", callback_data=f"{P}_set:risky_keywords"),
    )
    kb.row(
        B(f"{'🟢' if CONFIG.get('auto_refund_blacklist') else '🔴'} Автовозврат ЧС", callback_data=f"{P}_tgl:auto_refund_blacklist"),
        B(f"{'🟢' if CONFIG.get('auto_refund_risky') else '🔴'} Автовозврат Риск", callback_data=f"{P}_tgl:auto_refund_risky"),
    )
    kb.row(
        B(f"🚫 ЧС ({len(CONFIG.get('blacklist') or [])})", callback_data=f"{P}_bl"),
        B(f"🎁 Промокоды ({promos_cnt})", callback_data=f"{P}_promos"),
    )
    kb.row(B("✏️ Текст благодарности за отзыв", callback_data=f"{P}_set:review_pos_text"))
    kb.row(B("📢 Канал @tekzorr_hub", url="https://t.me/tekzorr_hub"))
    kb.row(B("◀️ Назад", callback_data=f"{CBT.EDIT_PLUGIN}:{UUID}:0"))
    return txt, kb


def _clear_own_state(chat_id: int, user_id: int):
    if not tg:
        return
    try:
        sd = tg.get_state(chat_id, user_id)
        if isinstance(sd, dict) and str(sd.get("state") or "").startswith(f"{P}_"):
            tg.clear_state(chat_id, user_id, False)
    except Exception:
        pass


def tg_main(call):
    _clear_own_state(call.message.chat.id, call.from_user.id)
    txt, kb = _render_main()
    _edit(call, txt, kb)


def cmd_buyerguard(message):
    txt, kb = _render_main()
    bot.send_message(message.chat.id, txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


def tg_tgl(call):
    key = call.data.split(":", 1)[1]
    with _storage_lock:
        CONFIG[key] = not bool(CONFIG.get(key, False))
        save_config()
    tg_main(call)


def tg_bl_menu(call):
    bl = CONFIG.get("blacklist") or []
    wl = CONFIG.get("whitelist") or []
    txt = (
        f"<b>🚫 Чёрный список ({len(bl)})</b>\n"
        + (", ".join(f"<code>{_html.escape(x)}</code>" for x in bl[:30]) if bl else "<i>пусто</i>")
        + f"\n\n<b>✅ Белый список ({len(wl)})</b>\n"
        + (", ".join(f"<code>{_html.escape(x)}</code>" for x in wl[:30]) if wl else "<i>пусто</i>")
    )
    kb = K()
    kb.row(B("➕ Добавить в ЧС", callback_data=f"{P}_set:add_bl"),
           B("➕ Добавить в Белый", callback_data=f"{P}_set:add_wl"))
    kb.row(B("🗑 Очистить ЧС", callback_data=f"{P}_clr_bl"),
           B("◀️ Назад", callback_data=f"{P}_main"))
    _edit(call, txt, kb)


def tg_clr_bl(call):
    with _storage_lock:
        CONFIG["blacklist"] = []
        save_config()
    tg_bl_menu(call)


def tg_promos_menu(call):
    pool = CONFIG.get("promo_pool") or []
    static_p = str(CONFIG.get("static_promo") or "")
    txt = (
        f"<b>🎁 Промокоды за отзыв (от {CONFIG.get('review_min_stars', 5)}★)</b>\n\n"
        f"Уникальных кодов в пуле: <b>{len(pool)}</b>\n"
        f"Статичный промокод (если пул пуст): <code>{_html.escape(static_p or 'не задан')}</code>\n\n"
        f"<i>При каждом отзыве бот берёт 1 код из пула и удаляет его, чтобы не было повторов.</i>"
    )
    kb = K()
    kb.row(B("➕ Загрузить пул кодов", callback_data=f"{P}_set:add_promos"))
    kb.row(B("🔖 Задать статичный промокод", callback_data=f"{P}_set:static_promo"))
    kb.row(B("🗑 Очистить пул", callback_data=f"{P}_clr_promos"),
           B("◀️ Назад", callback_data=f"{P}_main"))
    _edit(call, txt, kb)


def tg_clr_promos(call):
    with _storage_lock:
        CONFIG["promo_pool"] = []
        save_config()
    tg_promos_menu(call)


def tg_quick_action(call):
    action, val = call.data.split(":", 1)
    if action == f"{P}_refund":
        if not cardinal_instance or not getattr(cardinal_instance, "account", None):
            bot.answer_callback_query(call.id, "❌ Нет подключения к аккаунту FunPay", show_alert=True)
            return
        with _storage_lock:
            if val in _refunded_orders:
                bot.answer_callback_query(call.id, f"ℹ️ Возврат по #{val} уже выполнен", show_alert=True)
                return
            _refunded_orders.add(val)
        try:
            cardinal_instance.account.refund(val)
            with _storage_lock:
                info = _pending_refunds.pop(val, {})
            if info.get("chat_id"):
                _send_buyer(info["chat_id"], str(CONFIG.get("refund_buyer_text") or ""))
            kb = K()
            kb.row(B("🔗 Открыть заказ", url=f"https://funpay.com/orders/{val}/"))
            buyer_name = str(info.get("buyer") or "")
            if buyer_name:
                safe_buyer_cb = _utf8_trunc(buyer_name, 50)
                kb.row(
                    B("🚫 В ЧС", callback_data=f"{P}_addbl:{safe_buyer_cb}"),
                    B("✅ В белый список", callback_data=f"{P}_addwl:{safe_buyer_cb}"),
                )
            try:
                bot.edit_message_reply_markup(call.message.chat.id, call.message.id, reply_markup=kb)
            except Exception:
                pass
            bot.answer_callback_query(call.id, f"✅ Возврат #{val} выполнен", show_alert=True)
        except Exception as e:
            with _storage_lock:
                _refunded_orders.discard(val)
            bot.answer_callback_query(call.id, f"❌ Ошибка возврата: {str(e)[:120]}", show_alert=True)
    elif action == f"{P}_addbl":
        with _storage_lock:
            bl = list(CONFIG.get("blacklist") or [])
            if val.lower() not in {x.lower() for x in bl}:
                bl.append(val)
                CONFIG["blacklist"] = bl
                save_config()
        bot.answer_callback_query(call.id, f"🚫 {val} добавлен в ЧС")
    elif action == f"{P}_addwl":
        with _storage_lock:
            wl = list(CONFIG.get("whitelist") or [])
            if val.lower() not in {x.lower() for x in wl}:
                wl.append(val)
                CONFIG["whitelist"] = wl
                save_config()
        bot.answer_callback_query(call.id, f"✅ {val} добавлен в белый список")


def tg_set_field(call):
    field = call.data.split(":", 1)[1]
    prompts = {
        "min_reviews": "Введите минимальное число отзывов у покупателя (например <code>3</code>):",
        "min_age_days": "Введите минимальный возраст аккаунта покупателя в днях (например <code>14</code>):",
        "risky_keywords": "Введите ключевые слова рисковых лотов через запятую (например <code>gemini, gpt, нейро, аренда</code>):",
        "add_bl": "Отправьте ники или ID покупателей для добавления в ЧС (через запятую):",
        "add_wl": "Отправьте ники или ID покупателей для белого списка (через запятую):",
        "add_promos": "Отправьте уникальные промокоды (каждый код с новой строки):",
        "static_promo": "Отправьте статичный промокод (или <code>-</code> чтобы убрать):",
        "review_pos_text": "Отправьте новый текст благодарности за отзыв (без внешних ссылок):",
    }
    tg.set_state(call.message.chat.id, call.message.id, call.from_user.id, f"{P}_set:{field}")
    kb = K()
    kb.row(B("❌ Отмена", callback_data=f"{P}_main"))
    _edit(call, prompts.get(field, "Введите значение:"), kb)


def tg_msg_dispatch(message):
    chat_id = message.chat.id
    user_id = message.from_user.id
    sd = tg.get_state(chat_id, user_id)
    if not sd or not isinstance(sd, dict):
        return
    state = str(sd.get("state") or "")
    if not state.startswith(f"{P}_set:"):
        return

    field = state.split(":", 1)[1]
    text = str(message.text or "").strip()
    tg.clear_state(chat_id, user_id, True)
    kb = K()
    kb.row(B("◀️ В меню BuyerGuard", callback_data=f"{P}_main"))

    if field in ("min_reviews", "min_age_days"):
        if not text.isdigit():
            bot.send_message(chat_id, "❌ Введите целое число.", reply_markup=kb)
            return
        with _storage_lock:
            CONFIG[field] = int(text)
            save_config()
        bot.send_message(chat_id, f"✅ Значение сохранено: {int(text)}", reply_markup=kb)
    elif field == "risky_keywords":
        kws = [k.strip().lower() for k in text.split(",") if k.strip()]
        with _storage_lock:
            CONFIG["risky_keywords"] = kws
            save_config()
        bot.send_message(chat_id, f"✅ Рисковые слова обновлены ({len(kws)} шт.).", reply_markup=kb)
    elif field in ("add_bl", "add_wl"):
        target_key = "blacklist" if field == "add_bl" else "whitelist"
        items = [x.strip() for x in text.split(",") if x.strip()]
        with _storage_lock:
            cur = list(CONFIG.get(target_key) or [])
            for it in items:
                if it.lower() not in {x.lower() for x in cur}:
                    cur.append(it)
            CONFIG[target_key] = cur
            save_config()
        bot.send_message(chat_id, f"✅ Добавлено записей: {len(items)}.", reply_markup=kb)
    elif field == "add_promos":
        codes = [c.strip() for c in text.splitlines() if c.strip()]
        with _storage_lock:
            CONFIG.setdefault("promo_pool", []).extend(codes)
            total_pool = len(CONFIG["promo_pool"])
            save_config()
        bot.send_message(chat_id, f"✅ Добавлено промокодов: {len(codes)} (всего в пуле: {total_pool}).", reply_markup=kb)
    elif field == "static_promo":
        with _storage_lock:
            CONFIG["static_promo"] = "" if text == "-" else text
            save_config()
        bot.send_message(chat_id, "✅ Статичный промокод обновлён.", reply_markup=kb)
    elif field == "review_pos_text":
        with _storage_lock:
            CONFIG["review_pos_text"] = text
            save_config()
        bot.send_message(chat_id, "✅ Текст благодарности обновлён.", reply_markup=kb)


def init(cardinal: "Cardinal"):
    global cardinal_instance, tg, bot
    cardinal_instance = cardinal
    tg = cardinal.telegram
    bot = tg.bot if tg else None

    load_all()

    if tg and bot:
        cardinal.add_telegram_commands(UUID, [("buyerguard", "Антифрод и промокоды за отзыв (@tekzorr)", True)])

        def _safe(fn):
            def _wrap(call):
                try:
                    fn(call)
                except Exception as e:
                    logger.error(f"{LP} [TG] {fn.__name__}: {e}", exc_info=True)
                    try:
                        bot.answer_callback_query(call.id, "Ошибка, см. логи", show_alert=True)
                    except Exception:
                        pass
            return _wrap

        handlers = [
            (tg_main, lambda c: f"{CBT.PLUGIN_SETTINGS}:{UUID}" in c.data),
            (tg_main, lambda c: c.data == f"{P}_main"),
            (tg_tgl, lambda c: c.data.startswith(f"{P}_tgl:")),
            (tg_bl_menu, lambda c: c.data == f"{P}_bl"),
            (tg_clr_bl, lambda c: c.data == f"{P}_clr_bl"),
            (tg_promos_menu, lambda c: c.data == f"{P}_promos"),
            (tg_clr_promos, lambda c: c.data == f"{P}_clr_promos"),
            (tg_quick_action, lambda c: c.data.startswith((f"{P}_refund:", f"{P}_addbl:", f"{P}_addwl:"))),
            (tg_set_field, lambda c: c.data.startswith(f"{P}_set:")),
        ]
        for fn, cond in handlers:
            tg.cbq_handler(_safe(fn), cond)

        tg.msg_handler(cmd_buyerguard, commands=["buyerguard"])

        def _state_filter(m):
            sd = tg.get_state(m.chat.id, m.from_user.id)
            return isinstance(sd, dict) and str(sd.get("state") or "").startswith(f"{P}_")

        def _safe_msg(m):
            try:
                tg_msg_dispatch(m)
            except Exception as e:
                logger.error(f"{LP} [TG MSG]: {e}", exc_info=True)

        tg.msg_handler(_safe_msg, func=_state_filter)

    logger.info(f"{LP} Initialized v{VERSION} by {CREDITS}")


BIND_TO_PRE_INIT = [init]
BIND_TO_NEW_ORDER = [on_new_order]
BIND_TO_NEW_MESSAGE = [on_new_message]
BIND_TO_DELETE = on_delete
