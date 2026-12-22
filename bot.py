import os
import time
import math
import copy
import shutil
import logging
import asyncio
import json
import re
import html as html_lib
import threading
from datetime import datetime, timedelta, timezone
from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ChatPermissions
from telegram.error import RetryAfter, Forbidden, BadRequest
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    MessageHandler,
    CommandHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    filters
)

# تحميل متغيرات البيئة من ملف .env إن وُجد (اختياري لكنه موصى به)
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# وحدة الكلمات المحظورة الجديدة (كشف ذكي + ثلاث فئات + عقوبات متدرجة + لوحة إدارة)
import moderation
# وحدة مستقلة لحماية المجموعة من المحتوى الإباحي والعنيف (صور/فيديو/ملصقات/روابط)
import content_guard
# نظام تعدد المجموعات: صلاحيات المشرفين (RBAC) + سجل التعديلات + سجل الإذاعات
import tenant

# (اختياري) مكتبة Telethon: تُستخدم فقط لميزة «تاغ الكل» لجلب قائمة أعضاء المجموعة كاملة عبر MTProto.
# إن لم تكن مثبّتة أو لم تُضبط المتغيرات أدناه يعمل البوت كالمعتاد بالاعتماد على سجل الأعضاء.
try:
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    TELETHON_AVAILABLE = True
except Exception:
    TelegramClient = None
    StringSession = None
    TELETHON_AVAILABLE = False

BOT_TOKEN = os.environ.get("BOT_TOKEN")
# بيانات MTProto (اختيارية) من https://my.telegram.org  ← API development tools
TG_API_ID = os.environ.get("TG_API_ID")
TG_API_HASH = os.environ.get("TG_API_HASH")
INITIAL_ADMINS = [1611988598, 7065061464]
DATA_FILE = os.environ.get("BOT_DATA_FILE") or "bot_data.json"
ACTIVITY_FILE = os.environ.get("MEMBER_ACTIVITY_FILE") or "member_activity.json"
DATA_BACKUP_FILE = (DATA_FILE + ".before_group_settings.json") if os.environ.get("BOT_DATA_FILE") else "bot_data.before_group_settings.json"

# ملفات RBAC/السجلات/الإذاعات تُخزَّن بجانب bot_data.json
tenant.configure(DATA_FILE)

# توقيت الجزائر (UTC+1 بدون توقيت صيفي) يُستخدم في الإشعارات فقط
LOCAL_TZ = timezone(timedelta(hours=1))

# حالات الانتظار الخاصة بلوحة تحكم المشرفين
WAITING_STATES = {}
TEMP_BROADCAST = {}

# المجموعة التي اختارها المشرف حالياً في لوحة التحكم (وقتي، غير محفوظ).
# {user_id: group_id(str)} — يُعاد التحقق من صلاحية المشرف عليها مع كل إجراء.
CURRENT_GROUP = {}

# تتبّع وقتي (غير محفوظ) لنداءات الاستغاثة داخل كل مجموعة
# {chat_id: {"count": int, "callers": [names]}}
RESCUE_TRACK = {}

# تتبّع وقتي (غير محفوظ) لعدد الرسائل العشوائية المرسلة من غير المشرفين في الخاص
# {user_id: int}
PRIVATE_MSG_TRACK = {}

# تتبّع وقتي (غير محفوظ) لمخالفات الأعضاء داخل كل مجموعة (نظام الكتم التلقائي)
# {(chat_id, user_id): {"count": int, "ts": float}}
STRIKE_TRACK = {}

# تتبّع وقتي (غير محفوظ) لآخر رسالة اشتراك إجباري أُرسلت لكل عضو (لمنع تكرار الإزعاج)
# {(chat_id, user_id): timestamp}
FS_WARN_TRACK = {}

# مراجع لمهام المسح الجارية في الخلفية (حتى لا يجمعها جامع المهملات قبل انتهائها)
BACKGROUND_TASKS = set()

# ---------- حالة التاغ الجماعي (وقتية، غير محفوظة) ----------
# عمليات التاغ الجارية: {chat_id: {"id": int, "cancelled": bool, ...}}
TAG_JOBS = {}
# قوائم الاختيار المعلّقة: {(chat_id, menu_message_id): {...}}
TAG_PENDING = {}
# عدّاد معرّفات عمليات التاغ (لمنع تأثير أزرار قديمة على عملية جديدة)
TAG_JOB_SEQ = {"n": 0}
# مشرفون ناداوا البوت وننتظر منهم كتابة رسالة التاغ: {(chat_id, user_id): {...}}
TAG_AWAIT = {}
# ذاكرة مؤقتة لملف البيانات حتى لا نقرأ الملف مع كل رسالة في المجموعة (لقراءة إعدادات النداء)
TAG_CFG_CACHE = {"mtime": None, "data": None}

# عميل MTProto (اختياري) لميزة «تاغ الكل»
MTPROTO = {"client": None, "lock": None, "failed": False}

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)


# === سجل نشاط الأعضاء (يُستخدم في التاغ الجماعي) ===
# تيليجرام لا تتيح للبوتات جلب قائمة أعضاء المجموعة، لذلك يسجّل البوت آخر رسالة كتبها كل عضو
# (وانضمام الأعضاء ومغادرتهم). يُحفظ في ملف مستقل عن bot_data.json حتى لا يؤثر على بياناتك الحالية،
# ويُكتب على القرص بشكل دوري (كل 20 ثانية عند وجود تغيير) بدل كتابته مع كل رسالة.
# الصيغة: {group_id(str): {user_id(str): {"n": الاسم, "t": وقت آخر رسالة (0 = لم يكتب بعد)}}}
ACTIVITY_STATE = {"dirty": False}


def load_activity():
    if os.path.exists(ACTIVITY_FILE):
        try:
            with open(ACTIVITY_FILE, "r", encoding="utf-8") as f:
                content = json.load(f)
                if isinstance(content, dict):
                    return content
        except Exception:
            logging.exception("تعذّر قراءة ملف نشاط الأعضاء، سيبدأ سجل جديد")
    return {}


MEMBER_ACTIVITY = load_activity()


def flush_activity():
    """يحفظ سجل النشاط على القرص (كتابة آمنة عبر ملف مؤقت) إن وُجدت تغييرات."""
    if not ACTIVITY_STATE["dirty"]:
        return
    ACTIVITY_STATE["dirty"] = False
    try:
        tmp_path = ACTIVITY_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(MEMBER_ACTIVITY, f, ensure_ascii=False)
        os.replace(tmp_path, ACTIVITY_FILE)
    except Exception:
        ACTIVITY_STATE["dirty"] = True
        logging.exception("فشل حفظ ملف نشاط الأعضاء")


async def activity_flush_loop():
    while True:
        await asyncio.sleep(20)
        try:
            flush_activity()
        except Exception:
            logging.exception("خطأ في حلقة حفظ النشاط")


def record_activity(chat_id, user, is_message=True):
    """
    يسجّل العضو في سجل المجموعة.
    is_message=True  → يحدّث وقت آخر رسالة (نشاط كتابي).
    is_message=False → يسجّل العضو فقط (مثل الانضمام) دون اعتباره نشاطاً كتابياً.
    """
    if not user or getattr(user, "is_bot", False):
        return
    grp = MEMBER_ACTIVITY.setdefault(str(chat_id), {})
    uid = str(user.id)
    rec = grp.get(uid) or {"n": "", "t": 0}
    name = (getattr(user, "full_name", None) or getattr(user, "first_name", None) or "عضو").strip()[:40] or "عضو"
    rec["n"] = name
    if is_message:
        rec["t"] = int(time.time())
    grp[uid] = rec
    ACTIVITY_STATE["dirty"] = True


def forget_member(chat_id, user_id):
    grp = MEMBER_ACTIVITY.get(str(chat_id))
    if grp and grp.pop(str(user_id), None) is not None:
        ACTIVITY_STATE["dirty"] = True


def merge_members_into_registry(chat_id, mapping):
    """
    يدمج قائمة أعضاء {user_id: name} في سجل المجموعة دون المساس بوقت آخر رسالة لمن هم مسجّلون مسبقاً
    (يُستخدم عند مزامنة الأعضاء عبر MTProto لميزة «تاغ الكل»). يعيد عدد الأعضاء الجدد المضافين.
    """
    grp = MEMBER_ACTIVITY.setdefault(str(chat_id), {})
    added = 0
    for uid, name in mapping.items():
        uid = str(uid)
        rec = grp.get(uid)
        if rec is None:
            grp[uid] = {"n": (name or "عضو")[:40], "t": 0}
            added += 1
        elif not rec.get("n") and name:
            rec["n"] = name[:40]
    if added:
        ACTIVITY_STATE["dirty"] = True
    return added


# الإعدادات الافتراضية للميزات الجديدة (تُدمج تلقائياً مع أي بيانات قديمة دون التأثير عليها)
# ملاحظة: مفتاحا notify_join_leave و group_welcome يخصّان المالك (إشعارات إضافة/إخراج البوت) ويبقيان عامّين.
DEFAULT_SETTINGS = {
    "notify_join_leave": True,    # إشعار المطور عند إضافة/إخراج البوت من أي مجموعة
    "group_welcome": True,        # رسالة ترحيب وتعليمات داخل المجموعة عند إضافة البوت
    "clean_service": False,       # حذف رسائل انضمام/مغادرة الأعضاء
    "strikes_enabled": False,     # نظام المخالفات والكتم التلقائي
    "strikes_limit": 3,           # عدد المخالفات قبل الكتم
    "strikes_minutes": 10,        # مدة الكتم التلقائي بالدقائق
    "block_whispers": True,       # منع الهمسات (الرسائل المرسلة عبر بوتات إنلاين خارجية) حتى من المشرفين
    "block_premium_stickers": True  # حذف الملصقات المتحركة/الفيديو الشبيه بالملصق من أصحاب الحسابات المميزة
}

# الإعدادات التي أصبحت مستقلة لكل مجموعة (تُخزَّن داخل group_settings[group_id]["settings"])
GROUP_SETTINGS_DEFAULTS = {
    "clean_service": False,
    "strikes_enabled": False,
    "strikes_limit": 3,
    "strikes_minutes": 10,
    "block_whispers": True,
    "block_premium_stickers": True
}
# الإعدادات العامة الخاصة بالمالك فقط (إشعارات إضافة/إخراج البوت)
GLOBAL_SETTINGS_KEYS = ("notify_join_leave", "group_welcome")

# أوامر مسح الرسائل الافتراضية (يمكن للمشرف إضافة أوامر أخرى من لوحة التحكم)
# الصيغة: <الأمر> <العدد>  مثال: مسح 100  أو  بوت امسح 100
DEFAULT_PURGE_COMMANDS = ["مسح", "امسح", "بوت مسح", "بوت امسح"]

# أقصى عدد رسائل يمكن مسحه في أمر واحد
PURGE_MAX_COUNT = 5000

# === إعدادات التاغ الجماعي ===
TAG_BATCH_SIZE = 10          # عدد الأعضاء في كل رسالة
TAG_BATCH_DELAY = 2.5        # الفاصل بين كل رسالتين (ثوانٍ) لتفادي حدود تيليجرام
TAG_SEND_RETRIES = 5         # عدد محاولات إعادة الإرسال عند خطأ 429 (RetryAfter)
DEFAULT_TAG_MESSAGE = "📢 نداء لأعضاء المجموعة"
TAG_MESSAGE_MAX_LEN = 500
TAG_PENDING_TTL = 900        # مدة صلاحية قائمة الاختيار (ثوانٍ)
MTPROTO_FETCH_TIMEOUT = 120  # أقصى مدة لجلب الأعضاء عبر MTProto (ثوانٍ)

# (المفتاح، عدد الأيام، نص الزر)
TAG_PERIODS = [
    ("7", 7, "🕐 آخر 7 أيام"),
    ("20", 20, "📅 آخر 20 يوماً"),
    ("30", 30, "🗓️ آخر 30 يوماً"),
    ("60", 60, "📆 آخر 60 يوماً"),
]
TAG_PERIOD_DAYS = {"7": 7, "20": 20, "30": 30, "60": 60, "all": None, "everyone": None}
TAG_PERIOD_LABELS = {
    "7": "آخر 7 أيام (أسبوع)",
    "20": "آخر 20 يوماً",
    "30": "آخر 30 يوماً (شهر)",
    "60": "آخر 60 يوماً (شهران)",
    "all": "الجميع بدون استثناء",
    "everyone": "تاغ الكل (كل أعضاء المجموعة)",
}

# كلمات نداء التاغ الافتراضية (يمكن تغييرها من لوحة المشرفين ← إعدادات منادات التاغ)
DEFAULT_TAG_CALLS = ["طاق", "تاغ", "منشن"]
# مدة انتظار كتابة المشرف لرسالة التاغ بعد ندائه للبوت (ثوانٍ)
TAG_AWAIT_TTL = 120

# === نصوص ثابتة ===
DEVELOPER_USERNAME = "@Nabil1r"

NON_ADMIN_INFO_TEXT = (
    "🤖 **أهلاً بك في بوت مراقبة المجموعات الدراسية!**\n\n"
    "بوت حماية وإدارة احترافي، مُصمَّم ليكون **المشرف الذكي داخل مجموعات الدراسة**؛ "
    "يحافظ على جو المذاكرة الهادئ ويتصدى لكل ما يشتّت الأعضاء أو يسيء للمجموعة، ويعمل على مدار الساعة.\n\n"
    "🛡️ **الحماية التلقائية:**\n"
    "• حذف الإيموجيات غير المرغوب بها.\n"
    "• حذف الكلمات الممنوعة.\n"
    "• حظر الروابط (جميعها أو نطاقات محددة).\n"
    "• حذف الملصقات (الستيكرز) والصور المتحركة GIF.\n"
    "• منع الهمسات القادمة من البوتات الخارجية بشكل صارم.\n"
    "• حذف الملصقات المتحركة المرسلة من أصحاب الحسابات المميزة.\n"
    "• نظام مخالفات يكتم المكرِّر تلقائياً لمدة محددة.\n"
    "• تنظيف رسائل انضمام ومغادرة الأعضاء.\n\n"
    "🧹 **مسح الرسائل:** يستطيع مشرفو البوت (الذين هم مشرفون في المجموعة أيضاً) مسح آخر عدد محدد من الرسائل "
    "بكتابة أمر مثل: مسح 100 أو بوت امسح 100.\n\n"
    "🏷️ **التاغ الجماعي:** منشن أعضاء المجموعة حسب نشاطهم (آخر 7 / 20 / 30 / 60 يوماً أو الجميع) "
    "على دفعات من 10 أعضاء في كل رسالة، مع زر إلغاء فوري للمشرفين.\n\n"
    "🔇 **الوضع الصامت:** تفعيل لمدة مؤقتة جاهزة، أو بجدول يومي (من/إلى) مع رسالة توضيحية للأعضاء.\n\n"
    "🆘 **نداء الاستغاثة:** عند تكرار الأعضاء لكلمة النداء يُفعَّل الوضع الصامت تلقائياً "
    "حتى يصل المشرفون، ويمكن للمشرف إلغاؤه بضغطة زر.\n\n"
    "📢 **الاشتراك الإجباري:** لكل مجموعة قناتها المستقلة؛ يُحذف كلام غير المشترك ويُوجَّه له تنبيه "
    "**بمنشن باسمه** يعلمه أن الرسالة موجهة له، مع زر انضمام وزر تحقق فوري.\n\n"
    "⚖️ **أوامر الإشراف السريعة (بالرد على الرسالة):** حظر، كتم، إلغاء الحظر، إلغاء الكتم — دائماً أو لمدة محددة.\n\n"
    "📣 **الإذاعة:** إرسال إعلان واحد لكل المجموعات دفعة واحدة، أو لمجموعة محددة، أو للقنوات، أو لمستخدمي البوت، "
    "مع أزرار روابط ملونة، وخيار **تثبيت** الإعلان بعد إرساله.\n\n"
    "🔔 **تنبيه المطور:** يصل المطور إشعار فوري عند إضافة البوت إلى أي مجموعة أو إخراجه منها، "
    "ويتضمن حساب الشخص والمجموعة والرابط والوقت.\n\n"
    f"للحصول على هذه الميزات داخل مجموعتك، يرجى التواصل مع مطور البوت {DEVELOPER_USERNAME} "
    "كي يقوم بتفعيل البوت لك وإضافتك كمشرف."
)

NON_ADMIN_SPAM_TEXT = (
    "⚠️ **تنبيه:**\n"
    "هذا البوت غير مبرمج لاستقبال الرسائل، ورسائلك هذه **لا تصل إلى المطور نهائياً**، "
    "لذلك لن تحصل هنا على أي رد رسمي.\n\n"
    f"في حال احتجت لأي خدمة أو أردت تفعيل البوت داخل مجموعتك، يرجى التواصل مباشرة مع المطور: {DEVELOPER_USERNAME}\n\n"
    "شكراً لتفهمك 🙏"
)

NO_PERMISSION_TEXT = (
    "⛔ **ليس لديك صلاحية إدارة هذه المجموعة/القناة.**\n\n"
    "لا يمكنك تعديل إعدادات أو الإذاعة إلى مكان لست مشرفاً فيه. لم يتم تطبيق أي تغيير."
)


# === 1. إدارة قاعدة البيانات ===
def default_group_config():
    """الإعدادات المستقلة لكل مجموعة (القيم الافتراضية لأي مجموعة جديدة)."""
    return {
        "emojis": ["😂", "🤣", "💩"],
        "words": [],
        "banned_links": [],
        "block_all_links": False,
        "block_stickers": False,
        "block_animated_stickers": False,
        "silent_mode": {
            "enabled": False,
            "start_time": "22:00",
            "end_time": "07:00",
            "until_timestamp": 0,
            "custom_message": "🔇 المجموعة الآن في الوضع الصامت. الكتابة مقتصرة على المشرفين فقط."
        },
        "rescue_mode": {
            "enabled": False,
            "keyword": "بوت مراقبة",
            "threshold": 3,
            "duration_minutes": 30,
            "message": "⚠️ نداء الاستغاثة يدل على وجود مخالفة أو نزاع داخل المجموعة، الرجاء الانتظار حتى وصول المشرفين."
        },
        "settings": dict(GROUP_SETTINGS_DEFAULTS),
        "purge_commands": list(DEFAULT_PURGE_COMMANDS),
        "allowed_inline_bots": [],
        "tag_calls": list(DEFAULT_TAG_CALLS),
        "tag_require_mention": False
    }


def legacy_group_config(data, gid):
    """
    يبني إعدادات مجموعة من الإعدادات العامة القديمة (للترحيل الآمن):
    كل مجموعة موجودة تبدأ بنسخة من الإعدادات العامة الحالية حتى لا يتغير أي سلوك بعد التحديث.
    الوضع الصامت ونداء الاستغاثة كانا يعملان على «المجموعة المستهدفة» فقط، لذلك يبقى التفعيل
    على تلك المجموعة وحدها، وتحصل بقية المجموعات على نفس القيم لكن معطّلة.
    """
    cfg = default_group_config()
    for key in ("emojis", "words", "banned_links", "purge_commands", "allowed_inline_bots", "tag_calls"):
        if isinstance(data.get(key), list):
            cfg[key] = copy.deepcopy(data[key])
    for key in ("block_all_links", "block_stickers", "block_animated_stickers", "tag_require_mention"):
        if key in data:
            cfg[key] = bool(data[key])

    old_silent = data.get("silent_mode") or {}
    for key in cfg["silent_mode"]:
        if key in old_silent:
            cfg["silent_mode"][key] = copy.deepcopy(old_silent[key])
    if str(old_silent.get("target_group")) != str(gid):
        cfg["silent_mode"]["enabled"] = False
        cfg["silent_mode"]["until_timestamp"] = 0

    old_rescue = data.get("rescue_mode") or {}
    for key in cfg["rescue_mode"]:
        if key in old_rescue:
            cfg["rescue_mode"][key] = copy.deepcopy(old_rescue[key])
    if str(old_rescue.get("target_group")) != str(gid):
        cfg["rescue_mode"]["enabled"] = False

    old_settings = data.get("settings") or {}
    for key in GROUP_SETTINGS_DEFAULTS:
        if key in old_settings:
            cfg["settings"][key] = old_settings[key]
    return cfg


def migrate_group_settings(data):
    """ترحيل لمرة واحدة: ينسخ الإعدادات العامة الحالية كقيم ابتدائية لكل مجموعة موجودة (دون حذف أي بيانات قديمة)."""
    if data.get("group_settings_migrated"):
        return
    gs = data.setdefault("group_settings", {})
    for gid in list(data.get("groups", {}).keys()):
        if gid not in gs:
            gs[gid] = legacy_group_config(data, gid)
    data["group_settings_migrated"] = True


def ensure_group_cfg(data, gid):
    """يعيد إعدادات المجموعة (ينشئها بالقيم الافتراضية إن لم توجد، ويكمل أي مفاتيح ناقصة). التعديل عليها يتم داخل data نفسه."""
    gs = data.setdefault("group_settings", {})
    key = str(gid)
    cfg = gs.get(key)
    defaults = default_group_config()
    if not isinstance(cfg, dict):
        gs[key] = defaults
        return gs[key]
    for k, v in defaults.items():
        if k not in cfg:
            cfg[k] = v
        elif isinstance(v, dict):
            if not isinstance(cfg[k], dict):
                cfg[k] = v
            else:
                for sub_k, sub_v in v.items():
                    cfg[k].setdefault(sub_k, sub_v)
    return cfg


def default_data():
    return {
        "groups": {},
        # القنوات المسجّلة للإذاعة (المفتاح = معرّف القناة كنص)
        "channels": {},
        # كلمات نداء التاغ (قابلة للتغيير من لوحة المشرفين) + اشتراط منشن البوت قبل الكلمة
        # (قيم عامة قديمة؛ الإعدادات الفعلية أصبحت لكل مجموعة داخل group_settings)
        "tag_calls": list(DEFAULT_TAG_CALLS),
        "tag_require_mention": False,
        "users": [],
        "admins": list(INITIAL_ADMINS),
        "emojis": ["😂", "🤣", "💩"],
        "words": [],
        "banned_links": [],
        "block_all_links": False,
        "block_stickers": False,
        "block_animated_stickers": False,
        "silent_mode": {
            "enabled": False,
            "start_time": "22:00",
            "end_time": "07:00",
            "until_timestamp": 0,
            "custom_message": "🔇 المجموعة الآن في الوضع الصامت. الكتابة مقتصرة على المشرفين فقط.",
            "target_group": None
        },
        "rescue_mode": {
            "enabled": False,
            "target_group": None,
            "keyword": "بوت مراقبة",
            "threshold": 3,
            "duration_minutes": 30,
            "message": "⚠️ نداء الاستغاثة يدل على وجود مخالفة أو نزاع داخل المجموعة، الرجاء الانتظار حتى وصول المشرفين."
        },
        # إعدادات الاشتراك الإجباري: كل مجموعة (بالمعرّف كـ نص) لها إعداد مستقل خاص بها
        # المفتاح = group_id (str) → { channel_id, channel_title, channel_username, invite_link,
        #                              enabled, created_at, updated_at }
        "force_sub_groups": {},
        # تفاصيل المجموعات (من أضاف البوت ومتى + الرابط): المفتاح = group_id (str)
        "groups_info": {},
        # سجل المجموعات التي أُخرج منها البوت (آخر 50)
        "removed_groups": {},
        # إعدادات الميزات الجديدة
        "settings": dict(DEFAULT_SETTINGS),
        # أوامر مسح الرسائل (قابلة للتعديل من لوحة المشرفين)
        "purge_commands": list(DEFAULT_PURGE_COMMANDS),
        # بوتات الإنلاين المسموح لها بالإرسال رغم منع الهمسات (يوزرات بدون @ وبأحرف صغيرة)
        "allowed_inline_bots": [],
        # إعدادات مستقلة لكل مجموعة: المفتاح = group_id (str) → default_group_config()
        "group_settings": {},
        "group_settings_migrated": True
    }


def load_data():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)

                for admin in INITIAL_ADMINS:
                    if admin not in data.get("admins", []):
                        data.setdefault("admins", []).append(admin)

                data.setdefault("users", [])
                data.setdefault("groups", {})
                data.setdefault("channels", {})
                data.setdefault("tag_calls", list(DEFAULT_TAG_CALLS))
                data.setdefault("tag_require_mention", False)
                data.setdefault("emojis", ["😂", "🤣", "💩"])
                data.setdefault("words", [])
                data.setdefault("banned_links", [])
                data.setdefault("block_all_links", False)
                data.setdefault("block_stickers", False)
                data.setdefault("block_animated_stickers", False)

                data.setdefault("silent_mode", {})
                data["silent_mode"].setdefault("enabled", False)
                data["silent_mode"].setdefault("start_time", "22:00")
                data["silent_mode"].setdefault("end_time", "07:00")
                data["silent_mode"].setdefault("until_timestamp", 0)
                data["silent_mode"].setdefault(
                    "custom_message",
                    "🔇 المجموعة الآن في الوضع الصامت. الكتابة مقتصرة على المشرفين فقط."
                )
                data["silent_mode"].setdefault("target_group", None)

                data.setdefault("rescue_mode", {})
                data["rescue_mode"].setdefault("enabled", False)
                data["rescue_mode"].setdefault("target_group", None)
                data["rescue_mode"].setdefault("keyword", "بوت مراقبة")
                data["rescue_mode"].setdefault("threshold", 3)
                data["rescue_mode"].setdefault("duration_minutes", 30)
                data["rescue_mode"].setdefault(
                    "message",
                    "⚠️ نداء الاستغاثة يدل على وجود مخالفة أو نزاع داخل المجموعة، الرجاء الانتظار حتى وصول المشرفين."
                )

                # الاشتراك الإجباري - لا يؤثر على أي إعداد قديم
                data.setdefault("force_sub_groups", {})

                # الميزات الجديدة (تتبع المجموعات + الإعدادات)
                data.setdefault("groups_info", {})
                data.setdefault("removed_groups", {})
                data.setdefault("settings", {})
                for key, value in DEFAULT_SETTINGS.items():
                    data["settings"].setdefault(key, value)

                # أوامر المسح + بوتات الإنلاين المسموحة (تُضاف تلقائياً للبيانات القديمة)
                data.setdefault("purge_commands", list(DEFAULT_PURGE_COMMANDS))
                data.setdefault("allowed_inline_bots", [])

                # إعدادات كل مجموعة على حدة + الترحيل الآمن من الإعدادات العامة القديمة
                if not isinstance(data.get("group_settings"), dict):
                    data["group_settings"] = {}
                migrate_group_settings(data)

                return data
        except Exception:
            pass
    return default_data()


_DATA_LOCK = threading.RLock()


def save_data(data):
    """
    كتابة ذرّية لملف البيانات: كتابة نسخة مؤقتة كاملة ثم استبدال الملف الأصلي دفعة واحدة،
    مع قفل يمنع تداخل الكتابات المتزامنة (حماية من تلف الملف أو فقدان تعديلات).
    """
    with _DATA_LOCK:
        directory = os.path.dirname(os.path.abspath(DATA_FILE)) or "."
        os.makedirs(directory, exist_ok=True)
        tmp_path = f"{DATA_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, DATA_FILE)
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
    invalidate_tag_cfg()


def migrate_on_startup():
    """
    عند أول تشغيل بعد التحديث: ينسخ ملف البيانات القديم احتياطياً (مرة واحدة فقط) ثم يحفظ نسخة مُرحَّلة
    تحتوي إعدادات مستقلة لكل مجموعة. لا يُحذف أي من البيانات القديمة.
    """
    try:
        if os.path.exists(DATA_FILE):
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict) and not raw.get("group_settings_migrated"):
                if not os.path.exists(DATA_BACKUP_FILE):
                    shutil.copyfile(DATA_FILE, DATA_BACKUP_FILE)
                    logging.info("تم إنشاء نسخة احتياطية قبل ترحيل إعدادات المجموعات: %s", DATA_BACKUP_FILE)
        save_data(load_data())
    except Exception:
        logging.exception("فشل ترحيل إعدادات المجموعات عند بدء التشغيل")


def is_bot_admin(user_id):
    data = load_data()
    try:
        tenant.manager.ensure_initialized(data, INITIAL_ADMINS)
        tenant.manager.sync_legacy_admins(data)
        return tenant.manager.is_admin(user_id)
    except Exception:
        logging.exception("تعذّر فحص صلاحية المشرف عبر RBAC؛ استخدام القائمة القديمة مؤقتاً")
        return user_id in data.get("admins", [])


async def content_guard_authorize(user_id, gid, ctx=None):
    """وسيط صلاحية وحدة حماية المحتوى: يستخدم RBAC + المشرف الفعلي (ctx متاح عند الاتصال من تيليجرام)."""
    return await can_manage_group(ctx, user_id, gid)


async def content_guard_scoped_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    مدخل أزرار حماية المحتوى المرتبطة بمجموعة (G<id>|cg_...): يلغي أي انتظار نصي قديم
    ثم يفوّض التحقق من الصلاحية والتنفيذ إلى content_guard.callback.
    """
    query = getattr(update, "callback_query", None)
    if query and re.match(r"^G-?\d+\|cg_", query.data or ""):
        user_id = query.from_user.id
        WAITING_STATES[user_id] = None
        moderation.clear_pending(user_id)
    return await content_guard.callback(update, context)


def has_bot_permission(user_id, permission):
    try:
        data = load_data()
        tenant.manager.ensure_initialized(data, INITIAL_ADMINS)
        tenant.manager.sync_legacy_admins(data)
        return tenant.manager.has_permission(user_id, permission)
    except Exception:
        return False


def is_main_admin(user_id):
    """المشرف الرئيسي (المالك): الوحيد الذي يصل إلى كل المجموعات ويضيف مشرفين جدداً."""
    uid = None
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    if uid in INITIAL_ADMINS:
        return True
    try:
        data = load_data()
        tenant.manager.ensure_initialized(data, INITIAL_ADMINS)
        return tenant.manager.is_owner(uid)
    except Exception:
        return False


async def is_group_admin(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    if is_bot_admin(user_id):
        return True
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ['creator', 'administrator']
    except Exception:
        return False


async def is_real_group_admin(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    """
    يتحقق أن العضو مشرف فعلي (مالك/مشرف) داخل المجموعة نفسها.
    على عكس is_group_admin، لا يكتفي بكون العضو مشرفاً للبوت؛ يُستخدم في أوامر المسح
    التي تشترط أن يكون المنفّذ مشرفاً في البوت ومشرفاً في المجموعة معاً.
    """
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ['creator', 'administrator']
    except Exception:
        return False


async def can_manage_group(context: ContextTypes.DEFAULT_TYPE, user_id: int, chat_id, permission=None) -> bool:
    """
    فحص الصلاحية الإلزامي لأي إعداد/إذاعة على مجموعة أو قناة:
    • المشرف الرئيسي (المالك): مسموح له بكل شيء.
    • مشرف البوت العادي: يجب أن تكون المجموعة/القناة ضمن المجموعات المصرّح له بها في RBAC
      وأن يكون مشرفاً فعلياً فيها (فحص حي عبر getChatMember)، وأن يملك الصلاحية المطلوبة إن حُدّدت.
    • أي شخص آخر: مرفوض.
    """
    if is_main_admin(user_id):
        return True
    if not is_bot_admin(user_id):
        return False
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return False
    try:
        tenant.manager.ensure_initialized(load_data(), INITIAL_ADMINS)
        if not tenant.manager.is_group_granted(user_id, str(cid)):
            return False
        if permission and not tenant.manager.has_permission(user_id, permission):
            return False
    except Exception:
        return False
    return await is_real_group_admin(context, cid, user_id)


async def filter_manageable(context: ContextTypes.DEFAULT_TYPE, user_id: int, mapping):
    """
    يفلتر قاموساً {id: title} ويُبقي فقط ما يملك المستخدم صلاحية إدارته
    (RBAC + فحص حي لكل مجموعة/قناة). المشرف الرئيسي يرى الكل.
    """
    mapping = dict(mapping or {})
    if is_main_admin(user_id):
        return mapping
    if not is_bot_admin(user_id):
        return {}

    try:
        tenant.manager.ensure_initialized(load_data(), INITIAL_ADMINS)
        granted = tenant.manager.allowed_groups(user_id)
    except Exception:
        granted = set()
    if granted is not None:
        mapping = {g: t for g, t in mapping.items() if str(g) in granted}
    if not mapping:
        return {}

    sem = asyncio.Semaphore(10)

    async def check(gid):
        async with sem:
            try:
                return gid, await is_real_group_admin(context, int(gid), user_id)
            except Exception:
                return gid, False

    results = await asyncio.gather(*[check(g) for g in mapping])
    return {g: mapping[g] for g, ok in results if ok}


def register_group(chat_id, title):
    data = load_data()
    chat_id_str = str(chat_id)
    if chat_id_str not in data["groups"] or data["groups"][chat_id_str] != title:
        data["groups"][chat_id_str] = title
        ensure_group_cfg(data, chat_id_str)
        save_data(data)


def register_user(user_id):
    data = load_data()
    if user_id not in data.get("users", []):
        data.setdefault("users", []).append(user_id)
        save_data(data)


# === 2. سيرفر الويب ===
async def handle_ping(request):
    return web.Response(text="Bot is awake and running!")


async def start_web_server():
    app = web.Application()
    app.router.add_get('/', handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


# === 3. تحليل أزرار الروابط الملونة ===
def parse_button_markup(text):
    keyboard = []
    lines = text.strip().split("\n")

    style_map = {
        "green": "success",
        "blue": "primary",
        "red": "danger"
    }

    for line in lines:
        row = []
        btn_parts = line.split("|")
        for part in btn_parts:
            part_str = part.strip()
            if not part_str:
                continue

            btn_style = None
            style_match = re.search(r'(?:-\s*style:|\[)(green|blue|red)(?:\])?', part_str, re.IGNORECASE)
            if style_match:
                color_name = style_match.group(1).lower()
                btn_style = style_map.get(color_name)
                part_str = re.sub(r'\s*-\s*style:(green|blue|red)|\s*\[(green|blue|red)\]', '', part_str, flags=re.IGNORECASE).strip()

            if "-" in part_str:
                sub_parts = part_str.split("-", 1)
                title = sub_parts[0].strip()
                url = sub_parts[1].strip()

                if url.startswith("http://") or url.startswith("https://"):
                    btn_kwargs = {"text": title, "url": url}
                    if btn_style:
                        btn_kwargs["style"] = btn_style
                    row.append(InlineKeyboardButton(**btn_kwargs))

        if row:
            keyboard.append(row)

    return InlineKeyboardMarkup(keyboard) if keyboard else None


def escape_markdown(text):
    """
    يهرّب الرموز الخاصة بصيغة Markdown القديمة (legacy) حتى لا تتسبب عناوين القنوات/المجموعات
    (التي لا نتحكم بمحتواها) في كسر تنسيق الرسالة وفشل الإرسال بصمت.
    الرموز الخاصة في هذا الوضع: _ * ` [ ]
    """
    if not text:
        return text
    return re.sub(r'([_*`\[\]])', r'\\\1', str(text))


def h(text):
    """تهريب نص ليُستخدم داخل رسائل HTML بأمان."""
    return html_lib.escape(str(text if text is not None else ""))


def local_now_str():
    return datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M") + " (توقيت الجزائر)"


def user_mention_html(user_id, name):
    """منشن (تاغ) لعضو عبر معرّفه، يصله بإشعار حتى لو لم يكن لديه يوزر."""
    return f'<a href="tg://user?id={user_id}">{h(name)}</a>'


def user_details_html(user):
    """تفاصيل كاملة عن مستخدم (للإشعارات): الاسم بمنشن + اليوزر + المعرّف."""
    username = f"@{h(user.username)}" if getattr(user, "username", None) else "لا يوجد"
    return (
        f"   • الاسم: {user_mention_html(user.id, user.full_name)}\n"
        f"   • اليوزر: {username}\n"
        f"   • المعرّف: <code>{user.id}</code>"
    )


def user_contact_url(user):
    if getattr(user, "username", None):
        return f"https://t.me/{user.username}"
    return f"tg://user?id={user.id}"


def retry_wait_seconds(err):
    """يحوّل قيمة retry_after (int أو timedelta حسب إصدار المكتبة) إلى ثوانٍ."""
    wait = err.retry_after
    return wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)


async def safe_edit_text(message, text, reply_markup=None, parse_mode='Markdown'):
    """يحاول تعديل الرسالة بصيغة Markdown، وإذا فشل (لأي سبب) يعيد المحاولة كنص عادي بدل الفشل الصامت."""
    try:
        await message.edit_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
    except Exception:
        try:
            await message.edit_text(text, reply_markup=reply_markup)
        except Exception:
            logging.exception("فشل تعديل الرسالة (safe_edit_text)")


async def safe_reply_text(message, text, reply_markup=None, parse_mode='Markdown'):
    """يحاول الرد بصيغة Markdown، وإذا فشل (لأي سبب) يعيد المحاولة كنص عادي بدل الفشل الصامت."""
    try:
        await message.reply_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
    except Exception:
        try:
            await message.reply_text(text, reply_markup=reply_markup)
        except Exception:
            logging.exception("فشل إرسال الرد (safe_reply_text)")


def extract_forwarded_channel(message):
    """
    يحاول استخراج معلومات القناة (Chat) من رسالة مُعاد توجيهها (Forward).
    يدعم كلاً من:
    - الحقل الحديث forward_origin (Bot API 7.0+) عندما يكون النوع MessageOriginChannel.
    - الحقل القديم forward_from_chat (متوافقية رجعية مع نسخ أقدم).
    يعيد كائن Chat الخاص بالقناة إذا وُجد، أو None إذا لم تكن الرسالة توجيهاً صالحاً من قناة.
    """
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        chat = getattr(origin, "chat", None)
        if chat is not None and getattr(chat, "type", None) == "channel":
            return chat

    legacy_chat = getattr(message, "forward_from_chat", None)
    if legacy_chat is not None and getattr(legacy_chat, "type", None) == "channel":
        return legacy_chat

    return None


def member_is_subscribed(member):
    """يحدد هل العضو مشترك فعلاً في القناة (يعالج حالة restricted التي قد يكون صاحبها غادر)."""
    if member.status in ['left', 'kicked']:
        return False
    if member.status == 'restricted' and getattr(member, "is_member", True) is False:
        return False
    return True


# === 3.5 أدوات مسح الرسائل (ميزة جديدة) ===
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def normalize_text_spaces(text):
    """يوحّد المسافات (مسافة واحدة بين الكلمات) ويحذف الفراغات الزائدة."""
    return " ".join(str(text or "").strip().split())


def get_purge_commands(data):
    """يعيد قائمة أوامر المسح الحالية (أو الافتراضية إن كانت فارغة/تالفة). يقبل بيانات عامة أو إعدادات مجموعة."""
    cmds = data.get("purge_commands")
    if not isinstance(cmds, list) or not cmds:
        return list(DEFAULT_PURGE_COMMANDS)
    return [c for c in cmds if isinstance(c, str) and c.strip()]


def match_purge_command(text, commands):
    """
    يفحص هل النص بصيغة «<أمر مسح> <عدد>» مثل: مسح 100 أو بوت امسح 1000.
    يدعم الأرقام العربية الهندية (١٠٠). يعيد العدد (int) أو None إن لم يتطابق.
    الأوامر الأطول تُفحص أولاً حتى لا يتداخل «مسح» مع «بوت مسح».
    """
    if not text:
        return None
    clean = normalize_text_spaces(text).translate(_ARABIC_DIGITS)
    if not clean:
        return None
    for cmd in sorted(commands, key=len, reverse=True):
        norm_cmd = normalize_text_spaces(cmd)
        if not norm_cmd:
            continue
        m = re.match(r"^" + re.escape(norm_cmd) + r"\s+(\d{1,7})$", clean, re.IGNORECASE)
        if m:
            return int(m.group(1))
    return None


async def _delete_single_message(bot, chat_id, message_id, sem):
    """حذف رسالة واحدة (يُستخدم فقط كخطة بديلة إذا كانت نسخة المكتبة لا تدعم الحذف الجماعي)."""
    async with sem:
        for _ in range(2):
            try:
                await bot.delete_message(chat_id=chat_id, message_id=message_id)
                return True, None
            except RetryAfter as e:
                wait = e.retry_after
                wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
                await asyncio.sleep(wait + 1)
            except Exception as e:
                return False, e
        return False, None


async def delete_message_ids(context: ContextTypes.DEFAULT_TYPE, chat_id: int, ids):
    """
    يحذف قائمة معرّفات رسائل على دفعات (100 رسالة لكل طلب).
    الرسائل غير الموجودة أو التي لا يمكن حذفها تُتخطى بصمت (سلوك تيليجرام).
    يعيد (نجاح، أول_خطأ) حيث النجاح = False فقط عند وجود مشكلة صلاحيات حقيقية.
    """
    bot = context.bot
    use_bulk = hasattr(bot, "delete_messages")
    deleted_any = False
    first_error = None

    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]

        if use_bulk:
            for _ in range(3):
                try:
                    await bot.delete_messages(chat_id=chat_id, message_ids=chunk)
                    deleted_any = True
                    break
                except RetryAfter as e:
                    wait = e.retry_after
                    wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
                    await asyncio.sleep(wait + 1)
                except Exception as e:
                    if first_error is None:
                        first_error = e
                    break
        else:
            sem = asyncio.Semaphore(10)
            results = await asyncio.gather(*[_delete_single_message(bot, chat_id, mid, sem) for mid in chunk])
            for ok, err in results:
                if ok:
                    deleted_any = True
                elif err is not None and first_error is None:
                    first_error = err

        await asyncio.sleep(0.3)

    perm_error = False
    if first_error is not None:
        err_text = str(first_error).lower()
        perm_error = any(k in err_text for k in ("rights", "can't be deleted", "forbidden", "not enough", "admin"))
    return (deleted_any or not perm_error), first_error


# === 4. القوائم واللوحات ===
# ---------- نطاق المجموعة: كل زر داخل لوحة إعدادات مجموعة يحمل معرّفها بالشكل G<id>|<الإجراء> ----------
# أزرار لا تُربط بمجموعة (تعود للقائمة الرئيسية العامة)
UNSCOPED_CALLBACKS = {"main_menu"}

# الإجراءات التي تتطلب مجموعة محددة (إعدادات خاصة بكل مجموعة)
SCOPED_PREFIXES = (
    "manage_settings", "cfg_",
    "manage_inline_bots", "inline_bot_",
    "manage_purge", "purge_",
    "manage_tag_calls", "tcall_",
    "manage_silent", "toggle_silent", "silent_durations", "dur_", "set_silent_schedule", "edit_silent_msg",
    "manage_rescue", "rescue_",
    "manage_words", "add_word", "clear_words",
    "manage_emojis", "add_emoji", "clear_emojis",
    "manage_links", "toggle_block_all_links", "add_link", "clear_links",
    "manage_stickers", "toggle_block_stickers", "toggle_block_animated",
    "cg_menu", "cg_",
)

# الإجراءات التي تُفتح من القائمة الرئيسية: تبدأ بسؤال المشرف عن المجموعة المراد ضبطها
SCOPE_ENTRY_ACTIONS = {
    "manage_settings", "manage_silent", "manage_rescue", "manage_words", "manage_emojis",
    "manage_links", "manage_stickers", "manage_purge", "manage_tag_calls",
    "cg_menu",
}

# بادئات إجراءات الاشتراك الإجباري التي تحمل معرّف المجموعة في نهايتها (الأطول أولاً)
FS_GID_PREFIXES = (
    "fs_delete_confirm_", "fs_delete_", "fs_new_group_", "fs_manage_", "fs_toggle_",
    "fs_disable_", "fs_edit_channel_",
)


def is_scoped_action(action):
    return any(action.startswith(p) for p in SCOPED_PREFIXES)


def fs_gid_from_action(action):
    for prefix in FS_GID_PREFIXES:
        if action.startswith(prefix):
            return action[len(prefix):]
    return None


def scope_kb(markup, gid):
    """يُلحق معرّف المجموعة بكل أزرار callback في اللوحة (عدا الأزرار العامة مثل main_menu)."""
    if markup is None:
        return None
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for b in row:
            cb = getattr(b, "callback_data", None)
            if cb and cb not in UNSCOPED_CALLBACKS:
                new_row.append(InlineKeyboardButton(b.text, callback_data=f"G{gid}|{cb}"))
            else:
                new_row.append(b)
        rows.append(new_row)
    return InlineKeyboardMarkup(rows)


def group_header(data, gid):
    """سطر يوضّح اسم المجموعة التي تُضبط إعداداتها حالياً."""
    title = data.get("groups", {}).get(str(gid), f"#{gid}")
    return f"👥 **المجموعة:** {escape_markdown(title)}\n\n"


def get_main_admin_keyboard(is_main=True):
    keyboard = [
        [InlineKeyboardButton("📣 إذاعة (اختيار الهدف)", callback_data="bc_start")],
    ]
    if is_main:
        keyboard.append([InlineKeyboardButton("👤 إذاعة للمستخدمين (خاص)", callback_data="bc_users")])
    keyboard += [
        [InlineKeyboardButton("📊 الإحصائيات وسجل المجموعات", callback_data="show_stats")],
        [InlineKeyboardButton("🔇 إدارة الوضع الصامت", callback_data="manage_silent")],
        [InlineKeyboardButton("🆘 نداء الاستغاثة", callback_data="manage_rescue")],
        [InlineKeyboardButton("📢 الاشتراك الإجباري", callback_data="manage_force_sub")],
        [InlineKeyboardButton("🧹 أوامر مسح الرسائل", callback_data="manage_purge")],
        [InlineKeyboardButton("🏷️ إعدادات منادات التاغ", callback_data="manage_tag_calls")],
        [InlineKeyboardButton("⚙️ الإشعارات والحماية المتقدمة", callback_data="manage_settings")],
        [InlineKeyboardButton("📖 دليل أوامر الإشراف", callback_data="show_cmd_help")],
    ]
    if is_main:
        keyboard.append([InlineKeyboardButton("👥 إدارة المشرفين", callback_data="manage_admins")])
        keyboard.append([InlineKeyboardButton("👤 إضافة مشرف جديد", callback_data="add_admin")])
    keyboard += [
        [InlineKeyboardButton("⛔ الكلمات المحظورة (لكل مجموعة)", callback_data="manage_words"),
         InlineKeyboardButton("😀 الإيموجيات المحظورة", callback_data="manage_emojis")],
        [InlineKeyboardButton("🧠 مركز الكلمات الذكي (كشف متقدم)", callback_data="fw_menu")],
        [InlineKeyboardButton("🔗 الروابط المحظورة", callback_data="manage_links"),
         InlineKeyboardButton("🎭 الملصقات المتحركة", callback_data="manage_stickers")],
        [InlineKeyboardButton("🔞 حماية المجموعة من المحتوى الإباحي والعنيف", callback_data="cg_menu")]
    ]
    return InlineKeyboardMarkup(keyboard)


def get_silent_keyboard(cfg):
    silent_info = cfg.get("silent_mode", {})
    status = "🟢 مفعل" if silent_info.get("enabled") else "🔴 معطل"

    keyboard = [
        [InlineKeyboardButton(f"الحالة الحالية: {status}", callback_data="toggle_silent")],
        [InlineKeyboardButton("⏱️ وضع مدة مؤقتة جاهزة", callback_data="silent_durations")],
        [InlineKeyboardButton("⏰ ضبط توقيت يومي (من/إلى)", callback_data="set_silent_schedule")],
        [InlineKeyboardButton("✏️ تعديل الرسالة التوضيحية", callback_data="edit_silent_msg")],
        [InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(keyboard)


def get_durations_keyboard():
    keyboard = [
        [InlineKeyboardButton("5 دقائق", callback_data="dur_5"), InlineKeyboardButton("15 دقيقة", callback_data="dur_15"), InlineKeyboardButton("20 دقيقة", callback_data="dur_20")],
        [InlineKeyboardButton("25 دقيقة", callback_data="dur_25"), InlineKeyboardButton("30 دقيقة", callback_data="dur_30"), InlineKeyboardButton("35 دقيقة", callback_data="dur_35")],
        [InlineKeyboardButton("40 دقيقة", callback_data="dur_40"), InlineKeyboardButton("45 دقيقة", callback_data="dur_45"), InlineKeyboardButton("ساعة واحدة", callback_data="dur_60")],
        [InlineKeyboardButton("ساعة ونصف", callback_data="dur_90"), InlineKeyboardButton("ساعتان", callback_data="dur_120")],
        [InlineKeyboardButton("🔙 رجوع للوضع الصامت", callback_data="manage_silent")]
    ]
    return InlineKeyboardMarkup(keyboard)


def get_buttons_decision_keyboard():
    keyboard = [
        [InlineKeyboardButton("➕ إضافة أزرار روابط", callback_data="btn_add_yes")],
        [InlineKeyboardButton("🚀 إرسال بدون أزرار", callback_data="btn_add_no")],
        [InlineKeyboardButton("❌ إلغاء الإذاعة", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(keyboard)


# ---------- الخطوة الأخيرة قبل الإذاعة: إرسال عادي أم إرسال مع تثبيت (ميزة جديدة) ----------
def get_send_choice_keyboard():
    keyboard = [
        [InlineKeyboardButton("📨 إرسال عادي", callback_data="bc_send_normal")],
        [InlineKeyboardButton("📌 إرسال مع تثبيت الرسالة", callback_data="bc_send_pin")],
        [InlineKeyboardButton("❌ إلغاء الإذاعة", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(keyboard)


def get_send_choice_text(bc_type, target_desc=None):
    if bc_type == "users":
        pin_note = (
            "📌 **مع التثبيت:** تُثبَّت الرسالة داخل محادثة كل مستخدم مع البوت "
            "(قد يظهر للمستخدم إشعار «تم تثبيت رسالة»)."
        )
    elif bc_type == "channels":
        pin_note = (
            "📌 **مع التثبيت:** تُثبَّت الرسالة في كل قناة. يتطلب ذلك أن يملك البوت صلاحية "
            "تعديل الرسائل في القناة، وإلا تُرسل الرسالة عادية ويظهر ذلك في التقرير."
        )
    else:
        pin_note = (
            "📌 **مع التثبيت:** تُثبَّت الرسالة في كل مجموعة. يتطلب ذلك أن يملك البوت صلاحية "
            "«تثبيت الرسائل»، وإلا تُرسل الرسالة عادية ويظهر ذلك في التقرير."
        )
    target_line = f"🎯 **الهدف:** {escape_markdown(target_desc)}\n\n" if target_desc else ""
    return (
        f"{target_line}"
        "📮 **الخطوة الأخيرة: كيف تريد إرسال الإذاعة؟**\n\n"
        "📨 **إرسال عادي:** تصل الرسالة دون تثبيت.\n\n"
        f"{pin_note}"
    )


async def show_send_choice(message, user_id, reply_markup, as_new=False):
    """
    يعرض سؤال «إرسال عادي / إرسال مع تثبيت» ويحفظ لوحة الأزرار (إن وُجدت) إلى حين الضغط.
    as_new=True → يرسل السؤال كرسالة جديدة (بعد استلام تنسيق الأزرار)، وإلا يعدّل الرسالة الحالية.
    """
    data_bc = TEMP_BROADCAST.get(user_id)
    if not data_bc:
        text = "❌ حدث خطأ، أعد المحاولة من القائمة الرئيسية."
        if as_new:
            await message.reply_text(text, reply_markup=get_back_keyboard())
        else:
            await message.edit_text(text, reply_markup=get_back_keyboard())
        return

    data_bc["markup"] = reply_markup
    WAITING_STATES[user_id] = "ask_send_choice"
    text = get_send_choice_text(data_bc.get("type", ""), data_bc.get("target_desc"))
    if as_new:
        await safe_reply_text(message, text, reply_markup=get_send_choice_keyboard())
    else:
        await safe_edit_text(message, text, reply_markup=get_send_choice_keyboard())


def get_back_keyboard(target="main_menu"):
    keyboard = [[InlineKeyboardButton("🔙 رجوع", callback_data=target)]]
    return InlineKeyboardMarkup(keyboard)


def get_groups_selection_keyboard(bot_data, callback_prefix, back_target="main_menu"):
    """لوحة اختيار مجموعة من بين المجموعات المسجلة، تُستخدم لتحديد مجموعة مستهدفة."""
    groups = bot_data.get("groups", {})
    keyboard = []
    for g_id, g_title in groups.items():
        keyboard.append([InlineKeyboardButton(f"👥 {g_title}", callback_data=f"{callback_prefix}{g_id}")])
    keyboard.append([InlineKeyboardButton("🔙 رجوع", callback_data=back_target)])
    return InlineKeyboardMarkup(keyboard)


def get_group_chooser_keyboard(groups, action):
    """لوحة اختيار المجموعة المراد ضبط إعداداتها (تعرض فقط المجموعات التي يديرها المشرف فعلاً)."""
    keyboard = []
    for g_id, g_title in groups.items():
        keyboard.append([InlineKeyboardButton(f"👥 {g_title}", callback_data=f"G{g_id}|{action}")])
    keyboard.append([InlineKeyboardButton("🔙 رجوع", callback_data="main_menu")])
    return InlineKeyboardMarkup(keyboard)


def get_rescue_keyboard(cfg):
    r = cfg.get("rescue_mode", {})
    status = "🟢 مفعل" if r.get("enabled") else "🔴 معطل"

    keyboard = [
        [InlineKeyboardButton(f"الحالة الحالية: {status}", callback_data="rescue_toggle")],
        [InlineKeyboardButton(f"🗣️ كلمة النداء: {r.get('keyword')}", callback_data="rescue_set_keyword")],
        [InlineKeyboardButton(f"🔢 عدد النداءات: {r.get('threshold')}", callback_data="rescue_set_threshold")],
        [InlineKeyboardButton(f"⏱️ مدة الصمت: {r.get('duration_minutes')} دقيقة", callback_data="rescue_set_duration")],
        [InlineKeyboardButton("✏️ تعديل رسالة النداء", callback_data="rescue_set_message")],
        [InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(keyboard)


def get_links_keyboard(cfg):
    status = "🟢 مفعل" if cfg.get("block_all_links") else "🔴 معطل"
    keyboard = [
        [InlineKeyboardButton(f"حظر جميع الروابط: {status}", callback_data="toggle_block_all_links")],
        [InlineKeyboardButton("➕ إضافة رابط/نطاق محظور", callback_data="add_link"),
         InlineKeyboardButton("🗑️ مسح الكل", callback_data="clear_links")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(keyboard)


def get_stickers_keyboard(cfg):
    status_all = "🟢 مفعل" if cfg.get("block_stickers") else "🔴 معطل"
    status_anim = "🟢 مفعل" if cfg.get("block_animated_stickers") else "🔴 معطل"
    keyboard = [
        [InlineKeyboardButton(f"حظر جميع الملصقات: {status_all}", callback_data="toggle_block_stickers")],
        [InlineKeyboardButton(f"حظر الملصقات المتحركة و GIF: {status_anim}", callback_data="toggle_block_animated")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(keyboard)


# ---------- لوحة الإشعارات والحماية المتقدمة (ميزة جديدة) ----------
def get_settings_keyboard(data, cfg, is_main=True):
    s = cfg.get("settings", {})
    gl = data.get("settings", {})

    def st(key):
        return "🟢" if s.get(key) else "🔴"

    def st_global(key):
        return "🟢" if gl.get(key) else "🔴"

    allowed_count = len(cfg.get("allowed_inline_bots", []))

    keyboard = []
    # إشعارات إضافة/إخراج البوت ورسالة الترحيب تخص المالك (تحدث قبل أن تُضبط أي مجموعة) فتظهر له وحده
    if is_main:
        keyboard.append([InlineKeyboardButton(f"{st_global('notify_join_leave')} إشعاري عند إضافة/إخراج البوت", callback_data="cfg_toggle_notify_join_leave")])
        keyboard.append([InlineKeyboardButton(f"{st_global('group_welcome')} رسالة ترحيب وتعليمات عند الإضافة", callback_data="cfg_toggle_group_welcome")])
    keyboard += [
        [InlineKeyboardButton(f"{st('clean_service')} حذف رسائل الانضمام والمغادرة", callback_data="cfg_toggle_clean_service")],
        [InlineKeyboardButton(f"{st('strikes_enabled')} نظام المخالفات والكتم التلقائي", callback_data="cfg_toggle_strikes_enabled")],
        [InlineKeyboardButton(f"🔢 عدد المخالفات قبل الكتم: {s.get('strikes_limit')}", callback_data="cfg_strikes_limit")],
        [InlineKeyboardButton(f"⏱️ مدة الكتم التلقائي: {s.get('strikes_minutes')} دقيقة", callback_data="cfg_strikes_minutes")],
        [InlineKeyboardButton(f"{st('block_whispers')} 🤫 منع الهمسات (حتى من المشرفين)", callback_data="cfg_toggle_block_whispers")],
        [InlineKeyboardButton(f"🤖 بوتات الإنلاين المسموحة: {allowed_count}", callback_data="manage_inline_bots")],
        [InlineKeyboardButton(f"{st('block_premium_stickers')} 💎 منع الملصقات المتحركة من الحسابات المميزة", callback_data="cfg_toggle_block_premium_stickers")],
        [InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(keyboard)


def get_settings_text(is_main=True):
    owner_part = ""
    if is_main:
        owner_part = (
            "• **إشعاري عند إضافة/إخراج البوت:** يصلك تنبيه فوري بحساب الشخص والمجموعة والرابط والوقت (عام للمالك).\n"
            "• **رسالة الترحيب:** تظهر مؤقتاً داخل المجموعة وتشرح الصلاحيات المطلوبة للبوت (عام للمالك).\n"
        )
    return (
        "⚙️ **الإشعارات والحماية المتقدمة**\n\n"
        f"{owner_part}"
        "• **حذف رسائل الانضمام والمغادرة:** يبقي المجموعة نظيفة.\n"
        "• **نظام المخالفات:** من يكرر مخالفة الفلاتر خلال ساعة يُكتم تلقائياً للمدة المحددة.\n"
        "• **منع الهمسات:** تُحذف فوراً أي رسالة مرسلة عبر بوت إنلاين خارجي (الهمسات) حتى لو كان مرسلها مشرفاً، "
        "مع تنبيه صارم مختصر.\n"
        "• **بوتات الإنلاين المسموحة:** استثناء بوتات معينة من المنع (مثل بوتات الصور أو GIF).\n"
        "• **منع الملصقات المتحركة من الحسابات المميزة:** يحذف الملصقات المتحركة وفيديو الستيكر "
        "وملصقات بريميوم المرسلة من أصحاب حسابات تيليجرام المميز (لا يشمل الفيديو العادي MP4)."
    )


# ---------- لوحة أوامر مسح الرسائل (ميزة جديدة) ----------
def get_purge_text(cfg):
    cmds = get_purge_commands(cfg)
    cmds_text = "\n".join(f"• `{c} 100`" for c in cmds)
    return (
        "🧹 **أوامر مسح الرسائل**\n\n"
        "يكتب المشرف الأمر داخل المجموعة بصيغة: **الأمر + العدد** فيُحذف آخر عدد من الرسائل "
        "(صور، فيديو، رسائل صوتية، نصوص... أي نوع) مع رسالة الأمر نفسها.\n\n"
        "🔐 **شرط التنفيذ:** أن يكون المُنفِّذ مشرفاً في البوت **ومشرفاً في المجموعة** معاً.\n\n"
        f"📌 **الأوامر الحالية (مثال بالعدد 100):**\n{cmds_text}\n\n"
        f"الحد الأقصى في الأمر الواحد: {PURGE_MAX_COUNT} رسالة.\n"
        "يمكنك إضافة أوامر جديدة أو حذف أي أمر بالأزرار أدناه."
    )


def get_purge_keyboard(cfg):
    cmds = get_purge_commands(cfg)
    keyboard = [[InlineKeyboardButton("➕ إضافة أمر مسح جديد", callback_data="purge_add")]]
    for i, c in enumerate(cmds):
        keyboard.append([InlineKeyboardButton(f"🗑️ حذف الأمر: {c}", callback_data=f"purge_del_{i}")])
    keyboard.append([InlineKeyboardButton("♻️ استعادة الأوامر الافتراضية", callback_data="purge_reset")])
    keyboard.append([InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="main_menu")])
    return InlineKeyboardMarkup(keyboard)


# ---------- لوحة بوتات الإنلاين المسموحة (ميزة جديدة) ----------
def get_inline_bots_text(cfg):
    bots = cfg.get("allowed_inline_bots", [])
    bots_text = "، ".join(f"@{b}" for b in bots) if bots else "لا توجد"
    return (
        "🤖 **بوتات الإنلاين المسموحة**\n\n"
        "عند تفعيل «منع الهمسات» تُحذف أي رسالة مرسلة عبر بوت إنلاين (تظهر بعبارة via @bot) "
        "حتى لو كان مرسلها مشرفاً، **إلا** البوتات المضافة في هذه القائمة.\n\n"
        f"القائمة الحالية:\n{bots_text}"
    )


def get_inline_bots_keyboard():
    keyboard = [
        [InlineKeyboardButton("➕ إضافة بوت مسموح", callback_data="inline_bot_add"),
         InlineKeyboardButton("🗑️ مسح الكل", callback_data="inline_bot_clear")],
        [InlineKeyboardButton("🔙 رجوع للإعدادات", callback_data="manage_settings")]
    ]
    return InlineKeyboardMarkup(keyboard)


# ---------- لوحات الاشتراك الإجباري (ميزة جديدة) ----------
def get_force_sub_list_keyboard(data, allowed=None):
    """allowed: مجموعة معرّفات مسموح عرضها (None = الكل، للمشرف الرئيسي)."""
    fs_groups = data.get("force_sub_groups", {})
    groups = data.get("groups", {})
    keyboard = []
    for gid, cfg in fs_groups.items():
        if allowed is not None and gid not in allowed:
            continue
        gname = groups.get(gid, f"مجموعة #{gid}")
        status_icon = "🟢" if cfg.get("enabled") else "🔴"
        keyboard.append([InlineKeyboardButton(f"{status_icon} {gname}", callback_data=f"fs_manage_{gid}")])
    keyboard.append([InlineKeyboardButton("➕ إضافة مجموعة جديدة", callback_data="fs_add_new")])
    keyboard.append([InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="main_menu")])
    return InlineKeyboardMarkup(keyboard)


def get_force_sub_new_group_keyboard(data, allowed=None):
    groups = data.get("groups", {})
    keyboard = []
    for gid, title in groups.items():
        if allowed is not None and gid not in allowed:
            continue
        keyboard.append([InlineKeyboardButton(f"👥 {title}", callback_data=f"fs_new_group_{gid}")])
    keyboard.append([InlineKeyboardButton("🔙 رجوع", callback_data="manage_force_sub")])
    return InlineKeyboardMarkup(keyboard)


def get_force_sub_manage_keyboard(gid, cfg):
    status = "🟢 مفعل" if cfg.get("enabled") else "🔴 معطل"
    keyboard = [
        [InlineKeyboardButton(f"الحالة: {status} (اضغط للتبديل)", callback_data=f"fs_toggle_{gid}")],
    ]
    # زر واضح ومباشر لإلغاء (تعطيل) الاشتراك الإجباري لهذه المجموعة تحديداً، بدون حذف الإعدادات المحفوظة
    if cfg.get("enabled"):
        keyboard.append([InlineKeyboardButton("❌ إلغاء الاشتراك الإجباري لهذه المجموعة", callback_data=f"fs_disable_{gid}")])
    keyboard.append([InlineKeyboardButton("✏️ تعديل/تغيير القناة", callback_data=f"fs_edit_channel_{gid}")])
    keyboard.append([InlineKeyboardButton("🗑️ حذف الإعداد نهائياً", callback_data=f"fs_delete_{gid}")])
    keyboard.append([InlineKeyboardButton("🔙 رجوع لقائمة الاشتراك الإجباري", callback_data="manage_force_sub")])
    return InlineKeyboardMarkup(keyboard)


def get_force_sub_delete_confirm_keyboard(gid):
    keyboard = [
        [InlineKeyboardButton("✅ نعم، احذف الإعداد", callback_data=f"fs_delete_confirm_{gid}")],
        [InlineKeyboardButton("❌ إلغاء", callback_data=f"fs_manage_{gid}")]
    ]
    return InlineKeyboardMarkup(keyboard)


def format_force_sub_info(gid, cfg, groups):
    # تهريب أسماء المجموعة والقناة لأنها نصوص خارجة عن تحكمنا وقد تحتوي رموز Markdown خاصة
    # (كانت هذه هي السبب في فشل الرد بصمت عندما يحتوي اسم القناة على رمز مثل _ أو * أو `)
    gname = escape_markdown(groups.get(gid, f"مجموعة #{gid}"))
    channel_display = escape_markdown(cfg.get("channel_title") or "غير معروف")
    username = cfg.get("channel_username")
    if username:
        channel_display += f" (@{escape_markdown(username)})"
    return (
        "📢 **إعدادات الاشتراك الإجباري**\n\n"
        f"• المجموعة: {gname}\n"
        f"• القناة: {channel_display}\n"
        f"• الحالة: {'🟢 مفعل' if cfg.get('enabled') else '🔴 معطل'}\n"
        f"• تاريخ الإنشاء: {cfg.get('created_at', '-')}\n"
        f"• آخر تعديل: {cfg.get('updated_at', '-')}"
    )


def build_force_sub_join_keyboard(cfg, target_user_id=None):
    """
    يبني لوحة (زر الانضمام للقناة + زر إعادة التحقق) لعرضها للعضو غير المشترك.
    زر التحقق مرتبط بمعرّف العضو المستهدف حتى لا يستطيع غيره الضغط عليه وحذف الرسالة.
    """
    url = None
    if cfg.get("channel_username"):
        url = f"https://t.me/{cfg['channel_username']}"
    elif cfg.get("invite_link"):
        url = cfg["invite_link"]

    buttons = []
    if url:
        buttons.append([InlineKeyboardButton("📢 الانضمام إلى القناة", url=url)])
    recheck_data = f"fs_recheck_{target_user_id}" if target_user_id else "fs_recheck"
    buttons.append([InlineKeyboardButton("✅ تحقق مرة أخرى", callback_data=recheck_data)])
    return InlineKeyboardMarkup(buttons)


# ---------- الإحصائيات وسجل المجموعات (ميزة جديدة) ----------
def build_stats_html(data, allowed=None):
    """allowed: مجموعة معرّفات المجموعات المسموح عرضها (None = المشرف الرئيسي يرى كل شيء)."""
    all_groups = data.get("groups", {})
    groups = all_groups if allowed is None else {g: t for g, t in all_groups.items() if g in allowed}
    info = data.get("groups_info", {})
    removed = data.get("removed_groups", {})
    fs_active = sum(1 for c in data.get("force_sub_groups", {}).values() if c.get("enabled"))

    if allowed is None:
        lines = [
            "📊 <b>الإحصائيات وسجل المجموعات</b>",
            "",
            f"• المجموعات النشطة: <b>{len(groups)}</b>",
            f"• القنوات المسجّلة للإذاعة: <b>{len(data.get('channels', {}))}</b>",
            f"• مستخدمو البوت (الخاص): <b>{len(data.get('users', []))}</b>",
            f"• مشرفو البوت: <b>{len(data.get('admins', []))}</b>",
            f"• مجموعات الاشتراك الإجباري المفعّل: <b>{fs_active}</b>",
            "",
            "👥 <b>المجموعات:</b>",
        ]
    else:
        lines = [
            "📊 <b>الإحصائيات وسجل المجموعات</b>",
            "",
            f"• المجموعات التي تديرها: <b>{len(groups)}</b>",
            "",
            "👥 <b>المجموعات:</b>",
        ]

    total_len = sum(len(x) for x in lines)
    shown = 0
    for i, (gid, title) in enumerate(groups.items(), 1):
        inf = info.get(gid)
        entry = f"{i}. {h(title)}"
        if inf:
            adder = user_mention_html(inf.get("added_by_id"), inf.get("added_by_name", "غير معروف"))
            if inf.get("added_by_username"):
                adder += f" (@{h(inf['added_by_username'])})"
            entry += f"\n   ↳ أضافه: {adder} • {h(inf.get('added_at', '-'))}"
            if inf.get("link"):
                entry += f' • <a href="{h(inf["link"])}">رابط المجموعة</a>'
        else:
            entry += "\n   ↳ <i>مصدر الإضافة غير مسجّل (أُضيف قبل تفعيل التتبع)</i>"
        if total_len + len(entry) > 3300:
            break
        lines.append(entry)
        total_len += len(entry)
        shown += 1

    if shown < len(groups):
        lines.append(f"… و {len(groups) - shown} مجموعة أخرى.")

    if removed and allowed is None:
        lines.append("")
        lines.append("🚪 <b>آخر المجموعات التي أُخرج منها البوت:</b>")
        for gid, r in list(removed.items())[-5:]:
            entry = f"• {h(r.get('title', gid))} — {h(r.get('removed_at', '-'))}"
            if r.get("removed_by_name"):
                entry += f" — بواسطة {h(r['removed_by_name'])}"
            if total_len + len(entry) > 3900:
                break
            lines.append(entry)
            total_len += len(entry)

    return "\n".join(lines)


async def send_non_admin_response(update: Update):
    """رسالة تعريفية لغير المشرفين في أول رسالة، ثم رسالة توضح أن الرسائل لا تصل للمطور بعد ذلك."""
    user_id = update.effective_user.id
    count = PRIVATE_MSG_TRACK.get(user_id, 0) + 1
    PRIVATE_MSG_TRACK[user_id] = count

    if count <= 1:
        await safe_reply_text(update.message, NON_ADMIN_INFO_TEXT)
    else:
        await safe_reply_text(update.message, NON_ADMIN_SPAM_TEXT)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    register_user(user_id)
    if is_bot_admin(user_id):
        WAITING_STATES[user_id] = None
        CURRENT_GROUP.pop(user_id, None)
        moderation.clear_pending(user_id)
        await update.message.reply_text(
            "أهلاً بك يا أدمن في لوحة التحكم الإدارية! 🛠️\nاختر من الأزرار أدناه للتحكم بالبوت:",
            reply_markup=get_main_admin_keyboard(is_main_admin(user_id))
        )
    else:
        await send_non_admin_response(update)


# === 4.5 تتبع إضافة/إخراج البوت من المجموعات (ميزة جديدة) ===
def _in_chat(chat_member):
    """هل العضو (البوت هنا) موجود فعلاً داخل الدردشة؟"""
    if chat_member.status in ("member", "administrator", "creator"):
        return True
    if chat_member.status == "restricted":
        return bool(getattr(chat_member, "is_member", True))
    return False


async def notify_admins(context: ContextTypes.DEFAULT_TYPE, text, keyboard=None):
    """يرسل إشعاراً لكل مشرفي البوت (بصيغة HTML)."""
    data = load_data()
    for admin_id in data.get("admins", []):
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=text,
                parse_mode='HTML',
                reply_markup=keyboard,
                disable_web_page_preview=True
            )
        except Exception:
            # قد يكون المشرف لم يبدأ البوت بعد أو حظره؛ لا نوقف الإشعار لبقية المشرفين
            pass


async def get_group_link(context: ContextTypes.DEFAULT_TYPE, chat, stored_link=None):
    """
    يحاول جلب رابط المجموعة دون إتلاف أي رابط قائم:
    1) اليوزر العام  2) رابط محفوظ سابقاً  3) رابط الدعوة الأساسي إن كان البوت مشرفاً
    4) إنشاء رابط دعوة إضافي (لا يُلغي الروابط الحالية) إن كانت لديه الصلاحية.
    """
    if getattr(chat, "username", None):
        return f"https://t.me/{chat.username}"
    if stored_link:
        return stored_link
    try:
        full = await context.bot.get_chat(chat.id)
        if getattr(full, "username", None):
            return f"https://t.me/{full.username}"
        if getattr(full, "invite_link", None):
            return full.invite_link
    except Exception:
        pass
    try:
        invite = await context.bot.create_chat_invite_link(chat.id, name="BotOwner")
        return invite.invite_link
    except Exception:
        return None


async def send_group_welcome(context: ContextTypes.DEFAULT_TYPE, chat, is_admin):
    if is_admin:
        text = (
            "🛡️ شكراً لإضافتي! تم تفعيل البوت كمشرف ✅\n"
            f"لتفعيل ميزات الحماية الكاملة داخل المجموعة تواصل مع المطور {DEVELOPER_USERNAME}."
        )
    else:
        text = (
            "🛡️ شكراً لإضافتي إلى المجموعة!\n\n"
            "لأتمكن من حماية المجموعة يرجى رفعي إلى **مشرف** مع تفعيل الصلاحيات التالية:\n"
            "• حذف الرسائل\n"
            "• حظر المستخدمين\n"
            "• دعوة المستخدمين عبر رابط\n\n"
            f"ولتفعيل ميزات الحماية تواصل مع المطور {DEVELOPER_USERNAME}."
        )
    try:
        msg = await context.bot.send_message(chat_id=chat.id, text=text)
        asyncio.create_task(delete_after_delay(msg, 90))
    except Exception:
        pass


async def handle_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """يُستدعى عند أي تغيير في حالة البوت داخل مجموعة/قناة: إضافة، إخراج، ترقية، تنزيل."""
    cmu = update.my_chat_member
    if not cmu:
        return

    chat = cmu.chat
    if chat.type == "private":
        return

    try:
        actor = cmu.from_user
        old_cm = cmu.old_chat_member
        new_cm = cmu.new_chat_member
        was_in = _in_chat(old_cm)
        now_in = _in_chat(new_cm)

        data = load_data()
        settings = data.get("settings", {})
        notify = settings.get("notify_join_leave", True)
        gid = str(chat.id)
        is_group = chat.type in ("group", "supergroup")
        kind = "مجموعة" if is_group else "قناة"
        title = chat.title or "بدون اسم"

        # ---------- 1) تمت إضافة البوت ----------
        if now_in and not was_in:
            stored = data["groups_info"].get(gid, {})
            link = await get_group_link(context, chat, stored.get("link"))
            try:
                members_count = await context.bot.get_chat_member_count(chat.id)
            except Exception:
                members_count = "غير متاح"

            now_time = local_now_str()
            if is_group:
                data["groups"][gid] = title
                data["groups_info"][gid] = {
                    "title": title,
                    "chat_type": chat.type,
                    "added_by_id": actor.id,
                    "added_by_name": actor.full_name,
                    "added_by_username": actor.username,
                    "added_at": now_time,
                    "link": link
                }
                data["removed_groups"].pop(gid, None)
                # إعدادات مستقلة لهذه المجموعة (تبقى محفوظة إن كانت موجودة من قبل)
                ensure_group_cfg(data, gid)
                save_data(data)
            elif chat.type == "channel":
                # تسجيل القناة ضمن قائمة وجهات «إذاعة للقنوات»
                data.setdefault("channels", {})[gid] = title
                save_data(data)

            bot_is_admin = new_cm.status == "administrator"

            if notify:
                if link:
                    link_html = '<a href="' + h(link) + '">فتح ' + kind + '</a>'
                else:
                    link_html = 'غير متاح (خاصة والبوت ليس مشرفاً)'
                text = (
                    f"✅ <b>تمت إضافة البوت إلى {kind} جديدة!</b>\n\n"
                    f"📛 <b>الاسم:</b> {h(title)}\n"
                    f"🆔 <b>المعرّف:</b> <code>{chat.id}</code>\n"
                    f"🔗 <b>الرابط:</b> {link_html}\n"
                    f"👥 <b>عدد الأعضاء:</b> {members_count}\n"
                    f"🤖 <b>حالة البوت:</b> {'مشرف ✅' if bot_is_admin else 'عضو عادي ⚠️ (لن يعمل الحذف قبل ترقيته)'}\n\n"
                    f"👤 <b>الشخص الذي أضافه:</b>\n{user_details_html(actor)}\n\n"
                    f"🕒 <b>الوقت:</b> {h(now_time)}"
                )
                rows = [[InlineKeyboardButton("👤 التواصل مع الشخص", url=user_contact_url(actor))]]
                if link:
                    rows.append([InlineKeyboardButton(f"🔗 فتح {kind}", url=link)])
                rows.append([InlineKeyboardButton(f"🚪 إخراج البوت من هذه {kind}", callback_data=f"leave_ask_{chat.id}")])
                await notify_admins(context, text, InlineKeyboardMarkup(rows))

            if is_group and settings.get("group_welcome", True):
                await send_group_welcome(context, chat, bot_is_admin)
            return

        # ---------- 2) تم إخراج البوت ----------
        if was_in and not now_in:
            info = data["groups_info"].pop(gid, {})
            data["groups"].pop(gid, None)
            data.setdefault("channels", {}).pop(gid, None)
            RESCUE_TRACK.pop(chat.id, None)
            # سجل نشاط الأعضاء الخاص بهذه المجموعة لم يعد مطلوباً
            if MEMBER_ACTIVITY.pop(gid, None) is not None:
                ACTIVITY_STATE["dirty"] = True

            bot_left_by_self = actor.id == context.bot.id
            now_time = local_now_str()

            if is_group:
                data["removed_groups"][gid] = {
                    "title": title,
                    "removed_at": now_time,
                    "removed_by_id": actor.id,
                    "removed_by_name": actor.full_name,
                    "added_by_name": info.get("added_by_name"),
                    "link": info.get("link")
                }
                # نحتفظ بآخر 50 سجلاً فقط
                if len(data["removed_groups"]) > 50:
                    for old_key in list(data["removed_groups"].keys())[:-50]:
                        data["removed_groups"].pop(old_key, None)
            save_data(data)

            if notify:
                if bot_left_by_self:
                    who = "غادر البوت بأمر منك (من لوحة الإشعارات)"
                    who_block = ""
                else:
                    reason = "حظر البوت وطرده" if new_cm.status == "kicked" else "إخراج البوت (أو مغادرته)"
                    who = reason
                    who_block = f"\n\n👤 <b>الشخص الذي قام بذلك:</b>\n{user_details_html(actor)}"

                adder_block = ""
                if info.get("added_by_id"):
                    adder_name = user_mention_html(info["added_by_id"], info.get("added_by_name", "غير معروف"))
                    adder_block = f"\n\n➕ <b>كان قد أضافه:</b> {adder_name} بتاريخ {h(info.get('added_at', '-'))}"

                link = info.get("link") or (f"https://t.me/{chat.username}" if getattr(chat, "username", None) else None)
                if link:
                    link_html = '<a href="' + h(link) + '">فتح ' + kind + '</a>'
                else:
                    link_html = 'غير متاح'
                text = (
                    f"🚪 <b>تم إخراج البوت من {kind}!</b>\n\n"
                    f"📛 <b>الاسم:</b> {h(title)}\n"
                    f"🆔 <b>المعرّف:</b> <code>{chat.id}</code>\n"
                    f"🔗 <b>الرابط:</b> {link_html}\n"
                    f"📌 <b>السبب:</b> {who}"
                    f"{who_block}{adder_block}\n\n"
                    f"🕒 <b>الوقت:</b> {h(now_time)}"
                )
                rows = []
                if not bot_left_by_self:
                    rows.append([InlineKeyboardButton("👤 التواصل مع الشخص", url=user_contact_url(actor))])
                if link:
                    rows.append([InlineKeyboardButton(f"🔗 فتح {kind}", url=link)])
                await notify_admins(context, text, InlineKeyboardMarkup(rows) if rows else None)
            return

        # ---------- 3) تغيّرت صلاحيات البوت (ترقية/تنزيل) ----------
        if was_in and now_in and old_cm.status != new_cm.status and notify:
            if new_cm.status == "administrator":
                missing = []
                if not getattr(new_cm, "can_delete_messages", False):
                    missing.append("حذف الرسائل")
                if not getattr(new_cm, "can_restrict_members", False):
                    missing.append("حظر/كتم المستخدمين")
                if not getattr(new_cm, "can_invite_users", False):
                    missing.append("دعوة المستخدمين")
                warn = ("\n⚠️ <b>صلاحيات ناقصة:</b> " + "، ".join(missing)) if missing else "\n✅ جميع الصلاحيات الأساسية مفعّلة."
                text = (
                    f"⬆️ <b>تمت ترقية البوت إلى مشرف في {kind}</b>\n\n"
                    f"📛 {h(title)}\n🆔 <code>{chat.id}</code>\n"
                    f"👤 بواسطة: {user_mention_html(actor.id, actor.full_name)}"
                    f"{warn}\n\n🕒 {h(local_now_str())}"
                )
                await notify_admins(context, text)
            elif old_cm.status == "administrator":
                text = (
                    f"⬇️ <b>تم تنزيل البوت من الإشراف في {kind}</b>\n\n"
                    f"📛 {h(title)}\n🆔 <code>{chat.id}</code>\n"
                    f"👤 بواسطة: {user_mention_html(actor.id, actor.full_name)}\n"
                    "⚠️ لن يتمكن البوت من الحذف والإشراف حتى تتم ترقيته من جديد.\n\n"
                    f"🕒 {h(local_now_str())}"
                )
                await notify_admins(context, text)
    except Exception:
        logging.exception("خطأ أثناء معالجة تغيّر حالة البوت داخل مجموعة/قناة")


async def handle_chat_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    يرصد انضمام الأعضاء ومغادرتهم لتحديث سجل التاغ الجماعي (يصل هذا التحديث فقط إن كان البوت مشرفاً).
    الانضمام يسجّل العضو دون اعتباره نشاطاً كتابياً، والمغادرة تحذفه من السجل.
    """
    cm = update.chat_member
    if not cm:
        return
    try:
        chat = cm.chat
        if chat.type not in ("group", "supergroup"):
            return
        was_in = _in_chat(cm.old_chat_member)
        now_in = _in_chat(cm.new_chat_member)
        member_user = cm.new_chat_member.user
        if now_in and not was_in:
            record_activity(chat.id, member_user, is_message=False)
        elif was_in and not now_in:
            forget_member(chat.id, member_user.id)
    except Exception:
        logging.exception("خطأ أثناء تحديث سجل الأعضاء")


# === 4.55 منادات التاغ: كلمات النداء وإعداداتها (ميزة جديدة، مستقلة لكل مجموعة) ===
def get_tag_calls(data):
    """قائمة كلمات نداء التاغ الحالية (أو الافتراضية إن كانت فارغة/تالفة). تقبل بيانات عامة أو إعدادات مجموعة."""
    calls = data.get("tag_calls")
    if not isinstance(calls, list) or not calls:
        return list(DEFAULT_TAG_CALLS)
    return [c for c in calls if isinstance(c, str) and c.strip()]


def clean_tag_call(raw):
    """يتحقق من كلمة نداء جديدة ويعيدها منظّفة، أو None إن كانت غير صالحة."""
    cmd = normalize_text_spaces(raw)
    if not cmd or len(cmd) > 20:
        return None
    if cmd.startswith("/") or cmd.startswith("@") or cmd.isdigit():
        return None
    if re.search(r"[`*_\[\]<>]", cmd):
        return None
    return cmd


def invalidate_tag_cfg():
    TAG_CFG_CACHE["mtime"] = None


def get_tag_config(chat_id):
    """يعيد (كلمات النداء، هل يُشترط منشن البوت) لهذه المجموعة مع ذاكرة مؤقتة تتجدد عند تغيّر ملف البيانات."""
    try:
        mtime = os.path.getmtime(DATA_FILE)
    except OSError:
        mtime = None
    if mtime is None or mtime != TAG_CFG_CACHE["mtime"] or TAG_CFG_CACHE["data"] is None:
        TAG_CFG_CACHE["data"] = load_data()
        TAG_CFG_CACHE["mtime"] = mtime
    cfg = ensure_group_cfg(TAG_CFG_CACHE["data"], chat_id)
    return get_tag_calls(cfg), bool(cfg.get("tag_require_mention", False))


def match_tag_trigger(text, bot_username, calls, require_mention):
    """
    يفحص هل النص نداء للتاغ. يعيد None إن لم يكن نداءً، وإلا نص الرسالة المرفق بعد الكلمة (قد يكون "").
    الصيغ المقبولة (كلمة النداء = أي كلمة من القائمة، وتُغيَّر من اللوحة):
      • @يوزر_البوت كلمة_النداء [نص]
      • /كلمة_النداء[@البوت] [نص]
      • كلمة_النداء وحدها (إلا إذا فُعّل اشتراط منشن البوت)
      • الأوامر الثابتة: /tag  /tagall  /تاغ  /منشن
    """
    if not text:
        return None
    clean = text.strip()
    uname = (bot_username or "").lower()
    flags = re.IGNORECASE | re.DOTALL

    m = re.match(r"^/(?:tagall|tag|تاغ|منشن)(?:@(\w+))?(?:\s+(.*))?$", clean, flags)
    if m:
        addressed = (m.group(1) or "").lower()
        if addressed and addressed != uname:
            return None
        return (m.group(2) or "").strip()

    names = sorted({normalize_text_spaces(c) for c in calls if c and c.strip()}, key=len, reverse=True)
    for name in names:
        n = re.escape(name)
        m = re.match(r"^/" + n + r"(?:@(\w+))?(?:\s+(.*))?$", clean, flags)
        if m:
            addressed = (m.group(1) or "").lower()
            if addressed and addressed != uname:
                continue
            return (m.group(2) or "").strip()
        if uname:
            m = re.match(r"^@" + re.escape(uname) + r"\s+" + n + r"(?:\s+(.*))?$", clean, flags)
            if m:
                return (m.group(1) or "").strip()
        if not require_mention and re.match(r"^" + n + r"$", clean, flags):
            return ""
    return None


def match_tag_all_trigger(text, bot_username):
    """
    أمر «تاغ الكل» المباشر: /tageveryone أو /طاق_الكل (اختيارياً مع @يوزر_البوت ثم رسالة).
    يعيد None إن لم يكن الأمر، وإلا نص الرسالة المرفق (قد يكون "").
    """
    if not text:
        return None
    clean = text.strip()
    uname = (bot_username or "").lower()
    m = re.match(r"^/(?:tageveryone|طاق_الكل)(?:@(\w+))?(?:\s+(.*))?$", clean, re.IGNORECASE | re.DOTALL)
    if not m:
        return None
    addressed = (m.group(1) or "").lower()
    if addressed and addressed != uname:
        return None
    return (m.group(2) or "").strip()


def get_tag_calls_text(cfg, bot_username):
    calls = get_tag_calls(cfg)
    uname = bot_username or "BotUsername"
    example = calls[0]
    calls_text = "\n".join(f"• `{c}`" for c in calls)
    mention_status = "مفعّل 🟢" if cfg.get("tag_require_mention") else "معطّل 🔴"
    return (
        "🏷️ **إعدادات منادات التاغ**\n\n"
        "يستطيع أي مشرف (في البوت أو في المجموعة) مناداة البوت داخل المجموعة ليبدأ التاغ الجماعي "
        "بإحدى الصيغ التالية (مثال بالكلمة الأولى):\n\n"
        f"• `@{uname} {example}` : منشن يوزر البوت ثم كلمة النداء.\n"
        f"• `/{example}` : كلمة النداء بعد شرطة مائلة.\n"
        f"• `{example}` : كلمة النداء وحدها (تُعطَّل باشتراط المنشن).\n\n"
        "💡 يمكنك كتابة الرسالة بعد الكلمة مباشرة، أو تتركها فيسألك البوت عنها.\n\n"
        "🔄 **سير العمل داخل المجموعة:** النداء ← كتابة الرسالة ← اختيار الفئة "
        "(7 / 20 / 30 / 60 يوماً أو الجميع أو «🌐 تاغ الكل») ← زر «🏷️ طاق» ← زر «🛑 إلغاء التاغ» أثناء العمل.\n\n"
        "🌐 **تاغ الكل المباشر:** `/tageveryone` أو `/طاق_الكل` (لمشرفي المجموعة فقط) يبدأ تاغ كل الأعضاء مباشرة.\n\n"
        f"🔒 اشتراط منشن البوت قبل الكلمة: {mention_status}\n\n"
        f"📌 **كلمات النداء الحالية:**\n{calls_text}\n\n"
        "بالأزرار أدناه يمكنك تغيير اسم أي كلمة نداء أو حذفها أو إضافة كلمة جديدة."
    )


def get_tag_calls_keyboard(cfg):
    calls = get_tag_calls(cfg)
    rows = []
    for i, c in enumerate(calls):
        rows.append([
            InlineKeyboardButton(f"✏️ تغيير: {c}", callback_data=f"tcall_edit_{i}"),
            InlineKeyboardButton("🗑️ حذف", callback_data=f"tcall_del_{i}")
        ])
    rows.append([InlineKeyboardButton("➕ إضافة كلمة نداء", callback_data="tcall_add")])
    status = "🟢" if cfg.get("tag_require_mention") else "🔴"
    rows.append([InlineKeyboardButton(f"{status} اشتراط منشن البوت قبل الكلمة", callback_data="tcall_toggle_mention")])
    rows.append([InlineKeyboardButton("♻️ استعادة الافتراضي", callback_data="tcall_reset")])
    rows.append([InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="main_menu")])
    return InlineKeyboardMarkup(rows)


def find_tag_await_key(chat_id, message_id):
    for k, v in TAG_AWAIT.items():
        if k[0] == chat_id and v.get("prompt_id") == message_id:
            return k
    return None


# === 4.6 التاغ الجماعي على دفعات (ميزة جديدة) ===
async def fetch_group_admins(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """يجلب مشرفي المجموعة (غير البوتات) لتضمينهم في خيار «الجميع بدون استثناء»."""
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
        result = {}
        for a in admins:
            if getattr(a.user, "is_bot", False):
                continue
            result[str(a.user.id)] = (a.user.full_name or a.user.first_name or "عضو")[:40]
        return result
    except Exception:
        return {}


def select_tag_members(chat_id, days, admins_map):
    """
    يرجع قائمة (user_id, name) للأعضاء المراد منشنتهم، مرتبة من الأحدث نشاطاً إلى الأقدم.
    days=None → الجميع (كل من رصدهم البوت + مشرفو المجموعة)، وإلا من كتب خلال آخر days يوماً.
    """
    grp = MEMBER_ACTIVITY.get(str(chat_id), {})
    collected = {}
    if days is None:
        for uid, rec in grp.items():
            collected[uid] = (rec.get("t", 0), rec.get("n") or "عضو")
        for uid, name in (admins_map or {}).items():
            collected.setdefault(uid, (0, name))
    else:
        cutoff = time.time() - days * 86400
        for uid, rec in grp.items():
            if rec.get("t", 0) >= cutoff:
                collected[uid] = (rec.get("t", 0), rec.get("n") or "عضو")

    ordered = sorted(collected.items(), key=lambda kv: kv[1][0], reverse=True)
    result = []
    for uid, (_, name) in ordered:
        try:
            result.append((int(uid), name))
        except ValueError:
            continue
    return result


# ---------- «تاغ الكل»: جلب كل أعضاء المجموعة ----------
# واجهة Bot API لا تتيح للبوت جلب قائمة الأعضاء، لذلك تعتمد الميزة على طبقتين:
#  1) سجل الأعضاء الذي يبنيه البوت (من كتب / انضم / مشرفو المجموعة) — يعمل دائماً بدون أي إعداد إضافي.
#  2) (اختياري) مزامنة كاملة عبر MTProto باستخدام مكتبة Telethon بحساب البوت نفسه، فتُضاف إلى السجل
#     كل أعضاء المجموعة بمن فيهم الصامتون. تتطلب TG_API_ID و TG_API_HASH، وأن يكون البوت مشرفاً في المجموعة.
def mtproto_configured():
    return bool(TELETHON_AVAILABLE and TG_API_ID and TG_API_HASH and BOT_TOKEN)


async def get_mtproto_client():
    """ينشئ (مرة واحدة) عميل MTProto بحساب البوت. يعيد None عند عدم الإعداد أو الفشل (مع إعادة المحاولة بعد 10 دقائق)."""
    if not mtproto_configured():
        return None
    if MTPROTO["failed"] and time.time() - MTPROTO["failed"] < 600:
        return None

    client = MTPROTO["client"]
    try:
        if client is not None and client.is_connected():
            return client
    except Exception:
        pass

    if MTPROTO["lock"] is None:
        MTPROTO["lock"] = asyncio.Lock()
    async with MTPROTO["lock"]:
        client = MTPROTO["client"]
        try:
            if client is not None and client.is_connected():
                return client
        except Exception:
            pass
        try:
            client = TelegramClient(StringSession(), int(TG_API_ID), TG_API_HASH)
            await client.start(bot_token=BOT_TOKEN)
            MTPROTO["client"] = client
            MTPROTO["failed"] = False
            return client
        except Exception:
            logging.exception("تعذّر تشغيل عميل MTProto (تاغ الكل سيعتمد على سجل الأعضاء فقط)")
            MTPROTO["client"] = None
            MTPROTO["failed"] = time.time()
            return None


async def sync_members_via_mtproto(chat_id):
    """
    يزامن أعضاء المجموعة كاملة إلى سجل الأعضاء عبر MTProto.
    يعيد الحالة: "off" (غير مفعّل/غير مُعدّ) | "ok" (تمت المزامنة) | "failed" (فشلت، يُستخدم السجل الحالي).
    """
    if not mtproto_configured():
        return "off"
    client = await get_mtproto_client()
    if client is None:
        return "failed"

    async def _collect():
        members = {}
        async for u in client.iter_participants(int(chat_id)):
            if getattr(u, "bot", False) or getattr(u, "deleted", False):
                continue
            parts = [getattr(u, "first_name", None), getattr(u, "last_name", None)]
            name = " ".join(p for p in parts if p).strip() or getattr(u, "username", None) or "عضو"
            members[u.id] = name
        return members

    try:
        members = await asyncio.wait_for(_collect(), timeout=MTPROTO_FETCH_TIMEOUT)
        merge_members_into_registry(chat_id, members)
        return "ok"
    except Exception:
        logging.exception("فشلت مزامنة أعضاء المجموعة عبر MTProto")
        return "failed"


async def is_tag_all_allowed(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    """«تاغ الكل» لمشرفي هذه المجموعة فعلياً (فحص حي) أو للمشرف الرئيسي فقط."""
    if is_main_admin(user_id):
        return True
    return await is_real_group_admin(context, chat_id, user_id)


async def get_members_for_period(context: ContextTypes.DEFAULT_TYPE, chat_id: int, period_key, admins_map):
    """يعيد (قائمة الأعضاء، حالة مزامنة MTProto أو None). خيار everyone يزامن أولاً ثم يجمع كل المعروفين."""
    if period_key == "everyone":
        sync_state = await sync_members_via_mtproto(chat_id)
        fresh_admins = await fetch_group_admins(context, chat_id)
        merged_admins = dict(admins_map or {})
        merged_admins.update(fresh_admins)
        return select_tag_members(chat_id, None, merged_admins), sync_state
    return select_tag_members(chat_id, TAG_PERIOD_DAYS[period_key], admins_map), None


def format_tag_duration(batches):
    seconds = int(max(0, batches - 1) * TAG_BATCH_DELAY)
    if seconds < 60:
        return f"حوالي {max(seconds, 1)} ثانية"
    return f"حوالي {math.ceil(seconds / 60)} دقيقة"


def build_tag_menu_text(custom_text):
    return (
        "🏷️ <b>التاغ الجماعي</b>\n\n"
        f"📝 <b>الرسالة المرفقة مع كل دفعة:</b>\n{h(custom_text)}\n\n"
        "اختر فئة الأعضاء المراد منشنتهم حسب <b>آخر رسالة كتبوها</b> في المجموعة "
        f"(الرقم بين القوسين = عدد الأعضاء). يُمنشَن <b>{TAG_BATCH_SIZE}</b> أعضاء في كل رسالة.\n\n"
        "ℹ️ <i>تيليجرام لا تتيح للبوتات جلب قائمة الأعضاء كاملة، لذلك يشمل التاغ الأعضاء "
        "الذين رصدهم البوت داخل المجموعة.</i>"
    )


def get_tag_menu_keyboard(chat_id, admins_map):
    rows = []
    pair = []
    for key, days, label in TAG_PERIODS:
        count = len(select_tag_members(chat_id, days, admins_map))
        pair.append(InlineKeyboardButton(f"{label} ({count})", callback_data=f"tag_pick_{key}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    all_count = len(select_tag_members(chat_id, None, admins_map))
    rows.append([InlineKeyboardButton(f"👥 الجميع بدون استثناء ({all_count})", callback_data="tag_pick_all")])
    rows.append([InlineKeyboardButton(f"🌐 تاغ الكل — Tag All ({all_count}+)", callback_data="tag_pick_everyone")])
    rows.append([InlineKeyboardButton("❌ إغلاق", callback_data="tag_close")])
    return InlineKeyboardMarkup(rows)


def build_tag_confirm_text(period_key, members_count, custom_text, total=None, sync_state=None):
    batches = math.ceil(members_count / TAG_BATCH_SIZE)
    extra = ""
    if period_key == "everyone":
        if total:
            extra += f"📊 <b>التغطية:</b> {members_count} من أصل ≈{total} عضواً في المجموعة\n"
        if sync_state == "ok":
            extra += "✅ <i>تمت مزامنة قائمة الأعضاء كاملة عبر MTProto.</i>\n"
        elif sync_state == "failed":
            extra += "⚠️ <i>تعذّرت المزامنة عبر MTProto؛ اعتُمد سجل الأعضاء الذي رصده البوت.</i>\n"
        else:
            extra += (
                "ℹ️ <i>يعتمد هذا التاغ على الأعضاء الذين رصدهم البوت (كتابة/انضمام) ومشرفي المجموعة؛ "
                "قد لا يشمل الصامتين الذين لم يُرصدوا بعد.</i>\n"
            )
    return (
        "🏷️ <b>تأكيد التاغ الجماعي</b>\n\n"
        f"📌 <b>الفئة:</b> {h(TAG_PERIOD_LABELS[period_key])}\n"
        f"👥 <b>عدد الأعضاء:</b> {members_count}\n"
        f"{extra}"
        f"📦 <b>عدد الرسائل:</b> {batches} (كل رسالة {TAG_BATCH_SIZE} أعضاء)\n"
        f"⏱️ <b>المدة التقريبية:</b> {format_tag_duration(batches)}\n\n"
        f"📝 <b>الرسالة:</b>\n{h(custom_text)}\n\n"
        "يمكن إيقاف العملية في أي لحظة بزر «🛑 إلغاء التاغ» الظاهر أسفل آخر دفعة."
    )


def get_tag_confirm_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏷️ طاق", callback_data="tag_go")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="tag_back"),
         InlineKeyboardButton("❌ إغلاق", callback_data="tag_close")]
    ])


async def _edit_html(message, text, reply_markup=None):
    try:
        await message.edit_text(text, parse_mode='HTML', reply_markup=reply_markup, disable_web_page_preview=True)
    except Exception:
        # غالباً «message is not modified»؛ لا حاجة لأي إجراء
        pass


async def show_everyone_confirm(context: ContextTypes.DEFAULT_TYPE, chat_id: int, menu_id: int, pending):
    """يجمع أعضاء «تاغ الكل» (مع المزامنة الاختيارية) ثم يحوّل رسالة القائمة إلى شاشة التأكيد."""
    members, sync_state = await get_members_for_period(context, chat_id, "everyone", pending["admins"])
    try:
        total = await context.bot.get_chat_member_count(chat_id)
    except Exception:
        total = None

    if not members:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=menu_id,
                text="ℹ️ لا يوجد أعضاء مسجّلون بعد لهذه المجموعة.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="tag_back"),
                                                    InlineKeyboardButton("❌ إغلاق", callback_data="tag_close")]])
            )
        except Exception:
            pass
        return False

    pending["period"] = "everyone"
    pending["members"] = members
    pending["created"] = time.time()
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=menu_id,
            text=build_tag_confirm_text("everyone", len(members), pending["text"], total, sync_state),
            parse_mode='HTML',
            reply_markup=get_tag_confirm_keyboard(),
            disable_web_page_preview=True
        )
    except Exception:
        logging.exception("فشل عرض شاشة تأكيد تاغ الكل")
        return False
    return True


async def open_tag_menu(context: ContextTypes.DEFAULT_TYPE, chat_id: int, custom_text, admins_map, edit_message_id=None, preselect=None):
    """
    يعرض قائمة اختيار الفئة (7/20/30/60/الجميع/تاغ الكل). إن مُرّر edit_message_id تُحوَّل تلك الرسالة إلى القائمة،
    وإلا تُرسل قائمة جديدة. يعيد معرّف رسالة القائمة أو None عند الفشل.
    preselect="everyone" ينتقل مباشرة إلى شاشة تأكيد «تاغ الكل».
    """
    now_ts = time.time()
    for k in [k for k, v in TAG_PENDING.items() if now_ts - v.get("created", 0) > TAG_PENDING_TTL]:
        TAG_PENDING.pop(k, None)

    text = build_tag_menu_text(custom_text)
    kb = get_tag_menu_keyboard(chat_id, admins_map)
    menu_id = None

    if edit_message_id is not None:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=edit_message_id,
                text=text,
                parse_mode='HTML',
                reply_markup=kb,
                disable_web_page_preview=True
            )
            menu_id = edit_message_id
        except Exception:
            menu_id = None

    if menu_id is None:
        try:
            menu = await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode='HTML',
                reply_markup=kb,
                disable_web_page_preview=True
            )
            menu_id = menu.message_id
        except Exception:
            logging.exception("فشل إرسال قائمة التاغ")
            return None

    pending = {
        "text": custom_text,
        "admins": admins_map,
        "period": None,
        "created": now_ts
    }
    TAG_PENDING[(chat_id, menu_id)] = pending

    if preselect == "everyone":
        await show_everyone_confirm(context, chat_id, menu_id, pending)
    return menu_id


async def tag_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    نداء البوت للتاغ داخل المجموعة (يعمل في group=1 بجانب فلاتر الحماية):
      1) إن كان المشرف قد ناداه وننتظر رسالته: نلتقط أول رسالة يكتبها ونعرض قائمة الفئات.
      2) وإلا نفحص هل الرسالة نداء (@يوزر_البوت طاق / /طاق / طاق ...) من مشرف بوت أو مشرف مجموعة.
      3) أمر «تاغ الكل» المباشر (/tageveryone أو /طاق_الكل) لمشرفي هذه المجموعة فعلياً.
    كلمات النداء قابلة للتغيير من لوحة المشرفين (إعدادات منادات التاغ). غير المشرفين يُتجاهلون بصمت.
    """
    msg = update.message
    if not msg or not update.effective_chat:
        return

    chat = update.effective_chat
    chat_id = chat.id
    if chat.type not in ("group", "supergroup"):
        return

    user = update.effective_user
    uid = user.id if user else 0
    text = (msg.text or "").strip()

    calls, require_mention = get_tag_config(chat_id)
    rest = match_tag_trigger(text, context.bot.username, calls, require_mention) if text else None
    all_mode = False
    if rest is None and text:
        rest_all = match_tag_all_trigger(text, context.bot.username)
        if rest_all is not None:
            rest = rest_all
            all_mode = True

    # ---------- 1) التقاط رسالة التاغ بعد النداء ----------
    aw_key = (chat_id, uid)
    aw = TAG_AWAIT.get(aw_key)
    if aw and rest is None:
        if time.time() - aw["created"] > TAG_AWAIT_TTL:
            TAG_AWAIT.pop(aw_key, None)
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=aw["prompt_id"])
            except Exception:
                pass
        else:
            body = (msg.text or msg.caption or "").strip()
            if body:
                TAG_AWAIT.pop(aw_key, None)
                custom = body[:TAG_MESSAGE_MAX_LEN].strip() or DEFAULT_TAG_MESSAGE
                await open_tag_menu(
                    context, chat_id, custom, aw["admins"],
                    edit_message_id=aw["prompt_id"], preselect=aw.get("preselect")
                )
                try:
                    await msg.delete()
                except Exception:
                    pass
                return

    if rest is None:
        return

    # ---------- 2) نداء جديد للتاغ ----------
    is_anonymous_admin = bool(msg.sender_chat and msg.sender_chat.id == chat_id)
    if all_mode:
        # تاغ الكل: مشرف هذه المجموعة فعلياً فقط (أو المشرف الرئيسي)
        allowed = is_anonymous_admin or bool(user and await is_tag_all_allowed(context, chat_id, user.id))
    else:
        allowed = is_anonymous_admin or bool(user and await is_group_admin(context, chat_id, user.id))
    if not allowed:
        return

    if chat_id in TAG_JOBS:
        try:
            warn = await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ هناك عملية تاغ جارية حالياً في هذه المجموعة. أوقفها بزر «🛑 إلغاء التاغ» أو انتظر اكتمالها."
            )
            asyncio.create_task(delete_after_delay(warn, 8))
        except Exception:
            pass
        return

    if not rest and msg.reply_to_message:
        rest = (msg.reply_to_message.text or msg.reply_to_message.caption or "").strip()
    rest = rest[:TAG_MESSAGE_MAX_LEN].strip()

    admins_map = await fetch_group_admins(context, chat_id)
    preselect = "everyone" if all_mode else None

    # تنظيف أي انتظار قديم لنفس المشرف أو منتهي الصلاحية
    now_ts = time.time()
    for k in [k for k, v in TAG_AWAIT.items() if now_ts - v.get("created", 0) > TAG_AWAIT_TTL]:
        TAG_AWAIT.pop(k, None)
    old = TAG_AWAIT.pop(aw_key, None)
    if old:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=old["prompt_id"])
        except Exception:
            pass

    if rest:
        # الرسالة كُتبت مع النداء مباشرة: ننتقل لاختيار الفئة
        await open_tag_menu(context, chat_id, rest, admins_map, preselect=preselect)
    else:
        mention = user_mention_html(user.id, user.first_name) if (user and not is_anonymous_admin) else "المشرف"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📢 استخدام الرسالة الافتراضية", callback_data="tag_default")],
            [InlineKeyboardButton("❌ إلغاء", callback_data="tag_close")]
        ])
        try:
            prompt = await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"✍️ <b>{mention}</b>، اكتب الآن الرسالة التي تريد إرفاقها مع كل دفعة تاغ.\n\n"
                    f"⏳ لديك {TAG_AWAIT_TTL // 60} دقيقتان لكتابتها، أو اضغط الزر أدناه لاستخدام الرسالة الافتراضية."
                ),
                parse_mode='HTML',
                reply_markup=kb
            )
            TAG_AWAIT[aw_key] = {
                "prompt_id": prompt.message_id,
                "admins": admins_map,
                "created": now_ts,
                "preselect": preselect
            }
        except Exception:
            logging.exception("فشل إرسال طلب كتابة رسالة التاغ")
            return

    # نحذف رسالة النداء للحفاظ على نظافة المجموعة (إن كانت الصلاحية متاحة)
    try:
        await msg.delete()
    except Exception:
        pass


async def tag_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """أزرار التاغ الجماعي (القائمة + التأكيد + الإلغاء): متاحة فقط لمشرفي البوت ومشرفي المجموعة."""
    query = update.callback_query
    data = query.data or ""
    message = query.message
    if not message or message.chat.type == "private":
        await query.answer()
        return

    chat_id = message.chat.id
    user_id = query.from_user.id

    if not await is_group_admin(context, chat_id, user_id):
        await query.answer("❌ هذا الزر مخصص لمشرفي البوت ومشرفي المجموعة فقط.", show_alert=True)
        return

    # ---------- زر إلغاء التاغ ----------
    if data.startswith("tag_stop_"):
        try:
            job_id = int(data.replace("tag_stop_", ""))
        except ValueError:
            job_id = -1
        job = TAG_JOBS.get(chat_id)
        if not job or job["id"] != job_id:
            await query.answer("ℹ️ انتهت عملية التاغ بالفعل أو لم تعد نشطة.", show_alert=True)
            try:
                await message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            return
        job["cancelled"] = True
        job["cancelled_by"] = query.from_user.full_name or query.from_user.first_name or "مشرف"
        job["cancelled_by_id"] = user_id
        await query.answer("🛑 تم إلغاء التاغ.")
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    key = (chat_id, message.message_id)
    aw_key = find_tag_await_key(chat_id, message.message_id)

    if data == "tag_close":
        TAG_PENDING.pop(key, None)
        if aw_key:
            TAG_AWAIT.pop(aw_key, None)
        await query.answer()
        try:
            await message.delete()
        except Exception:
            pass
        return

    if data == "tag_default":
        aw = TAG_AWAIT.pop(aw_key, None) if aw_key else None
        if not aw or time.time() - aw["created"] > TAG_AWAIT_TTL:
            await query.answer("⌛ انتهت صلاحية هذا الطلب، ناد البوت من جديد.", show_alert=True)
            try:
                await message.delete()
            except Exception:
                pass
            return
        await query.answer()
        await open_tag_menu(
            context, chat_id, DEFAULT_TAG_MESSAGE, aw["admins"],
            edit_message_id=message.message_id, preselect=aw.get("preselect")
        )
        return

    pending = TAG_PENDING.get(key)
    if not pending or time.time() - pending.get("created", 0) > TAG_PENDING_TTL:
        TAG_PENDING.pop(key, None)
        await query.answer("⌛ انتهت صلاحية هذه القائمة، أعد كتابة أمر التاغ.", show_alert=True)
        try:
            await message.delete()
        except Exception:
            pass
        return

    if data == "tag_back":
        pending["period"] = None
        pending.pop("members", None)
        await query.answer()
        await _edit_html(
            message,
            build_tag_menu_text(pending["text"]),
            get_tag_menu_keyboard(chat_id, pending["admins"])
        )
        return

    if data.startswith("tag_pick_"):
        period_key = data.replace("tag_pick_", "")
        if period_key not in TAG_PERIOD_DAYS:
            await query.answer()
            return

        if period_key == "everyone":
            # تاغ الكل: مشرف هذه المجموعة فعلياً فقط (فحص حي)
            if not await is_tag_all_allowed(context, chat_id, user_id):
                await query.answer("❌ «تاغ الكل» مخصص لمشرفي هذه المجموعة فقط.", show_alert=True)
                return
            await query.answer("⏳ جاري تجميع قائمة الأعضاء...")
            await show_everyone_confirm(context, chat_id, message.message_id, pending)
            return

        members = select_tag_members(chat_id, TAG_PERIOD_DAYS[period_key], pending["admins"])
        if not members:
            await query.answer("ℹ️ لا يوجد أعضاء مسجّلون ضمن هذه الفئة بعد.", show_alert=True)
            return
        pending["period"] = period_key
        await query.answer()
        await _edit_html(
            message,
            build_tag_confirm_text(period_key, len(members), pending["text"]),
            get_tag_confirm_keyboard()
        )
        return

    if data == "tag_go":
        period_key = pending.get("period")
        if period_key not in TAG_PERIOD_DAYS:
            await query.answer("ℹ️ اختر الفئة أولاً.", show_alert=True)
            return
        if chat_id in TAG_JOBS:
            await query.answer("⚠️ هناك عملية تاغ جارية بالفعل.", show_alert=True)
            return

        if period_key == "everyone":
            if not await is_tag_all_allowed(context, chat_id, user_id):
                await query.answer("❌ «تاغ الكل» مخصص لمشرفي هذه المجموعة فقط.", show_alert=True)
                return
            members = pending.get("members") or []
        else:
            members = select_tag_members(chat_id, TAG_PERIOD_DAYS[period_key], pending["admins"])
        if not members:
            await query.answer("ℹ️ لا يوجد أعضاء ضمن هذه الفئة.", show_alert=True)
            return

        TAG_PENDING.pop(key, None)
        TAG_JOB_SEQ["n"] += 1
        job = {
            "id": TAG_JOB_SEQ["n"],
            "cancelled": False,
            "cancelled_by": None,
            "cancelled_by_id": None
        }
        TAG_JOBS[chat_id] = job
        await query.answer("🚀 بدأ التاغ الجماعي")
        try:
            await message.delete()
        except Exception:
            pass

        task = asyncio.create_task(run_tag_job(context, chat_id, job, members, pending["text"]))
        BACKGROUND_TASKS.add(task)
        task.add_done_callback(BACKGROUND_TASKS.discard)
        return

    await query.answer()


async def run_tag_job(context: ContextTypes.DEFAULT_TYPE, chat_id: int, job, members, custom_text):
    """
    ينفّذ التاغ على دفعات (10 أعضاء لكل رسالة). كل دفعة تحمل الرسالة المرفقة وزر «إلغاء التاغ»؛
    وعند إرسال الدفعة التالية يُزال الزر من السابقة بحيث يبقى زر واحد ظاهر أسفل آخر دفعة.
    عند خطأ 429 (RetryAfter) ينتظر البوت المدة التي يطلبها تيليجرام ثم يعيد المحاولة.
    """
    batches = [members[i:i + TAG_BATCH_SIZE] for i in range(0, len(members), TAG_BATCH_SIZE)]
    total_batches = len(batches)
    header = h(custom_text)
    prev_msg_id = None
    tagged = 0
    failed = False

    cancel_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🛑 إلغاء التاغ", callback_data=f"tag_stop_{job['id']}")]
    ])

    try:
        for idx, batch in enumerate(batches, 1):
            if job["cancelled"]:
                break

            lines = "\n".join(f"• {user_mention_html(uid, name)}" for uid, name in batch)
            body = (
                f"📢 <b>{header}</b>\n\n"
                f"{lines}\n\n"
                f"<i>📦 الدفعة {idx} من {total_batches}</i>"
            )

            sent = None
            for _ in range(TAG_SEND_RETRIES):
                if job["cancelled"]:
                    break
                try:
                    sent = await context.bot.send_message(
                        chat_id=chat_id,
                        text=body,
                        parse_mode='HTML',
                        reply_markup=cancel_kb,
                        disable_web_page_preview=True
                    )
                    break
                except RetryAfter as e:
                    await asyncio.sleep(retry_wait_seconds(e) + 1)

            if sent is None:
                if not job["cancelled"]:
                    failed = True
                break

            tagged += len(batch)

            # إزالة زر الإلغاء من الدفعة السابقة (يبقى الزر فقط تحت آخر دفعة)
            if prev_msg_id:
                try:
                    await context.bot.edit_message_reply_markup(chat_id=chat_id, message_id=prev_msg_id, reply_markup=None)
                except Exception:
                    pass
            prev_msg_id = sent.message_id

            if idx < total_batches:
                # انتظار موزّع على خطوات صغيرة ليُلاحَظ الإلغاء بسرعة
                waited = 0.0
                while waited < TAG_BATCH_DELAY and not job["cancelled"]:
                    await asyncio.sleep(0.5)
                    waited += 0.5
    except Exception:
        failed = True
        logging.exception("خطأ أثناء تنفيذ التاغ الجماعي")
    finally:
        TAG_JOBS.pop(chat_id, None)

    # إزالة زر الإلغاء من آخر دفعة
    if prev_msg_id:
        try:
            await context.bot.edit_message_reply_markup(chat_id=chat_id, message_id=prev_msg_id, reply_markup=None)
        except Exception:
            pass

    if job["cancelled"]:
        who = user_mention_html(job.get("cancelled_by_id") or 0, job.get("cancelled_by") or "مشرف")
        summary = f"🛑 تم إلغاء التاغ الجماعي بواسطة {who}.\n👥 تم منشن {tagged} من أصل {len(members)} عضواً."
    elif failed:
        summary = (
            f"⚠️ توقف التاغ الجماعي بسبب خطأ في الإرسال.\n👥 تم منشن {tagged} من أصل {len(members)} عضواً."
        )
    else:
        summary = f"✅ اكتمل التاغ الجماعي.\n👥 تم منشن {tagged} عضواً في {total_batches} رسالة."

    try:
        notice = await context.bot.send_message(chat_id=chat_id, text=summary, parse_mode='HTML')
        asyncio.create_task(delete_after_delay(notice, 30))
    except Exception:
        pass


# === 5. التحكم في الأزرار ===
async def handle_force_sub_recheck(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """معالجة زر '✅ تحقق مرة أخرى' الذي يظهر لأي عضو داخل المجموعة (وليس فقط للمشرفين)."""
    query = update.callback_query
    chat_id = query.message.chat.id

    # الزر الجديد يحمل معرّف العضو المستهدف: لا يسمح لغيره بالتحكم برسالته
    parts = query.data.split("_")
    if len(parts) >= 3 and parts[2].isdigit():
        target_id = int(parts[2])
        if query.from_user.id != target_id:
            await query.answer("❌ هذا الزر مخصص للعضو المذكور في الرسالة فقط.", show_alert=True)
            return

    bot_data = load_data()
    fs_config = bot_data.get("force_sub_groups", {}).get(str(chat_id))

    if not fs_config or not fs_config.get("enabled"):
        await query.answer("✅ لا يوجد اشتراك إجباري مفعل حالياً في هذه المجموعة.", show_alert=True)
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    channel_id = fs_config.get("channel_id")
    try:
        member = await context.bot.get_chat_member(channel_id, query.from_user.id)
        subscribed = member_is_subscribed(member)
    except Exception:
        await query.answer("⚠️ تعذر التحقق حالياً، يرجى المحاولة مرة أخرى بعد قليل.", show_alert=True)
        return

    if subscribed:
        FS_WARN_TRACK.pop((chat_id, query.from_user.id), None)
        await query.answer("✅ تم التحقق بنجاح! يمكنك الآن إرسال الرسائل في المجموعة.", show_alert=True)
        try:
            await query.message.delete()
        except Exception:
            pass
    else:
        await query.answer("❌ لم يتم رصد اشتراكك بعد. يرجى الاشتراك في القناة أولاً ثم إعادة المحاولة.", show_alert=True)


async def allowed_group_ids(context: ContextTypes.DEFAULT_TYPE, user_id: int, bot_data):
    """مجموعة معرّفات المجموعات التي يديرها المستخدم فعلاً (فحص حي). None = المشرف الرئيسي (كل المجموعات)."""
    if is_main_admin(user_id):
        return None
    groups = await filter_manageable(context, user_id, bot_data.get("groups", {}))
    return set(groups.keys())


async def show_group_chooser(query, context, user_id, action, bot_data):
    """الخطوة الأولى قبل أي لوحة إعدادات: اختيار المجموعة (تظهر فقط المجموعات التي يشرف عليها المستخدم فعلاً)."""
    groups = await filter_manageable(context, user_id, bot_data.get("groups", {}))
    if not groups:
        await safe_edit_text(
            query.message,
            "❌ لا توجد مجموعات تملك صلاحية إدارتها حالياً.\n\n"
            "يجب أن يكون البوت داخل المجموعة وأن تكون أنت مشرفاً فيها.",
            reply_markup=get_back_keyboard()
        )
        return
    await safe_edit_text(
        query.message,
        "🎯 **اختر المجموعة التي تريد ضبط إعداداتها:**\n\n"
        "تظهر هنا فقط المجموعات التي أنت مشرف فيها، وأي تغيير يُطبَّق على المجموعة المختارة وحدها.",
        reply_markup=get_group_chooser_keyboard(groups, action)
    )


async def scoped_action_handler(query, context, user_id, action, gid, bot_data, cfg, is_main):
    """
    غلاف يسجّل كل تغيير في إعدادات المجموعة (فرق قبل/بعد التنفيذ) ويرسل إشعاراً للمشرف الرئيسي فقط.
    """
    before = copy.deepcopy(cfg)
    try:
        return await _scoped_action_handler_impl(query, context, user_id, action, gid, bot_data, cfg, is_main)
    finally:
        try:
            after = ensure_group_cfg(bot_data, gid)
            changes = tenant.diff_group_configs(before, after)
            if changes:
                _, actor_name, actor_username = _actor_from_query(query)
                gname = bot_data.get("groups", {}).get(str(gid)) or bot_data.get("channels", {}).get(str(gid)) or f"#{gid}"
                entries = tenant.manager.record_audit(
                    user_id, actor_name, gid, gname, changes,
                    change_type="group_settings", extra={"actor_username": actor_username},
                )
                await notify_owners_audit(context, entries)
        except Exception:
            logging.exception("تعذّر تسجيل/إشعار تغيير إعدادات المجموعة")


async def _scoped_action_handler_impl(query, context, user_id, action, gid, bot_data, cfg, is_main):
    """
    كل إعدادات المجموعة الواحدة (الكلمات، الإيموجي، الروابط، الملصقات، الوضع الصامت، الاستغاثة، المسح،
    منادات التاغ، الإشعارات والحماية). تُنفَّذ دائماً على إعدادات المجموعة المختارة فقط (cfg)،
    وقد تم التحقق من صلاحية المستخدم عليها قبل الوصول إلى هنا.
    """
    def S(kb):
        return scope_kb(kb, gid)

    hdr = group_header(bot_data, gid)

    # ---------- الإشعارات والحماية المتقدمة ----------
    if action == "manage_settings":
        await safe_edit_text(query.message, hdr + get_settings_text(is_main), reply_markup=S(get_settings_keyboard(bot_data, cfg, is_main)))

    elif action.startswith("cfg_toggle_"):
        key = action.replace("cfg_toggle_", "")
        if key in GROUP_SETTINGS_DEFAULTS and isinstance(GROUP_SETTINGS_DEFAULTS[key], bool):
            cfg["settings"][key] = not cfg["settings"].get(key, GROUP_SETTINGS_DEFAULTS[key])
            save_data(bot_data)
        elif key in GLOBAL_SETTINGS_KEYS and is_main:
            bot_data["settings"][key] = not bot_data["settings"].get(key, DEFAULT_SETTINGS[key])
            save_data(bot_data)
        await safe_edit_text(query.message, hdr + get_settings_text(is_main), reply_markup=S(get_settings_keyboard(bot_data, cfg, is_main)))

    elif action == "cfg_strikes_limit":
        WAITING_STATES[user_id] = "cfg_strikes_limit"
        await safe_edit_text(
            query.message,
            hdr + "🔢 **أرسل عدد المخالفات التي يُكتم بعدها العضو تلقائياً (رقم):**",
            reply_markup=S(get_back_keyboard("manage_settings"))
        )

    elif action == "cfg_strikes_minutes":
        WAITING_STATES[user_id] = "cfg_strikes_minutes"
        await safe_edit_text(
            query.message,
            hdr + "⏱️ **أرسل مدة الكتم التلقائي بالدقائق (رقم):**",
            reply_markup=S(get_back_keyboard("manage_settings"))
        )

    # ---------- بوتات الإنلاين المسموحة ----------
    elif action == "manage_inline_bots":
        await safe_edit_text(query.message, hdr + get_inline_bots_text(cfg), reply_markup=S(get_inline_bots_keyboard()))

    elif action == "inline_bot_add":
        WAITING_STATES[user_id] = "add_inline_bot"
        await safe_edit_text(
            query.message,
            hdr + "✏️ **أرسل يوزر بوت الإنلاين المسموح (مثال: @gif):**",
            reply_markup=S(get_back_keyboard("manage_inline_bots"))
        )

    elif action == "inline_bot_clear":
        cfg["allowed_inline_bots"] = []
        save_data(bot_data)
        await safe_edit_text(query.message, hdr + get_inline_bots_text(cfg), reply_markup=S(get_inline_bots_keyboard()))

    # ---------- أوامر مسح الرسائل ----------
    elif action == "manage_purge":
        await safe_edit_text(query.message, hdr + get_purge_text(cfg), reply_markup=S(get_purge_keyboard(cfg)))

    elif action == "purge_add":
        WAITING_STATES[user_id] = "add_purge_cmd"
        await safe_edit_text(
            query.message,
            hdr + "✏️ **أرسل كلمة أو عبارة أمر المسح الجديد (بدون الرقم).**\n\n"
            "مثال: إذا أرسلت `نظف` فسيصبح الأمر داخل المجموعة: `نظف 100`",
            reply_markup=S(get_back_keyboard("manage_purge"))
        )

    elif action.startswith("purge_del_"):
        try:
            idx = int(action.replace("purge_del_", ""))
        except ValueError:
            idx = -1
        cmds = get_purge_commands(cfg)
        if len(cmds) <= 1:
            await safe_edit_text(
                query.message,
                hdr + "⚠️ لا يمكن حذف آخر أمر مسح متبقٍ. أضف أمراً جديداً أولاً ثم احذف القديم.\n\n" + get_purge_text(cfg),
                reply_markup=S(get_purge_keyboard(cfg))
            )
            return
        if 0 <= idx < len(cmds):
            removed_cmd = cmds.pop(idx)
            cfg["purge_commands"] = cmds
            save_data(bot_data)
            await safe_edit_text(
                query.message,
                hdr + f"✅ تم حذف الأمر: {removed_cmd}\n\n" + get_purge_text(cfg),
                reply_markup=S(get_purge_keyboard(cfg))
            )
        else:
            await safe_edit_text(query.message, hdr + get_purge_text(cfg), reply_markup=S(get_purge_keyboard(cfg)))

    elif action == "purge_reset":
        cfg["purge_commands"] = list(DEFAULT_PURGE_COMMANDS)
        save_data(bot_data)
        await safe_edit_text(
            query.message,
            hdr + "✅ تمت استعادة أوامر المسح الافتراضية.\n\n" + get_purge_text(cfg),
            reply_markup=S(get_purge_keyboard(cfg))
        )

    # ---------- إعدادات منادات التاغ ----------
    elif action == "manage_tag_calls":
        await safe_edit_text(
            query.message,
            hdr + get_tag_calls_text(cfg, context.bot.username),
            reply_markup=S(get_tag_calls_keyboard(cfg))
        )

    elif action == "tcall_add":
        WAITING_STATES[user_id] = "add_tag_call"
        await safe_edit_text(
            query.message,
            hdr + "✏️ **أرسل كلمة النداء الجديدة** (كلمة أو عبارة قصيرة حتى 20 حرفاً، بدون رموز خاصة)\n\n"
            "مثال: إذا أرسلت `نادي` فسيصبح النداء داخل المجموعة: `@يوزر_البوت نادي`",
            reply_markup=S(get_back_keyboard("manage_tag_calls"))
        )

    elif action.startswith("tcall_edit_"):
        try:
            idx = int(action.replace("tcall_edit_", ""))
        except ValueError:
            idx = -1
        calls = get_tag_calls(cfg)
        if 0 <= idx < len(calls):
            WAITING_STATES[user_id] = f"edit_tag_call_{idx}"
            await safe_edit_text(
                query.message,
                hdr + f"✏️ **أرسل الاسم الجديد بدل كلمة النداء** `{calls[idx]}`",
                reply_markup=S(get_back_keyboard("manage_tag_calls"))
            )
        else:
            await safe_edit_text(query.message, hdr + get_tag_calls_text(cfg, context.bot.username), reply_markup=S(get_tag_calls_keyboard(cfg)))

    elif action.startswith("tcall_del_"):
        try:
            idx = int(action.replace("tcall_del_", ""))
        except ValueError:
            idx = -1
        calls = get_tag_calls(cfg)
        if len(calls) <= 1:
            await safe_edit_text(
                query.message,
                hdr + "⚠️ لا يمكن حذف آخر كلمة نداء متبقية. أضف كلمة جديدة أولاً ثم احذف القديمة.\n\n"
                + get_tag_calls_text(cfg, context.bot.username),
                reply_markup=S(get_tag_calls_keyboard(cfg))
            )
            return
        if 0 <= idx < len(calls):
            removed_call = calls.pop(idx)
            cfg["tag_calls"] = calls
            save_data(bot_data)
            await safe_edit_text(
                query.message,
                hdr + f"✅ تم حذف كلمة النداء: {removed_call}\n\n" + get_tag_calls_text(cfg, context.bot.username),
                reply_markup=S(get_tag_calls_keyboard(cfg))
            )
        else:
            await safe_edit_text(query.message, hdr + get_tag_calls_text(cfg, context.bot.username), reply_markup=S(get_tag_calls_keyboard(cfg)))

    elif action == "tcall_toggle_mention":
        cfg["tag_require_mention"] = not cfg.get("tag_require_mention", False)
        save_data(bot_data)
        await safe_edit_text(
            query.message,
            hdr + get_tag_calls_text(cfg, context.bot.username),
            reply_markup=S(get_tag_calls_keyboard(cfg))
        )

    elif action == "tcall_reset":
        cfg["tag_calls"] = list(DEFAULT_TAG_CALLS)
        cfg["tag_require_mention"] = False
        save_data(bot_data)
        await safe_edit_text(
            query.message,
            hdr + "✅ تمت استعادة كلمات النداء الافتراضية.\n\n" + get_tag_calls_text(cfg, context.bot.username),
            reply_markup=S(get_tag_calls_keyboard(cfg))
        )

    # ---------- الوضع الصامت ----------
    elif action == "manage_silent":
        s = cfg.get("silent_mode", {})
        msg = (
            hdr + "🔇 **إعدادات الوضع الصامت:**\n\n"
            f"• التفعيل التلقائي: {'تفعيل' if s.get('enabled') else 'تعطيل'}\n"
            f"• الجدول اليومي: من `{s.get('start_time')}` إلى `{s.get('end_time')}`\n"
            f"• رسالة التنبيه:\n_{s.get('custom_message')}_"
        )
        await safe_edit_text(query.message, msg, reply_markup=S(get_silent_keyboard(cfg)))

    elif action == "toggle_silent":
        cfg["silent_mode"]["enabled"] = not cfg["silent_mode"].get("enabled", False)
        save_data(bot_data)
        await safe_edit_text(query.message, hdr + "تم تغيير حالة الوضع الصامت بنجاح!", reply_markup=S(get_silent_keyboard(cfg)))

    elif action == "silent_durations":
        await safe_edit_text(query.message, hdr + "⏱️ **اختر مدة الوضع الصامت المباشر:**", reply_markup=S(get_durations_keyboard()))

    elif action.startswith("dur_"):
        try:
            minutes = int(action.replace("dur_", ""))
        except ValueError:
            return
        until_ts = int((datetime.now() + timedelta(minutes=minutes)).timestamp())
        cfg["silent_mode"]["until_timestamp"] = until_ts
        cfg["silent_mode"]["enabled"] = True
        save_data(bot_data)

        custom_msg = cfg["silent_mode"].get("custom_message", "")
        try:
            await context.bot.send_message(
                chat_id=int(gid),
                text=f"🔇 **تم تفعيل الوضع الصامت لمدة {minutes} دقيقة!**\n\n{custom_msg}",
                parse_mode='Markdown'
            )
        except Exception:
            pass

        await safe_edit_text(query.message, hdr + f"✅ تم تفعيل الوضع الصامت لمدة {minutes} دقيقة بنجاح!", reply_markup=S(get_silent_keyboard(cfg)))

    elif action == "set_silent_schedule":
        WAITING_STATES[user_id] = "set_schedule"
        await safe_edit_text(
            query.message,
            hdr + "⏰ **أرسل وقت البدء والانتهاء للوضع الصامت بالشكل التالي:**\n\n"
            "`22:00-07:00`\n"
            "(مع الأخذ بالاعتبار نظام 24 ساعة)",
            reply_markup=S(get_back_keyboard("manage_silent"))
        )

    elif action == "edit_silent_msg":
        WAITING_STATES[user_id] = "set_silent_msg"
        await safe_edit_text(query.message, hdr + "✏️ **أرسل الرسالة التوضيحية الجديدة للوضع الصامت:**", reply_markup=S(get_back_keyboard("manage_silent")))

    # ---------- نداء الاستغاثة ----------
    elif action == "manage_rescue":
        r = cfg.get("rescue_mode", {})
        msg = (
            hdr + "🆘 **إعدادات نداء الاستغاثة:**\n\n"
            f"• الحالة: {'مفعل' if r.get('enabled') else 'معطل'}\n"
            f"• كلمة النداء: `{r.get('keyword')}`\n"
            f"• عدد النداءات المطلوبة: {r.get('threshold')}\n"
            f"• مدة الصمت التلقائي: {r.get('duration_minutes')} دقيقة\n"
            f"• رسالة النداء:\n_{r.get('message')}_\n\n"
            "عند تكرار كلمة النداء من الأعضاء بالعدد المحدد، يتم تفعيل الوضع الصامت تلقائياً في هذه المجموعة."
        )
        await safe_edit_text(query.message, msg, reply_markup=S(get_rescue_keyboard(cfg)))

    elif action == "rescue_toggle":
        cfg["rescue_mode"]["enabled"] = not cfg["rescue_mode"].get("enabled", False)
        RESCUE_TRACK.pop(int(gid), None)
        save_data(bot_data)
        await safe_edit_text(query.message, hdr + "تم تغيير حالة نداء الاستغاثة بنجاح!", reply_markup=S(get_rescue_keyboard(cfg)))

    elif action == "rescue_set_keyword":
        WAITING_STATES[user_id] = "rescue_set_keyword"
        await safe_edit_text(query.message, hdr + "🗣️ **أرسل كلمة أو عبارة النداء الجديدة:**", reply_markup=S(get_back_keyboard("manage_rescue")))

    elif action == "rescue_set_threshold":
        WAITING_STATES[user_id] = "rescue_set_threshold"
        await safe_edit_text(query.message, hdr + "🔢 **أرسل عدد مرات النداء المطلوبة لتفعيل الوضع الصامت (رقم):**", reply_markup=S(get_back_keyboard("manage_rescue")))

    elif action == "rescue_set_duration":
        WAITING_STATES[user_id] = "rescue_set_duration"
        await safe_edit_text(query.message, hdr + "⏱️ **أرسل مدة الوضع الصامت بالدقائق (رقم):**", reply_markup=S(get_back_keyboard("manage_rescue")))

    elif action == "rescue_set_message":
        WAITING_STATES[user_id] = "rescue_set_message"
        await safe_edit_text(query.message, hdr + "✏️ **أرسل رسالة النداء الجديدة التي تظهر عند تفعيل الوضع الصامت تلقائياً:**", reply_markup=S(get_back_keyboard("manage_rescue")))

    # ---------- الكلمات ----------
    elif action == "manage_words":
        words = ", ".join(cfg.get("words", [])) or "لا توجد"
        keyboard = [
            [InlineKeyboardButton("➕ إضافة كلمة", callback_data="add_word"), InlineKeyboardButton("🗑️ مسح الكل", callback_data="clear_words")],
            [InlineKeyboardButton("🔙 رجوع", callback_data="main_menu")]
        ]
        await safe_edit_text(query.message, hdr + f"⛔ **الكلمات المحظورة:**\n`{words}`", reply_markup=S(InlineKeyboardMarkup(keyboard)))

    elif action == "add_word":
        WAITING_STATES[user_id] = "add_word"
        await safe_edit_text(query.message, hdr + "✏️ **أرسل الكلمة المحظورة:**", reply_markup=S(get_back_keyboard("manage_words")))

    elif action == "clear_words":
        cfg["words"] = []
        save_data(bot_data)
        await safe_edit_text(query.message, hdr + "✅ تم تفريغ الكلمات.", reply_markup=S(get_back_keyboard("manage_words")))

    # ---------- الإيموجيات ----------
    elif action == "manage_emojis":
        emojis = " ".join(cfg.get("emojis", [])) or "لا توجد"
        keyboard = [
            [InlineKeyboardButton("➕ إضافة إيموجي", callback_data="add_emoji"), InlineKeyboardButton("🗑️ مسح الكل", callback_data="clear_emojis")],
            [InlineKeyboardButton("🔙 رجوع", callback_data="main_menu")]
        ]
        await safe_edit_text(query.message, hdr + f"😀 **الإيموجيات المحظورة:**\n{emojis}", reply_markup=S(InlineKeyboardMarkup(keyboard)))

    elif action == "add_emoji":
        WAITING_STATES[user_id] = "add_emoji"
        await safe_edit_text(query.message, hdr + "✏️ **أرسل الإيموجي المحظور:**", reply_markup=S(get_back_keyboard("manage_emojis")))

    elif action == "clear_emojis":
        cfg["emojis"] = []
        save_data(bot_data)
        await safe_edit_text(query.message, hdr + "✅ تم تفريغ الإيموجيات.", reply_markup=S(get_back_keyboard("manage_emojis")))

    # ---------- الروابط ----------
    elif action == "manage_links":
        links = ", ".join(cfg.get("banned_links", [])) or "لا توجد"
        await safe_edit_text(
            query.message,
            hdr + f"🔗 **إعدادات الروابط المحظورة:**\n\nالقائمة الحالية:\n`{links}`",
            reply_markup=S(get_links_keyboard(cfg))
        )

    elif action == "toggle_block_all_links":
        cfg["block_all_links"] = not cfg.get("block_all_links", False)
        save_data(bot_data)
        await safe_edit_text(query.message, hdr + "✅ تم تحديث إعداد حظر جميع الروابط.", reply_markup=S(get_links_keyboard(cfg)))

    elif action == "add_link":
        WAITING_STATES[user_id] = "add_link"
        await safe_edit_text(query.message, hdr + "✏️ **أرسل الرابط أو النطاق المراد حظره (مثال: example.com):**", reply_markup=S(get_back_keyboard("manage_links")))

    elif action == "clear_links":
        cfg["banned_links"] = []
        save_data(bot_data)
        await safe_edit_text(query.message, hdr + "✅ تم تفريغ قائمة الروابط المحظورة.", reply_markup=S(get_back_keyboard("manage_links")))

    # ---------- الملصقات ----------
    elif action == "manage_stickers":
        await safe_edit_text(
            query.message,
            hdr + "🎭 **إعدادات حظر الملصقات والصور المتحركة:**",
            reply_markup=S(get_stickers_keyboard(cfg))
        )

    elif action == "toggle_block_stickers":
        cfg["block_stickers"] = not cfg.get("block_stickers", False)
        save_data(bot_data)
        await safe_edit_text(query.message, hdr + "✅ تم تحديث إعداد حظر الملصقات.", reply_markup=S(get_stickers_keyboard(cfg)))

    elif action == "toggle_block_animated":
        cfg["block_animated_stickers"] = not cfg.get("block_animated_stickers", False)
        save_data(bot_data)
        await safe_edit_text(query.message, hdr + "✅ تم تحديث إعداد حظر الملصقات المتحركة و GIF.", reply_markup=S(get_stickers_keyboard(cfg)))


# ---------- الإذاعة: اختيار الهدف ----------
async def show_broadcast_targets(query, context, user_id, bot_data):
    """الخطوة الأولى لأي إذاعة: قائمة أزرار بالمجموعات/القنوات المسموح للمستخدم الإذاعة إليها (فحص حي)."""
    groups = await filter_manageable(context, user_id, bot_data.get("groups", {}))
    channels = await filter_manageable(context, user_id, bot_data.get("channels", {}))
    is_main = is_main_admin(user_id)

    if not groups and not channels:
        await safe_edit_text(
            query.message,
            "❌ لا توجد مجموعات أو قنوات تملك صلاحية الإذاعة إليها حالياً.\n\n"
            "يجب أن يكون البوت داخلها وأن تكون أنت مشرفاً فيها.",
            reply_markup=get_back_keyboard()
        )
        return

    keyboard = []
    for g_id, g_title in groups.items():
        keyboard.append([InlineKeyboardButton(f"👥 {g_title}", callback_data=f"bc_to_{g_id}")])
    for c_id, c_title in channels.items():
        if c_id in groups:
            continue
        keyboard.append([InlineKeyboardButton(f"📡 {c_title}", callback_data=f"bc_to_{c_id}")])
    # خيارات الإذاعة العامة منفصلة وليست الافتراضية، وكلها تطلب تأكيداً قبل الإرسال
    keyboard.append([InlineKeyboardButton("🌐 إذاعة للجميع (كل المجموعات والقنوات)", callback_data="bc_all")])
    if is_main:
        keyboard.append([InlineKeyboardButton("📡 إذاعة لكل القنوات فقط", callback_data="bc_channels")])
    keyboard.append([InlineKeyboardButton("🔙 رجوع", callback_data="main_menu")])

    await safe_edit_text(
        query.message,
        "🎯 **اختر الهدف الذي تريد الإذاعة إليه:**\n\n"
        "تظهر هنا فقط المجموعات والقنوات التي أنت مشرف فيها. "
        "خيار «إذاعة للجميع» منفصل ويطلب منك تأكيداً قبل الإرسال.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def resolve_broadcast_targets(context: ContextTypes.DEFAULT_TYPE, user_id: int, bc_type: str, bot_data):
    """
    يحدد وجهات الإذاعة مع فحص الصلاحية الحي.
    يعيد (قائمة المعرّفات، وصف الهدف)؛ والوصف None يعني أن المستخدم غير مخوّل لهذا الهدف.
    """
    is_main = is_main_admin(user_id)

    if bc_type == "users":
        if not is_main:
            return [], None
        users = list(bot_data.get("users", []))
        return users, f"👤 مستخدمو البوت ({len(users)})"

    if bc_type == "channels":
        if not is_main:
            return [], None
        ids = list(bot_data.get("channels", {}).keys())
        return ids, f"📡 كل القنوات ({len(ids)})"

    if bc_type == "all":
        groups = await filter_manageable(context, user_id, bot_data.get("groups", {}))
        channels = await filter_manageable(context, user_id, bot_data.get("channels", {}))
        ids = list(groups.keys()) + [c for c in channels.keys() if c not in groups]
        return ids, f"🌐 الجميع ({len(groups)} مجموعة + {len(channels)} قناة)"

    if bc_type.startswith("single_"):
        tid = bc_type.replace("single_", "")
        name = bot_data.get("groups", {}).get(tid) or bot_data.get("channels", {}).get(tid)
        if name is None:
            return [], None
        if not await can_manage_group(context, user_id, tid):
            return [], None
        return [tid], f"🎯 {name}"

    return [], None


# ===========================================================================
# RBAC: إدارة المشرفين + إشعارات سجل التعديلات + أدوات الإذاعة القابلة لإعادة الاستخدام
# ===========================================================================
def _actor_from_query(query):
    user = getattr(query, "from_user", None)
    uid = getattr(user, "id", None)
    name = getattr(user, "full_name", None) or getattr(user, "first_name", None) or f"مشرف {uid}"
    return uid, name, getattr(user, "username", "") or ""


def _actor_from_message(message):
    user = getattr(message, "from_user", None)
    uid = getattr(user, "id", None)
    name = getattr(user, "full_name", None) or getattr(user, "first_name", None) or f"مشرف {uid}"
    return uid, name, getattr(user, "username", "") or ""


def _owner_ids():
    try:
        return [int(x) for x in tenant.manager.load_rbac().get("owners", [])]
    except Exception:
        return []


async def notify_owners_audit(context, entries):
    """يرسل إشعارات تعديل الإعدادات إلى المشرف الرئيسي فقط."""
    if not entries:
        return
    bot = getattr(context, "bot", None)
    owners = _owner_ids()
    if bot is None or not owners:
        return
    for owner_id in owners:
        for entry in entries[:10]:
            try:
                await bot.send_message(
                    chat_id=owner_id,
                    text=tenant.manager.format_audit_message(entry),
                )
            except Exception:
                logging.exception("تعذّر إرسال إشعار تعديل الإعدادات للمالك %s", owner_id)


def _group_display_name(bot_data, gid):
    return (
        (bot_data or {}).get("groups", {}).get(str(gid))
        or (bot_data or {}).get("channels", {}).get(str(gid))
        or f"#{gid}"
    )


def _filter_audit_changes(changes):
    """استبعاد طوابع التحديث الداخلية حتى لا تظهر كتغييرات إعدادات وهمية."""
    ignored_suffixes = ("updated_at", "created_at")
    return [c for c in (changes or []) if not str(c.get("field", "")).endswith(ignored_suffixes)]


async def record_group_audit(context, user_id, actor_name, actor_username, gid, before, after,
                             change_type="group_settings"):
    """يسجّل فرق إعدادات مجموعة/قناة في سجل المالك ويرسل الإشعار للمالك فقط."""
    changes = _filter_audit_changes(tenant.diff_group_configs(before or {}, after or {}))
    if not changes:
        return []
    data = load_data()
    entries = tenant.manager.record_audit(
        user_id, actor_name or f"مشرف {user_id}", gid, _group_display_name(data, gid),
        changes, change_type=change_type,
        extra={"actor_username": actor_username or ""},
    )
    await notify_owners_audit(context, entries)
    return entries


def _force_sub_changes(before, after):
    return _filter_audit_changes(tenant.diff_group_configs(
        {"force_sub": before or {}}, {"force_sub": after or {}},
    ))


async def record_force_sub_audit(context, user_id, actor_name, actor_username, gid, before, after,
                                 change_type="force_sub"):
    changes = _force_sub_changes(before, after)
    if not changes:
        return []
    data = load_data()
    entries = tenant.manager.record_audit(
        user_id, actor_name or f"مشرف {user_id}", gid, _group_display_name(data, gid),
        changes, change_type=change_type,
        extra={"actor_username": actor_username or ""},
    )
    await notify_owners_audit(context, entries)
    return entries


def _admin_audit_snapshot(entry):
    if not entry:
        return {}
    return {k: copy.deepcopy(entry.get(k)) for k in ("name", "role", "permissions", "allowed_groups")}


async def record_admin_audit(context, actor_id, actor_name, actor_username, target_id,
                             before, after, change_type="rbac"):
    changes = _filter_audit_changes(tenant.diff_group_configs(
        {"admin": _admin_audit_snapshot(before)}, {"admin": _admin_audit_snapshot(after)},
    ))
    if not changes:
        return []
    target_name = (after or before or {}).get("name") or f"مشرف {target_id}"
    entries = tenant.manager.record_audit(
        actor_id, actor_name or f"مشرف {actor_id}", f"admin:{target_id}",
        f"المشرف {target_name} ({target_id})", changes, change_type=change_type,
        extra={"actor_username": actor_username or "", "target_admin_id": target_id},
    )
    await notify_owners_audit(context, entries)
    return entries


async def moderation_callback_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """حماية أزرار مركز الكلمات المحظورة (fw_) بصلاحية RBAC قبل تمريرها للوحدة."""
    query = update.callback_query
    if not query:
        return
    user_id = query.from_user.id
    if not is_bot_admin(user_id):
        try:
            await query.answer("⛔ هذه اللوحة مخصصة لمشرفي البوت فقط.", show_alert=True)
        except Exception:
            pass
        return
    if not has_bot_permission(user_id, "manage_filters"):
        try:
            await query.answer("⛔ لا تملك صلاحية إدارة الكلمات المحظورة والفلاتر.", show_alert=True)
        except Exception:
            pass
        return
    WAITING_STATES[user_id] = None
    moderation.clear_pending(user_id)
    CURRENT_GROUP.pop(user_id, None)
    content_guard.clear_pending(user_id)
    return await moderation.moderation_callback(update, context)


def _permission_for_action(action):
    """الصلاحية المطلوبة لكل إجراء إداري (None = متاح لأي مشرف في البوت)."""
    if not action:
        return None
    if action in ("manage_admins", "adm_add") or action.startswith("adm_"):
        return "manage_admins"
    if action.startswith("cg_"):
        return "manage_content_guard"
    if action == "manage_force_sub" or action.startswith("fs_"):
        return "manage_force_sub"
    if action.startswith("bc_") or action.startswith("bc"):
        return "broadcast"
    if action in ("manage_settings",) or action.startswith("cfg_"):
        return "manage_group_settings"
    filter_prefixes = (
        "manage_words", "add_word", "clear_words", "manage_emojis", "add_emoji", "clear_emojis",
        "manage_links", "toggle_block_all_links", "add_link", "clear_links",
        "manage_stickers", "toggle_block_stickers", "toggle_block_animated",
        "manage_purge", "purge_", "manage_tag_calls", "tcall_",
        "manage_silent", "toggle_silent", "silent_durations", "dur_", "set_silent_schedule", "edit_silent_msg",
        "manage_rescue", "rescue_", "manage_inline_bots", "inline_bot_",
    )
    if action.startswith(filter_prefixes):
        return "manage_filters"
    return None


def _scope_of_group(gid):
    return str(gid) if gid is not None else ""


def _admin_role_label(role):
    return tenant.ROLE_LABELS.get(role, role or "-")


def _groups_text_for_admin(entry, groups, channels):
    allowed = entry.get("allowed_groups") or []
    if entry.get("role") == tenant.ROLE_OWNER or tenant.WILDCARD in allowed:
        return "🌐 كل المجموعات والقنوات"
    if not allowed:
        return "لا توجد مجموعات مسموح بها"
    names = []
    for gid in allowed:
        name = groups.get(str(gid)) or channels.get(str(gid)) or f"#{gid}"
        names.append(name)
    return "، ".join(names)


def get_admin_management_text():
    data = load_data()
    groups = data.get("groups", {})
    channels = data.get("channels", {})
    admins = tenant.manager.list_admins()
    lines = [
        "👥 **إدارة المشرفين**",
        "",
        f"عدد الحسابات المسجلة: {len(admins)}",
        "المشرف الرئيسي (المالك) محمي ولا يمكن حذفه أو تعديل صلاحياته.",
        "",
    ]
    for e in admins:
        perms = e.get("permissions") or []
        if e.get("role") == tenant.ROLE_OWNER:
            perms_text = "كل الصلاحيات"
        else:
            perm_names = [tenant.PERMISSIONS.get(p, p).split(" (")[0] for p in perms if p in tenant.PERMISSIONS]
            perms_text = "، ".join(perm_names) if perm_names else "لا توجد صلاحيات"
        lines.extend([
            f"• **{e.get('name') or 'بدون اسم'}** — ID: `{e.get('id')}` — {_admin_role_label(e.get('role'))}",
            f"  ⚙️ الصلاحيات: {perms_text}",
            f"  🏘️ المجموعات المسموح بها: {_groups_text_for_admin(e, groups, channels)}",
            f"  📅 تاريخ الإضافة: {e.get('added_at') or '—'}",
        ])
    return "\n".join(lines)


def get_admin_management_keyboard():
    rows = []
    for e in tenant.manager.list_admins():
        uid = e.get("id")
        role = e.get("role")
        title = f"{'👑' if role == tenant.ROLE_OWNER else '🛡️' if role == tenant.ROLE_ADMIN else '🔹'} {e.get('name') or uid} ({uid})"
        rows.append([InlineKeyboardButton(title, callback_data=f"adm_view_{uid}")])
        if role != tenant.ROLE_OWNER:
            rows.append([
                InlineKeyboardButton("✏️ تعديل الصلاحيات", callback_data=f"adm_perm_{uid}"),
                InlineKeyboardButton("🏘️ إدارة المجموعات المسموحة", callback_data=f"adm_groups_{uid}"),
            ])
            rows.append([
                InlineKeyboardButton("🗑️ حذف المشرف", callback_data=f"adm_del_{uid}"),
            ])
    rows.append([InlineKeyboardButton("📜 سجل التعديلات", callback_data="adm_audit_0")])
    rows.append([InlineKeyboardButton("👤 إضافة مشرف جديد", callback_data="add_admin")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="main_menu")])
    return InlineKeyboardMarkup(rows)


def get_admin_view_text(entry):
    data = load_data()
    groups = data.get("groups", {})
    channels = data.get("channels", {})
    perms = entry.get("permissions") or []
    if entry.get("role") == tenant.ROLE_OWNER:
        perms_text = "كل الصلاحيات (مالك)"
    else:
        perms_text = "\n".join(
            f"• {tenant.PERMISSIONS[p]}" for p in tenant.PERMISSIONS if p in perms
        ) or "لا توجد صلاحيات"
    username = entry.get("username") or ""
    lines = [
        "👤 **بطاقة المشرف**",
        "",
        f"• الاسم: **{entry.get('name') or '-'}**",
        f"• Telegram ID: `{entry.get('id')}`",
        f"• اليوزر: {('@' + username.lstrip('@')) if username else '—'}",
        f"• الدور: {_admin_role_label(entry.get('role'))}",
        f"• تاريخ الإضافة: {entry.get('added_at') or '—'}",
        f"• المجموعات المسموح بها: {_groups_text_for_admin(entry, groups, channels)}",
        "",
        "⚙️ **الصلاحيات:**",
        perms_text,
    ]
    return "\n".join(lines)


def get_admin_view_keyboard(entry):
    uid = entry.get("id")
    rows = []
    if entry.get("role") != tenant.ROLE_OWNER:
        rows.append([InlineKeyboardButton("✏️ تعديل الصلاحيات", callback_data=f"adm_perm_{uid}"),
                     InlineKeyboardButton("🏘️ إدارة المجموعات المسموحة", callback_data=f"adm_groups_{uid}")])
        rows.append([InlineKeyboardButton("🗑️ حذف المشرف", callback_data=f"adm_del_{uid}")])
    rows.append([InlineKeyboardButton("🔙 رجوع لقائمة المشرفين", callback_data="manage_admins")])
    return InlineKeyboardMarkup(rows)


def get_admin_permissions_text(entry):
    lines = [
        f"✏️ **صلاحيات المشرف:** {entry.get('name')} (`{entry.get('id')}`)",
        "",
        f"الدور الحالي: {_admin_role_label(entry.get('role'))}",
        "",
        "اضغط على أي صلاحية لتفعيلها أو تعطيلها:",
    ]
    return "\n".join(lines)


def get_admin_permissions_keyboard(entry):
    uid = entry.get("id")
    role = entry.get("role")
    perms = entry.get("permissions") or []
    rows = []
    rows.append([
        InlineKeyboardButton(
            ("✅ " if role == tenant.ROLE_ADMIN else "") + "🛡️ مشرف إدارة",
            callback_data=f"adm_role_{uid}_{tenant.ROLE_ADMIN}",
        ),
        InlineKeyboardButton(
            ("✅ " if role == tenant.ROLE_MODERATOR else "") + "🔹 مشرف محدود",
            callback_data=f"adm_role_{uid}_{tenant.ROLE_MODERATOR}",
        ),
    ])
    for code, label in tenant.PERMISSIONS.items():
        mark = "✅" if code in perms else "⬜"
        rows.append([InlineKeyboardButton(f"{mark} {label}", callback_data=f"adm_toggle_{uid}_{code}")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data=f"adm_view_{uid}")])
    return InlineKeyboardMarkup(rows)


def get_admin_groups_text(entry):
    data = load_data()
    groups = data.get("groups", {})
    channels = data.get("channels", {})
    lines = [
        f"🏘️ **المجموعات المسموح بها للمشرف:** {entry.get('name')} (`{entry.get('id')}`)",
        "",
        f"الحالة الحالية: {_groups_text_for_admin(entry, groups, channels)}",
        "",
        "اضغط على مجموعة لتفعيل/تعطيل السماح بإدارتها:",
    ]
    return "\n".join(lines)


def get_admin_groups_keyboard(entry):
    data = load_data()
    groups = data.get("groups", {})
    channels = data.get("channels", {})
    uid = entry.get("id")
    allowed = entry.get("allowed_groups") or []
    wildcard = tenant.WILDCARD in allowed
    rows = [[InlineKeyboardButton(
        ("✅ " if wildcard else "⬜ ") + "🌐 السماح بكل المجموعات والقنوات",
        callback_data=f"adm_gall_{uid}",
    )]]
    shown = set()
    for gid, title in groups.items():
        shown.add(str(gid))
        mark = "✅" if (wildcard or str(gid) in allowed) else "⬜"
        rows.append([InlineKeyboardButton(f"{mark} 👥 {title}", callback_data=f"adm_gtog_{uid}_{gid}")])
    for cid, title in channels.items():
        if str(cid) in shown:
            continue
        mark = "✅" if (wildcard or str(cid) in allowed) else "⬜"
        rows.append([InlineKeyboardButton(f"{mark} 📡 {title}", callback_data=f"adm_gtog_{uid}_{cid}")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data=f"adm_view_{uid}")])
    return InlineKeyboardMarkup(rows)


def get_audit_text(page=0):
    entries = list(reversed(tenant.manager.list_audit(500)))
    page_size = 5
    total = len(entries)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(int(page or 0), total_pages - 1))
    chunk = entries[page * page_size:(page + 1) * page_size]
    lines = [
        "📜 **سجل تعديلات الإعدادات (للمالك فقط)**",
        "",
        f"إجمالي السجلات المحفوظة: {total}",
        "",
    ]
    if not chunk:
        lines.append("لا توجد تعديلات مسجّلة بعد.")
    for e in chunk:
        old = e.get("old")
        new = e.get("new")
        def _fmt(v):
            if isinstance(v, bool):
                return "مفعّل" if v else "معطّل"
            if isinstance(v, (list, dict)):
                return tenant.json.dumps(v, ensure_ascii=False)[:80]
            return str(v)[:80]
        lines.append(
            f"#{e.get('id')} — {e.get('time')}\n"
            f"👤 {e.get('actor_name')} (`{e.get('actor_id')}`) — 👥 {e.get('group_name')}\n"
            f"⚙️ {e.get('label') or e.get('field')}: {_fmt(old)} ← {_fmt(new)}"
        )
    return "\n".join(lines), page, total_pages


def get_audit_keyboard(page, total_pages):
    rows = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_audit_{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"adm_audit_{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🔙 رجوع لإدارة المشرفين", callback_data="manage_admins")])
    return InlineKeyboardMarkup(rows)


# ---------- الإذاعة: لقطة محتوى + إعادة استخدام ----------
def serialize_markup(markup):
    if markup is None:
        return None
    try:
        if hasattr(markup, "to_dict"):
            return markup.to_dict()
        if isinstance(markup, dict):
            return copy.deepcopy(markup)
    except Exception:
        pass
    return None


def deserialize_markup(data):
    if not data or not isinstance(data, dict):
        return None
    rows = []
    for row in data.get("inline_keyboard", []) or []:
        new_row = []
        for b in row:
            if not isinstance(b, dict):
                continue
            text = b.get("text") or "زر"
            if b.get("url"):
                new_row.append(InlineKeyboardButton(text, url=b["url"]))
            elif b.get("callback_data"):
                new_row.append(InlineKeyboardButton(text, callback_data=b["callback_data"]))
            else:
                new_row.append(InlineKeyboardButton(text, url="https://t.me"))
        if new_row:
            rows.append(new_row)
    if not rows:
        return None
    try:
        return InlineKeyboardMarkup(rows)
    except Exception:
        return None


def snapshot_message_content(msg):
    """لقطة قابلة للحفظ من محتوى رسالة الإذاعة (بدون حفظ أي ملف على القرص)."""
    snap = {"kind": "text", "text": None, "caption": None, "file_id": None,
            "parse_mode": getattr(msg, "parse_mode", None)}
    if msg is None:
        return snap
    photo = getattr(msg, "photo", None)
    if photo:
        try:
            snap["kind"] = "photo"
            snap["file_id"] = photo[-1].file_id
            snap["caption"] = getattr(msg, "caption", None)
            return snap
        except Exception:
            pass
    for attr, kind in (("video", "video"), ("animation", "animation"), ("audio", "audio"),
                       ("voice", "voice"), ("video_note", "video_note"), ("sticker", "sticker"),
                       ("document", "document")):
        obj = getattr(msg, attr, None)
        if obj is not None:
            snap["kind"] = kind
            snap["file_id"] = getattr(obj, "file_id", None)
            snap["caption"] = getattr(msg, "caption", None)
            return snap
    snap["text"] = getattr(msg, "text", None)
    return snap


def get_broadcast_result_keyboard(hist_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔁 إذاعة مرة أخرى لنفس المجموعة", callback_data=f"bc_again_same_{hist_id}")],
        [InlineKeyboardButton("🏘️ إذاعة لمجموعة أخرى", callback_data=f"bc_again_group_{hist_id}")],
        [InlineKeyboardButton("📢 إذاعة لقناة أخرى", callback_data=f"bc_again_channel_{hist_id}")],
        [InlineKeyboardButton("✏️ تعديل الرسالة وإعادة إرسالها", callback_data=f"bc_edit_{hist_id}")],
        [InlineKeyboardButton("🔙 العودة إلى قائمة الإذاعة", callback_data="bc_start")],
    ])


async def _send_snapshot_to_target(context, target_id, hist, markup_obj):
    """إعادة إرسال محتوى إذاعة محفوظة إلى وجهة واحدة."""
    source_chat = hist.get("source_chat_id")
    source_msg = hist.get("source_message_id")
    if source_chat is not None and source_msg is not None:
        try:
            await context.bot.copy_message(
                chat_id=int(target_id), from_chat_id=int(source_chat),
                message_id=int(source_msg), reply_markup=markup_obj,
            )
            return "ok"
        except Exception:
            pass
    content = hist.get("content") or {}
    kind = content.get("kind") or "text"
    try:
        if kind == "photo":
            await context.bot.send_photo(chat_id=int(target_id), photo=content.get("file_id"),
                                         caption=content.get("caption") or "", reply_markup=markup_obj)
        elif kind == "video":
            await context.bot.send_video(chat_id=int(target_id), video=content.get("file_id"),
                                         caption=content.get("caption") or "", reply_markup=markup_obj)
        elif kind == "animation":
            await context.bot.send_animation(chat_id=int(target_id), animation=content.get("file_id"),
                                             caption=content.get("caption") or "", reply_markup=markup_obj)
        elif kind == "document":
            await context.bot.send_document(chat_id=int(target_id), document=content.get("file_id"),
                                            caption=content.get("caption") or "", reply_markup=markup_obj)
        elif kind == "audio":
            await context.bot.send_audio(chat_id=int(target_id), audio=content.get("file_id"),
                                         caption=content.get("caption") or "", reply_markup=markup_obj)
        elif kind == "voice":
            await context.bot.send_voice(chat_id=int(target_id), voice=content.get("file_id"),
                                         caption=content.get("caption") or "", reply_markup=markup_obj)
        elif kind == "sticker":
            await context.bot.send_sticker(chat_id=int(target_id), sticker=content.get("file_id"),
                                           reply_markup=markup_obj)
        elif kind == "video_note":
            await context.bot.send_video_note(chat_id=int(target_id), video_note=content.get("file_id"),
                                              reply_markup=markup_obj)
        else:
            await context.bot.send_message(chat_id=int(target_id), text=content.get("text") or "",
                                           reply_markup=markup_obj)
        return "ok"
    except Exception as exc:
        return _classify_send_error(exc)


async def reuse_broadcast(context, user_id, hist_id, target_ids, status_msg, target_desc,
                          actor_name="", actor_username=""):
    """يعيد استخدام محتوى إذاعة محفوظة ويسجّل النتيجة في السجل."""
    hist = tenant.manager.get_broadcast(hist_id)
    if not hist:
        await safe_edit_text(status_msg, "❌ لم يتم العثور على الإذاعة الأصلية.", reply_markup=get_back_keyboard())
        return
    markup_obj = deserialize_markup(hist.get("markup"))
    await status_msg.edit_text("⏳ جاري إعادة الإذاعة...")
    findings = []
    for t in target_ids:
        status = await _send_snapshot_to_target(context, t, hist, markup_obj)
        findings.append((str(t), status))
    sent = sum(1 for _, s in findings if s == "ok")
    failed = len(findings) - sent
    actor_name = actor_name or _LAST_BROADCAST_ACTOR.get("name") or f"مشرف {user_id}"
    new_hist = tenant.manager.save_broadcast({
        "actor_id": int(user_id), "actor_name": actor_name,
        "actor_username": actor_username or _LAST_BROADCAST_ACTOR.get("username", ""),
        "type": hist.get("type"), "target_desc": target_desc,
        "target_ids": [str(t) for t in target_ids],
        "pin": False, "source_chat_id": hist.get("source_chat_id"),
        "source_message_id": hist.get("source_message_id"),
        "content": hist.get("content"), "markup": hist.get("markup"),
        "sent": sent, "failed": failed, "total": len(findings),
        "results": [{"target": t, "status": s} for t, s in findings],
        "reused_from": hist.get("id"),
    })
    report = (
        f"✅ تمت إعادة الإذاعة!\n- 🎯 الهدف: {target_desc}\n"
        f"- نجاح: {sent}\n- فشل: {failed}\n- 🆔 رقم العملية: {new_hist.get('id')}"
    )
    await status_msg.edit_text(report, reply_markup=get_broadcast_result_keyboard(new_hist.get("id")))


_LAST_BROADCAST_ACTOR = {}
_LAST_ACTOR_NAMES = {}


async def button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    action = query.data

    # زر التحقق من الاشتراك الإجباري متاح لأي عضو داخل المجموعة (وليس فقط أدمن البوت)
    if action == "fs_recheck" or action.startswith("fs_recheck_"):
        await handle_force_sub_recheck(update, context)
        return

    await query.answer()

    # زر إلغاء الوضع الصامت يظهر داخل المجموعة، ومتاح لمشرفي هذه المجموعة فعلياً (فحص حي)
    if action == "cancel_silent":
        chat_id = query.message.chat.id
        allowed = is_main_admin(user_id) or await is_real_group_admin(context, chat_id, user_id)
        if not allowed:
            try:
                await context.bot.answer_callback_query(query.id, "❌ هذا الزر مخصص لمشرفي المجموعة فقط.", show_alert=True)
            except Exception:
                pass
            return
        bot_data = load_data()
        cfg = ensure_group_cfg(bot_data, chat_id)
        old_until = cfg["silent_mode"].get("until_timestamp", 0)
        cfg["silent_mode"]["until_timestamp"] = 0
        save_data(bot_data)
        _, actor_name, actor_username = _actor_from_query(query)
        await record_group_audit(
            context, user_id, actor_name, actor_username, chat_id,
            {"silent_mode": {"until_timestamp": old_until}},
            {"silent_mode": {"until_timestamp": 0}},
            change_type="silent_cancel",
        )
        try:
            await query.message.edit_text("✅ تم إلغاء الوضع الصامت، يمكن للأعضاء الكتابة الآن.")
        except Exception:
            await context.bot.send_message(chat_id, "✅ تم إلغاء الوضع الصامت، يمكن للأعضاء الكتابة الآن.")
        return

    if not is_bot_admin(user_id):
        await query.message.reply_text("❌ عذراً، هذه اللوحة مخصصة للمشرفين فقط.")
        return

    # الأزرار داخل لوحات المجموعات تحمل معرّف المجموعة بالشكل G<id>|<الإجراء>
    gid_ctx = None
    m = re.match(r"^G(-?\d+)\|(.+)$", action, re.DOTALL)
    if m:
        gid_ctx = m.group(1)
        action = m.group(2)

    # أزرار لوحة حماية المحتوى تُنشأ داخل الوحدة دون بادئة المجموعة أحياناً.
    # نعيد ربطها بالمجموعة التي اختارها المشرف عند فتح اللوحة، بدلاً من تمريرها
    # إلى المعالج العام الذي لا يعرف سياق المجموعة.
    if action.startswith("cg_") and gid_ctx is None and action != "cg_menu":
        selected_gid = CURRENT_GROUP.get(user_id)
        if selected_gid:
            if not await can_manage_group(context, user_id, selected_gid):
                CURRENT_GROUP.pop(user_id, None)
                await safe_edit_text(query.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard())
                return
            if not has_bot_permission(user_id, "manage_content_guard"):
                await safe_edit_text(query.message, "⛔ لا تملك صلاحية إدارة حماية المحتوى.", reply_markup=get_back_keyboard())
                return
            query.data = f"G{selected_gid}|{action}"
            await content_guard.callback(update, context)
            return

    # أي ضغطة زر تُلغي أي انتظار نص سابق (الأزرار التي تحتاج نصاً تعيد ضبط الحالة بنفسها بعد ذلك)
    WAITING_STATES[user_id] = None
    moderation.clear_pending(user_id)
    content_guard.clear_pending(user_id)

    # ---------- فرض صلاحيات RBAC على كل إجراء ----------
    required_perm = _permission_for_action(action)
    if required_perm and not has_bot_permission(user_id, required_perm):
        await safe_edit_text(
            query.message,
            "⛔ **لا تملك الصلاحية المطلوبة لهذا الإجراء.**\n\n"
            "تواصل مع المشرف الرئيسي لمنحك الصلاحية المناسبة.",
            reply_markup=get_back_keyboard()
        )
        return

    bot_data = load_data()
    is_main = is_main_admin(user_id)

    # ---------- 👥 إدارة المشرفين (للمشرف الرئيسي فقط) ----------
    if action == "manage_admins" or action.startswith("adm_"):
        if not is_main:
            await safe_edit_text(query.message, "⛔ إدارة المشرفين متاحة للمشرف الرئيسي فقط.", reply_markup=get_back_keyboard())
            return
        if action == "manage_admins":
            await query.message.edit_text(get_admin_management_text(), parse_mode='Markdown',
                                          reply_markup=get_admin_management_keyboard())
        elif action.startswith("adm_view_"):
            uid = action.replace("adm_view_", "")
            entry = tenant.manager.get_admin(uid)
            if not entry:
                await safe_edit_text(query.message, "❌ المشرف غير موجود.", reply_markup=get_admin_management_keyboard())
            else:
                await query.message.edit_text(get_admin_view_text(entry), parse_mode='Markdown',
                                              reply_markup=get_admin_view_keyboard(entry))
        elif action.startswith("adm_perm_"):
            uid = action.replace("adm_perm_", "")
            entry = tenant.manager.get_admin(uid)
            if not entry:
                await safe_edit_text(query.message, "❌ المشرف غير موجود.", reply_markup=get_admin_management_keyboard())
            elif entry.get("role") == tenant.ROLE_OWNER:
                await safe_edit_text(query.message, "👑 صلاحيات المشرف الرئيسي محمية ولا يمكن تعديلها.",
                                     reply_markup=get_admin_view_keyboard(entry))
            else:
                await query.message.edit_text(get_admin_permissions_text(entry), parse_mode='Markdown',
                                              reply_markup=get_admin_permissions_keyboard(entry))
        elif action.startswith("adm_role_"):
            m2 = re.match(r"^adm_role_(\d+)_(admin|moderator)$", action)
            entry = tenant.manager.get_admin(m2.group(1)) if m2 else None
            if m2 and entry:
                before_entry = entry
                _, actor_name, actor_username = _actor_from_query(query)
                _, rbac_status = tenant.manager.set_role(int(m2.group(1)), m2.group(2), bot_data)
                if rbac_status == "ok":
                    save_data(bot_data)
                    entry = tenant.manager.get_admin(int(m2.group(1)))
                    await record_admin_audit(context, user_id, actor_name, actor_username,
                                             int(m2.group(1)), before_entry, entry,
                                             change_type="rbac_role")
            await safe_edit_text(query.message, get_admin_permissions_text(entry) if entry else "❌ المشرف غير موجود.",
                                 reply_markup=get_admin_permissions_keyboard(entry) if entry else get_admin_management_keyboard())
        elif action.startswith("adm_toggle_"):
            m2 = re.match(r"^adm_toggle_(\d+)_([a-z_]+)$", action)
            entry = tenant.manager.get_admin(m2.group(1)) if m2 else None
            if m2 and entry and m2.group(2) in tenant.PERMISSIONS:
                before_entry = entry
                _, actor_name, actor_username = _actor_from_query(query)
                _, rbac_status = tenant.manager.toggle_permission(int(m2.group(1)), m2.group(2), bot_data)
                if rbac_status == "ok":
                    save_data(bot_data)
                    entry = tenant.manager.get_admin(int(m2.group(1)))
                    await record_admin_audit(context, user_id, actor_name, actor_username,
                                             int(m2.group(1)), before_entry, entry,
                                             change_type="rbac_permission")
            await safe_edit_text(query.message, get_admin_permissions_text(entry) if entry else "❌ المشرف غير موجود.",
                                 reply_markup=get_admin_permissions_keyboard(entry) if entry else get_admin_management_keyboard())
        elif action.startswith("adm_groups_"):
            uid = action.replace("adm_groups_", "")
            entry = tenant.manager.get_admin(uid)
            if not entry:
                await safe_edit_text(query.message, "❌ المشرف غير موجود.", reply_markup=get_admin_management_keyboard())
            elif entry.get("role") == tenant.ROLE_OWNER:
                await safe_edit_text(query.message, "👑 المالك يملك الوصول إلى كل المجموعات تلقائياً.",
                                     reply_markup=get_admin_view_keyboard(entry))
            else:
                await query.message.edit_text(get_admin_groups_text(entry), parse_mode='Markdown',
                                              reply_markup=get_admin_groups_keyboard(entry))
        elif action.startswith("adm_gall_"):
            uid = action.replace("adm_gall_", "")
            entry = tenant.manager.get_admin(uid)
            if entry and entry.get("role") != tenant.ROLE_OWNER:
                before_entry = entry
                _, actor_name, actor_username = _actor_from_query(query)
                currently_all = tenant.WILDCARD in (entry.get("allowed_groups") or [])
                _, rbac_status = tenant.manager.set_all_groups(int(uid), not currently_all, bot_data)
                if rbac_status == "ok":
                    save_data(bot_data)
                    entry = tenant.manager.get_admin(uid)
                    await record_admin_audit(context, user_id, actor_name, actor_username,
                                             int(uid), before_entry, entry,
                                             change_type="rbac_groups")
            await safe_edit_text(query.message, get_admin_groups_text(entry) if entry else "❌ المشرف غير موجود.",
                                 reply_markup=get_admin_groups_keyboard(entry) if entry else get_admin_management_keyboard())
        elif action.startswith("adm_gtog_"):
            m2 = re.match(r"^adm_gtog_(\d+)_(-?\d+)$", action)
            entry = tenant.manager.get_admin(m2.group(1)) if m2 else None
            if m2 and entry and entry.get("role") != tenant.ROLE_OWNER:
                before_entry = entry
                _, actor_name, actor_username = _actor_from_query(query)
                _, rbac_status = tenant.manager.toggle_allowed_group(int(m2.group(1)), m2.group(2), bot_data)
                if rbac_status == "ok":
                    save_data(bot_data)
                    entry = tenant.manager.get_admin(int(m2.group(1)))
                    await record_admin_audit(context, user_id, actor_name, actor_username,
                                             int(m2.group(1)), before_entry, entry,
                                             change_type="rbac_groups")
            await safe_edit_text(query.message, get_admin_groups_text(entry) if entry else "❌ المشرف غير موجود.",
                                 reply_markup=get_admin_groups_keyboard(entry) if entry else get_admin_management_keyboard())
        elif action.startswith("adm_del_yes_"):
            uid = action.replace("adm_del_yes_", "")
            before_entry = tenant.manager.get_admin(uid)
            _, actor_name, actor_username = _actor_from_query(query)
            ok, status = tenant.manager.remove_admin(int(uid) if str(uid).lstrip('-').isdigit() else uid, bot_data)
            if ok:
                save_data(bot_data)
                if str(uid).lstrip('-').isdigit():
                    await record_admin_audit(context, user_id, actor_name, actor_username,
                                             int(uid), before_entry, None, change_type="rbac_delete")
                await query.message.edit_text(
                    f"✅ تم حذف المشرف `{uid}` وإلغاء صلاحياته الإدارية.\nلم تُحذف أي بيانات مجموعات أو إعدادات.",
                    parse_mode='Markdown', reply_markup=get_admin_management_keyboard()
                )
            else:
                reason = "المشرف الرئيسي محمي ولا يمكن حذفه." if status == "owner_protected" else "المشرف غير موجود."
                await safe_edit_text(query.message, f"⚠️ {reason}", reply_markup=get_admin_management_keyboard())
        elif action.startswith("adm_del_"):
            uid = action.replace("adm_del_", "")
            entry = tenant.manager.get_admin(uid)
            if not entry:
                await safe_edit_text(query.message, "❌ المشرف غير موجود.", reply_markup=get_admin_management_keyboard())
            elif entry.get("role") == tenant.ROLE_OWNER:
                await safe_edit_text(query.message, "👑 المشرف الرئيسي محمي ولا يمكن حذفه.", reply_markup=get_admin_view_keyboard(entry))
            else:
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ نعم، احذف المشرف", callback_data=f"adm_del_yes_{uid}")],
                    [InlineKeyboardButton("❌ تراجع", callback_data=f"adm_view_{uid}")],
                ])
                await query.message.edit_text(
                    f"⚠️ **تأكيد حذف المشرف**\n\nالاسم: {escape_markdown(entry.get('name') or '')}\nID: `{uid}`\n\n"
                    "سيتم إلغاء صلاحياته الإدارية في البوت دون حذف بيانات المجموعات أو إعداداتها. هل أنت متأكد؟",
                    parse_mode='Markdown', reply_markup=kb
                )
        elif action.startswith("adm_audit_"):
            try:
                page = int(action.replace("adm_audit_", ""))
            except ValueError:
                page = 0
            text, page, total_pages = get_audit_text(page)
            await query.message.edit_text(text, parse_mode='Markdown', reply_markup=get_audit_keyboard(page, total_pages))
        return

    # ---------- 🔁 إعادة استخدام الإذاعة (الأزرار التي تظهر بعد الإرسال) ----------
    if action.startswith("bc_again_") or action.startswith("bc_edit_"):
        actor_id, actor_name, actor_username = _actor_from_query(query)
        _LAST_BROADCAST_ACTOR.clear()
        _LAST_BROADCAST_ACTOR.update({"id": actor_id, "name": actor_name, "username": actor_username})
        if action.startswith("bc_again_same_"):
            hid = action.replace("bc_again_same_", "")
            hist = tenant.manager.get_broadcast(hid)
            if not hist:
                await safe_edit_text(query.message, "❌ لم يتم العثور على الإذاعة.", reply_markup=get_back_keyboard("bc_start"))
                return
            allowed_targets = []
            for t in hist.get("target_ids", []):
                if await can_manage_group(context, user_id, t, permission="broadcast"):
                    allowed_targets.append(t)
            if not allowed_targets:
                await safe_edit_text(query.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard("bc_start"))
                return
            await reuse_broadcast(context, user_id, hid, allowed_targets, query.message,
                                  hist.get("target_desc") or "نفس الهدف", actor_name, actor_username)
        elif action.startswith("bc_again_group_"):
            hid = action.replace("bc_again_group_", "")
            groups = await filter_manageable(context, user_id, bot_data.get("groups", {}))
            if not groups:
                await safe_edit_text(query.message, "❌ لا توجد مجموعات تملك صلاحية الإذاعة إليها.", reply_markup=get_back_keyboard("bc_start"))
                return
            rows = [[InlineKeyboardButton(f"👥 {title}", callback_data=f"bc_again_pick_{hid}_{gid}")] for gid, title in groups.items()]
            rows.append([InlineKeyboardButton("🔙 رجوع", callback_data=f"bc_again_same_{hid}")])
            await query.message.edit_text("🏘️ **اختر المجموعة الجديدة للإذاعة:**\n\nسيُعاد استخدام نفس محتوى الإذاعة الأصلية.",
                                          parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(rows))
        elif action.startswith("bc_again_channel_"):
            hid = action.replace("bc_again_channel_", "")
            channels = await filter_manageable(context, user_id, bot_data.get("channels", {}))
            if not channels:
                await safe_edit_text(query.message, "❌ لا توجد قنوات تملك صلاحية الإذاعة إليها.", reply_markup=get_back_keyboard("bc_start"))
                return
            rows = [[InlineKeyboardButton(f"📡 {title}", callback_data=f"bc_again_pick_{hid}_{cid}")] for cid, title in channels.items()]
            rows.append([InlineKeyboardButton("🔙 رجوع", callback_data=f"bc_again_same_{hid}")])
            await query.message.edit_text("📢 **اختر القناة الجديدة للإذاعة:**\n\nسيُعاد استخدام نفس محتوى الإذاعة الأصلية.",
                                          parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(rows))
        elif action.startswith("bc_again_pick_"):
            m2 = re.match(r"^bc_again_pick_(\d+)_(-?\d+)$", action)
            if not m2:
                await safe_edit_text(query.message, "❌ طلب غير صالح.", reply_markup=get_back_keyboard("bc_start"))
                return
            hid, target_id = m2.group(1), m2.group(2)
            name = bot_data.get("groups", {}).get(target_id) or bot_data.get("channels", {}).get(target_id)
            if not name:
                await safe_edit_text(query.message, "❌ الهدف غير مسجّل.", reply_markup=get_back_keyboard("bc_start"))
                return
            if not await can_manage_group(context, user_id, target_id, permission="broadcast"):
                await safe_edit_text(query.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard("bc_start"))
                return
            await reuse_broadcast(context, user_id, hid, [target_id], query.message, f"🎯 {name}", actor_name, actor_username)
        elif action.startswith("bc_edit_"):
            hid = action.replace("bc_edit_", "")
            hist = tenant.manager.get_broadcast(hid)
            if not hist:
                await safe_edit_text(query.message, "❌ لم يتم العثور على الإذاعة.", reply_markup=get_back_keyboard("bc_start"))
                return
            allowed_targets = []
            for t in hist.get("target_ids", []):
                if await can_manage_group(context, user_id, t, permission="broadcast"):
                    allowed_targets.append(t)
            if not allowed_targets:
                await safe_edit_text(query.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard("bc_start"))
                return
            WAITING_STATES[user_id] = f"bc_edit_{hid}"
            await query.message.edit_text(
                "✏️ **أرسل الآن الرسالة الجديدة (نصاً أو صورة/فيديو/ملفاً) وسيتم إرسالها إلى نفس الوجهات:**\n"
                f"- 🎯 {escape_markdown(hist.get('target_desc') or '')}",
                parse_mode='Markdown', reply_markup=get_back_keyboard("bc_start")
            )
        return

    # ---------- إعدادات خاصة بكل مجموعة: اختيار المجموعة أولاً ثم فحص الصلاحية على كل إجراء ----------
    if is_scoped_action(action):
        if not gid_ctx:
            if action in SCOPE_ENTRY_ACTIONS:
                await show_group_chooser(query, context, user_id, action, bot_data)
            else:
                await safe_edit_text(
                    query.message,
                    "⚠️ انتهت صلاحية هذه اللوحة، افتحها من جديد من القائمة الرئيسية.",
                    reply_markup=get_back_keyboard()
                )
            return

        if not await can_manage_group(context, user_id, gid_ctx):
            CURRENT_GROUP.pop(user_id, None)
            await safe_edit_text(query.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard())
            return

        cfg = ensure_group_cfg(bot_data, gid_ctx)
        CURRENT_GROUP[user_id] = gid_ctx
        # لوحة حماية المحتوى الإباحي/العنيف: تعمل بنطاق المجموعة المختارة (G<id>|cg_...)
        if action.startswith("cg_"):
            if not has_bot_permission(user_id, "manage_content_guard"):
                await safe_edit_text(query.message, "⛔ لا تملك صلاحية إدارة حماية المحتوى.", reply_markup=get_back_keyboard())
                return
            await content_guard.callback(update, context)
            return
        await scoped_action_handler(query, context, user_id, action, gid_ctx, bot_data, cfg, is_main)
        return

    # ---------- الاشتراك الإجباري: كل إجراء يحمل معرّف مجموعة يُفحص عليه الصلاحية ----------
    fs_gid = fs_gid_from_action(action)
    if fs_gid is not None and not await can_manage_group(context, user_id, fs_gid):
        await safe_edit_text(query.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard())
        return

    if action == "main_menu":
        WAITING_STATES[user_id] = None
        TEMP_BROADCAST.pop(user_id, None)
        CURRENT_GROUP.pop(user_id, None)
        await query.message.edit_text("أهلاً بك في لوحة التحكم الإدارية! 🛠️", reply_markup=get_main_admin_keyboard(is_main))

    elif action == "show_cmd_help":
        help_text = (
            "📖 **دليل أوامر الإشراف السريعة للمجموعات:**\n\n"
            "يمكنك استخدام هذه الأوامر مباشرة داخل المجموعة (بالرد على الرسالة):\n\n"
            "• `/حظر` : حظر المستخدم نهائياً.\n"
            "• `/حظر 10m` أو `/حظر 2h` : حظر مؤقت.\n"
            "• `/كتم` أو `/كتم 30m` : كتم المستخدم.\n"
            "• `/الغاء_الحظر` : إزالة الحظر عن المستخدم بالرد عليه.\n"
            "• `/الغاء_الكتم` : السماح للمستخدم بالكتابة مجدداً بالرد عليه.\n\n"
            "🧹 **أوامر مسح الرسائل (بدون رد):**\n"
            "• `مسح 100` أو `بوت امسح 100` : حذف آخر 100 رسالة (صور، فيديو، صوتيات... أي نوع).\n"
            "• `مسح 1000` : حذف آخر 1000 رسالة.\n"
            f"• الحد الأقصى: {PURGE_MAX_COUNT} رسالة في الأمر الواحد.\n"
            "• شرط التنفيذ: أن يكون المنفّذ مشرفاً في البوت **ومشرفاً في المجموعة** معاً.\n"
            "• يمكنك إضافة أوامر مسح أخرى من زر «🧹 أوامر مسح الرسائل».\n\n"
            "🏷️ **التاغ الجماعي (داخل المجموعة):**\n"
            "• ناد البوت داخل المجموعة بمنشن يوزره ثم كلمة النداء، مثال: `@يوزر_البوت طاق` "
            "(أو `/طاق` أو كلمة «طاق» وحدها). فيرد عليك البوت ليطلب رسالتك، ثم تختار الفئة "
            "(آخر 7 / 20 / 30 / 60 يوماً أو الجميع أو «🌐 تاغ الكل»)، ثم تضغط «🏷️ طاق».\n"
            "• 🌐 **تاغ الكل:** منشن كل أعضاء المجموعة (لمشرفي المجموعة فقط) من زر «تاغ الكل» في القائمة، "
            "أو مباشرة بالأمر `/tageveryone` أو `/طاق_الكل`.\n"
            "• يمكنك كتابة الرسالة بعد الكلمة مباشرة، أو الرد بالنداء على رسالة ليُستخدم نصها.\n"
            "• كلمات النداء قابلة للتغيير لكل مجموعة من زر «🏷️ إعدادات منادات التاغ» في هذه اللوحة.\n"
            f"• يُمنشَن {TAG_BATCH_SIZE} أعضاء في كل رسالة، ويظهر زر «🛑 إلغاء التاغ» لمشرفي البوت والمجموعة فقط.\n"
            "• يعتمد التاغ على الأعضاء الذين رصدهم البوت (آخر رسالة كتبوها)، فيبدأ الرصد من لحظة تشغيل هذه الميزة.\n\n"
            "📣 **الإذاعة:** تختار أولاً الهدف (مجموعة/قناة) ثم تكتب الرسالة ثم تؤكد الإرسال. "
            "خيار «إذاعة للجميع» منفصل ويطلب تأكيداً إضافياً، وفي آخر خطوة تختار بين «إرسال عادي» و«إرسال مع تثبيت».\n\n"
            "🆘 **نداء الاستغاثة:** إذا كتب الأعضاء كلمة النداء المحددة عدداً من المرات المتتالية "
            "داخل المجموعة، يتم تفعيل الوضع الصامت تلقائياً."
        )
        await safe_edit_text(query.message, help_text, reply_markup=get_back_keyboard())

    # ---------- الإحصائيات وسجل المجموعات (جديد) ----------
    elif action == "show_stats":
        try:
            allowed = await allowed_group_ids(context, user_id, bot_data)
            await query.message.edit_text(
                build_stats_html(bot_data, allowed),
                parse_mode='HTML',
                reply_markup=get_back_keyboard(),
                disable_web_page_preview=True
            )
        except Exception:
            logging.exception("فشل عرض الإحصائيات")
            await query.message.edit_text("❌ تعذّر عرض الإحصائيات حالياً.", reply_markup=get_back_keyboard())

    # ---------- إخراج البوت من مجموعة عبر الإشعار (جديد) ----------
    elif action.startswith("leave_ask_"):
        gid = action.replace("leave_ask_", "")
        if not await can_manage_group(context, user_id, gid):
            await safe_reply_text(query.message, NO_PERMISSION_TEXT)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ نعم، غادر الآن", callback_data=f"leave_do_{gid}")],
            [InlineKeyboardButton("❌ تراجع", callback_data="dismiss_msg")]
        ])
        await query.message.reply_text(
            f"⚠️ هل أنت متأكد من إخراج البوت من هذه الدردشة؟\n`{gid}`",
            parse_mode='Markdown',
            reply_markup=kb
        )

    elif action.startswith("leave_do_"):
        gid = action.replace("leave_do_", "")
        if not await can_manage_group(context, user_id, gid):
            await safe_edit_text(query.message, NO_PERMISSION_TEXT)
            return
        try:
            await context.bot.leave_chat(int(gid))
            await query.message.edit_text("✅ غادر البوت الدردشة بنجاح.")
        except Exception as e:
            await query.message.edit_text(f"❌ تعذّرت المغادرة: {e}")

    elif action == "dismiss_msg":
        try:
            await query.message.delete()
        except Exception:
            pass

    # ---------- الاشتراك الإجباري ----------
    elif action == "manage_force_sub":
        allowed = await allowed_group_ids(context, user_id, bot_data)
        await query.message.edit_text(
            "📢 **إدارة الاشتراك الإجباري**\n\n"
            "من هنا يمكنك تفعيل الاشتراك الإجباري بشكل مستقل لكل مجموعة على حدة، بحيث يُطلب من "
            "الأعضاء الاشتراك في قناة محددة (خاصة بتلك المجموعة) قبل السماح لهم بالكتابة.\n\n"
            "💡 تُرسل رسالة التنبيه مع منشن (تاغ) للعضو المعني ليعلم أنها موجهة له خصيصاً.",
            parse_mode='Markdown',
            reply_markup=get_force_sub_list_keyboard(bot_data, allowed)
        )

    elif action == "fs_add_new":
        allowed = await allowed_group_ids(context, user_id, bot_data)
        visible = bot_data.get("groups", {}) if allowed is None else {g: t for g, t in bot_data.get("groups", {}).items() if g in allowed}
        if not visible:
            await query.message.edit_text(
                "❌ لا توجد مجموعات تملك صلاحية إدارتها. أضف البوت إلى مجموعة أنت مشرف فيها أولاً ثم أعد المحاولة.",
                reply_markup=get_back_keyboard("manage_force_sub")
            )
            return
        await query.message.edit_text(
            "🎯 **اختر المجموعة التي تريد تفعيل الاشتراك الإجباري لها:**",
            parse_mode='Markdown',
            reply_markup=get_force_sub_new_group_keyboard(bot_data, allowed)
        )

    elif action.startswith("fs_new_group_"):
        gid = action.replace("fs_new_group_", "")
        try:
            bot_member = await context.bot.get_chat_member(int(gid), context.bot.id)
            if bot_member.status not in ['administrator', 'creator']:
                await query.message.edit_text(
                    "❌ البوت ليس مشرفاً داخل هذه المجموعة.\n"
                    "يرجى ترقية البوت إلى مشرف داخل المجموعة أولاً، ثم إعادة المحاولة.",
                    reply_markup=get_back_keyboard("manage_force_sub")
                )
                return
        except Exception:
            await query.message.edit_text(
                "❌ تعذّر التحقق من صلاحيات البوت داخل المجموعة. تأكد أن البوت لا يزال داخل المجموعة.",
                reply_markup=get_back_keyboard("manage_force_sub")
            )
            return

        WAITING_STATES[user_id] = f"fs_forward_channel_{gid}"
        await query.message.edit_text(
            "📩 **قم الآن بإعادة توجيه (Forward) أي رسالة من القناة المطلوب الاشتراك الإجباري بها إلى هنا.**\n\n"
            "⚠️ تأكد أن البوت مشرف داخل القناة قبل المتابعة، وإلا لن يتمكن من التحقق من اشتراك الأعضاء.",
            parse_mode='Markdown',
            reply_markup=get_back_keyboard("manage_force_sub")
        )

    elif action.startswith("fs_manage_"):
        gid = action.replace("fs_manage_", "")
        cfg = bot_data.get("force_sub_groups", {}).get(gid)
        if not cfg:
            allowed = await allowed_group_ids(context, user_id, bot_data)
            await query.message.edit_text("❌ لا يوجد إعداد لهذه المجموعة.", reply_markup=get_force_sub_list_keyboard(bot_data, allowed))
            return
        await safe_edit_text(
            query.message,
            format_force_sub_info(gid, cfg, bot_data.get("groups", {})),
            reply_markup=get_force_sub_manage_keyboard(gid, cfg)
        )

    elif action.startswith("fs_toggle_"):
        gid = action.replace("fs_toggle_", "")
        cfg = bot_data.get("force_sub_groups", {}).get(gid)
        if not cfg:
            allowed = await allowed_group_ids(context, user_id, bot_data)
            await query.message.edit_text("❌ لا يوجد إعداد لهذه المجموعة.", reply_markup=get_force_sub_list_keyboard(bot_data, allowed))
            return
        before_fs = copy.deepcopy(cfg)
        cfg["enabled"] = not cfg.get("enabled", False)
        cfg["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        save_data(bot_data)
        _, actor_name, actor_username = _actor_from_query(query)
        await record_force_sub_audit(context, user_id, actor_name, actor_username, gid, before_fs, cfg)
        await safe_edit_text(
            query.message,
            format_force_sub_info(gid, cfg, bot_data.get("groups", {})),
            reply_markup=get_force_sub_manage_keyboard(gid, cfg)
        )

    elif action.startswith("fs_disable_"):
        # زر إلغاء صريح: يعطّل الاشتراك الإجباري لهذه المجموعة تحديداً فوراً (بدون حذف الإعداد المحفوظ)
        gid = action.replace("fs_disable_", "")
        cfg = bot_data.get("force_sub_groups", {}).get(gid)
        if not cfg:
            allowed = await allowed_group_ids(context, user_id, bot_data)
            await query.message.edit_text("❌ لا يوجد إعداد لهذه المجموعة.", reply_markup=get_force_sub_list_keyboard(bot_data, allowed))
            return
        before_fs = copy.deepcopy(cfg)
        cfg["enabled"] = False
        cfg["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        save_data(bot_data)
        _, actor_name, actor_username = _actor_from_query(query)
        await record_force_sub_audit(context, user_id, actor_name, actor_username, gid, before_fs, cfg)
        await safe_edit_text(
            query.message,
            "✅ تم إلغاء الاشتراك الإجباري لهذه المجموعة.\n\n" + format_force_sub_info(gid, cfg, bot_data.get("groups", {})),
            reply_markup=get_force_sub_manage_keyboard(gid, cfg)
        )

    elif action.startswith("fs_edit_channel_"):
        gid = action.replace("fs_edit_channel_", "")
        if gid not in bot_data.get("force_sub_groups", {}):
            allowed = await allowed_group_ids(context, user_id, bot_data)
            await query.message.edit_text("❌ لا يوجد إعداد لهذه المجموعة.", reply_markup=get_force_sub_list_keyboard(bot_data, allowed))
            return
        WAITING_STATES[user_id] = f"fs_forward_channel_{gid}"
        await query.message.edit_text(
            "📩 **قم بإعادة توجيه رسالة من القناة الجديدة المراد ربطها بهذه المجموعة.**",
            parse_mode='Markdown',
            reply_markup=get_back_keyboard(f"fs_manage_{gid}")
        )

    elif action.startswith("fs_delete_confirm_"):
        gid = action.replace("fs_delete_confirm_", "")
        before_fs = copy.deepcopy(bot_data.get("force_sub_groups", {}).get(gid))
        bot_data.get("force_sub_groups", {}).pop(gid, None)
        save_data(bot_data)
        _, actor_name, actor_username = _actor_from_query(query)
        await record_force_sub_audit(context, user_id, actor_name, actor_username, gid, before_fs, None,
                                     change_type="force_sub_delete")
        allowed = await allowed_group_ids(context, user_id, bot_data)
        await query.message.edit_text("✅ تم حذف إعداد الاشتراك الإجباري لهذه المجموعة.", reply_markup=get_force_sub_list_keyboard(bot_data, allowed))

    elif action.startswith("fs_delete_"):
        gid = action.replace("fs_delete_", "")
        if gid not in bot_data.get("force_sub_groups", {}):
            allowed = await allowed_group_ids(context, user_id, bot_data)
            await query.message.edit_text("❌ لا يوجد إعداد لهذه المجموعة.", reply_markup=get_force_sub_list_keyboard(bot_data, allowed))
            return
        await query.message.edit_text(
            "⚠️ هل أنت متأكد من حذف إعداد الاشتراك الإجباري لهذه المجموعة؟",
            reply_markup=get_force_sub_delete_confirm_keyboard(gid)
        )

    # ---------- الإذاعات: اختيار الهدف ← كتابة الرسالة ← تأكيد ← إرسال ----------
    elif action in ("bc_start", "bc_single_select"):
        await show_broadcast_targets(query, context, user_id, bot_data)

    elif action.startswith("bc_to_"):
        target_id = action.replace("bc_to_", "")
        name = bot_data.get("groups", {}).get(target_id) or bot_data.get("channels", {}).get(target_id)
        if name is None:
            await safe_edit_text(query.message, "❌ هذا الهدف لم يعد مسجلاً (ربما أُخرج البوت منه).", reply_markup=get_back_keyboard("bc_start"))
            return
        if not await can_manage_group(context, user_id, target_id):
            await safe_edit_text(query.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard("bc_start"))
            return
        WAITING_STATES[user_id] = f"bc_msg_single_{target_id}"
        await safe_edit_text(
            query.message,
            f"📝 **أرسل منشور الإذاعة إلى:** {escape_markdown(name)}",
            reply_markup=get_back_keyboard()
        )

    elif action == "bc_all":
        targets, desc = await resolve_broadcast_targets(context, user_id, "all", bot_data)
        if not targets:
            await safe_edit_text(query.message, "❌ لا توجد وجهات متاحة للإذاعة العامة.", reply_markup=get_back_keyboard("bc_start"))
            return
        WAITING_STATES[user_id] = "bc_msg_all"
        await safe_edit_text(
            query.message,
            f"📝 **أرسل الآن منشور الإذاعة للجميع** ({escape_markdown(desc)}).\n\n"
            "⚠️ سيُطلب منك تأكيد قبل الإرسال.",
            reply_markup=get_back_keyboard()
        )

    elif action == "bc_users":
        if not is_main:
            await safe_edit_text(query.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard())
            return
        WAITING_STATES[user_id] = "bc_msg_users"
        await query.message.edit_text("📝 **أرسل الآن منشور الإذاعة الخاص للمستخدمين:**", reply_markup=get_back_keyboard())

    elif action == "bc_channels":
        if not is_main:
            await safe_edit_text(query.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard())
            return
        if not bot_data.get("channels"):
            await query.message.edit_text(
                "❌ لا توجد قنوات مسجلة للإذاعة بعد.\n\n"
                "أضف البوت كمشرف في القناة (مع صلاحية نشر الرسائل)، أو اربط القناة عبر "
                "«📢 الاشتراك الإجباري» ليتم تسجيلها تلقائياً، ثم أعد المحاولة.",
                reply_markup=get_back_keyboard()
            )
            return
        WAITING_STATES[user_id] = "bc_msg_channels"
        await query.message.edit_text(
            f"📝 **أرسل الآن منشور الإذاعة للقنوات ({len(bot_data.get('channels', {}))} قناة مسجلة):**",
            reply_markup=get_back_keyboard()
        )

    elif action == "btn_add_yes":
        WAITING_STATES[user_id] = "wait_for_btn_format"
        guide = (
            "✏️ **أرسل قائمة أزرار الروابط بهذا التنسيق (مع تحديد الألوان اختيارياً):**\n\n"
            "الزر 1 - http://example1.com - style:green\n"
            "الزر 2 - http://example2.com - style:blue\n"
            "الزر 3 - http://example3.com - style:red\n\n"
            "🎨 **الألوان المتاحة:**\n"
            "• `style:green` : لون أخضر 🟢\n"
            "• `style:blue` : لون أزرق 🔵\n"
            "• `style:red` : لون أحمر 🔴\n\n"
            "💡 يمكنك أيضاً وضع أكثر من زر في نفس السطر بوضع الرمز `|` بينهما."
        )
        await query.message.edit_text(guide, parse_mode='Markdown', reply_markup=get_back_keyboard())

    elif action == "btn_add_no":
        # الإرسال بدون أزرار: ننتقل أولاً لسؤال «إرسال عادي / إرسال مع تثبيت»
        await show_send_choice(query.message, user_id, None)

    elif action in ("bc_send_normal", "bc_send_pin"):
        data_bc = TEMP_BROADCAST.get(user_id)
        if not data_bc:
            await safe_edit_text(query.message, "❌ حدث خطأ، أعد المحاولة من القائمة الرئيسية.", reply_markup=get_back_keyboard())
            return
        pin = (action == "bc_send_pin")
        stored_markup = data_bc.get("markup")

        if data_bc.get("type") in ("all", "channels", "users"):
            # الإذاعة العامة (للجميع) لا تُرسل قبل تأكيد صريح إضافي
            data_bc["pin"] = pin
            confirm_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ نعم، أرسل الآن", callback_data="bc_confirm_send")],
                [InlineKeyboardButton("❌ إلغاء الإذاعة", callback_data="main_menu")]
            ])
            await safe_edit_text(
                query.message,
                "⚠️ **تأكيد الإذاعة العامة**\n\n"
                f"🎯 **الهدف:** {escape_markdown(data_bc.get('target_desc') or '')}\n"
                f"📌 **التثبيت:** {'نعم' if pin else 'لا'}\n\n"
                "ستُرسل الرسالة إلى جميع الوجهات أعلاه ولا يمكن التراجع عن ذلك. هل أنت متأكد؟",
                reply_markup=confirm_kb
            )
            return

        await execute_broadcast(context, user_id, query.message, stored_markup, pin=pin)

    elif action == "bc_confirm_send":
        data_bc = TEMP_BROADCAST.get(user_id)
        if not data_bc:
            await safe_edit_text(query.message, "❌ حدث خطأ، أعد المحاولة من القائمة الرئيسية.", reply_markup=get_back_keyboard())
            return
        await execute_broadcast(context, user_id, query.message, data_bc.get("markup"), pin=bool(data_bc.get("pin")))

    elif action == "add_admin":
        if not is_main:
            await safe_edit_text(query.message, "⛔ إضافة المشرفين متاحة للمشرف الرئيسي فقط.", reply_markup=get_back_keyboard())
            return
        WAITING_STATES[user_id] = "add_admin"
        await query.message.edit_text("👤 **أرسل ID المشرف الجديد:**", reply_markup=get_back_keyboard())


# === 6. تنفيذ عملية الإذاعة (محسّنة: إرسال متزامن + تنظيف الوجهات الميتة + تقرير مفصل + تثبيت اختياري) ===
def _classify_send_error(err):
    """يصنّف خطأ الإرسال: dead = الوجهة لم تعد صالحة (طُرد البوت/حُذفت المجموعة/حُظر البوت)."""
    msg = str(err).lower()
    dead_markers = ["blocked", "kicked", "chat not found", "deleted", "not a member", "deactivated", "forbidden"]
    if any(marker in msg for marker in dead_markers):
        return "dead"
    return "fail"


async def execute_broadcast(context: ContextTypes.DEFAULT_TYPE, user_id: int, status_msg, reply_markup, pin=False):
    data_bc = TEMP_BROADCAST.get(user_id)
    if not data_bc:
        await status_msg.edit_text("❌ حدث خطأ، أعد المحاولة.", reply_markup=get_back_keyboard())
        return

    # حماية من الضغط المزدوج على زر الإرسال (حتى لا تُرسل الإذاعة مرتين)
    if data_bc.get("sending"):
        return
    data_bc["sending"] = True

    bc_type = data_bc["type"]
    msg_to_copy = data_bc["msg"]
    bot_data = load_data()

    await status_msg.edit_text("⏳ جاري الإذاعة مع التثبيت 📌..." if pin else "⏳ جاري الإذاعة...")

    # إعادة التحقق من الصلاحية لحظة الإرسال (فحص حي) وتحديد الوجهات المسموحة فقط
    targets, target_desc = await resolve_broadcast_targets(context, user_id, bc_type, bot_data)
    if target_desc is None:
        TEMP_BROADCAST.pop(user_id, None)
        WAITING_STATES[user_id] = None
        await safe_edit_text(status_msg, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard())
        return

    sem = asyncio.Semaphore(15)

    async def send_one(target_id):
        """يعيد (الوجهة، حالة الإرسال ok/fail/dead، حالة التثبيت None/pinned/pin_fail)."""
        async with sem:
            sent_msg = None
            for _ in range(2):
                try:
                    sent_msg = await msg_to_copy.copy(chat_id=int(target_id), reply_markup=reply_markup)
                    break
                except RetryAfter as e:
                    await asyncio.sleep(retry_wait_seconds(e) + 1)
                except (Forbidden, BadRequest) as e:
                    return target_id, _classify_send_error(e), None
                except Exception:
                    return target_id, "fail", None

            if sent_msg is None:
                return target_id, "fail", None

            pin_state = None
            if pin:
                # فشل التثبيت لا يُلغي نجاح الإرسال؛ يُسجَّل فقط في التقرير
                pin_state = "pin_fail"
                for _ in range(2):
                    try:
                        await context.bot.pin_chat_message(chat_id=int(target_id), message_id=sent_msg.message_id)
                        pin_state = "pinned"
                        break
                    except RetryAfter as e:
                        await asyncio.sleep(retry_wait_seconds(e) + 1)
                    except Exception:
                        break
            return target_id, "ok", pin_state

    results = await asyncio.gather(*[send_one(t) for t in targets]) if targets else []

    sent = sum(1 for _, r, _p in results if r == "ok")
    failed_ids = [t for t, r, _p in results if r != "ok"]
    dead_ids = [t for t, r, _p in results if r == "dead"]

    # تنظيف الوجهات الميتة تلقائياً (مجموعات/قنوات طُرد منها البوت / مستخدمون حظروا البوت)
    removed_count = 0
    if dead_ids:
        if bc_type == "users":
            for t in dead_ids:
                try:
                    bot_data["users"].remove(int(t))
                    removed_count += 1
                except (ValueError, KeyError):
                    pass
        else:
            for t in dead_ids:
                removed_group = bot_data["groups"].pop(str(t), None)
                removed_channel = bot_data.setdefault("channels", {}).pop(str(t), None)
                if removed_group is not None or removed_channel is not None:
                    removed_count += 1
        save_data(bot_data)

    TEMP_BROADCAST.pop(user_id, None)
    WAITING_STATES[user_id] = None

    def dest_name(t):
        return (
            bot_data.get("groups", {}).get(str(t))
            or bot_data.get("channels", {}).get(str(t))
            or str(t)
        )

    report = f"✅ تمت الإذاعة!\n- 🎯 الهدف: {target_desc}\n- نجاح: {sent}\n- فشل: {len(failed_ids)}"

    if pin:
        pinned_count = sum(1 for _, r, p in results if p == "pinned")
        pin_failed_ids = [t for t, r, p in results if p == "pin_fail"]
        report += f"\n- 📌 تم التثبيت: {pinned_count}"
        if pin_failed_ids:
            report += f"\n- ⚠️ تعذّر التثبيت: {len(pin_failed_ids)} (أُرسلت الرسالة دون تثبيت)"

    if removed_count:
        if bc_type == "users":
            label = "مستخدم حظر البوت"
        elif bc_type == "channels":
            label = "قناة لم يعد البوت فيها"
        else:
            label = "مجموعة/قناة لم يعد البوت فيها"
        report += f"\n- 🧹 تمت إزالة {removed_count} ({label}) من القائمة تلقائياً"

    if failed_ids and bc_type != "users":
        names = [dest_name(t) for t in failed_ids[:10]]
        report += "\n\n⚠️ وجهات فشل الإرسال إليها:\n" + "\n".join(f"• {n}" for n in names)
        if len(failed_ids) > 10:
            report += f"\n… و {len(failed_ids) - 10} أخرى"

    if pin and bc_type != "users":
        pin_failed_ids = [t for t, r, p in results if p == "pin_fail"]
        if pin_failed_ids:
            names = [dest_name(t) for t in pin_failed_ids[:10]]
            report += (
                "\n\n📌 وجهات تعذّر التثبيت فيها (تأكد من صلاحية تثبيت الرسائل للبوت):\n"
                + "\n".join(f"• {n}" for n in names)
            )
            if len(pin_failed_ids) > 10:
                report += f"\n… و {len(pin_failed_ids) - 10} أخرى"

    hist = None
    try:
        hist = tenant.manager.save_broadcast({
            "actor_id": int(user_id),
            "actor_name": data_bc.get("actor_name") or f"مشرف {user_id}",
            "actor_username": data_bc.get("actor_username") or "",
            "type": bc_type,
            "target_desc": target_desc,
            "target_ids": [str(t) for t in targets],
            "pin": bool(pin),
            "source_chat_id": int(user_id),
            "source_message_id": getattr(msg_to_copy, "message_id", None),
            "content": snapshot_message_content(msg_to_copy),
            "markup": serialize_markup(reply_markup),
            "sent": sent,
            "failed": len(failed_ids),
            "total": len(results),
            "pinned": sum(1 for _, r, p in results if p == "pinned"),
            "results": [{"target": str(t), "status": r, "pin": p} for t, r, p in results],
            "removed_dead": removed_count,
        })
    except Exception:
        logging.exception("تعذّر حفظ سجل الإذاعة")

    if hist:
        report += f"\n- 🆔 رقم العملية: {hist.get('id')}"
        await status_msg.edit_text(report, reply_markup=get_broadcast_result_keyboard(hist.get("id")))
    else:
        await status_msg.edit_text(report, reply_markup=get_back_keyboard())


# === 7. معالجة الرسائل الخاصة بأدمن البوت ===
# حالات الانتظار التي لا ترتبط بمجموعة محددة (إذاعة، إضافة مشرف، ربط قناة...)
UNSCOPED_STATE_PREFIXES = ("bc_msg_", "bc_edit_", "fs_forward_channel_")
UNSCOPED_STATES = {"wait_for_btn_format", "add_admin", "ask_buttons", "ask_send_choice"}


async def handle_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    غلاف حول المعالج الأصلي: يراقب تغييرات إعدادات المجموعة الناتجة عن الإدخال النصي
    ويسجّلها في سجل التعديلات ويرسل إشعاراً للمشرف الرئيسي.
    """
    if not update.message:
        return
    user_id = update.message.from_user.id
    snapshot = None
    actor = None
    try:
        if is_bot_admin(user_id):
            state = WAITING_STATES.get(user_id)
            gid = CURRENT_GROUP.get(user_id) if state else None
            is_scoped_state = bool(state) and gid and not (
                state.startswith(UNSCOPED_STATE_PREFIXES) or state in UNSCOPED_STATES
            )
            if is_scoped_state:
                data_before = load_data()
                cfg_before = ensure_group_cfg(data_before, gid)
                snapshot = (gid, copy.deepcopy(cfg_before), data_before)
                actor = _actor_from_message(update.message)
    except Exception:
        snapshot = None
    try:
        return await _handle_private_message_impl(update, context)
    finally:
        if snapshot:
            try:
                gid, before, _ = snapshot
                data_after = load_data()
                after = ensure_group_cfg(data_after, gid)
                changes = tenant.diff_group_configs(before, after)
                if changes:
                    _, actor_name, actor_username = actor or (user_id, f"مشرف {user_id}", "")
                    gname = data_after.get("groups", {}).get(str(gid)) or data_after.get("channels", {}).get(str(gid)) or f"#{gid}"
                    entries = tenant.manager.record_audit(
                        user_id, actor_name, gid, gname, changes,
                        change_type="group_settings_input", extra={"actor_username": actor_username},
                    )
                    await notify_owners_audit(context, entries)
            except Exception:
                logging.exception("تعذّر تسجيل/إشعار تغيير إعدادات المجموعة عبر الإدخال النصي")


async def _handle_private_message_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    user_id = update.message.from_user.id
    register_user(user_id)

    if not is_bot_admin(user_id):
        await send_non_admin_response(update)
        return

    # إدخال نصي خاص بلوحة حماية المحتوى الإباحي/العنيف (استثناءات/حدود/عتبات)
    if await content_guard.handle_private_input(update, context):
        return

    # حماية مدخلات مركز الكلمات المحظورة بصلاحية RBAC (إضافة/تعديل/حذف الكلمات)
    if moderation.has_pending(user_id) and not has_bot_permission(user_id, "manage_filters"):
        moderation.clear_pending(user_id)
        await safe_reply_text(update.message, "⛔ لا تملك صلاحية إدارة الكلمات المحظورة والفلاتر.", reply_markup=get_back_keyboard())
        return
    # إدخال نصي خاص بلوحة الكلمات المحظورة الجديدة (إضافة/تعديل/بحث/إعدادات)
    if await moderation.handle_private_input(update, context):
        return

    is_main = is_main_admin(user_id)
    state = WAITING_STATES.get(user_id)
    if not state:
        await update.message.reply_text("يرجى استخدام الأوامر عبر القائمة من /start", reply_markup=get_main_admin_keyboard(is_main))
        return

    bot_data = load_data()

    # ---------- حالات إعدادات المجموعة: إعادة التحقق من الصلاحية على المجموعة المختارة قبل أي تعديل ----------
    gid = None
    cfg = None
    is_scoped_state = not (state.startswith(UNSCOPED_STATE_PREFIXES) or state in UNSCOPED_STATES)
    if is_scoped_state:
        gid = CURRENT_GROUP.get(user_id)
        if not gid or not await can_manage_group(context, user_id, gid):
            WAITING_STATES[user_id] = None
            await safe_reply_text(update.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard())
            return
        cfg = ensure_group_cfg(bot_data, gid)

    def GB(target):
        """زر رجوع مربوط بالمجموعة المختارة."""
        return scope_kb(get_back_keyboard(target), gid)

    if state.startswith("bc_msg_"):
        bc_type = state.replace("bc_msg_", "")
        if not has_bot_permission(user_id, "broadcast"):
            WAITING_STATES[user_id] = None
            await safe_reply_text(update.message, "⛔ لا تملك صلاحية الإذاعة.", reply_markup=get_back_keyboard())
            return
        targets, desc = await resolve_broadcast_targets(context, user_id, bc_type, bot_data)
        if desc is None:
            WAITING_STATES[user_id] = None
            await safe_reply_text(update.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard())
            return
        if not targets:
            WAITING_STATES[user_id] = None
            await update.message.reply_text("❌ لا توجد وجهات متاحة لهذه الإذاعة.", reply_markup=get_back_keyboard())
            return
        _, actor_name, actor_username = _actor_from_message(update.message)
        TEMP_BROADCAST[user_id] = {
            "type": bc_type,
            "msg": update.message,
            "target_desc": desc,
            "actor_name": actor_name,
            "actor_username": actor_username,
        }
        WAITING_STATES[user_id] = "ask_buttons"
        await update.message.reply_text("🔗 **هل ترغب بإضافة أزرار روابط للمنشور؟**", reply_markup=get_buttons_decision_keyboard())

    elif state.startswith("bc_edit_"):
        # ✏️ تعديل الرسالة وإعادة إرسالها: المحتوى الجديد يُرسل لنفس وجهات الإذاعة الأصلية
        hid = state.replace("bc_edit_", "")
        WAITING_STATES[user_id] = None
        if not has_bot_permission(user_id, "broadcast"):
            await safe_reply_text(update.message, "⛔ لا تملك صلاحية الإذاعة.", reply_markup=get_back_keyboard())
            return
        hist = tenant.manager.get_broadcast(hid)
        if not hist:
            await update.message.reply_text("❌ لم يتم العثور على الإذاعة الأصلية.", reply_markup=get_back_keyboard("bc_start"))
            return
        allowed_targets = []
        for t in hist.get("target_ids", []):
            if await can_manage_group(context, user_id, t, permission="broadcast"):
                allowed_targets.append(t)
        if not allowed_targets:
            await safe_reply_text(update.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard("bc_start"))
            return
        _, actor_name, actor_username = _actor_from_message(update.message)
        _LAST_BROADCAST_ACTOR.clear()
        _LAST_BROADCAST_ACTOR.update({"id": user_id, "name": actor_name, "username": actor_username})
        markup_obj = deserialize_markup(hist.get("markup"))
        findings = []
        for t in allowed_targets:
            try:
                await update.message.copy(chat_id=int(t), reply_markup=markup_obj)
                findings.append((str(t), "ok"))
            except Exception as exc:
                findings.append((str(t), _classify_send_error(exc)))
        sent = sum(1 for _, s in findings if s == "ok")
        failed = len(findings) - sent
        new_hist = tenant.manager.save_broadcast({
            "actor_id": int(user_id), "actor_name": actor_name, "actor_username": actor_username,
            "type": hist.get("type"), "target_desc": hist.get("target_desc"),
            "target_ids": [str(t) for t in allowed_targets],
            "pin": False, "source_chat_id": int(user_id),
            "source_message_id": getattr(update.message, "message_id", None),
            "content": snapshot_message_content(update.message), "markup": hist.get("markup"),
            "sent": sent, "failed": failed, "total": len(findings),
            "results": [{"target": t, "status": s} for t, s in findings],
            "edited_from": hist.get("id"),
        })
        await update.message.reply_text(
            f"✅ تم إرسال الرسالة المعدّلة!\n- 🎯 الهدف: {hist.get('target_desc') or ''}\n"
            f"- نجاح: {sent}\n- فشل: {failed}\n- 🆔 رقم العملية: {new_hist.get('id')}",
            reply_markup=get_broadcast_result_keyboard(new_hist.get("id"))
        )

    elif state == "wait_for_btn_format":
        btn_markup = parse_button_markup(update.message.text or "")
        if not btn_markup:
            await update.message.reply_text("❌ التنسيق غير صحيح! التأكد من إرسال رابط صحيح (https://...)\nحاول مرة أخرى:")
            return
        # بعد قبول الأزرار ننتقل لسؤال «إرسال عادي / إرسال مع تثبيت» قبل التنفيذ الفعلي
        await show_send_choice(update.message, user_id, btn_markup, as_new=True)

    elif state == "set_schedule":
        WAITING_STATES[user_id] = None
        txt = update.message.text.strip()
        if re.match(r"^\d{2}:\d{2}-\d{2}:\d{2}$", txt):
            start, end = txt.split("-")
            cfg["silent_mode"]["start_time"] = start
            cfg["silent_mode"]["end_time"] = end
            cfg["silent_mode"]["enabled"] = True
            save_data(bot_data)
            await update.message.reply_text(f"✅ تم ضبط جدول الوضع الصامت من `{start}` إلى `{end}`!", parse_mode='Markdown', reply_markup=GB("manage_silent"))
        else:
            await update.message.reply_text("❌ صيغة غير صحيحة، اكتبها مثل: `22:00-07:00`", parse_mode='Markdown', reply_markup=GB("manage_silent"))

    elif state == "set_silent_msg":
        WAITING_STATES[user_id] = None
        cfg["silent_mode"]["custom_message"] = update.message.text
        save_data(bot_data)
        await update.message.reply_text("✅ تم حفظ الوصف الجديد للوضع الصامت!", reply_markup=GB("manage_silent"))

    elif state == "add_admin":
        WAITING_STATES[user_id] = None
        if not is_main:
            await update.message.reply_text("⛔ إضافة المشرفين متاحة للمشرف الرئيسي فقط.", reply_markup=get_back_keyboard())
            return
        try:
            raw_add = update.message.text.strip()
            add_match = re.match(r"^(\d+)(?:\s+(.+))?$", raw_add)
            if not add_match:
                raise ValueError("invalid")
            new_id = int(add_match.group(1))
            new_name = (add_match.group(2) or "").strip() or None
            if not tenant.manager.is_admin(new_id):
                _, actor_name, actor_username = _actor_from_message(update.message)
                entry, status = tenant.manager.add_admin(
                    new_id, name=new_name or f"مشرف {new_id}", role=tenant.ROLE_ADMIN,
                    permissions=list(tenant.ROLE_DEFAULT_PERMISSIONS[tenant.ROLE_ADMIN]),
                    allowed_groups=[], added_by=user_id, bot_data=bot_data,
                )
                if status == "ok":
                    save_data(bot_data)
                    await record_admin_audit(context, user_id, actor_name, actor_username,
                                             new_id, None, entry, change_type="rbac_add")
                    await update.message.reply_text(
                        f"✅ تم إضافة المشرف `{new_id}`!\n\n"
                        "يمكنك الآن تحديد صلاحياته والمجموعات المسموح له بإدارتها من زر «👥 إدارة المشرفين».",
                        parse_mode='Markdown', reply_markup=get_admin_view_keyboard(entry)
                    )
                else:
                    await update.message.reply_text("⚠️ تعذّرت إضافة المشرف.", reply_markup=get_back_keyboard())
            else:
                await update.message.reply_text("⚠️ هذا المستخدم مشرف بالفعل.", reply_markup=get_back_keyboard())
        except ValueError:
            await update.message.reply_text("❌ يرجى إرسال أرقام الـ ID فقط (ويمكن إضافة الاسم بعده).", reply_markup=get_back_keyboard())

    elif state == "add_word":
        WAITING_STATES[user_id] = None
        word = update.message.text.strip().lower()
        if word not in cfg["words"]:
            cfg["words"].append(word)
            save_data(bot_data)
            await update.message.reply_text(f"✅ تم إضافة الكلمة `{word}`!", parse_mode='Markdown', reply_markup=GB("manage_words"))

    elif state == "add_emoji":
        WAITING_STATES[user_id] = None
        emoji = update.message.text.strip()
        if emoji not in cfg["emojis"]:
            cfg["emojis"].append(emoji)
            save_data(bot_data)
            await update.message.reply_text(f"✅ تم إضافة الإيموجي {emoji}!", reply_markup=GB("manage_emojis"))

    elif state == "add_link":
        WAITING_STATES[user_id] = None
        link = update.message.text.strip().lower()
        if link not in cfg["banned_links"]:
            cfg["banned_links"].append(link)
            save_data(bot_data)
            await update.message.reply_text(f"✅ تم إضافة الرابط `{link}` للقائمة المحظورة!", parse_mode='Markdown', reply_markup=GB("manage_links"))

    elif state == "rescue_set_keyword":
        WAITING_STATES[user_id] = None
        keyword = update.message.text.strip()
        cfg["rescue_mode"]["keyword"] = keyword
        save_data(bot_data)
        await update.message.reply_text(f"✅ تم تحديث كلمة النداء إلى: `{keyword}`", parse_mode='Markdown', reply_markup=GB("manage_rescue"))

    elif state == "rescue_set_threshold":
        WAITING_STATES[user_id] = None
        try:
            threshold = int(update.message.text.strip())
            if threshold < 1:
                raise ValueError
            cfg["rescue_mode"]["threshold"] = threshold
            save_data(bot_data)
            await update.message.reply_text(f"✅ تم تحديث عدد النداءات إلى: {threshold}", reply_markup=GB("manage_rescue"))
        except ValueError:
            await update.message.reply_text("❌ يرجى إرسال رقم صحيح أكبر من صفر.", reply_markup=GB("manage_rescue"))

    elif state == "rescue_set_duration":
        WAITING_STATES[user_id] = None
        try:
            duration = int(update.message.text.strip())
            if duration < 1:
                raise ValueError
            cfg["rescue_mode"]["duration_minutes"] = duration
            save_data(bot_data)
            await update.message.reply_text(f"✅ تم تحديث مدة الصمت التلقائي إلى: {duration} دقيقة", reply_markup=GB("manage_rescue"))
        except ValueError:
            await update.message.reply_text("❌ يرجى إرسال رقم صحيح أكبر من صفر.", reply_markup=GB("manage_rescue"))

    elif state == "rescue_set_message":
        WAITING_STATES[user_id] = None
        cfg["rescue_mode"]["message"] = update.message.text
        save_data(bot_data)
        await update.message.reply_text("✅ تم تحديث رسالة النداء!", reply_markup=GB("manage_rescue"))

    # ---------- إعدادات نظام المخالفات (جديد) ----------
    elif state == "cfg_strikes_limit":
        WAITING_STATES[user_id] = None
        try:
            value = int(update.message.text.strip())
            if value < 1:
                raise ValueError
            cfg["settings"]["strikes_limit"] = value
            save_data(bot_data)
            await update.message.reply_text(f"✅ تم تحديث عدد المخالفات قبل الكتم إلى: {value}", reply_markup=GB("manage_settings"))
        except ValueError:
            await update.message.reply_text("❌ يرجى إرسال رقم صحيح أكبر من صفر.", reply_markup=GB("manage_settings"))

    elif state == "cfg_strikes_minutes":
        WAITING_STATES[user_id] = None
        try:
            value = int(update.message.text.strip())
            if value < 1:
                raise ValueError
            cfg["settings"]["strikes_minutes"] = value
            save_data(bot_data)
            await update.message.reply_text(f"✅ تم تحديث مدة الكتم التلقائي إلى: {value} دقيقة", reply_markup=GB("manage_settings"))
        except ValueError:
            await update.message.reply_text("❌ يرجى إرسال رقم صحيح أكبر من صفر.", reply_markup=GB("manage_settings"))

    # ---------- إضافة أمر مسح جديد (جديد) ----------
    elif state == "add_purge_cmd":
        raw = update.message.text or ""
        cmd = normalize_text_spaces(raw).translate(_ARABIC_DIGITS)
        # نزيل أي رقم في نهاية النص إن أرسله المشرف مثل «نظف 100» ونحتفظ بالكلمة فقط
        cmd = re.sub(r"\s*\d+$", "", cmd).strip()

        if not cmd or len(cmd) > 30 or cmd.startswith("/") or re.search(r"[`*_\[\]]", cmd) or cmd.isdigit():
            await update.message.reply_text(
                "❌ أمر غير صالح. أرسل كلمة أو عبارة قصيرة (حتى 30 حرفاً) بدون رموز خاصة وبدون رقم، مثل: نظف\n"
                "أو اضغط رجوع للإلغاء.",
                reply_markup=GB("manage_purge")
            )
            return

        WAITING_STATES[user_id] = None
        cmds = get_purge_commands(cfg)
        if any(normalize_text_spaces(c).lower() == cmd.lower() for c in cmds):
            await update.message.reply_text("⚠️ هذا الأمر موجود بالفعل.", reply_markup=GB("manage_purge"))
            return
        cmds.append(cmd)
        cfg["purge_commands"] = cmds
        save_data(bot_data)
        await safe_reply_text(
            update.message,
            f"✅ تمت إضافة أمر المسح: `{cmd}`\nاستخدمه داخل المجموعة هكذا: `{cmd} 100`",
            reply_markup=GB("manage_purge")
        )

    # ---------- إضافة/تغيير كلمة نداء التاغ (جديد) ----------
    elif state == "add_tag_call":
        cmd = clean_tag_call(update.message.text or "")
        if not cmd:
            await update.message.reply_text(
                "❌ كلمة غير صالحة. أرسل كلمة أو عبارة قصيرة (حتى 20 حرفاً) بدون رموز خاصة أو @ أو /، مثل: نادي\n"
                "أو اضغط رجوع للإلغاء.",
                reply_markup=GB("manage_tag_calls")
            )
            return
        WAITING_STATES[user_id] = None
        calls = get_tag_calls(cfg)
        if any(normalize_text_spaces(c).lower() == cmd.lower() for c in calls):
            await update.message.reply_text("⚠️ كلمة النداء هذه موجودة بالفعل.", reply_markup=GB("manage_tag_calls"))
            return
        calls.append(cmd)
        cfg["tag_calls"] = calls
        save_data(bot_data)
        invalidate_tag_cfg()
        await safe_reply_text(
            update.message,
            f"✅ تمت إضافة كلمة النداء: `{cmd}`\nاستخدمها داخل المجموعة هكذا: `@{context.bot.username} {cmd}`",
            reply_markup=GB("manage_tag_calls")
        )

    elif state.startswith("edit_tag_call_"):
        try:
            idx = int(state.replace("edit_tag_call_", ""))
        except ValueError:
            idx = -1
        calls = get_tag_calls(cfg)
        if not (0 <= idx < len(calls)):
            WAITING_STATES[user_id] = None
            await update.message.reply_text("⚠️ تعذّر تحديد كلمة النداء المراد تغييرها.", reply_markup=GB("manage_tag_calls"))
            return
        cmd = clean_tag_call(update.message.text or "")
        if not cmd:
            await update.message.reply_text(
                "❌ كلمة غير صالحة. أرسل كلمة أو عبارة قصيرة (حتى 20 حرفاً) بدون رموز خاصة أو @ أو /.\n"
                "أو اضغط رجوع للإلغاء.",
                reply_markup=GB("manage_tag_calls")
            )
            return
        WAITING_STATES[user_id] = None
        if any(i != idx and normalize_text_spaces(c).lower() == cmd.lower() for i, c in enumerate(calls)):
            await update.message.reply_text("⚠️ كلمة النداء هذه موجودة بالفعل.", reply_markup=GB("manage_tag_calls"))
            return
        old_name = calls[idx]
        calls[idx] = cmd
        cfg["tag_calls"] = calls
        save_data(bot_data)
        invalidate_tag_cfg()
        await safe_reply_text(
            update.message,
            f"✅ تم تغيير كلمة النداء من `{old_name}` إلى `{cmd}`",
            reply_markup=GB("manage_tag_calls")
        )

    # ---------- إضافة بوت إنلاين مسموح (جديد) ----------
    elif state == "add_inline_bot":
        raw = (update.message.text or "").strip()
        uname = raw.replace("https://t.me/", "").replace("t.me/", "").lstrip("@").strip().lower()
        if not re.match(r"^[a-z0-9_]{3,64}$", uname):
            await update.message.reply_text(
                "❌ يوزر غير صالح. أرسل يوزر البوت مثل: @gif\nأو اضغط رجوع للإلغاء.",
                reply_markup=GB("manage_inline_bots")
            )
            return
        WAITING_STATES[user_id] = None
        allowed = cfg.setdefault("allowed_inline_bots", [])
        if uname in allowed:
            await update.message.reply_text("⚠️ هذا البوت موجود بالفعل في القائمة.", reply_markup=GB("manage_inline_bots"))
            return
        allowed.append(uname)
        save_data(bot_data)
        await update.message.reply_text(f"✅ تم السماح لبوت الإنلاين @{uname}.", reply_markup=GB("manage_inline_bots"))

    # ---------- استقبال رسالة القناة المُعاد توجيهها (الاشتراك الإجباري) ----------
    elif state.startswith("fs_forward_channel_"):
        gid = state.replace("fs_forward_channel_", "")

        # إعادة التحقق من صلاحية المشرف على هذه المجموعة قبل ربط أي قناة بها
        if not await can_manage_group(context, user_id, gid):
            WAITING_STATES[user_id] = None
            await safe_reply_text(update.message, NO_PERMISSION_TEXT, reply_markup=get_back_keyboard("manage_force_sub"))
            return

        before_fs = copy.deepcopy(bot_data.get("force_sub_groups", {}).get(gid))
        fs_actor_id, fs_actor_name, fs_actor_username = _actor_from_message(update.message)

        # نغلّف الخطوة بالكامل بمعالجة أخطاء شاملة حتى لا يحدث "عدم رد" صامت من البوت
        # مهما كان سبب أي عطل غير متوقع (مشاكل شبكة، صلاحيات، تنسيق النص...الخ).
        try:
            channel_chat = extract_forwarded_channel(update.message)
            if not channel_chat:
                await update.message.reply_text(
                    "❌ لم يتم العثور على معلومات قناة في هذه الرسالة.\n\n"
                    "تأكد من أنك تقوم بإعادة توجيه (Forward) حقيقية لرسالة من داخل القناة نفسها "
                    "(وليس نسخ/لصق النص، وليست رسالة من مجموعة أو من مستخدم عادي).\n\n"
                    "💡 إن استمرت المشكلة: افتح القناة مباشرة، اختر أي منشور بها، ثم اضغط Forward → اختر هذا البوت.",
                    reply_markup=get_back_keyboard("manage_force_sub")
                )
                return

            try:
                bot_member = await context.bot.get_chat_member(channel_chat.id, context.bot.id)
                if bot_member.status not in ['administrator', 'creator']:
                    await update.message.reply_text(
                        "❌ البوت ليس مشرفاً داخل هذه القناة.\n"
                        "يرجى ترقية البوت إلى مشرف داخل القناة أولاً (ويفضّل منحه صلاحية دعوة الأعضاء)، ثم أعد إرسال التوجيه.",
                        reply_markup=get_back_keyboard("manage_force_sub")
                    )
                    return
            except Exception as e:
                logging.exception("فشل التحقق من صلاحيات البوت داخل القناة")
                await update.message.reply_text(
                    "❌ تعذّر التحقق من صلاحيات البوت داخل القناة.\n"
                    "تأكد من أن البوت عضو ومشرف في القناة، ثم أعد المحاولة.\n"
                    f"(تفاصيل تقنية: {e})",
                    reply_markup=get_back_keyboard("manage_force_sub")
                )
                return

            # إذا كانت القناة خاصة (بدون يوزر عام)، نحاول إنشاء رابط دعوة يستخدمه الأعضاء للانضمام
            invite_link = None
            if not channel_chat.username:
                try:
                    invite_obj = await context.bot.create_chat_invite_link(channel_chat.id)
                    invite_link = invite_obj.invite_link
                except Exception:
                    invite_link = None

            WAITING_STATES[user_id] = None
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            fs_groups = bot_data.setdefault("force_sub_groups", {})
            existing = fs_groups.get(gid)

            fs_groups[gid] = {
                "channel_id": channel_chat.id,
                "channel_title": channel_chat.title or "قناة بدون اسم",
                "channel_username": channel_chat.username,
                "invite_link": invite_link,
                "enabled": existing.get("enabled", True) if existing else True,
                "created_at": existing.get("created_at", now_str) if existing else now_str,
                "updated_at": now_str
            }
            # القناة التي تأكدنا أن البوت مشرف فيها تُسجَّل أيضاً ضمن وجهات «إذاعة للقنوات»
            bot_data.setdefault("channels", {})[str(channel_chat.id)] = channel_chat.title or "قناة بدون اسم"
            save_data(bot_data)
            await record_force_sub_audit(context, fs_actor_id or user_id, fs_actor_name, fs_actor_username,
                                         gid, before_fs, fs_groups[gid], change_type="force_sub_channel")

            await safe_reply_text(
                update.message,
                "✅ تم ربط القناة بنجاح!\n\n" + format_force_sub_info(gid, fs_groups[gid], bot_data.get("groups", {})),
                reply_markup=get_force_sub_manage_keyboard(gid, fs_groups[gid])
            )
        except Exception as e:
            logging.exception("خطأ غير متوقع أثناء ربط القناة بالاشتراك الإجباري")
            WAITING_STATES[user_id] = None
            try:
                await update.message.reply_text(
                    f"⚠️ حدث خطأ غير متوقع أثناء معالجة القناة: {e}\nيرجى المحاولة مرة أخرى.",
                    reply_markup=get_back_keyboard("manage_force_sub")
                )
            except Exception:
                pass


# === 8. أوامر الإشراف السريعة للمجموعات ===
def parse_time(time_str):
    unit = time_str[-1].lower()
    value = int(time_str[:-1])
    if unit == 'm':
        return timedelta(minutes=value)
    elif unit == 'h':
        return timedelta(hours=value)
    elif unit == 'd':
        return timedelta(days=value)
    return None


async def admin_actions_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or update.effective_chat.type == 'private':
        return

    chat_id = update.effective_chat.id
    user_id = update.effective_user.id

    if not await is_group_admin(context, chat_id, user_id):
        return

    text = update.message.text.strip()
    cmd = text.split()[0].lower()

    target_user_id = None
    target_user_name = "المستخدم"

    if update.message.reply_to_message:
        target_user_id = update.message.reply_to_message.from_user.id
        target_user_name = update.message.reply_to_message.from_user.first_name

    if cmd in ["/حظر", "/ban"]:
        if not target_user_id:
            await update.message.reply_text("❌ يرجى الرد على رسالة المستخدم للقيام بالحظر.")
            return

        duration = None
        if len(context.args) > 0 and not context.args[0].startswith("@"):
            try:
                duration = parse_time(context.args[0])
            except Exception:
                pass

        try:
            until_date = datetime.now() + duration if duration else None
            await context.bot.ban_chat_member(chat_id, target_user_id, until_date=until_date)
            dur_text = f" لمدة {context.args[0]}" if duration else " نهائياً"
            await update.message.reply_text(f"🚫 تم حظر {target_user_name}{dur_text}.")
        except Exception as e:
            await update.message.reply_text(f"❌ فشل الحظر: {e}")

    elif cmd in ["/كتم", "/mute"]:
        if not target_user_id:
            await update.message.reply_text("❌ يرجى الرد على رسالة المستخدم للقيام بالكتم.")
            return

        duration = None
        if len(context.args) > 0 and not context.args[0].startswith("@"):
            try:
                duration = parse_time(context.args[0])
            except Exception:
                pass

        try:
            until_date = datetime.now() + duration if duration else None
            permissions = ChatPermissions(can_send_messages=False)
            await context.bot.restrict_chat_member(chat_id, target_user_id, permissions=permissions, until_date=until_date)
            dur_text = f" لمدة {context.args[0]}" if duration else " نهائياً"
            await update.message.reply_text(f"🔇 تم كتم {target_user_name}{dur_text}.")
        except Exception as e:
            await update.message.reply_text(f"❌ فشل الكتم: {e}")

    elif cmd in ["/الغاء_الحظر", "/unban"]:
        if not target_user_id:
            await update.message.reply_text("❌ يرجى الرد على رسالة المستخدم لإلغاء الحظر.")
            return

        try:
            await context.bot.unban_chat_member(chat_id, target_user_id)
            await update.message.reply_text(f"✅ تم إلغاء حظر {target_user_name}.")
        except Exception as e:
            await update.message.reply_text(f"❌ فشل إلغاء الحظر: {e}")

    elif cmd in ["/الغاء_الكتم", "/unmute"]:
        if not target_user_id:
            await update.message.reply_text("❌ يرجى الرد على رسالة المستخدم لإلغاء الكتم.")
            return

        try:
            permissions = ChatPermissions(can_send_messages=True, can_send_other_messages=True)
            await context.bot.restrict_chat_member(chat_id, target_user_id, permissions=permissions)
            await update.message.reply_text(f"🔊 تم إلغاء كتم {target_user_name}.")
        except Exception as e:
            await update.message.reply_text(f"❌ فشل إلغاء الكتم: {e}")


# === 9. فلتر المجموعات ===
def is_silent_active(bot_data, chat_id):
    """يتحقق مما إذا كان الوضع الصامت مفعلاً في هذه المجموعة (الإعداد مستقل لكل مجموعة)."""
    cfg = ensure_group_cfg(bot_data, chat_id)
    s = cfg.get("silent_mode", {})
    if not s.get("enabled"):
        return False

    now = datetime.now()

    until_ts = s.get("until_timestamp", 0)
    if until_ts > 0:
        if now.timestamp() < until_ts:
            return True
        else:
            cfg["silent_mode"]["until_timestamp"] = 0
            save_data(bot_data)

    start_str = s.get("start_time", "22:00")
    end_str = s.get("end_time", "07:00")

    try:
        sh, sm = map(int, start_str.split(":"))
        eh, em = map(int, end_str.split(":"))

        start_time = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
        end_time = now.replace(hour=eh, minute=em, second=0, microsecond=0)

        if start_time < end_time:
            return start_time <= now <= end_time
        else:
            return now >= start_time or now <= end_time
    except Exception:
        return False


async def register_strike(context, chat_id, user_id):
    """
    نظام المخالفات: يسجّل مخالفة للعضو، وعند بلوغ الحد خلال ساعة يكتمه تلقائياً.
    الإعدادات (الحد/المدة/التفعيل) مستقلة لكل مجموعة.
    يعيد (تم_الكتم, عدد_المخالفات, الحد, مدة_الكتم) أو (False, 0, 0, 0) إذا كان النظام معطلاً.
    """
    settings = ensure_group_cfg(load_data(), chat_id).get("settings", {})
    if not settings.get("strikes_enabled"):
        return False, 0, 0, 0

    limit = int(settings.get("strikes_limit", 3))
    minutes = int(settings.get("strikes_minutes", 10))
    key = (chat_id, user_id)
    now_ts = datetime.now().timestamp()

    track = STRIKE_TRACK.get(key)
    if not track or now_ts - track["ts"] > 3600:
        track = {"count": 0, "ts": now_ts}
    track["count"] += 1
    track["ts"] = now_ts
    STRIKE_TRACK[key] = track

    if track["count"] >= limit:
        STRIKE_TRACK.pop(key, None)
        try:
            until_date = datetime.now() + timedelta(minutes=minutes)
            await context.bot.restrict_chat_member(
                chat_id, user_id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until_date
            )
            return True, limit, limit, minutes
        except Exception:
            return False, track["count"], limit, minutes

    return False, track["count"], limit, minutes


async def delete_and_warn(msg, context, chat_id, first_name, reason, user_id=None):
    try:
        await msg.delete()
    except Exception:
        return

    try:
        muted, count, limit, minutes = (False, 0, 0, 0)
        if user_id:
            muted, count, limit, minutes = await register_strike(context, chat_id, user_id)

        text = f"عذراً يا {first_name}، يمنع استخدام ({reason}) في المجموعة!"
        if muted:
            text += f"\n🔇 تم كتمك لمدة {minutes} دقيقة بسبب تكرار المخالفات."
        elif limit:
            text += f"\n⚠️ مخالفة {count}/{limit} — عند تكرارها سيتم كتمك تلقائياً."

        warning_msg = await context.bot.send_message(chat_id=chat_id, text=text)
        await asyncio.sleep(10 if muted else 5)
        await warning_msg.delete()
    except Exception:
        pass


async def trigger_rescue_silent(context, chat_id, bot_data, rescue):
    """تفعيل الوضع الصامت تلقائياً بعد اكتمال نداء الاستغاثة (في هذه المجموعة وحدها)."""
    cfg = ensure_group_cfg(bot_data, chat_id)
    duration = rescue.get("duration_minutes", 30)
    until_ts = int((datetime.now() + timedelta(minutes=duration)).timestamp())

    cfg["silent_mode"]["until_timestamp"] = until_ts
    cfg["silent_mode"]["enabled"] = True
    save_data(bot_data)

    RESCUE_TRACK[chat_id] = {"count": 0, "callers": []}

    kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ إلغاء الوضع الصامت", callback_data="cancel_silent")]])
    threshold = rescue.get("threshold", 3)
    text = (
        f"🚨 **تم تفعيل الوضع الصامت تلقائياً** بسبب تكرار نداء الاستغاثة ({threshold}/{threshold})!\n\n"
        f"{rescue.get('message', '')}\n\n"
        "يمكن لمشرفي المجموعة إلغاء الوضع الصامت بالضغط على الزر أدناه."
    )
    try:
        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode='Markdown', reply_markup=kb)
    except Exception:
        pass


async def handle_rescue_keyword(update, context, chat_id, bot_data, text):
    rescue = ensure_group_cfg(bot_data, chat_id).get("rescue_mode", {})
    if not rescue.get("enabled"):
        return False

    keyword = (rescue.get("keyword") or "").strip()
    if not keyword or keyword not in text:
        return False

    threshold = rescue.get("threshold", 3)
    track = RESCUE_TRACK.setdefault(chat_id, {"count": 0, "callers": []})
    track["count"] += 1
    caller_name = update.effective_user.first_name if update.effective_user else "عضو"
    track["callers"].append(caller_name)
    count = track["count"]

    if count >= threshold:
        await trigger_rescue_silent(context, chat_id, bot_data, rescue)
    elif count == 1:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"🆘 تم رصد نداء استغاثة ({count}/{threshold})\nفي حال تكرر النداء سيتم تفعيل الوضع الصامت تلقائياً."
        )
    else:
        callers_text = "، ".join(track["callers"])
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"⚠️ تحذير: نداء استغاثة ({count}/{threshold})\n"
                f"في حال كان النداء بدون سبب حقيقي، سيتم حظر من قام بالنداء عند تفعيل الوضع الصامت: {callers_text}"
            )
        )

    return True


async def delete_after_delay(message, delay_seconds):
    """يحذف رسالة معينة بعد مهلة زمنية محددة، مستخدَمة لرسالة الاشتراك الإجباري (25 ثانية)."""
    try:
        await asyncio.sleep(delay_seconds)
        await message.delete()
    except Exception:
        pass


async def check_force_subscription(update, context, chat_id, bot_data, user_id, first_name):
    """
    يتحقق مما إذا كان العضو مشتركاً في القناة المطلوبة الخاصة بهذه المجموعة تحديداً
    (كل مجموعة لها قناتها المستقلة الخاصة بها).
    يعيد True للسماح بمرور الرسالة، أو False في حال تم حذفها بسبب عدم الاشتراك.
    الرسالة التحذيرية تتضمن منشن (تاغ) للعضو المستهدف ليعلم أنها موجهة له خصيصاً.
    """
    fs_config = bot_data.get("force_sub_groups", {}).get(str(chat_id))
    if not fs_config or not fs_config.get("enabled"):
        return True  # لا يوجد اشتراك إجباري مفعل لهذه المجموعة تحديداً

    channel_id = fs_config.get("channel_id")
    try:
        member = await context.bot.get_chat_member(channel_id, user_id)
        subscribed = member_is_subscribed(member)
    except Exception:
        # تعذر التحقق (غالباً بسبب فقدان صلاحية الإشراف داخل القناة)
        # نسمح بمرور الرسالة تفادياً لتعطيل المجموعة بالكامل بسبب خلل مؤقت في الصلاحيات
        return True

    if subscribed:
        return True

    try:
        await update.message.delete()
    except Exception:
        pass

    # منع تكرار رسائل التنبيه لنفس العضو إذا أرسل عدة رسائل متتالية (تبقى رسائله محذوفة)
    now_ts = datetime.now().timestamp()
    last_ts = FS_WARN_TRACK.get((chat_id, user_id), 0)
    if now_ts - last_ts < 25:
        return False
    FS_WARN_TRACK[(chat_id, user_id)] = now_ts

    channel_name = fs_config.get("channel_title") or "القناة"
    mention = user_mention_html(user_id, first_name)
    uname = getattr(update.effective_user, "username", None)
    uname_part = f" (@{h(uname)})" if uname else ""
    text = (
        f"🔒 عذراً يا {mention}{uname_part}،\n\n"
        f"⚠️ هذه الرسالة موجّهة إليك أنت خصيصاً.\n"
        f"يرجى الاشتراك أولاً في قناة «{h(channel_name)}» حتى تتمكن من المشاركة وإرسال الرسائل داخل هذه المجموعة.\n\n"
        "بعد الاشتراك اضغط على زر «تحقق مرة أخرى»."
    )
    try:
        warn = await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode='HTML',
            reply_markup=build_force_sub_join_keyboard(fs_config, user_id)
        )
        asyncio.create_task(delete_after_delay(warn, 25))
    except Exception:
        pass

    return False


# ---------- منع الهمسات (ميزة جديدة) ----------
async def handle_whisper_block(update: Update, context: ContextTypes.DEFAULT_TYPE, msg, chat_id) -> bool:
    """
    الهمسات تُرسَل عبر بوتات الإنلاين الخارجية، وتظهر في المجموعة كرسالة «via @bot» (الحقل via_bot).
    عند تفعيل المنع تُحذف الرسالة فوراً حتى لو كان مرسلها مشرفاً في البوت والمجموعة،
    ثم تُرسل ملاحظة صارمة مختصرة تُحذف تلقائياً بعد ثوانٍ.
    الإعداد وقائمة البوتات المسموحة مستقلان لكل مجموعة.
    يعيد True إذا حُذفت الرسالة.
    """
    via_bot = getattr(msg, "via_bot", None)
    if not via_bot:
        return False

    cfg = ensure_group_cfg(load_data(), chat_id)
    if not cfg.get("settings", {}).get("block_whispers", True):
        return False

    via_username = (getattr(via_bot, "username", None) or "").lower()
    if via_username and via_username in cfg.get("allowed_inline_bots", []):
        return False

    try:
        await msg.delete()
    except Exception:
        # لا توجد صلاحية حذف: لا يمكن المنع، نتجاوز بصمت
        return False

    try:
        user = update.effective_user
        if user and msg.sender_chat is None:
            who = user_mention_html(user.id, user.first_name)
        else:
            who = "المشرف"
        warn = await context.bot.send_message(
            chat_id=chat_id,
            text=f"🚫 {who}\nالهمسات ممنوعة منعاً باتاً في هذه المجموعة، وتم حذف رسالتك.",
            parse_mode='HTML'
        )
        asyncio.create_task(delete_after_delay(warn, 6))
    except Exception:
        pass
    return True


# ---------- حذف الملصقات المتحركة من الحسابات المميزة (ميزة جديدة) ----------
def is_premium_animated_sticker(msg, user):
    """
    يحدد هل الرسالة ملصق (ستيكر) متحرك/فيديو-ستيكر مرسل من حساب مميز (Premium).
    - الملصقات ذات تأثير بريميوم (premium_animation) لا يرسلها إلا أصحاب الحسابات المميزة.
    - الملصق المتحرك (TGS) وملصق الفيديو (WEBM) يُحذفان إذا كان مرسلهما مميزاً.
    لا يشمل الفيديو العادي MP4 ولا الصور المتحركة GIF.
    """
    sticker = getattr(msg, "sticker", None)
    if not sticker:
        return False
    if getattr(sticker, "premium_animation", None):
        return True
    sender_is_premium = bool(getattr(user, "is_premium", False)) if user else False
    if sender_is_premium and (getattr(sticker, "is_animated", False) or getattr(sticker, "is_video", False)):
        return True
    return False


# ---------- مسح آخر الرسائل (ميزة جديدة) ----------
async def run_purge(context: ContextTypes.DEFAULT_TYPE, chat_id: int, command_msg_id: int, count: int, requester):
    """
    ينفّذ المسح: يحذف رسالة الأمر نفسها + آخر (count) رسالة سابقة لها بحسب تسلسل معرّفات الرسائل
    (واجهة تيليجرام للبوتات لا تتيح جلب سجل الرسائل، لذا يُستخدم تسلسل المعرّفات).
    """
    ids = [i for i in range(command_msg_id, command_msg_id - count - 1, -1) if i >= 1]
    ok, error = await delete_message_ids(context, chat_id, ids)

    if ok:
        text = f"🧹 تم تنفيذ أمر المسح لآخر {count} رسالة بواسطة {user_mention_html(requester.id, requester.first_name)}."
    else:
        logging.warning("فشل أمر المسح: %s", error)
        text = (
            "❌ تعذّر تنفيذ المسح.\n"
            "تأكد أن البوت مشرف في المجموعة ولديه صلاحية «حذف الرسائل»."
        )
    try:
        notice = await context.bot.send_message(chat_id=chat_id, text=text, parse_mode='HTML')
        asyncio.create_task(delete_after_delay(notice, 6))
    except Exception:
        pass


async def handle_purge_command(update: Update, context: ContextTypes.DEFAULT_TYPE, msg, chat_id, count):
    """يتحقق من حدود العدد ثم يشغّل المسح في الخلفية حتى لا يتعطل البوت أثناء المسح الكبير."""
    if count < 1:
        return

    if count > PURGE_MAX_COUNT:
        try:
            warn = await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ الحد الأقصى للمسح في الأمر الواحد هو {PURGE_MAX_COUNT} رسالة."
            )
            asyncio.create_task(delete_after_delay(warn, 6))
        except Exception:
            pass
        return

    task = asyncio.create_task(run_purge(context, chat_id, msg.message_id, count, update.effective_user))
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)


async def group_filter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_chat:
        return

    msg = update.message
    chat_id = update.effective_chat.id

    # استثناء منشورات القناة المربوطة
    if msg.is_automatic_forward:
        return

    # رصد نشاط الأعضاء لميزة التاغ الجماعي (آخر رسالة لكل عضو + الانضمام/المغادرة).
    # يتم قبل أي فلتر حتى تُحتسب رسائل الأعضاء حتى لو حذفها البوت، ولا يؤثر على سير الفلاتر.
    try:
        if msg.new_chat_members:
            for new_member in msg.new_chat_members:
                record_activity(chat_id, new_member, is_message=False)
        elif msg.left_chat_member:
            forget_member(chat_id, msg.left_chat_member.id)
        elif update.effective_user and not msg.sender_chat:
            record_activity(chat_id, update.effective_user, is_message=True)
    except Exception:
        logging.exception("خطأ أثناء رصد نشاط الأعضاء")

    # منع الهمسات: يُفحص قبل أي استثناء لأنه يشمل المشرفين أيضاً (حتى الأدمن المتخفي)
    if getattr(msg, "via_bot", None):
        if await handle_whisper_block(update, context, msg, chat_id):
            return

    # استثناء الرسائل المرسلة باسم الأدمن المتخفي (GroupAnonymousBot / اسم المجموعة)
    if msg.sender_chat and msg.sender_chat.id == chat_id:
        return

    user_id = update.effective_user.id if update.effective_user else None
    register_group(chat_id, update.effective_chat.title or "مجموعة")

    bot_data = load_data()
    # إعدادات هذه المجموعة وحدها (مستقلة تماماً عن بقية المجموعات)
    cfg = ensure_group_cfg(bot_data, chat_id)

    # حذف رسائل الانضمام والمغادرة (إن كانت الميزة مفعلة)
    if msg.new_chat_members or msg.left_chat_member:
        if cfg.get("settings", {}).get("clean_service"):
            try:
                await msg.delete()
            except Exception:
                pass
        return

    # أوامر مسح الرسائل: «مسح 100» / «بوت امسح 100» ... (مشرف بوت + مشرف مجموعة معاً)
    if msg.text and user_id:
        purge_count = match_purge_command(msg.text, get_purge_commands(cfg))
        if purge_count is not None:
            if user_id in bot_data.get("admins", []) and await is_real_group_admin(context, chat_id, user_id):
                await handle_purge_command(update, context, msg, chat_id, purge_count)
                return

    user_is_admin = False
    if user_id:
        user_is_admin = await is_group_admin(context, chat_id, user_id)

    # فحص الوضع الصامت (مستقل لكل مجموعة)
    if is_silent_active(bot_data, chat_id):
        if user_id and not user_is_admin:
            try:
                await msg.delete()
                custom_msg = cfg["silent_mode"].get("custom_message", "🔇 الوضع الصامت مفعل حالياً!")
                first_name = update.effective_user.first_name if update.effective_user else "العضو"
                warn = await context.bot.send_message(chat_id=chat_id, text=f"عذراً يا {first_name}:\n{custom_msg}")
                await asyncio.sleep(5)
                await warn.delete()
            except Exception:
                pass
            return

    # المشرفون معفيون من فلاتر المحتوى (كلمات/إيموجي/روابط/ملصقات/نداء الاستغاثة/الاشتراك الإجباري)
    if user_is_admin:
        return

    # ⛔ الكلمات المحظورة (النظام الجديد): يُفحص قبل الاشتراك الإجباري وبقية الفلاتر.
    # إن كانت الرسالة مخالفة (A: حظر فوري / B,C: حذف + إنذار + كتم متدرج) تُعالَج وتُستهلك هنا.
    if user_id and not msg.new_chat_members and not msg.left_chat_member:
        try:
            handled_by_moderation = await moderation.enforce_message(
                update, context, chat_id, user_id,
                update.effective_user.first_name if update.effective_user else "العضو",
                cfg
            )
        except Exception:
            logging.exception("خطأ في نظام الكلمات المحظورة")
            handled_by_moderation = False
        if handled_by_moderation:
            return

    # 🛡️ حماية المحتوى الإباحي/العنيف (وحدة مستقلة): صور/فيديو/ملصقات/إطارات/روابط.
    # تُفحص قبل الاشتراك الإجباري وبقية الفلاتر حتى لا تتجاوز رسالة وسائط غير مرغوبة.
    if user_id:
        try:
            handled_by_guard = await content_guard.inspect_message(
                update, context, chat_id, user_id,
                update.effective_user.first_name if update.effective_user else "العضو",
                cfg,
            )
        except Exception:
            logging.exception("خطأ في وحدة حماية المحتوى الإباحي/العنيف")
            handled_by_guard = False
        if handled_by_guard:
            return

    first_name = update.effective_user.first_name if update.effective_user else "المستخدم"

    # فحص الاشتراك الإجباري الخاص بهذه المجموعة تحديداً (إن وُجد ومفعّل)
    if user_id:
        allowed = await check_force_subscription(update, context, chat_id, bot_data, user_id, first_name)
        if not allowed:
            return

    # حذف الملصقات المتحركة/فيديو الستيكر/ملصقات بريميوم من أصحاب الحسابات المميزة
    if msg.sticker and cfg.get("settings", {}).get("block_premium_stickers", True):
        if is_premium_animated_sticker(msg, update.effective_user):
            await delete_and_warn(msg, context, chat_id, first_name, "ملصق متحرك من حساب مميز", user_id)
            return

    # فحص الملصقات (ستيكرز) والصور المتحركة GIF
    if msg.sticker:
        is_animated_or_video = bool(msg.sticker.is_animated or msg.sticker.is_video)
        if cfg.get("block_animated_stickers") and is_animated_or_video:
            await delete_and_warn(msg, context, chat_id, first_name, "ملصق متحرك", user_id)
            return
        if cfg.get("block_stickers"):
            await delete_and_warn(msg, context, chat_id, first_name, "ملصقات (ستيكرز)", user_id)
            return

    if msg.animation and cfg.get("block_animated_stickers"):
        await delete_and_warn(msg, context, chat_id, first_name, "صورة متحركة GIF", user_id)
        return

    # فحص الكلمات والإيموجي والروابط الممنوعة + نداء الاستغاثة
    text = msg.text or msg.caption
    if not text:
        return

    # نداء الاستغاثة (يُفحص بشكل مستقل عن باقي المخالفات)
    handled = await handle_rescue_keyword(update, context, chat_id, bot_data, text)
    if handled:
        return

    text_lower = text.lower()

    forbidden_emojis = cfg.get("emojis", [])
    # ملاحظة: قائمة cfg["words"] القديمة لم تعد تُفحص هنا؛ أصبحت ضمن نظام الكلمات المحظورة
    # الجديد (moderation.py + moderation_data.json) وتُفحص قبل هذا الفلتر مع عقوبات متدرجة.
    forbidden_links = cfg.get("banned_links", [])
    block_all_links = cfg.get("block_all_links", False)

    is_violating = False
    reason = ""

    for emoji in forbidden_emojis:
        if emoji in text:
            is_violating = True
            reason = "إيموجي ممنوع"
            break

    url_regex = re.compile(r'(https?://\S+|t\.me/\S+|www\.\S+)', re.IGNORECASE)
    has_link = bool(url_regex.search(text))

    if not is_violating and block_all_links and has_link:
        is_violating = True
        reason = "رابط ممنوع"

    # قائمة الكلمات المحظورة الخاصة بهذه المجموعة (مستقلة عن بقية المجموعات)
    for word in cfg.get("words", []) or []:
        w = str(word or "").strip().lower()
        if w and w in text_lower:
            is_violating = True
            reason = "كلمة محظورة"
            break

    if not is_violating:
        for link in forbidden_links:
            if link and link in text_lower:
                is_violating = True
                reason = "رابط محظور"
                break

    if is_violating:
        await delete_and_warn(msg, context, chat_id, first_name, reason, user_id)


# === 10. معالج أخطاء عام (شبكة أمان) ===
async def global_error_handler(update, context: ContextTypes.DEFAULT_TYPE):
    """
    يلتقط أي استثناء غير متوقع يحدث داخل أي معالج (Handler) في البوت ويسجّله،
    ويحاول إعلام المستخدم بدل ترك الطلب بدون أي رد (وهو ما كان يسبب انطباع 'البوت لا يرد').
    """
    logging.error("حدث استثناء غير متوقع أثناء معالجة تحديث:", exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "⚠️ حدث خطأ غير متوقع أثناء تنفيذ هذا الإجراء. يرجى المحاولة مرة أخرى، "
                "وفي حال تكرر الخطأ يرجى التواصل مع المطور."
            )
    except Exception:
        pass


# === 11. تشغيل البوت ===
async def main():
    if not BOT_TOKEN:
        print("خطأ: لم يتم ضبط BOT_TOKEN!")
        return

    # ترحيل آمن لإعدادات المجموعات (نسخة احتياطية تلقائية ثم حفظ البيانات المُرحَّلة)
    migrate_on_startup()

    # تهيئة نظام الصلاحيات (RBAC): ترحيل المشرفين الحاليين إلى أدوار دون حذف أي بيانات
    try:
        tenant.manager.ensure_initialized(load_data(), INITIAL_ADMINS)
        logging.info("تمت تهيئة نظام صلاحيات المشرفين (RBAC) بنجاح")
    except Exception:
        logging.exception("تعذّر تهيئة نظام صلاحيات المشرفين")

    # تهيئة نظام الكلمات المحظورة (قاعدة مستقلة moderation_data.json + استيراد القوائم الأولية)
    try:
        moderation.configure(load_data, save_data)
        legacy_report = moderation.migrate_legacy_words(load_data(), save_data)
        if legacy_report.get("migrated"):
            logging.info("تم ترحيل %s كلمة محظورة قديمة إلى التصنيف B", len(legacy_report.get("added", [])))
    except Exception:
        logging.exception("تعذّر تهيئة نظام الكلمات المحظورة")

    # تهيئة نظام حماية المحتوى الإباحي/العنيف (قاعدة مستقلة content_guard_data.json)
    try:
        content_guard.configure(
            load_data,
            authorize=content_guard_authorize,
            is_admin_check=is_bot_admin,
            has_permission=has_bot_permission,
        )
        logging.info("تم تهيئة حماية المحتوى الإباحي/العنيف (مزوّد التحليل: %s)", content_guard.cgc.provider_status()["label"])
    except Exception:
        logging.exception("تعذّر تهيئة نظام حماية المحتوى الإباحي/العنيف")

    await start_web_server()

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_command))

    # أزرار التاغ الجماعي (يجب تسجيلها قبل المعالج العام للأزرار)
    app.add_handler(CallbackQueryHandler(tag_callback, pattern=r"^tag_"))
    # أزرار لوحة الكلمات المحظورة الجديدة (fw_) تُسجَّل قبل المعالج العام مع فحص صلاحية RBAC
    app.add_handler(CallbackQueryHandler(moderation_callback_guard, pattern=r"^fw_"))
    # أزرار لوحة حماية المحتوى المرتبطة بمجموعة محددة G<id>|cg_... فقط (قبل المعالج العام).
    # زر القائمة الرئيسية cg_menu غير المرتبط بمجموعة يمر عبر button_click ليختار المشرف المجموعة أولاً.
    app.add_handler(CallbackQueryHandler(content_guard_scoped_callback, pattern=r"^G-?\d+\|cg_"))
    app.add_handler(CallbackQueryHandler(button_click))

    # تتبع إضافة/إخراج/ترقية البوت داخل المجموعات والقنوات (ميزة جديدة)
    app.add_handler(ChatMemberHandler(handle_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    # رصد انضمام/مغادرة الأعضاء لتحديث سجل التاغ الجماعي (يتطلب أن يكون البوت مشرفاً)
    app.add_handler(ChatMemberHandler(handle_chat_member_update, ChatMemberHandler.CHAT_MEMBER))

    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & (~filters.COMMAND), handle_private_message))

    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.Regex(r"^/(حظر|كتم|الغاء_الحظر|الغاء_الكتم|ban|mute|unban|unmute)"), admin_actions_handler))

    app.add_handler(MessageHandler(filters.ChatType.GROUPS, group_filter))

    # نداء التاغ الجماعي والتقاط رسالته: في مجموعة معالجات مستقلة (group=1) حتى لا يتعارض مع فلاتر الحماية
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION), tag_text_handler),
        group=1
    )

    app.add_error_handler(global_error_handler)

    if mtproto_configured():
        print("MTProto (Telethon) مُعدّ: «تاغ الكل» سيزامن أعضاء المجموعة كاملة.")
    else:
        print("MTProto غير مُعدّ: «تاغ الكل» سيعتمد على سجل الأعضاء الذي يرصده البوت.")

    print("البوت يعمل بنجاح...")
    await app.initialize()
    await app.start()

    # حفظ سجل نشاط الأعضاء دورياً في الخلفية
    flush_task = asyncio.create_task(activity_flush_loop())
    BACKGROUND_TASKS.add(flush_task)
    flush_task.add_done_callback(BACKGROUND_TASKS.discard)

    # إشعار المجموعات تلقائياً بعد انتهاء مدة الكتم المسجلة في قاعدة الكلمات.
    expiry_task = asyncio.create_task(moderation.expiry_notice_loop(app.bot))
    BACKGROUND_TASKS.add(expiry_task)
    expiry_task.add_done_callback(BACKGROUND_TASKS.discard)

    await app.updater.start_polling(
        drop_pending_updates=True,
        allowed_updates=["message", "callback_query", "my_chat_member", "chat_member"]
    )
    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass


