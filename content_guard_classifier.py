# -*- coding: utf-8 -*-
"""
طبقة تصنيف الوسائط والروابط لنظام حماية المجموعة من المحتوى الإباحي والعنيف.

الهدف: فصل مزوّد التحليل عن منطق البوت، بحيث يمكن استبداله لاحقاً دون تعديل بقية النظام.

المزوّدات المدعومة (تُختار عبر CONTENT_GUARD_PROVIDER):
  • openai       : OpenAI omni-moderation-latest (صور + نصوص مصاحبة).
  • sightengine  : Sightengine (توافق خلفي).
  • google_vision: Google Cloud Vision SafeSearch (توافق خلفي).
  • custom       : أي API خارجي يعيد JSON بسيط {explicit, gore, reason}.
  • none         : تعطيل تحليل الوسائط (يبقى فحص الروابط المعروفة فقط).

كل الدوال غير المتزامنة وآمنة ضد الأخطاء: أي فشل يعيد حالة خطأ ولا يوقف البوت.
لا تخزّن هذه الطبقة أي وسائط؛ تتعامل مع البايتات في الذاكرة فقط.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
from dataclasses import dataclass, field
from typing import Optional

try:
    import aiohttp
except Exception:  # pragma: no cover - aiohttp مطلوب أصلاً لتشغيل البوت
    aiohttp = None


DEFAULT_TIMEOUT = 20


def _env(name, default=""):
    value = os.environ.get(name)
    return default if value is None else str(value).strip()


def _env_float(name, default, lo=1.0, hi=120.0):
    try:
        v = float(_env(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


@dataclass
class MediaAnalysis:
    explicit: float = 0.0
    gore: float = 0.0
    reason: str = ""
    provider: str = ""
    available: bool = False
    error: str = ""
    details: dict = field(default_factory=dict)

    def best_category(self):
        if self.explicit <= 0 and self.gore <= 0:
            return None, 0.0
        if self.explicit >= self.gore:
            return "explicit", self.explicit
        return "gore", self.gore


@dataclass
class UrlAnalysis:
    score: float = 0.0
    reason: str = ""
    provider: str = ""
    available: bool = False
    error: str = ""
    host: str = ""


class ClassifierError(Exception):
    pass


def provider_name():
    name = _env("CONTENT_GUARD_PROVIDER", "auto").lower()
    if name == "auto":
        if _env("OPENAI_API_KEY"):
            return "openai"
        if _env("SIGHTENGINE_API_USER") and _env("SIGHTENGINE_API_SECRET"):
            return "sightengine"
        if _env("GOOGLE_VISION_API_KEY"):
            return "google_vision"
        if _env("CONTENT_GUARD_API_URL"):
            return "custom"
        return "none"
    return name


def provider_status():
    """وصف مختصر لحالة المزوّد لعرضه في اللوحة (لا يكشف أي مفتاح)."""
    name = provider_name()
    if name == "openai":
        if _env("OPENAI_API_KEY"):
            return {"provider": "openai", "available": True, "label": "OpenAI Omni Moderation (omni-moderation-latest)"}
        return {"provider": "openai", "available": False, "label": "OpenAI Omni Moderation — OPENAI_API_KEY غير مضبوط"}
    if name == "sightengine":
        if _env("SIGHTENGINE_API_USER") and _env("SIGHTENGINE_API_SECRET"):
            return {"provider": "sightengine", "available": True, "label": "Sightengine (صور)"}
        return {"provider": "sightengine", "available": False, "label": "Sightengine — المفاتيح ناقصة"}
    if name == "google_vision":
        if _env("GOOGLE_VISION_API_KEY"):
            return {"provider": "google_vision", "available": True, "label": "Google Vision SafeSearch"}
        return {"provider": "google_vision", "available": False, "label": "Google Vision — المفتاح ناقص"}
    if name == "custom":
        if _env("CONTENT_GUARD_API_URL"):
            return {"provider": "custom", "available": True, "label": "مزوّد مخصص"}
        return {"provider": "custom", "available": False, "label": "مزوّد مخصص — الرابط ناقص"}
    return {
        "provider": "none",
        "available": False,
        "label": "غير مفعّل — أضف مفاتيح مزوّد التحليل",
    }


def _session_timeout():
    return aiohttp.ClientTimeout(total=_env_float("CONTENT_GUARD_PROVIDER_TIMEOUT", DEFAULT_TIMEOUT, 3, 90))


async def _post_json(url, *, data=None, json=None, headers=None):
    if aiohttp is None:
        raise ClassifierError("aiohttp غير متوفر")
    timeout = _session_timeout()
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, data=data, json=json, headers=headers) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise ClassifierError(f"HTTP {resp.status}: {text[:200]}")
            try:
                return await resp.json(content_type=None)
            except Exception as exc:
                raise ClassifierError(f"استجابة غير صالحة من مزوّد التحليل: {exc}")


def _clamp(value):
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _guess_image_mime(blob):
    """يحدّد نوع الصورة من البايتات لإرسالها للمزوّد بنوع صحيح."""
    head = bytes(blob[:16]) if blob else b""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "media.png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "media.jpg"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif", "media.gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", "media.webp"
    if head[4:8] == b"ftyp":
        return "image/heic", "media.heic"
    return "image/jpeg", "media.jpg"


async def _analyze_openai(blob):
    """تحليل صورة عبر OpenAI Omni Moderation باستخدام data URL.

    لا تُحفظ الصورة محلياً أو في قاعدة البيانات؛ تُرسل مباشرة إلى واجهة
    Moderations API ثم تُهمل الاستجابة التفصيلية بعد استخراج الدرجات.
    """
    api_key = _env("OPENAI_API_KEY")
    if not api_key:
        raise ClassifierError("متغير OPENAI_API_KEY غير مضبوط")

    mime, _filename = _guess_image_mime(blob)
    # Omni Moderation يقبل JPEG/PNG/WEBP. ملفات HEIC تُحوّل إلى JPEG
    # عند الإمكان حتى لا تفشل بسبب صيغة غير مدعومة.
    if mime == "image/heic":
        try:
            from PIL import Image
            import io
            with Image.open(io.BytesIO(blob)) as im:
                output = io.BytesIO()
                im.convert("RGB").save(output, format="JPEG", quality=90)
                blob = output.getvalue()
            mime = "image/jpeg"
        except Exception as exc:
            raise ClassifierError(f"صيغة HEIC غير مدعومة للتحليل: {exc}")

    import base64
    data_url = f"data:{mime};base64," + base64.b64encode(blob).decode("ascii")
    payload = await _post_json(
        "https://api.openai.com/v1/moderations",
        json={
            "model": _env("OPENAI_MODERATION_MODEL", "omni-moderation-latest"),
            "input": [{"type": "image_url", "image_url": {"url": data_url}}],
        },
        headers={"Authorization": f"Bearer {api_key}"},
    )
    results = payload.get("results") or []
    if not results or not isinstance(results[0], dict):
        raise ClassifierError("استجابة OpenAI Moderation فارغة أو غير صالحة")

    result = results[0]
    scores = result.get("category_scores") or {}
    categories = result.get("categories") or {}
    # فئات sexual و violence و violence/graphic تدعم الصور وفق التوثيق.
    # sexual/minors فئة نصية فقط؛ لا نعتمد عليها لتصنيف الصور.
    explicit = _clamp(scores.get("sexual", 0))
    violence = _clamp(scores.get("violence", 0))
    graphic_violence = _clamp(scores.get("violence/graphic", 0))
    gore = max(graphic_violence, violence * 0.75)

    reasons = []
    if categories.get("sexual") or explicit >= 0.01:
        reasons.append(f"محتوى جنسي/إباحي ({explicit:.2f})")
    if categories.get("violence/graphic") or categories.get("violence") or gore >= 0.01:
        reasons.append(f"عنف/دماء ({gore:.2f})")

    return MediaAnalysis(
        explicit=explicit,
        gore=gore,
        reason="، ".join(reasons) or "لا إشارات قوية",
        provider="openai",
        available=True,
        details={
            "model": payload.get("model", _env("OPENAI_MODERATION_MODEL", "omni-moderation-latest")),
            "flagged": bool(result.get("flagged", False)),
            "categories": {k: bool(v) for k, v in categories.items() if k in ("sexual", "violence", "violence/graphic")},
        },
    )


async def _analyze_sightengine(blob):
    user = _env("SIGHTENGINE_API_USER")
    secret = _env("SIGHTENGINE_API_SECRET")
    if not user or not secret:
        raise ClassifierError("مفاتيح Sightengine غير مضبوطة")
    models = _env("SIGHTENGINE_MODELS", "nudity-2.1,gore-2.0")
    mime, filename = _guess_image_mime(blob)
    form = aiohttp.FormData()
    form.add_field("models", models)
    form.add_field("api_user", user)
    form.add_field("api_secret", secret)
    form.add_field("media", blob, filename=filename, content_type=mime)
    payload = await _post_json("https://api.sightengine.com/1.0/check.json", data=form)
    if str(payload.get("status", "")).lower() != "success":
        err = payload.get("error") or payload.get("message") or "استجابة مزوّد غير ناجحة"
        raise ClassifierError(str(err)[:200])
    nudity = payload.get("nudity") or {}
    explicit = max(
        _clamp(nudity.get("sexual_activity")),
        _clamp(nudity.get("sexual_display")),
        _clamp(nudity.get("erotica")),
    )
    # المحتوى الشديد الإيحاء يُحتسب بوزن أقل حتى لا يرفع الحظر الخاطئ.
    very_suggestive = _clamp(nudity.get("very_suggestive"))
    explicit = max(explicit, very_suggestive * 0.55)
    gore_obj = payload.get("gore") or {}
    gore = _clamp(gore_obj.get("prob", gore_obj.get("gore", 0)))
    reasons = []
    if explicit:
        reasons.append(f"إباحي/جنسي صريح ({explicit:.2f})")
    if gore:
        reasons.append(f"عنف/دماء ({gore:.2f})")
    return MediaAnalysis(
        explicit=explicit, gore=gore, reason="، ".join(reasons) or "لا إشارات قوية",
        provider="sightengine", available=True,
    )


_VISION_LEVELS = {
    "VERY_UNLIKELY": 0.02,
    "UNLIKELY": 0.20,
    "POSSIBLE": 0.62,
    "LIKELY": 0.86,
    "VERY_LIKELY": 0.99,
}


async def _analyze_google_vision(blob):
    key = _env("GOOGLE_VISION_API_KEY")
    if not key:
        raise ClassifierError("مفتاح Google Vision غير مضبوط")
    body = {
        "requests": [{
            "image": {"content": base64.b64encode(blob).decode("ascii")},
            "features": [{"type": "SAFE_SEARCH_DETECTION"}],
        }]
    }
    payload = await _post_json(
        "https://vision.googleapis.com/v1/images:annotate",
        json=body,
        headers={"x-goog-api-key": key},
    )
    responses = payload.get("responses") or []
    if not responses:
        raise ClassifierError("استجابة Google Vision فارغة")
    annotation = responses[0].get("safeSearchAnnotation") or {}
    adult = _VISION_LEVELS.get(str(annotation.get("adult", "")).upper(), 0.0)
    racy = _VISION_LEVELS.get(str(annotation.get("racy", "")).upper(), 0.0)
    violence = _VISION_LEVELS.get(str(annotation.get("violence", "")).upper(), 0.0)
    # racy يشمل ملابس السباحة والصور الفنية؛ وزن منخفض لتفادي الحظر الخاطئ.
    explicit = max(adult, racy * 0.55)
    gore = violence
    reasons = []
    if explicit:
        reasons.append(f"احتمال محتوى جنسي ({explicit:.2f})")
    if gore:
        reasons.append(f"احتمال عنف ({gore:.2f})")
    return MediaAnalysis(
        explicit=explicit, gore=gore, reason="، ".join(reasons) or "لا إشارات قوية",
        provider="google_vision", available=True,
    )


async def _analyze_custom(blob):
    url = _env("CONTENT_GUARD_API_URL")
    if not url:
        raise ClassifierError("رابط المزوّد المخصص غير مضبوط")
    mime, filename = _guess_image_mime(blob)
    form = aiohttp.FormData()
    form.add_field("media", blob, filename=filename, content_type=mime)
    headers = {}
    key = _env("CONTENT_GUARD_API_KEY")
    if key:
        headers["Authorization"] = _env("CONTENT_GUARD_API_AUTH_HEADER") or f"Bearer {key}"
    payload = await _post_json(url, data=form, headers=headers)
    explicit = _clamp(payload.get("explicit", payload.get("sexual", 0)))
    gore = _clamp(payload.get("gore", payload.get("violence", 0)))
    category = str(payload.get("category", "")).lower()
    confidence = _clamp(payload.get("confidence", 0))
    if category in ("explicit", "porn", "adult", "sexual"):
        explicit = max(explicit, confidence)
    elif category in ("gore", "violence", "graphic"):
        gore = max(gore, confidence)
    return MediaAnalysis(
        explicit=explicit, gore=gore,
        reason=str(payload.get("reason", "") or "نتيجة المزوّد المخصص")[:300],
        provider="custom", available=True,
    )


async def analyze_image(blob):
    """
    يحلّل صورة (بايتات) ويعيد MediaAnalysis. لا يرفع استثناءً أبداً.
    """
    name = provider_name()
    if not blob:
        return MediaAnalysis(error="صورة فارغة", provider=name, available=False)
    try:
        if name == "openai":
            return await asyncio.wait_for(_analyze_openai(blob), timeout=_env_float("CONTENT_GUARD_PROVIDER_TIMEOUT", DEFAULT_TIMEOUT, 3, 90))
        if name == "sightengine":
            return await asyncio.wait_for(_analyze_sightengine(blob), timeout=_env_float("CONTENT_GUARD_PROVIDER_TIMEOUT", DEFAULT_TIMEOUT, 3, 90))
        if name == "google_vision":
            return await asyncio.wait_for(_analyze_google_vision(blob), timeout=_env_float("CONTENT_GUARD_PROVIDER_TIMEOUT", DEFAULT_TIMEOUT, 3, 90))
        if name == "custom":
            return await asyncio.wait_for(_analyze_custom(blob), timeout=_env_float("CONTENT_GUARD_PROVIDER_TIMEOUT", DEFAULT_TIMEOUT, 3, 90))
        return MediaAnalysis(provider=name, available=False, error="لم يتم ضبط مزوّد تحليل الوسائط")
    except asyncio.TimeoutError:
        logging.warning("مهلة تحليل الوسائط انتهت (المزوّد: %s)", name)
        return MediaAnalysis(provider=name, available=False, error="انتهت مهلة مزوّد التحليل")
    except Exception as exc:
        logging.warning("فشل تحليل الوسائط عبر المزوّد %s: %s", name, exc)
        return MediaAnalysis(provider=name, available=False, error=str(exc)[:300])


async def analyze_images(blobs, max_frames=6):
    """يحلّل عدة إطارات/صور ويدمج أعلى درجة لكل فئة."""
    blobs = [b for b in (blobs or []) if b][:max(1, int(max_frames or 1))]
    if not blobs:
        return MediaAnalysis(error="لا توجد صور للتحليل", provider=provider_name(), available=False)
    results = []
    # تسلسلي لتفادي استهلاك الحصة/الذاكرة؛ الحد الأقصى صغير أصلاً.
    for blob in blobs:
        results.append(await analyze_image(blob))
    available = [r for r in results if r.available]
    if not available:
        first = results[0]
        return MediaAnalysis(provider=first.provider, available=False, error=first.error)
    explicit = max(r.explicit for r in available)
    gore = max(r.gore for r in available)
    reasons = []
    for r in available:
        if r.reason and r.reason not in reasons and r.reason != "لا إشارات قوية":
            reasons.append(r.reason)
    return MediaAnalysis(
        explicit=explicit, gore=gore, reason="، ".join(reasons)[:400],
        provider=available[0].provider, available=True,
        details={"frames": len(blobs), "analyzed": len(available)},
    )


async def analyze_url_external(url):
    """
    فحص سمعة رابط عبر مزوّد خارجي اختياري.
    يدعم Google Safe Browsing (روابط ضارة) وأي API مخصص يعيد
    {category: adult|malicious|safe, confidence: 0..1, reason: ...}.
    يعيد UrlAnalysis، ولا يرفع استثناءً.
    """
    gsb_key = _env("GOOGLE_SAFE_BROWSING_API_KEY")
    custom_url = _env("CONTENT_GUARD_URL_API_URL")
    if not gsb_key and not custom_url:
        return UrlAnalysis(available=False, error="لا يوجد مزوّد فحص روابط خارجي")

    if gsb_key:
        body = {
            "client": {"clientId": "study-group-bot", "clientVersion": "1.0"},
            "threatInfo": {
                "threatTypes": ["MALWARE", "SOCIAL_ENGINEERING", "UNWANTED_SOFTWARE", "POTENTIALLY_HARMFUL_APPLICATION"],
                "platformTypes": ["ANY_PLATFORM"],
                "threatEntryTypes": ["URL"],
                "threatEntries": [{"url": url}],
            },
        }
        try:
            payload = await _post_json(
                f"https://safebrowsing.googleapis.com/v4/threatMatches:find?key={gsb_key}",
                json=body,
            )
            matches = payload.get("matches") or []
            if matches:
                threat = matches[0].get("threatType", "MALICIOUS")
                return UrlAnalysis(
                    score=0.99, reason=f"رابط ضار حسب Google Safe Browsing ({threat})",
                    provider="safe_browsing", available=True,
                )
            return UrlAnalysis(score=0.0, reason="", provider="safe_browsing", available=True)
        except Exception as exc:
            logging.warning("فشل فحص Google Safe Browsing: %s", exc)
            # نجرب المزوّد المخصص إن وُجد بدل إفشال الفحص كاملاً.

    if custom_url:
        try:
            headers = {}
            key = _env("CONTENT_GUARD_URL_API_KEY")
            if key:
                headers["Authorization"] = f"Bearer {key}"
            payload = await _post_json(custom_url, json={"url": url}, headers=headers)
            category = str(payload.get("category", "")).lower()
            confidence = _clamp(payload.get("confidence", 0))
            if category in ("adult", "porn", "explicit", "malicious", "phishing", "inappropriate"):
                return UrlAnalysis(
                    score=confidence or 0.9,
                    reason=str(payload.get("reason", "") or f"تصنيف المزوّد: {category}")[:300],
                    provider="custom_url", available=True,
                )
            return UrlAnalysis(score=0.0, reason="", provider="custom_url", available=True)
        except Exception as exc:
            logging.warning("فشل فحص سمعة الرابط عبر المزوّد المخصص: %s", exc)
            return UrlAnalysis(provider="custom_url", available=False, error=str(exc)[:200])

    return UrlAnalysis(available=False, error="تعذّر فحص الرابط")


__all__ = [
    "MediaAnalysis", "UrlAnalysis", "provider_name", "provider_status",
    "analyze_image", "analyze_images", "analyze_url_external",
]
