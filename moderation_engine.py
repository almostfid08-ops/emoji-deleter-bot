# -*- coding: utf-8 -*-
"""
محرّك الكلمات المحظورة والكشف الذكي (بدون أي اعتماد على مكتبة تيليجرام).

هذا الملف مسؤول عن:
  • قاعدة بيانات الكلمات المحظورة وتصنيفاتها (A / B / C) وإعدادات العقوبات.
  • تطبيع النص العربي واللاتيني (Arabizi) وكشف محاولات التمويه.
  • إدارة الكلمات والإصدارات البديلة والتصنيفات والتعارضات.
  • عدّاد المخالفات المستمر وسجل التدقيق.

يمكن اختباره وتشغيله بشكل مستقل تماماً عن البوت.
"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# 1) التصنيفات والإعدادات
# ---------------------------------------------------------------------------
CATEGORY_A = "A"  # حظر فوري
CATEGORY_B = "B"  # إنذار + عقوبات متدرجة
CATEGORY_C = "C"  # رياضة / خارج عن الموضوع (تُطبَّق عليها عقوبات متدرجة مستقلة)

CATEGORIES = (CATEGORY_A, CATEGORY_B, CATEGORY_C)
CATEGORY_PRIORITY = {CATEGORY_A: 3, CATEGORY_B: 2, CATEGORY_C: 1}

CATEGORY_NAMES_AR = {
    CATEGORY_A: "الحظر الفوري",
    CATEGORY_B: "الإنذار والعقوبات المتدرجة",
    CATEGORY_C: "الرياضة والخارج عن الموضوع",
}
CATEGORY_ICONS = {CATEGORY_A: "🔴", CATEGORY_B: "🟡", CATEGORY_C: "⚽"}

LOCAL_TZ = timezone(timedelta(hours=1))  # توقيت الجزائر

DEFAULT_SETTINGS = {
    "b_limit": 3,          # عدد المخالفات (B) قبل الكتم
    "b_mute_minutes": 60,  # مدة الكتم الافتراضية لـ B
    "c_limit": 3,          # عدد مخالفات الرياضة/الخارج عن الموضوع قبل الكتم
    "c_mute_minutes": 60,
    "notify_mode": "all",  # all = إشعار عند كل مخالفة، repeat = المتكررة فقط
}

LIMIT_MIN, LIMIT_MAX = 1, 100
MUTE_MIN_MINUTES, MUTE_MAX_MINUTES = 1, 43200  # حتى 30 يوماً
MAX_LOGS = 500
MAX_MESSAGE_LOG = 900
MAX_TERM_LENGTH = 250

# ---------------------------------------------------------------------------
# 2) القوائم الأولية المورّدة من المالك (تُستورد مرة واحدة فقط)
# ---------------------------------------------------------------------------
def _lines(raw: str):
    return [line.strip() for line in raw.splitlines() if line.strip()]


# 🔴 Category A — Instant Ban
INITIAL_A = _lines(r"""
نكمك
قحبة
قحاب
رخيس
زامل
ديوث
حتشون
سوة
ثرمة
مفرخ
فروخا
ڤوينة
زب
زابا
كفات
قواد
قود
نيك يماك
شكوبي
نمي
فاكيو
بيتش
النيك
طحان
طحاحنة
بغل
جحش
داعش
ناناك
نبحي
نبح
مذلول
مذلولة
ياشكبي
شكبي
منحرف
منحرفة
حقير
حقيرة
مكلخ
مكلخة
بنياط
تبنيط
نيكماتكم
خرا
خراي
تمنيك
تتمنيك
تمنيكو
زحي
زح
زحاني
سكارجي
خامج
نبغيك
نحبك
نعشقك
نتعرفو
نتعرف
عجبتك
عجبتيني
حبيتك
نحبو
نتزوجو
تتزوجي
طلقني
طالق
بهيمة
حمار
حمارة
كلب
كلبة
منتزوجش
متتزوجيش
تزوج
عاشق
زطلة
نزطل
تتكيف
يتكيف
فايح
فايحة
حلوف
حلوفة
nkmk
m9wd
Zpi
Nkmk
9a7ba
9ahba
bio
zab
zebi
zb
nik
nik mok
nikmok
nik mk
hatchoun
htchoun
htchn
soua
gahba
n9ch
no9ch
9wdo
mnayek
rkhis
ta7an
tahan
7achak
hachak
pute
salope
fuck
بيبا
atay
atai
ataya
ataia
غوث غيرل
ڨوث ڨيرل
ڨوث غيرل
goth girl
gothgirl
""")

# 🟡 Category B — Warning & Graduated Penalties
INITIAL_B = _lines(r"""
صورتك
ابعثي صورتك
ابعتي صورتك
وريني صورتك
عندك حبيب
عندك راجل
عندك صاحب
célibataire
single
تعالي بريفي
تعالي للخاص
اجي خاص
أجي خاص
dm
ابعثي خاص
ابعتي خاص
راسلي خاص
راسليني
راسلني
ابعثلي خاص
ابعتيلي خاص
نهدرو خاص
نحكيو خاص
نتعارفو
ممكن نتعارف
ممكن نتعرف عليك
واش اسمك
شحال في عمرك
وين تسكني
وين ساكنة
منين نتي
منين انتي
ارواحو بريفي
prive
عندك سناب
عطيني سناب
سنابك
snap
snapchat
عطيني انستا
عطيني انستغرام
انستاك
instagram
عطيني رقمك
رقمك
numéro تاعك
عطيني النيميرو
تعالي خاص
رابط قناتي
رابط قروبي
ادخلو قناتي
ادخلو للقروب
انضم لقناتي
انضموا لقناتي
قناة جديدة
قروب جديد
عندي قناة
عندي صفحة
تابع الصفحة
تابعوا الصفحة
ديرو متابعة
follow
follow me
subscribe
subscriber
abonne toi
abonnez-vous
échange abonnement
échange abonné
follow back
f4f
aboni
abonne
abonnez
دعموني
ديرولي ابوني
ديرو ابوني
تابعوني
متابعة
قناتي
قروبي
صفحتي
باجة تاعي
باجة نتاعي
لاباج
chaine
جروب
كاين قروب
نحلو قروب
قروب سناب
واتساب
whatsapp
انضمو
نبعثلكم الرابط
بارطاج
بارطاجي
partage
partagez
partager
اشتركو
مردودة
ادعموني
تبادل متابعين
تبادل دعم
دعم متبادل
رابط في البايو
link in bio
ربح مضمون
أرباح مضمونة
ارباح مضمونة
دخل مضمون
دخل إضافي
دخل اضافي
دخل من المنزل
العمل من المنزل
اربح من هاتفك
ربح من الهاتف
فرصة عمل
فرصة استثمار
استثمار مضمون
ضاعف أموالك
ضاعف اموالك
مضاعفة الأموال
بدون رأس مال
بدون راس مال
بدون خبرة
سجل الآن
سجل الان
سجّل الآن
places limitées
فرصة محدودة
تواصل خاص للتفاصيل
التفاصيل في الخاص
ابعثلي خاص للتفاصيل
crypto signal
إشارات تداول
اشارات تداول
بوت تداول
تعدين
ربح usdt
usdt مجاني
للاستفسار والحجز يرجى التواصل معنا عبر الخاص
تشتغل من جوالك وفي وقت فراغك.
تفضل تواصل معه خاص يعطيك الطريقه
اخواني خواتي الي يبغا يكون لديه ذخل يومي وهوه قاعد في منزله يكلمني خاص اقسم براب الكون انه حقيقه الي يبغا يجرب يكلمه خاص
@abu2muhammad
نحبك
نبغيك
نعشقك
نتعرفو
نتعرف
عجبتك
عجبتيني
حبيتك
نحبو
نتزوجو
تتزوجي
طلقني
طالق
تزوج
عاشق
""")

# ⚽ Category C — Sports / Off-topic (الterms المورّدة صراحةً فقط)
INITIAL_C = _lines(r"""
بارصا
برشلونة
ريال
ريال مدريد
كلاسيكو
مدريد
ميسي
نيمار
ديدين
تراب كينغ
مولودية
شناوة
""")

# كلمات تحتاج سياقاً خاصاً لتفادي الإيجابيات الكاذبة في الرسائل التعليمية.
# (هذه ليست كلمات إضافية، بل ضوابط دقة للكلمات المورّدة أصلاً.)
AMBIGUOUS_GUARDS = {
    "ريال": "currency",
    "single": "academic",
    "bio": "academic",
    "dm": "academic",
    "follow": "academic",
    "partage": "academic",
    "partager": "academic",
    "partagez": "academic",
    "تعدين": "academic",
}

# ---------------------------------------------------------------------------
# 3) التطبيع العربي/اللاتيني
# ---------------------------------------------------------------------------
# NFKC يحوّل أشكال العرض العربية (ﺍ ﻝ ...) إلى حروف عادية، وNFD يفصل الهمزات
# والحركات، ثم نحذف الحركات/المحارف غير المرئية. النتيجة: نص موحّد للمقارنة.
ARABIC_CHAR_MAP = {
    "ة": "ه", "ۀ": "ه", "ە": "ه", "ہ": "ه", "ھ": "ه",
    "ى": "ي", "ی": "ي", "ێ": "ي", "ې": "ي", "ۍ": "ي", "ے": "ي",
    "گ": "ك", "ک": "ك", "ڭ": "ك", "ڠ": "ك",
    "ڤ": "ف", "ڨ": "ق",
    "پ": "ب", "چ": "ج", "ژ": "ز",
    "ٹ": "ت", "ڈ": "د", "ڑ": "ر", "ں": "ن", "ټ": "ت",
    "ۆ": "و", "ۇ": "و", "ۈ": "و", "ۉ": "و",
    "ء": "",
}

# توحيد Arabizi/اللاتيني: 9/g => q، 7 => h، 3 => a، وغيرها من البدائل الشائعة.
# يُطبَّق على النص والكلمة المحظورة معاً، لذا لا يغيّر المطابقة الأصلية.
LATIN_FOLD = {
    "0": "o", "1": "i", "3": "a", "4": "a", "5": "s",
    "7": "h", "8": "b", "9": "q", "g": "q",
    "@": "a", "$": "s",
}

_ARABIC_RANGES = (
    ("\u0600", "\u06ff"),
    ("\u0750", "\u077f"),
    ("\u08a0", "\u08ff"),
    ("\ufb50", "\ufdff"),
    ("\ufe70", "\ufeff"),
)

_WS_RE = re.compile(r"\s+")


def _is_arabic_letter(ch: str) -> bool:
    return any(lo <= ch <= hi for lo, hi in _ARABIC_RANGES)


def normalize_text(text) -> str:
    """
    يطبع النص إلى «هيكل» من الحروف/الأرقام الصغيرة والمسافات فقط:
      • NFKC (أشكال العرض، الحروف المزخرفة، الأرقام الكاملة العرض).
      • NFD ثم حذف الحركات (Mn/Me) والمحارف غير المرئية (Cf/Cc).
      • حذف التطويل (ـ).
      • توحيد الهمزات والألفات والتاء المربوطة والألف المقصورة والحروف الفارسية.
      • تحويل كل ما ليس حرفاً/رقماً (رموز، إيموجي، ترقيم، _) إلى مسافة.
      • توحيد Arabizi/leet.
    """
    if text is None:
        return ""
    s = unicodedata.normalize("NFKC", str(text))
    s = unicodedata.normalize("NFD", s)
    out = []
    last_space = False

    for ch in s:
        if ch == "\u0640":  # تطويل
            continue
        cat = unicodedata.category(ch)
        if ch.isspace() or cat.startswith("Z"):
            if out and not last_space:
                out.append(" ")
                last_space = True
            continue
        if cat in ("Mn", "Me", "Cf", "Cc"):
            continue
        low = ch.lower()
        if low in ARABIC_CHAR_MAP:
            low = ARABIC_CHAR_MAP[low]
            if not low:
                continue
        if low.isalnum():
            out.append(low)
            last_space = False
        else:
            if out and not last_space:
                out.append(" ")
                last_space = True

    # توحيد Arabizi/leet على مستوى الكلمة اللاتينية فقط:
    # الكلمة التي تحتوي حرفاً لاتينياً (a-z) ولا تحتوي حرفاً عربياً تُطبَّع
    # (9a7ba => qahba، f4f => faf). الأرقام المستقلة مثل 100 لا تُمَس.
    folded = []
    for token in _WS_RE.sub(" ", "".join(out)).strip().split(" "):
        if token and any("a" <= c <= "z" for c in token) and not any(_is_arabic_letter(c) for c in token):
            token = "".join(LATIN_FOLD.get(c, c) for c in token)
        folded.append(token)
    return " ".join(folded).strip()


def _dedupe_consecutive(s: str) -> str:
    """نكككمك => نكمك، fuuuck => fuck (للسماح بالتكرار داخل الكلمة)."""
    out = []
    for ch in s:
        if not out or out[-1] != ch:
            out.append(ch)
    return "".join(out)


def term_key(term) -> str:
    """المفتاح القياسي للمقارنة: نص مطبّع بلا مسافات مع دمج التكرار المتتالي."""
    norm = normalize_text(term)
    compact = "".join(norm.split())
    return _dedupe_consecutive(compact)


def clean_term(raw):
    """ينظّف كلمة/عبارة يدخلها المشرف. يعيد None إن كانت غير صالحة."""
    if raw is None:
        return None
    s = _WS_RE.sub(" ", str(raw).replace("\r", " ").replace("\n", " ")).strip()
    if not s or len(s) > MAX_TERM_LENGTH:
        return None
    if not term_key(s):
        return None
    return s


# ---------------------------------------------------------------------------
# 4) ضوابط السياق (دقة الكشف)
# ---------------------------------------------------------------------------
def _norm_hints(items):
    return tuple(normalize_text(x) for x in items if normalize_text(x))


# مؤشرات رياضية قوية فقط (لا تُستخدم كلمات عامة مثل «هدف» أو «فريق» أو «كرة» منفردة
# حتى لا تُعطّل ضابط السياق الاقتصادي لكلمة «ريال» في جمل تعليمية مثل «هدف الدرس...»).
_SPORTS_HINTS = _norm_hints([
    "ريال مدريد", "مدريد", "برشلونة", "كلاسيكو", "مباراة", "مباريات", "دوري",
    "كأس العالم", "كاس العالم", "كرة القدم", "منتخب", "لاعب كرة", "ملعب",
    "football", "soccer", "match", "league", "real madrid", "barcelona", "fc",
    "transfer", "mercatо",
])

_CURRENCY_HINTS = _norm_hints([
    "دينار", "درهم", "دولار", "يورو", "سعر", "أسعار", "اسعار", "ثمن", "تكلفة",
    "ميزانية", "اقتصاد", "اقتصادي", "عملة", "عملات", "صرف", "راتب", "أجرة", "اجرة",
    "سعودي", "قطري", "يمني", "عماني", "بحريني", "إيراني", "ايراني",
    "dinar", "dirham", "dollar", "euro", "price", "cost", "budget", "salary",
    "money", "currency", "exchange", "economy", "economic",
])

_ACADEMIC_HINTS = _norm_hints([
    "رياضيات", "معادلة", "معادلات", "دالة", "دوال", "متغير", "متغيرة", "مصفوفة",
    "مصفوفات", "تكامل", "تفاضل", "هندسة", "فيزياء", "كيمياء", "أحياء", "احياء",
    "علوم", "بحث", "دراسة", "مقال", "اقتصاد", "محاسبة", "تمويل", "عملة", "عملات",
    "سعر", "أسعار", "اسعار", "ثمن", "تكلفة", "ميزانية", "دينار", "درهم", "دولار",
    "يورو", "صرف", "درس", "محاضرة", "امتحان", "بكالوريا", "ثانوي", "جامعة",
    "مدرسة", "أستاذ", "استاذ", "تمرين", "واجب", "شرح",
    "math", "mathematics", "function", "variable", "equation", "matrix",
    "integral", "derivative", "physics", "chemistry", "biology", "science",
    "research", "study", "academic", "economy", "economic", "currency", "price",
    "cost", "budget", "finance", "accounting", "lesson", "exam", "university",
    "school", "exercise", "homework", "argent", "money",
])

_SOCIAL_HINTS = _norm_hints([
    "snap", "snapchat", "instagram", "insta", "whatsapp", "prive", "خاص",
    "follow", "abonne", "abonnement", "célibataire", "celibataire",
    "copine", "copain", "حبيب", "حبيبة", "علاقة", "زواج", "ارتباط", "صورتك",
    "صورتي", "رقمك", "نمرتك", "قناتي", "قروب", "صفحتي", "متابع", "اشترك",
    "link in bio",
])


def _contains_hint(norm: str, hint: str) -> bool:
    if not hint:
        return False
    if hint.isascii() and len(hint) <= 4 and " " not in hint:
        return re.search(r"(?<![a-z0-9])" + re.escape(hint) + r"(?![a-z0-9])", norm) is not None
    return hint in norm


def _has_any(norm: str, hints) -> bool:
    return any(_contains_hint(norm, x) for x in hints)


def guard_skips(guard, norm: str, key: str = "") -> bool:
    """
    True = لا تُحتسب هذه المطابقة لأنها استعمال بريء في سياق تعليمي/اقتصادي.
    الضوابط محدودة ومقصودة، ولا تمنع الكشف في السياق الاجتماعي/الترويجي.
    """
    if not guard:
        return False

    if guard == "currency":
        if _has_any(norm, _SPORTS_HINTS):
            return False
        if _has_any(norm, _CURRENCY_HINTS):
            return True
        # مثل: 100 ريال، 500ريال
        if re.search(r"\d+\s*ريال", norm):
            return True
        return False

    if guard == "academic":
        # «تعدين»: بريء في درس جغرافيا/جيولوجيا، لكنه مخالف في سياق العملات/الترويج.
        if key == "تعدين":
            study_hints = _norm_hints([
                "درس", "محاضرة", "امتحان", "جامعة", "مدرسة", "بحث", "دراسة",
                "هندسة", "علوم", "جغرافيا", "جيولوجيا", "lesson", "study",
                "research", "school", "university", "exam", "geology",
            ])
            promo_hints = _norm_hints([
                "العملات", "عملة رقمية", "بيتكوين", "bitcoin", "crypto", "ربح",
                "usdt", "تداول", "mining", "تعدين العملات",
            ])
            return _has_any(norm, study_hints) and not _has_any(norm, promo_hints)

        # وحدات قياس مثل 10 dm أو 5 dm (حتى لو لم توجد كلمات أكاديمية أخرى)
        if key == "dm" and re.search(r"\d+\s*dm(?![a-z])", norm) and not _has_any(norm, _SOCIAL_HINTS):
            return True
        if not _has_any(norm, _ACADEMIC_HINTS):
            return False
        if _has_any(norm, _SOCIAL_HINTS):
            return False
        return True

    return False


# ---------------------------------------------------------------------------
# 5) بناء أنماط الكشف
# ---------------------------------------------------------------------------
# حدود الكلمة: لا يسبق/يلي الحرف حرفٌ أو رقم (المسافات والرموز تفصل).
_BOUND_L = r"(?<![^\W_])"
_BOUND_R = r"(?![^\W_])"
_SEP = r" ?"  # الهيكل النصي يحوّل أي فاصل/رمز/إيموجي إلى مسافة واحدة

# لواحق/سوابق عربية شائعة (ال، و، ف، ب، ل، ك...) ولواحق الضمائر/التثنية/الجمع.
_AR_PREFIX = r"(?:وال|فال|بال|كال|لل|ال|و|ف|ب|ل|ك)?"
_AR_SUFFIX = r"(?:ه|ها|هم|هن|ك|كم|كن|ي|نا|ات|ان|ين|ون)?"
# لواحق لاتينية شائعة (s, ing, er, ed...) للكلمات من 4 أحرف فأكثر.
# ملاحظة: g تُطبَّع إلى q، لذا نكتب ing بصيغة inq.
_LAT_SUFFIX = r"(?:s|es|inq|ers|er|ed|r)?"


def _char_pattern(ch: str) -> str:
    """حرف واحد مع السماح بتكراره (للتمويه: ن ن كمك / نكككمك)."""
    e = re.escape(ch)
    return e + r"(?: ?" + e + r")*"


def compile_term_pattern(term: str):
    """
    يبني regex للكلمة/العبارة يكتشف:
      • الكلمة الأصلية.
      • الفصل بمسافات أو رموز أو إيموجي أو محارف غير مرئية (تُحذف قبل المطابقة).
      • التكرار داخل الحروف (نكككمك).
      • السوابق واللواحق العربية الشائعة (والكلب، كلبك...).
      • لواحق لاتينية شائعة (fucking, salopes...).
    ويعيد dict فيه regex والمفتاح والطول وعدد الكلمات والنوع.
    """
    norm = normalize_text(term)
    compact = "".join(norm.split())
    key = _dedupe_consecutive(compact)
    if not key:
        return None

    has_ar = any(_is_arabic_letter(c) for c in key)
    has_lat = any(("a" <= c <= "z") for c in key)
    if has_ar and has_lat:
        script = "mixed"
    elif has_ar:
        script = "ar"
    else:
        script = "latin"

    body = _SEP.join(_char_pattern(ch) for ch in key)

    prefix = ""
    suffix = ""
    if script == "ar":
        # Strict Arabic token matching: a banned entry is matched as a complete
        # token/phrase only. Do not infer Arabic clitics (ل/و/ب/ال) or suffixes,
        # and do not absorb repeated trailing letters. This avoids false positives
        # such as "خرا" inside the dialect word "لخراا" (الأخيرة), or "زب" in
        # "زبون/زبائن". Add explicit variants only when moderators intend them.
        prefix = ""
        suffix = ""
        body = r" ?".join(re.escape(ch) for ch in key)
    elif script == "latin" and len(key) >= 4:
        suffix = _LAT_SUFFIX

    try:
        regex = re.compile(_BOUND_L + prefix + body + suffix + _BOUND_R, re.UNICODE)
    except re.error:
        return None

    return {
        "regex": regex,
        "key": key,
        "normalized": norm,
        "length": len(key),
        "words": len(norm.split()),
        "script": script,
        "term": term,
    }


# ---------------------------------------------------------------------------
# 6) قاعدة البيانات
# ---------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _now_ts() -> float:
    return time.time()


def _safe_int(value, default, lo, hi):
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


class ModerationStore:
    """
    مخزن الكلمات المحظورة والمخالفات. كل العمليات تُحفظ ذرّياً عبر ملف مؤقت ثم os.replace.
    يمكن إنشاء أكثر من نسخة (للاستخدام في الاختبارات) بمسار ملف مستقل.
    """

    def __init__(self, path=None, auto_seed=True):
        self.path = path or os.environ.get("MODERATION_DB_FILE", "moderation_data.json")
        self.auto_seed = auto_seed
        self._db = None
        self._mtime = None
        self._patterns = None
        self._lock = threading.RLock()

    # ---------- قراءة/كتابة ----------
    def _new_db(self):
        db = {
            "version": 1,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "initial_import_done": False,
            "next_id": 1,
            "entries": {},
            "settings": dict(DEFAULT_SETTINGS),
            "violations": {},
            "logs": [],
            "import_report": {},
            "pack": {"imported": False, "imported_at": None, "imported_count": 0},
            "legacy_migration": {"done": False, "migrated_at": None, "added": [], "skipped": []},
        }
        if self.auto_seed:
            self._seed_initial(db)
        return db

    def _ensure_schema(self, db):
        db.setdefault("version", 1)
        db.setdefault("created_at", _now_iso())
        db.setdefault("updated_at", _now_iso())
        db.setdefault("initial_import_done", False)
        db.setdefault("next_id", 1)
        if not isinstance(db.get("entries"), dict):
            db["entries"] = {}
        settings = db.get("settings")
        if not isinstance(settings, dict):
            settings = {}
        for k, v in DEFAULT_SETTINGS.items():
            settings.setdefault(k, v)
        settings["b_limit"] = _safe_int(settings.get("b_limit"), DEFAULT_SETTINGS["b_limit"], LIMIT_MIN, LIMIT_MAX)
        settings["c_limit"] = _safe_int(settings.get("c_limit"), DEFAULT_SETTINGS["c_limit"], LIMIT_MIN, LIMIT_MAX)
        settings["b_mute_minutes"] = _safe_int(settings.get("b_mute_minutes"), DEFAULT_SETTINGS["b_mute_minutes"], MUTE_MIN_MINUTES, MUTE_MAX_MINUTES)
        settings["c_mute_minutes"] = _safe_int(settings.get("c_mute_minutes"), DEFAULT_SETTINGS["c_mute_minutes"], MUTE_MIN_MINUTES, MUTE_MAX_MINUTES)
        if settings.get("notify_mode") not in ("all", "repeat"):
            settings["notify_mode"] = "all"
        db["settings"] = settings
        if not isinstance(db.get("violations"), dict):
            db["violations"] = {}
        if not isinstance(db.get("logs"), list):
            db["logs"] = []
        if not isinstance(db.get("import_report"), dict):
            db["import_report"] = {}
        if not isinstance(db.get("pack"), dict):
            db["pack"] = {"imported": False, "imported_at": None, "imported_count": 0}
        db.setdefault("pack", {}).setdefault("imported", False)
        db["pack"].setdefault("imported_at", None)
        db["pack"].setdefault("imported_count", 0)
        if not isinstance(db.get("legacy_migration"), dict):
            db["legacy_migration"] = {"done": False, "migrated_at": None, "added": [], "skipped": []}
        db["legacy_migration"].setdefault("done", False)
        db["legacy_migration"].setdefault("migrated_at", None)
        db["legacy_migration"].setdefault("added", [])
        db["legacy_migration"].setdefault("skipped", [])
        # تنظيف أي معرّفات غير رقمية/ناقصة
        try:
            db["next_id"] = max(int(db.get("next_id", 1)), max([int(k) for k in db["entries"].keys()] + [0]) + 1)
        except (TypeError, ValueError):
            db["next_id"] = 1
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
                db = self._new_db()
                self._db = db
                self.save(db)
                return db

            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    db = json.load(f)
                if not isinstance(db, dict):
                    raise ValueError("moderation DB root is not an object")
            except Exception:
                # ملف تالف: نحتفظ بنسخة منه ثم نبدأ قاعدة جديدة (لا نمسح بيانات المستخدم بصمت)
                try:
                    backup = self.path + ".corrupt." + str(int(time.time()))
                    os.replace(self.path, backup)
                except Exception:
                    pass
                db = self._new_db()
                self._db = db
                self.save(db)
                return db

            self._ensure_schema(db)
            if not db.get("initial_import_done") and self.auto_seed:
                self._seed_initial(db)
                self._db = db
                self.save(db)
            else:
                self._db = db
                self._mtime = mtime
                self._patterns = None
            return self._db

    def save(self, db=None):
        with self._lock:
            if db is None:
                db = self._db
            if db is None:
                return
            db["updated_at"] = _now_iso()
            directory = os.path.dirname(os.path.abspath(self.path)) or "."
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".moderation_", suffix=".tmp", dir=directory)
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
            self._patterns = None

    # ---------- الاستيراد الأولي ----------
    def _find_by_key(self, db, key, include_variants=True):
        for eid, entry in db["entries"].items():
            if term_key(entry.get("term", "")) == key:
                return eid, entry, "term"
            if include_variants:
                for idx, v in enumerate(entry.get("variants", [])):
                    if term_key(v) == key:
                        return eid, entry, f"variant:{idx}"
        return None, None, None

    def _seed_initial(self, db):
        now = _now_iso()
        duplicates = []
        conflicts = []
        supplied_counts = {}
        raw_counts = {}

        for cat, terms in ((CATEGORY_A, INITIAL_A), (CATEGORY_B, INITIAL_B), (CATEGORY_C, INITIAL_C)):
            raw_counts[cat] = len(terms)
            for raw in terms:
                term = clean_term(raw)
                if not term:
                    continue
                key = term_key(term)
                existing_id, existing, where = self._find_by_key(db, key, include_variants=False)
                if existing is not None:
                    if cat not in existing.setdefault("supplied_categories", [existing["category"]]):
                        existing["supplied_categories"].append(cat)
                    if existing["category"] != cat:
                        conflicts.append({
                            "term": existing["term"],
                            "key": key,
                            "categories": sorted(set(existing.get("supplied_categories", []) + [cat])),
                            "chosen": existing["category"],
                            "note": "طُبّقت أولوية التصنيف الأعلى (A ثم B ثم C). يمكن للمشرف تغيير التصنيف يدوياً.",
                        })
                    else:
                        duplicates.append({"term": term, "category": cat, "key": key})
                    continue

                entry = self._build_entry(db, term, cat, source="initial_import", supplied=[cat], now=now)
                db["entries"][str(entry["id"])] = entry
                supplied_counts[cat] = supplied_counts.get(cat, 0) + 1

        db["initial_import_done"] = True
        db["import_report"] = {
            "created_at": now,
            "source": "supplied_lists",
            "raw_counts": raw_counts,
            "unique_counts": {c: sum(1 for e in db["entries"].values() if c in e.get("supplied_categories", [e["category"]])) for c in CATEGORIES},
            "imported_counts": supplied_counts,
            "duplicates": duplicates,
            "conflicts": conflicts,
            "notes": [
                "الكلمات المكررة داخل نفس التصنيف حُفظت مرة واحدة.",
                "الكلمات المورّدة في أكثر من تصنيف حُفظت مرة واحدة تحت التصنيف الأعلى أولوية (A ثم B ثم C)، وسُجّل التعارض هنا وفي شاشة التعارضات.",
                "الحزمة الرياضية المقترحة (sports_starter_pack.json) غير مفعّلة وتنتظر اعتماد المشرف من لوحة التحكم.",
            ],
        }

    def _build_entry(self, db, term, category, source="admin", variants=None, guard=None, supplied=None, now=None):
        now = now or _now_iso()
        eid = int(db.get("next_id", 1))
        db["next_id"] = eid + 1
        key = term_key(term)
        if guard is None:
            guard = AMBIGUOUS_GUARDS.get(normalize_text(term)) or AMBIGUOUS_GUARDS.get(term.lower())
        clean_variants = []
        seen = {key}
        for v in variants or []:
            cv = clean_term(v)
            if not cv:
                continue
            vk = term_key(cv)
            if vk and vk not in seen:
                seen.add(vk)
                clean_variants.append(cv)
        return {
            "id": eid,
            "term": term,
            "category": category,
            "enabled": True,
            "variants": clean_variants,
            "supplied_categories": list(supplied or [category]),
            "guard": guard,
            "source": source,
            "created_at": now,
            "updated_at": now,
        }

    # ---------- إدارة الكلمات ----------
    def add_entry(self, term, category, source="admin", variants=None):
        """
        يضيف كلمة جديدة. يعيد (entry, status, info):
          status = "ok" | "duplicate" | "invalid_category" | "invalid_term"
        """
        if category not in CATEGORIES:
            return None, "invalid_category", None
        clean = clean_term(term)
        if not clean:
            return None, "invalid_term", None
        with self._lock:
            db = self.load()
            key = term_key(clean)
            existing_id, existing, where = self._find_by_key(db, key, include_variants=True)
            if existing is not None:
                return None, "duplicate", {"id": existing_id, "term": existing.get("term"), "where": where, "category": existing.get("category")}
            entry = self._build_entry(db, clean, category, source=source, variants=variants)
            db["entries"][str(entry["id"])] = entry
            self.save(db)
            return entry, "ok", None

    def add_entries_batch(self, terms, category, source="admin"):
        """إضافة دفعة (سطر لكل كلمة). يعيد تقريراً: added / duplicates / invalid."""
        added, duplicates, invalid = [], [], []
        for raw in terms:
            clean = clean_term(raw)
            if not clean:
                if str(raw).strip():
                    invalid.append(str(raw).strip())
                continue
            entry, status, info = self.add_entry(clean, category, source=source)
            if status == "ok":
                added.append(entry["term"])
            elif status == "duplicate":
                duplicates.append({"term": clean, "existing": info})
            else:
                invalid.append(str(raw).strip())
        return {"added": added, "duplicates": duplicates, "invalid": invalid}

    def update_term(self, entry_id, new_term):
        """تعديل نص كلمة موجودة. يعيد (entry, status, info)."""
        clean = clean_term(new_term)
        if not clean:
            return None, "invalid_term", None
        with self._lock:
            db = self.load()
            entry = db["entries"].get(str(entry_id))
            if not entry:
                return None, "not_found", None
            key = term_key(clean)
            existing_id, existing, where = self._find_by_key(db, key, include_variants=True)
            if existing is not None and str(existing_id) != str(entry_id):
                return None, "duplicate", {"id": existing_id, "term": existing.get("term"), "where": where}
            # إن كان المفتاح الجديد يساوي إحدى الكلمات البديلة لنفس الكلمة، نزيل التكرار
            entry["variants"] = [v for v in entry.get("variants", []) if term_key(v) != key]
            entry["term"] = clean
            entry["guard"] = AMBIGUOUS_GUARDS.get(normalize_text(clean)) or AMBIGUOUS_GUARDS.get(clean.lower())
            entry["updated_at"] = _now_iso()
            self.save(db)
            return entry, "ok", None

    def delete_entry(self, entry_id):
        with self._lock:
            db = self.load()
            entry = db["entries"].pop(str(entry_id), None)
            if entry is None:
                return None
            self.save(db)
            return entry

    def set_category(self, entry_id, category):
        if category not in CATEGORIES:
            return None, "invalid_category"
        with self._lock:
            db = self.load()
            entry = db["entries"].get(str(entry_id))
            if not entry:
                return None, "not_found"
            entry["category"] = category
            if category not in entry.setdefault("supplied_categories", []):
                # لا نضيف التصنيف الجديد إلى supplied_categories لأنه اختيار إداري لاحق وليس تصنيفاً مورّداً
                pass
            entry["updated_at"] = _now_iso()
            self.save(db)
            return entry, "ok"

    def toggle_entry(self, entry_id, enabled=None):
        with self._lock:
            db = self.load()
            entry = db["entries"].get(str(entry_id))
            if not entry:
                return None
            entry["enabled"] = (not entry.get("enabled", True)) if enabled is None else bool(enabled)
            entry["updated_at"] = _now_iso()
            self.save(db)
            return entry

    def add_variant(self, entry_id, variant):
        clean = clean_term(variant)
        if not clean:
            return None, "invalid_term", None
        with self._lock:
            db = self.load()
            entry = db["entries"].get(str(entry_id))
            if not entry:
                return None, "not_found", None
            key = term_key(clean)
            existing_id, existing, where = self._find_by_key(db, key, include_variants=True)
            if existing is not None:
                return None, "duplicate", {"id": existing_id, "term": existing.get("term"), "where": where}
            entry.setdefault("variants", []).append(clean)
            entry["updated_at"] = _now_iso()
            self.save(db)
            return entry, "ok", None

    def delete_variant(self, entry_id, idx):
        with self._lock:
            db = self.load()
            entry = db["entries"].get(str(entry_id))
            if not entry:
                return None, "not_found"
            variants = entry.get("variants", [])
            if not (0 <= idx < len(variants)):
                return None, "not_found"
            removed = variants.pop(idx)
            entry["updated_at"] = _now_iso()
            self.save(db)
            return removed, "ok"

    def get_entry(self, entry_id):
        return self.load()["entries"].get(str(entry_id))

    def list_entries(self, category=None, enabled=None, query=None):
        db = self.load()
        items = list(db["entries"].values())
        if category:
            items = [e for e in items if e.get("category") == category]
        if enabled is not None:
            items = [e for e in items if bool(e.get("enabled", True)) == enabled]
        if query:
            q = normalize_text(query)
            if q:
                items = [
                    e for e in items
                    if q in normalize_text(e.get("term", ""))
                    or any(q in normalize_text(v) for v in e.get("variants", []))
                ]
        items.sort(key=lambda e: (normalize_text(e.get("term", "")), e.get("id", 0)))
        return items

    def find_duplicates_and_conflicts(self):
        db = self.load()
        entries = list(db["entries"].values())
        dynamic_conflicts = []
        for e in entries:
            supplied = e.get("supplied_categories", [e.get("category")])
            if len(set(supplied)) > 1:
                dynamic_conflicts.append({
                    "id": e.get("id"),
                    "term": e.get("term"),
                    "categories": sorted(set(supplied)),
                    "chosen": e.get("category"),
                    "resolved": e.get("category") != (CATEGORY_A if CATEGORY_A in supplied else (CATEGORY_B if CATEGORY_B in supplied else CATEGORY_C)),
                })
        report = db.get("import_report", {})
        return {
            "import_duplicates": report.get("duplicates", []),
            "import_conflicts": report.get("conflicts", []),
            "dynamic_conflicts": dynamic_conflicts,
        }

    # ---------- إعدادات العقوبات ----------
    def update_setting(self, key, value):
        if key not in DEFAULT_SETTINGS:
            return None, "invalid_key"
        if key in ("b_limit", "c_limit"):
            try:
                value = int(value)
            except (TypeError, ValueError):
                return None, "invalid_value"
            if value < LIMIT_MIN or value > LIMIT_MAX:
                return None, "invalid_value"
        elif key in ("b_mute_minutes", "c_mute_minutes"):
            try:
                value = int(value)
            except (TypeError, ValueError):
                return None, "invalid_value"
            if value < MUTE_MIN_MINUTES or value > MUTE_MAX_MINUTES:
                return None, "invalid_value"
        elif key == "notify_mode":
            if value not in ("all", "repeat"):
                return None, "invalid_value"
        with self._lock:
            db = self.load()
            db["settings"][key] = value
            self.save(db)
            return db["settings"], "ok"

    # ---------- الكشف ----------
    def _compile_all(self, db):
        patterns = []
        for entry in db["entries"].values():
            if not entry.get("enabled", True):
                continue
            cat = entry.get("category")
            if cat not in CATEGORIES:
                continue
            guard = entry.get("guard")
            terms = [entry.get("term", "")] + list(entry.get("variants", []))
            seen_keys = set()
            for term in terms:
                p = compile_term_pattern(term)
                if not p or p["key"] in seen_keys:
                    continue
                seen_keys.add(p["key"])
                p.update({
                    "entry_id": entry.get("id"),
                    "entry_term": entry.get("term"),
                    "category": cat,
                    "guard": guard,
                    "source": entry.get("source"),
                })
                patterns.append(p)
        return patterns

    def _get_patterns(self, db):
        if self._patterns is None:
            self._patterns = self._compile_all(db)
        return self._patterns

    def detect(self, text):
        """
        يفحص النص ويعيد أفضل مطابقة (الأعلى تصنيفاً ثم الأطول/الأكثر تحديداً)، أو None.
        النتيجة: dict {entry_id, term, normalized, category, key, guard, score}
        """
        norm = normalize_text(text)
        if not norm:
            return None
        with self._lock:
            db = self.load()
            patterns = self._get_patterns(db)

        best = None
        best_score = None
        for p in patterns:
            if not p["regex"].search(norm):
                continue
            if p["guard"] and guard_skips(p["guard"], norm, p["key"]):
                continue
            score = (
                CATEGORY_PRIORITY.get(p["category"], 0),
                p["length"],
                p["words"],
                len(p["entry_term"] or ""),
            )
            if best_score is None or score > best_score:
                best_score = score
                best = {
                    "entry_id": p["entry_id"],
                    "term": p["entry_term"],
                    "matched_term": p["term"],
                    "normalized": p["normalized"],
                    "key": p["key"],
                    "category": p["category"],
                    "guard": p["guard"],
                    "score": score,
                }
        return best

    def preview_violation(self, chat_id, user_id, category, now_ts=None):
        """يحسب نتيجة المخالفة القادمة دون حفظ (لمعرفة هل يجب الكتم)."""
        db = self.load()
        settings = db["settings"]
        group = "b" if category == CATEGORY_B else "c"
        limit = int(settings.get(f"{group}_limit", DEFAULT_SETTINGS[f"{group}_limit"]))
        minutes = int(settings.get(f"{group}_mute_minutes", DEFAULT_SETTINGS[f"{group}_mute_minutes"]))
        rec = db["violations"].get(f"{chat_id}:{user_id}", {})
        g = rec.get(group, {})
        active = int(g.get("active", 0)) + 1
        total = int(g.get("total", 0)) + 1
        should_mute = active >= limit
        return {
            "group": group,
            "limit": limit,
            "minutes": minutes,
            "active": active,
            "total": total,
            "should_mute": should_mute,
            "notify_mode": settings.get("notify_mode", "all"),
        }

    def register_violation(self, chat_id, user_id, category, mute_ok=False, now_ts=None):
        """
        يسجّل مخالفة ويحدّث العدّادات بشكل ذرّي (داخل قفل المتجر).
        • A: عدّاد دائم فقط.
        • B/C: عدّاد نشط + إجمالي. عند بلوغ الحد: إن نجح الكتم يُصفَّر العدّاد النشط
          وتُسجَّل mute_until؛ وإن فشل الكتم يبقى العدّاد نشطاً للمحاولة القادمة.
        يعيد dict فيه active/total/muted/limit/minutes/group.
        """
        now_ts = now_ts if now_ts is not None else _now_ts()
        with self._lock:
            db = self.load()
            settings = db["settings"]
            key = f"{chat_id}:{user_id}"
            rec = db["violations"].setdefault(key, {})
            rec["chat_id"] = chat_id
            rec["user_id"] = user_id
            rec["last_at"] = now_ts
            rec["last_category"] = category
            rec["total"] = int(rec.get("total", 0)) + 1

            if category == CATEGORY_A:
                a = rec.setdefault("a", {})
                a["total"] = int(a.get("total", 0)) + 1
                a["last_at"] = now_ts
                self.save(db)
                return {
                    "group": "a", "active": a["total"], "total": a["total"],
                    "muted": False, "limit": 0, "minutes": 0, "mute_until": 0,
                    "notify_mode": settings.get("notify_mode", "all"),
                }

            group = "b" if category == CATEGORY_B else "c"
            limit = int(settings.get(f"{group}_limit", DEFAULT_SETTINGS[f"{group}_limit"]))
            minutes = int(settings.get(f"{group}_mute_minutes", DEFAULT_SETTINGS[f"{group}_mute_minutes"]))
            g = rec.setdefault(group, {})
            active = int(g.get("active", 0)) + 1
            total = int(g.get("total", 0)) + 1
            muted = False
            mute_until = 0

            if active >= limit:
                if mute_ok:
                    muted = True
                    mute_until = now_ts + minutes * 60
                    g["active"] = 0
                    g["last_mute_until"] = mute_until
                    g.pop("expiry_notice_sent_at", None)
                    g["last_mute_minutes"] = minutes
                    g["last_mute_at"] = now_ts
                    g["mutes"] = int(g.get("mutes", 0)) + 1
                else:
                    # فشل الكتم: نبقي العدّاد عند الحد كي يُعاد الكتم عند أول مخالفة تالية
                    g["active"] = active
                    g["last_mute_failed_at"] = now_ts
            else:
                g["active"] = active

            g["total"] = total
            g["last_at"] = now_ts
            self.save(db)
            return {
                "group": group, "active": active if not muted else limit, "total": total,
                "muted": muted, "limit": limit, "minutes": minutes,
                "mute_until": mute_until, "notify_mode": settings.get("notify_mode", "all"),
            }

    def expired_mutes_pending_notice(self, now_ts=None):
        """Return timed mutes whose Telegram expiry passed and notice is not sent."""
        now_ts = now_ts if now_ts is not None else _now_ts()
        with self._lock:
            db = self.load()
            pending = []
            for rec in db.get("violations", {}).values():
                chat_id = rec.get("chat_id")
                user_id = rec.get("user_id")
                if chat_id is None or user_id is None:
                    continue
                for group_key in ("b", "c"):
                    g = rec.get(group_key, {})
                    until_ts = float(g.get("last_mute_until", 0) or 0)
                    if until_ts and until_ts <= now_ts and not g.get("expiry_notice_sent_at"):
                        pending.append({"chat_id": int(chat_id), "user_id": int(user_id),
                                        "until_ts": until_ts, "group": group_key})
            return pending

    def mark_mute_expiry_notice_sent(self, chat_id, user_id, group_key, now_ts=None):
        now_ts = now_ts if now_ts is not None else _now_ts()
        with self._lock:
            db = self.load()
            rec = db.get("violations", {}).get(f"{chat_id}:{user_id}")
            if not rec:
                return False
            g = rec.get(group_key, {})
            if not g or float(g.get("last_mute_until", 0) or 0) > now_ts:
                return False
            g["expiry_notice_sent_at"] = now_ts
            self.save(db)
            return True

    def mark_manual_lift(self, chat_id, user_id, action, now_ts=None):
        now_ts = now_ts if now_ts is not None else _now_ts()
        with self._lock:
            db = self.load()
            rec = db.get("violations", {}).get(f"{chat_id}:{user_id}")
            if rec:
                rec["manual_lift_at"] = now_ts
                rec["manual_lift_action"] = action
                for group_key in ("b", "c"):
                    g = rec.get(group_key, {})
                    if g:
                        g["last_mute_until"] = 0
                        g["expiry_notice_sent_at"] = now_ts
                self.save(db)
            return True

    # ---------- السجلات والإحصائيات ----------
    def add_log(self, log):
        with self._lock:
            db = self.load()
            db["logs"].append(log)
            if len(db["logs"]) > MAX_LOGS:
                db["logs"] = db["logs"][-MAX_LOGS:]
            self.save(db)
            return log

    def recent_logs(self, limit=10):
        db = self.load()
        return list(reversed(db["logs"][-limit:]))

    def stats(self):
        db = self.load()
        entries = list(db["entries"].values())
        by_cat = {c: sum(1 for e in entries if e.get("category") == c) for c in CATEGORIES}
        enabled_by_cat = {c: sum(1 for e in entries if e.get("category") == c and e.get("enabled", True)) for c in CATEGORIES}
        violations = db.get("violations", {})
        total_violations = sum(int(v.get("total", 0)) for v in violations.values())
        now = _now_ts()
        active_mutes = 0
        for v in violations.values():
            for g in ("b", "c"):
                if float(v.get(g, {}).get("last_mute_until", 0) or 0) > now:
                    active_mutes += 1
                    break
        by_category_violations = {c: 0 for c in CATEGORIES}
        for v in violations.values():
            by_category_violations[CATEGORY_A] += int(v.get("a", {}).get("total", 0))
            by_category_violations[CATEGORY_B] += int(v.get("b", {}).get("total", 0))
            by_category_violations[CATEGORY_C] += int(v.get("c", {}).get("total", 0))
        return {
            "entries": len(entries),
            "by_category": by_cat,
            "enabled_by_category": enabled_by_cat,
            "violations_total": total_violations,
            "violations_by_category": by_category_violations,
            "tracked_users": len(violations),
            "active_mutes": active_mutes,
            "logs": len(db.get("logs", [])),
            "settings": dict(db.get("settings", {})),
            "pack": dict(db.get("pack", {})),
        }

    # ---------- الحزمة الرياضية المقترحة ----------
    def import_suggested_pack(self, terms, source="sports_pack"):
        """
        يستورد قائمة رياضية مقترحة (بعد اعتماد المشرف فقط) تحت التصنيف C.
        يعيد تقريراً كاملاً بكل ما أُضيف/تُخطّي.
        """
        added, duplicates, invalid = [], [], []
        with self._lock:
            db = self.load()
            for raw in terms:
                clean = clean_term(raw)
                if not clean:
                    if str(raw).strip():
                        invalid.append(str(raw).strip())
                    continue
                key = term_key(clean)
                existing_id, existing, where = self._find_by_key(db, key, include_variants=True)
                if existing is not None:
                    duplicates.append({"term": clean, "existing_id": existing_id, "existing_term": existing.get("term"), "where": where, "category": existing.get("category")})
                    continue
                entry = self._build_entry(db, clean, CATEGORY_C, source=source, supplied=[CATEGORY_C])
                db["entries"][str(entry["id"])] = entry
                added.append(clean)
            db["pack"]["imported"] = True
            db["pack"]["imported_at"] = _now_iso()
            db["pack"]["imported_count"] = len(added)
            self.save(db)
        return {"added": added, "duplicates": duplicates, "invalid": invalid}

    # ---------- ترحيل الكلمات القديمة (bot_data.json → التصنيف B) ----------
    def migrate_legacy_words(self, words):
        """
        ترحيل لمرة واحدة لكلمات الحظر القديمة (cfg["words"]) إلى النظام الجديد تحت التصنيف B.
        لا يُكرر الترحيل عند إعادة التشغيل، ولا يُنشئ تكرارات مع القوائم الأولية أو كلمات أضافها المشرف.
        يعيد تقريراً: {migrated, added, skipped, already_done}
        """
        with self._lock:
            db = self.load()
            state = db.setdefault("legacy_migration", {"done": False, "migrated_at": None, "added": [], "skipped": []})
            if state.get("done"):
                return {
                    "migrated": False, "already_done": True,
                    "added": list(state.get("added", [])), "skipped": list(state.get("skipped", [])),
                }
            added, skipped = [], []
            for raw in words or []:
                clean = clean_term(raw)
                if not clean:
                    continue
                key = term_key(clean)
                existing_id, existing, where = self._find_by_key(db, key, include_variants=True)
                if existing is not None:
                    skipped.append({"term": clean, "existing_term": existing.get("term"), "category": existing.get("category")})
                    continue
                entry = self._build_entry(db, clean, CATEGORY_B, source="legacy_words_migration", supplied=[CATEGORY_B])
                db["entries"][str(entry["id"])] = entry
                added.append(clean)
            state["done"] = True
            state["migrated_at"] = _now_iso()
            state["added"] = added
            state["skipped"] = skipped
            self.save(db)
            return {"migrated": True, "already_done": False, "added": added, "skipped": skipped}


# ---------------------------------------------------------------------------
# 7) أدوات مساعدة للعرض/التوقيت
# ---------------------------------------------------------------------------
def format_local(ts=None) -> str:
    dt = datetime.fromtimestamp(ts, LOCAL_TZ) if ts is not None else datetime.now(LOCAL_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S") + " (توقيت الجزائر)"


def mute_until_datetime(minutes: int):
    """يعيد datetime واعياً بتوقيت UTC صالحاً لـ Telegram حتى_date."""
    return datetime.now(timezone.utc) + timedelta(minutes=max(MUTE_MIN_MINUTES, int(minutes)))


__all__ = [
    "CATEGORY_A", "CATEGORY_B", "CATEGORY_C", "CATEGORIES", "CATEGORY_PRIORITY",
    "CATEGORY_NAMES_AR", "CATEGORY_ICONS", "DEFAULT_SETTINGS", "LIMIT_MIN", "LIMIT_MAX",
    "MUTE_MIN_MINUTES", "MUTE_MAX_MINUTES", "MAX_LOGS", "MAX_MESSAGE_LOG", "MAX_TERM_LENGTH",
    "INITIAL_A", "INITIAL_B", "INITIAL_C", "AMBIGUOUS_GUARDS", "ModerationStore",
    "normalize_text", "term_key", "clean_term", "compile_term_pattern", "guard_skips",
    "format_local", "mute_until_datetime",
]
