# -*- coding: utf-8 -*-
"""
محرّك حماية المجموعة من المحتوى الإباحي والعنيف — مستقل تماماً عن نظام الكلمات المحظورة.

يحتوي:
  • إعدادات الحماية والحساسية والحدود.
  • قائمة استثناءات موثوقة (مستخدمون).
  • اشتراك المشرفين الصريح في الإشعارات.
  • سجل المخالفات وقائمة المراجعة البشرية.
  • كاش لمنع معالجة الرسالة نفسها مرتين (يبقى بعد إعادة التشغيل).
  • تصنيف الروابط المعروفة + دعم مزوّد خارجي لسمعة الروابط.
  • تخزين ذرّي آمن في ملف JSON مستقل.

لا يعتمد هذا الملف على python-telegram-bot، ويمكن اختباره منفرداً.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

LOCAL_TZ = timezone(timedelta(hours=1))  # توقيت الجزائر

CATEGORY_EXPLICIT = "explicit"
CATEGORY_GORE = "gore"
CATEGORY_URL = "url"
CATEGORIES = (CATEGORY_EXPLICIT, CATEGORY_GORE, CATEGORY_URL)
CATEGORY_LABELS = {
    CATEGORY_EXPLICIT: "محتوى إباحي/جنسي صريح",
    CATEGORY_GORE: "عنف مفرط/دماء/تشويه",
    CATEGORY_URL: "رابط إلى محتوى غير لائق",
}
CATEGORY_ICONS = {
    CATEGORY_EXPLICIT: "🔞",
    CATEGORY_GORE: "🩸",
    CATEGORY_URL: "🔗",
}

SENSITIVITY_PRESETS = {
    "strict": {
        "label": "صارم (حساس)",
        "explicit_threshold": 0.55,
        "gore_threshold": 0.60,
        "url_threshold": 0.65,
        "review_threshold": 0.35,
    },
    "balanced": {
        "label": "متوازن (موصى به)",
        "explicit_threshold": 0.80,
        "gore_threshold": 0.80,
        "url_threshold": 0.85,
        "review_threshold": 0.55,
    },
    "relaxed": {
        "label": "مرن (أقل حساسية)",
        "explicit_threshold": 0.90,
        "gore_threshold": 0.90,
        "url_threshold": 0.95,
        "review_threshold": 0.70,
    },
}

REVIEW_POLICIES = {
    "delete_review": "حذف الرسالة + إضافتها للمراجعة البشرية (بدون حظر)",
    "warn_review": "حذف الرسالة + إنذار العضو + مراجعة بشرية",
    "review_only": "إضافة للمراجعة دون حذف أو حظر",
}

DEFAULT_SETTINGS = {
    "enabled": False,
    "auto_ban": True,
    "notify_enabled": True,
    "sensitivity": "balanced",
    "explicit_threshold": 0.80,
    "gore_threshold": 0.80,
    "url_threshold": 0.85,
    "review_threshold": 0.55,
    "review_policy": "delete_review",
    "max_media_mb": 20,
    "max_video_mb": 20,
    "max_frames": 3,
    "scan_custom_emoji": True,
    "scan_documents": True,
}

MAX_LOGS = 600
MAX_REVIEW_ITEMS = 300
MAX_SEEN = 5000
SEEN_TTL_SECONDS = 7 * 24 * 3600

# ---------------------------------------------------------------------------
# نطاقات معروفة للمحتوى الإباحي (مطابقة النطاق أو النطاقات الفرعية فقط).
# ليست قائمة شاملة؛ المزوّد الخارجي (URL API) يوسّع التغطية.
# لا تُصنَّف كل الروابط: فقط نطاق معروف أو نتيجة مزوّد موثوق.
# ---------------------------------------------------------------------------
KNOWN_ADULT_DOMAINS = {
    "pornhub.com", "xvideos.com", "xnxx.com", "xhamster.com", "redtube.com",
    "youporn.com", "spankbang.com", "onlyfans.com", "chaturbate.com",
    "livejasmin.com", "bongacams.com", "stripchat.com", "cam4.com",
    "xlovecam.com", "jerkmate.com", "adultfriendfinder.com", "beeg.com",
    "tube8.com", "tnaflix.com", "motherless.com", "eporner.com",
    "hqporner.com", "porn.com", "sex.com", "xmovies.com", "brazzers.com",
    "bangbros.com", "realitykings.com", "naughtyamerica.com", "mofos.com",
    "twistys.com", "digitalplayground.com", "private.com", "ddfnetwork.com",
    "fakehub.com", "faphouse.com", "hanime.tv", "hentaihaven.xxx",
    "nhentai.net", "e-hentai.org", "rule34.xxx", "rule34.paheal.net",
    "gelbooru.com", "danbooru.donmai.us", "sankakucomplex.com",
    "javhd.com", "javbus.com", "javdb.com", "missav.com", "supjav.com",
    "porntrex.com", "pornone.com", "pornhat.com", "porn300.com",
    "sexvid.xxx", "sexu.com", "sexvid.com", "ixxx.com", "alotporn.com",
    "hotmovs.com", "justporno.tv", "pornoxo.com", "pornhd.com",
    "pornkTube.com".lower(), "pornktube.com", "pornwhite.com",
    "hdzog.com", "hclips.com", "tubepornclassic.com", "vjav.com",
    "jav.guru", "javwhores.com", "javmost.com", "javfun.me",
    "arabporn.com", "arabsex.com", "sexarab.com", "xnxx.tv",
    "xnxx-arab.com", "porn-arab.com", "arabxn.com", "arab-porn.net",
    "3arabporn.com", "arabicporn.com", "sexarabic.com", "arabsexvideo.com",
    "txxx.com", "tubegalore.com", "pornhub.org", "pornhub.net",
    "pornhubpremium.com", "xvideos2.com", "xhamster.desi", "xhamster.one",
    "xhaccess.com", "xhopen.com", "redtubefiles.com", "spankbang.party",
    "beeg.porn", "beeg.xxx", "brazzers.xxx", "onlyfans.tv",
    "fansly.com", "manyvids.com", "clips4sale.com", "iwantclips.com",
    "extrafans.xxx", "justfor.fans", "fancentro.com", "loyalfans.com",
    "unlockd.me", "throne.com", "adultnode.com", "porn4fans.com",
}

# نطاقات موثوقة افتراضية للحد من الإيجابيات الخاطئة في السياق الطبي/العلمي/الإخباري.
# يمكن للمشرف إضافة نطاقات أخرى أو إزالة النطاقات المخصصة فقط.
DEFAULT_TRUSTED_DOMAINS = {
    "wikipedia.org", "wikimedia.org", "who.int", "mayoclinic.org", "nhs.uk",
    "webmd.com", "healthline.com", "medlineplus.gov", "cdc.gov", "nih.gov",
    "ncbi.nlm.nih.gov", "pubmed.ncbi.nlm.nih.gov", "sciencedirect.com",
    "nature.com", "science.org", "scientificamerican.com", "khanacademy.org",
    "openstax.org", "britannica.com", "nasa.gov", "un.org", "redcross.org",
    "icrc.org", "msf.org", "nationalgeographic.com", "bbc.com", "cnn.com",
    "reuters.com", "apnews.com", "aljazeera.net", "aljazeera.com", "france24.com",
    "dw.com", "skynewsarabia.com", "alarabiya.net", "youm7.com", "aawsat.com",
    "education.gov", "ed.gov", "unesco.org", "unicef.org", "worldbank.org",
}

_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>()\[\]{}\"']+")
_ADULT_HINT_RE = re.compile(
    r"(?i)(?:porn|xxx|xnxx|xvideos|sex|adult|nude|naked|hentai|camsex|onlyfans|escort)"
)


def _now_iso():
    return datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _now_ts():
    return time.time()


def format_local(ts=None):
    dt = datetime.fromtimestamp(ts, LOCAL_TZ) if ts is not None else datetime.now(LOCAL_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S") + " (توقيت الجزائر)"


def normalize_host(host):
    host = (host or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def domain_matches(host, domain):
    host = normalize_host(host)
    domain = normalize_host(domain)
    return bool(host and domain and (host == domain or host.endswith("." + domain)))


def is_known_adult_domain(host):
    return any(domain_matches(host, d) for d in KNOWN_ADULT_DOMAINS)


def is_default_trusted_domain(host):
    return any(domain_matches(host, d) for d in DEFAULT_TRUSTED_DOMAINS)


def extract_urls(text):
    """يستخرج الروابط من النص/التعليق مع إزالة علامات الترقيم الطرفية."""
    urls = []
    for match in _URL_RE.finditer(text or ""):
        url = match.group(0).rstrip(".,;:!?)]}>'\"،؛؟")
        if url and url not in urls:
            urls.append(url)
    return urls


def url_host(url):
    try:
        if not re.match(r"(?i)^https?://", url):
            url = "http://" + url
        return normalize_host(urlparse(url).hostname or "")
    except Exception:
        return ""


def classify_url_builtin(url):
    """
    تصنيف محلي محافظ: لا يصنّف إلا نطاقاً معروفاً صراحةً.
    يعيد (score, reason) حيث score=0.99 لنطاق معروف، و0 لغير المعروف.
    """
    host = url_host(url)
    if host and is_known_adult_domain(host):
        return 0.99, f"نطاق معروف للمحتوى الإباحي: {host}"
    return 0.0, ""


def classify_url_result(url, external=None):
    """
    يدمج التصنيف المحلي مع نتيجة مزوّد خارجي (اختياري).
    external متوقع: {"category": "adult|malicious|safe", "confidence": 0..1, "reason": str}
    """
    score, reason = classify_url_builtin(url)
    category = CATEGORY_URL if score >= 0.5 else None
    if external:
        try:
            conf = float(external.get("confidence", 0) or 0)
        except (TypeError, ValueError):
            conf = 0.0
        ext_cat = str(external.get("category", "")).lower()
        if ext_cat in ("adult", "porn", "explicit", "malicious", "inappropriate") and conf > score:
            score = max(0.0, min(1.0, conf))
            reason = external.get("reason") or f"مزوّد سمعة الروابط: {ext_cat}"
            category = CATEGORY_URL
    return {"score": score, "reason": reason, "category": category, "host": url_host(url)}


def _safe_float(value, default, lo=0.0, hi=1.0):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _safe_int(value, default, lo, hi):
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


class ContentGuardStore:
    """مخزن إعدادات/سوابق/سجلات حماية المحتوى. كل الكتابات ذرّية ومحمية بقفل."""

    def __init__(self, path=None):
        self.path = path or os.environ.get("CONTENT_GUARD_DB_FILE", "content_guard_data.json")
        self._db = None
        self._mtime = None
        self._lock = threading.RLock()
        # المجموعة النشطة حالياً (تُضبط أثناء فحص رسالة أو استعراض لوحة مجموعة) — None = الإعدادات الأصلية العامة
        self._active_chat = contextvars.ContextVar("content_guard_active_chat", default=None)

    # ---------- نطاق المجموعة ----------
    def current_chat(self):
        return self._active_chat.get()

    @contextmanager
    def use_chat(self, chat_id):
        """يستخدم إعدادات المجموعة المحددة مؤقتاً (آمن للتزامن عبر ContextVar)."""
        token = self._active_chat.set(str(chat_id) if chat_id is not None else None)
        try:
            yield
        finally:
            self._active_chat.reset(token)

    def _new_db(self):
        return {
            "version": 1,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "settings": dict(DEFAULT_SETTINGS),
            # إعدادات مستقلة لكل مجموعة: المفتاح = chat_id (نص) → إعدادات المجموعة
            "group_settings": {},
            "exceptions": {"users": {}, "domains": {}},
            "admin_opt_in": [],
            "next_review_id": 1,
            "violations": {},
            "logs": [],
            "review": [],
            "seen": {},
            "stats": {"scans": 0, "clean": 0, "violations": 0, "errors": 0, "last_scan_at": None},
        }

    def _normalize_settings(self, raw, base=None):
        """يرجع نسخة إعدادات صالحة ومكتملة (base = قيمة ابتدائية)."""
        defaults = dict(DEFAULT_SETTINGS)
        if isinstance(base, dict):
            defaults.update(base)
        settings = dict(defaults)
        if isinstance(raw, dict):
            settings.update(raw)
        settings["enabled"] = bool(settings.get("enabled", False))
        settings["auto_ban"] = bool(settings.get("auto_ban", True))
        settings["notify_enabled"] = bool(settings.get("notify_enabled", True))
        settings["scan_custom_emoji"] = bool(settings.get("scan_custom_emoji", True))
        settings["scan_documents"] = bool(settings.get("scan_documents", True))
        if settings.get("sensitivity") not in SENSITIVITY_PRESETS:
            settings["sensitivity"] = "balanced"
        for key in ("explicit_threshold", "gore_threshold", "url_threshold", "review_threshold"):
            settings[key] = _safe_float(settings.get(key), DEFAULT_SETTINGS[key])
        if settings.get("review_policy") not in REVIEW_POLICIES:
            settings["review_policy"] = "delete_review"
        settings["max_media_mb"] = _safe_int(settings.get("max_media_mb"), 20, 1, 50)
        settings["max_video_mb"] = _safe_int(settings.get("max_video_mb"), 20, 1, 50)
        settings["max_frames"] = _safe_int(settings.get("max_frames"), 3, 1, 8)
        return settings

    def _ensure_schema(self, db):
        db.setdefault("version", 1)
        db.setdefault("created_at", _now_iso())
        db.setdefault("updated_at", _now_iso())
        db["settings"] = self._normalize_settings(db.get("settings"))
        group_settings = db.get("group_settings")
        if not isinstance(group_settings, dict):
            group_settings = {}
        normalized_groups = {}
        for gid, raw in group_settings.items():
            if isinstance(raw, dict):
                # إعدادات المجموعة ترث الإعدادات الأصلية الحالية لأي مفتاح غير محفوظ بعد
                normalized_groups[str(gid)] = self._normalize_settings(raw, base=db["settings"])
        db["group_settings"] = normalized_groups


        exceptions = db.get("exceptions")
        if not isinstance(exceptions, dict):
            exceptions = {}
        if not isinstance(exceptions.get("users"), dict):
            exceptions["users"] = {}
        if not isinstance(exceptions.get("domains"), dict):
            exceptions["domains"] = {}
        db["exceptions"] = exceptions
        try:
            db["next_review_id"] = max(1, int(db.get("next_review_id", 1) or 1))
        except (TypeError, ValueError):
            db["next_review_id"] = 1
        if not isinstance(db.get("admin_opt_in"), list):
            db["admin_opt_in"] = []
        db["admin_opt_in"] = [str(x) for x in db["admin_opt_in"] if str(x).isdigit()]
        if not isinstance(db.get("violations"), dict):
            db["violations"] = {}
        if not isinstance(db.get("logs"), list):
            db["logs"] = []
        if not isinstance(db.get("review"), list):
            db["review"] = []
        if not isinstance(db.get("seen"), dict):
            db["seen"] = {}
        stats = db.get("stats")
        if not isinstance(stats, dict):
            stats = {}
        for k in ("scans", "clean", "violations", "errors"):
            stats[k] = int(stats.get(k, 0) or 0)
        stats.setdefault("last_scan_at", None)
        db["stats"] = stats
        return db

    def load(self, force=False):
        with self._lock:
            try:
                mtime = os.path.getmtime(self.path)
            except OSError:
                mtime = None
            if not force and self._db is not None and mtime == self._mtime:
                return self._db
            if mtime is None:
                db = self._ensure_schema(self._new_db())
                self._db = db
                self.save(db)
                return db
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    db = json.load(f)
                if not isinstance(db, dict):
                    raise ValueError("content guard DB root is not an object")
            except Exception:
                try:
                    os.replace(self.path, self.path + ".corrupt." + str(int(time.time())))
                except Exception:
                    pass
                db = self._ensure_schema(self._new_db())
                self._db = db
                self.save(db)
                return db
            db = self._ensure_schema(db)
            self._db = db
            self._mtime = mtime
            return db

    def save(self, db=None):
        with self._lock:
            if db is None:
                db = self._db
            if db is None:
                return
            db["updated_at"] = _now_iso()
            directory = os.path.dirname(os.path.abspath(self.path)) or "."
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".content_guard_", suffix=".tmp", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(db, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.path)
            except Exception:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                raise
            self._db = db
            try:
                self._mtime = os.path.getmtime(self.path)
            except OSError:
                self._mtime = None

    # ---------- الإعدادات ----------
    def _settings_dict(self, db, chat_id=None):
        """يرجع قاموس الإعدادات الفعلي للمجموعة المطلوبة (أو الإعدادات العامة عند عدم تحديد مجموعة)."""
        gid = str(chat_id) if chat_id is not None else self._active_chat.get()
        if gid:
            group_settings = db.setdefault("group_settings", {})
            if gid not in group_settings:
                group_settings[gid] = self._normalize_settings({}, base=db.get("settings"))
            return group_settings[gid]
        return db["settings"]

    def has_group_settings(self, chat_id):
        return str(chat_id) in self.load().get("group_settings", {})

    def settings(self, chat_id=None):
        with self._lock:
            db = self.load()
            return dict(self._settings_dict(db, chat_id))

    def update_setting(self, key, value, chat_id=None):
        if key not in DEFAULT_SETTINGS:
            return None, "invalid_key"
        allowed_bool = {"enabled", "auto_ban", "notify_enabled", "scan_custom_emoji", "scan_documents"}
        target = chat_id if chat_id is not None else self._active_chat.get()
        with self._lock:
            db = self.load()
            settings = self._settings_dict(db, target)
            if key in allowed_bool:
                settings[key] = bool(value)
            elif key in ("explicit_threshold", "gore_threshold", "url_threshold", "review_threshold"):
                try:
                    v = float(value)
                except (TypeError, ValueError):
                    return None, "invalid_value"
                if not (0.0 <= v <= 1.0):
                    return None, "invalid_value"
                settings[key] = round(v, 3)
            elif key == "sensitivity":
                if value not in SENSITIVITY_PRESETS:
                    return None, "invalid_value"
                settings["sensitivity"] = value
                preset = SENSITIVITY_PRESETS[value]
                for k in ("explicit_threshold", "gore_threshold", "url_threshold", "review_threshold"):
                    settings[k] = preset[k]
            elif key == "review_policy":
                if value not in REVIEW_POLICIES:
                    return None, "invalid_value"
                settings["review_policy"] = value
            elif key in ("max_media_mb", "max_video_mb"):
                try:
                    v = int(value)
                except (TypeError, ValueError):
                    return None, "invalid_value"
                if not (1 <= v <= 50):
                    return None, "invalid_value"
                settings[key] = v
            elif key == "max_frames":
                try:
                    v = int(value)
                except (TypeError, ValueError):
                    return None, "invalid_value"
                if not (1 <= v <= 8):
                    return None, "invalid_value"
                settings[key] = v
            else:
                return None, "invalid_key"
            self.save(db)
            return dict(settings), "ok"

    # ---------- الاستثناءات الموثوقة ----------
    def add_exception(self, user_id, note=""):
        try:
            uid = str(int(user_id))
        except (TypeError, ValueError):
            return None, "invalid_id"
        with self._lock:
            db = self.load()
            db["exceptions"]["users"][uid] = {"added_at": _now_iso(), "note": str(note or "")[:200]}
            self.save(db)
            return db["exceptions"]["users"][uid], "ok"

    def remove_exception(self, user_id):
        uid = str(user_id)
        with self._lock:
            db = self.load()
            if uid not in db["exceptions"]["users"]:
                return False
            db["exceptions"]["users"].pop(uid, None)
            self.save(db)
            return True

    def is_trusted(self, user_id):
        return str(user_id) in self.load()["exceptions"]["users"]

    def list_exceptions(self):
        users = self.load()["exceptions"]["users"]
        return [{"user_id": int(uid), **info} for uid, info in users.items() if str(uid).isdigit()]

    # ---------- استثناءات النطاقات الموثوقة ----------
    def add_trusted_domain(self, domain, note=""):
        host = normalize_host(domain)
        if not host or "." not in host or " " in host or len(host) > 253:
            return None, "invalid_domain"
        with self._lock:
            db = self.load()
            db["exceptions"]["domains"][host] = {"added_at": _now_iso(), "note": str(note or "")[:200]}
            self.save(db)
            return db["exceptions"]["domains"][host], "ok"

    def remove_trusted_domain(self, domain):
        host = normalize_host(domain)
        with self._lock:
            db = self.load()
            if host not in db["exceptions"]["domains"]:
                return False
            db["exceptions"]["domains"].pop(host, None)
            self.save(db)
            return True

    def is_trusted_domain(self, host):
        host = normalize_host(host)
        if not host:
            return False
        if is_default_trusted_domain(host):
            return True
        return any(domain_matches(host, d) for d in self.load()["exceptions"]["domains"])

    def list_trusted_domains(self):
        domains = self.load()["exceptions"]["domains"]
        return [{"domain": d, **info} for d, info in sorted(domains.items())]

    # ---------- اشتراك المشرفين في الإشعارات ----------
    def toggle_admin_opt_in(self, admin_id):
        aid = str(int(admin_id))
        with self._lock:
            db = self.load()
            current = set(db["admin_opt_in"])
            if aid in current:
                current.remove(aid)
                state = False
            else:
                current.add(aid)
                state = True
            db["admin_opt_in"] = sorted(current, key=lambda x: int(x) if x.isdigit() else 0)
            self.save(db)
            return state, db["admin_opt_in"]

    def is_admin_opted_in(self, admin_id):
        return str(admin_id) in set(self.load()["admin_opt_in"])

    def opted_in_admins(self):
        return [int(x) for x in self.load()["admin_opt_in"] if str(x).isdigit()]

    # ---------- منع التكرار ----------
    def _prune_seen(self, db):
        now = _now_ts()
        seen = db.get("seen", {})
        stale = [k for k, v in seen.items() if now - float(v or 0) > SEEN_TTL_SECONDS]
        for k in stale:
            seen.pop(k, None)
        if len(seen) > MAX_SEEN:
            for k, _ in sorted(seen.items(), key=lambda x: float(x[1] or 0))[: len(seen) - MAX_SEEN]:
                seen.pop(k, None)

    def is_processed(self, chat_id, message_id):
        key = f"{chat_id}:{message_id}"
        db = self.load()
        ts = float(db.get("seen", {}).get(key, 0) or 0)
        return ts and (_now_ts() - ts) <= SEEN_TTL_SECONDS

    def mark_processed(self, chat_id, message_id):
        key = f"{chat_id}:{message_id}"
        with self._lock:
            db = self.load()
            self._prune_seen(db)
            db["seen"][key] = _now_ts()
            self.save(db)

    def clear_processed(self, chat_id, message_id):
        key = f"{chat_id}:{message_id}"
        with self._lock:
            db = self.load()
            if db["seen"].pop(key, None) is not None:
                self.save(db)

    # ---------- السجلات والمخالفات ----------
    def _bump_stats(self, key, db, amount=1):
        db["stats"][key] = int(db["stats"].get(key, 0) or 0) + amount
        if key == "scans":
            db["stats"]["last_scan_at"] = _now_iso()

    def add_log(self, log):
        with self._lock:
            db = self.load()
            db["logs"].append(log)
            if len(db["logs"]) > MAX_LOGS:
                db["logs"] = db["logs"][-MAX_LOGS:]
            self.save(db)
            return log

    def log_scan(self, clean=True, error=False):
        with self._lock:
            db = self.load()
            self._bump_stats("scans", db)
            if error:
                self._bump_stats("errors", db)
            elif clean:
                self._bump_stats("clean", db)
            self.save(db)

    def register_violation(self, chat_id, user_id, category, action, confidence, message_id, meta=None, log_entry=None):
        now_ts = _now_ts()
        with self._lock:
            db = self.load()
            key = f"{chat_id}:{user_id}"
            rec = db["violations"].setdefault(key, {
                "chat_id": chat_id, "user_id": user_id, "total": 0,
                "explicit": 0, "gore": 0, "url": 0,
            })
            rec["total"] = int(rec.get("total", 0)) + 1
            rec[category] = int(rec.get(category, 0)) + 1
            rec["last_at"] = now_ts
            rec["last_category"] = category
            rec["last_action"] = action
            rec["last_confidence"] = confidence
            rec["last_message_id"] = message_id
            if log_entry:
                log = dict(log_entry)
                log.setdefault("ts", now_ts)
                log.setdefault("time", format_local(now_ts))
                log.setdefault("chat_id", chat_id)
                log.setdefault("user_id", user_id)
                log.setdefault("message_id", message_id)
                log.setdefault("category", category)
                log.setdefault("action", action)
                log.setdefault("confidence", round(float(confidence), 3))
                log.setdefault("meta", meta or {})
                log["total"] = rec["total"]
            else:
                log = {
                    "ts": now_ts,
                    "time": format_local(now_ts),
                    "chat_id": chat_id,
                    "user_id": user_id,
                    "message_id": message_id,
                    "category": category,
                    "action": action,
                    "confidence": round(float(confidence), 3),
                    "total": rec["total"],
                    "meta": meta or {},
                }
            db["logs"].append(log)
            if len(db["logs"]) > MAX_LOGS:
                db["logs"] = db["logs"][-MAX_LOGS:]
            self._bump_stats("violations", db)
            self.save(db)
            return log, dict(rec)

    def add_review(self, item):
        with self._lock:
            db = self.load()
            item = dict(item)
            item.setdefault("id", int(db.get("next_review_id", 1)))
            db["next_review_id"] = int(item["id"]) + 1
            item.setdefault("created_at", _now_iso())
            item.setdefault("ts", _now_ts())
            item["status"] = "pending"
            db["review"].append(item)
            if len(db["review"]) > MAX_REVIEW_ITEMS:
                db["review"] = db["review"][-MAX_REVIEW_ITEMS:]
            self.save(db)
            return item

    def list_review(self, status="pending"):
        items = list(self.load().get("review", []))
        if status:
            items = [i for i in items if i.get("status") == status]
        return list(reversed(items))

    def get_review(self, review_id):
        for item in self.load().get("review", []):
            if int(item.get("id", -1)) == int(review_id):
                return item
        return None

    def resolve_review(self, review_id, resolution, admin_id=None):
        with self._lock:
            db = self.load()
            for item in db.get("review", []):
                if int(item.get("id", -1)) == int(review_id):
                    item["status"] = "resolved"
                    item["resolution"] = str(resolution)[:50]
                    item["resolved_at"] = _now_iso()
                    item["resolved_by"] = admin_id
                    self.save(db)
                    return item
            return None

    def recent_logs(self, limit=20):
        return list(reversed(self.load().get("logs", [])[-limit:]))

    def stats(self):
        db = self.load()
        recs = list(db["violations"].values())
        by_cat = {c: sum(int(r.get(c, 0)) for r in recs) for c in CATEGORIES}
        return {
            "settings": dict(db["settings"]),
            "violations_total": sum(int(r.get("total", 0)) for r in recs),
            "violations_by_category": by_cat,
            "tracked_users": len(recs),
            "logs": len(db["logs"]),
            "review_pending": len([i for i in db["review"] if i.get("status") == "pending"]),
            "exceptions": len(db["exceptions"]["users"]),
            "trusted_domains": len(db["exceptions"]["domains"]),
            "opted_in_admins": len(db["admin_opt_in"]),
            "scans": int(db["stats"].get("scans", 0)),
            "clean": int(db["stats"].get("clean", 0)),
            "errors": int(db["stats"].get("errors", 0)),
            "last_scan_at": db["stats"].get("last_scan_at"),
            "seen": len(db["seen"]),
        }

    def find_user_violations(self, user_id):
        needle = str(user_id)
        return [v for k, v in self.load()["violations"].items() if k.endswith(":" + needle)]

    def violation_records(self, limit=200):
        """سجلات المخالفات مرتّبة من الأحدث، مع مفتاح chat:user."""
        recs = []
        for key, rec in self.load()["violations"].items():
            item = dict(rec)
            item["key"] = key
            recs.append(item)
        recs.sort(key=lambda r: float(r.get("last_at", 0) or 0), reverse=True)
        return recs[:max(1, int(limit or 200))]

    def get_violation(self, chat_id, user_id):
        return self.load()["violations"].get(f"{chat_id}:{user_id}")

    def delete_violation(self, chat_id, user_id):
        with self._lock:
            db = self.load()
            if db["violations"].pop(f"{chat_id}:{user_id}", None) is None:
                return False
            self.save(db)
            return True


__all__ = [
    "CATEGORY_EXPLICIT", "CATEGORY_GORE", "CATEGORY_URL", "CATEGORIES",
    "CATEGORY_LABELS", "CATEGORY_ICONS", "SENSITIVITY_PRESETS", "REVIEW_POLICIES",
    "DEFAULT_SETTINGS", "KNOWN_ADULT_DOMAINS", "DEFAULT_TRUSTED_DOMAINS",
    "ContentGuardStore", "extract_urls", "url_host", "is_known_adult_domain",
    "is_default_trusted_domain", "classify_url_builtin", "classify_url_result",
    "format_local", "LOCAL_TZ",
]
