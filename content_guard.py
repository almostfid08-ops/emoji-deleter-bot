# -*- coding: utf-8 -*-
"""
حماية المجموعة من المحتوى الإباحي والعنيف — وحدة مستقلة تماماً.

المسؤوليات:
  • تحليل الصور والفيديو (إطارات مختارة) والملصقات والصور المتحركة والملصقات المخصصة.
  • تحليل روابط المحتوى الإباحي/الضار المعروفة، مع دعم مزوّد سمعة روابط اختياري.
  • تطبيق السياسة: حذف + حظر دائم للمحتوى عالي الثقة، ومراجعة بشرية للمحتوى غير المؤكد.
  • استثناءات موثوقة (أعضاء/نطاقات) وحماية من الإيجابيات الخاطئة في السياق الطبي/العلمي/الإخباري.
  • منع معالجة الرسالة نفسها أكثر من مرة، حتى مع التزامن أو إعادة التشغيل.
  • إشعارات خاصة فقط للمشرفين المصرّح لهم الذين فعّلوا الاشتراك صراحةً.

الوحدة لا تعتمد على نظام الكلمات المحظورة، ولا تخزّن أي وسائط صريحة.
"""
from __future__ import annotations

import asyncio
import html as html_lib
import logging
import os
import re
import shutil
import tempfile
import time
from contextlib import nullcontext
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import ContextTypes

import content_guard_classifier as cgc
import content_guard_engine as eng

# ---------------------------------------------------------------------------
# الحالة والتهيئة
# ---------------------------------------------------------------------------
_STORE = None
_RUNTIME = {"load_bot_data": None}
_CG_PENDING = {}
_INFLIGHT = set()
_BG_TASKS = set()
_SEMAPHORE = None
_PAGE = 8
_PROVIDER_WARNED = False

CONTEXT_HINTS = re.compile(
    r"(?i)(?:"
    r"طب|طبي|طبية|تشريح|تعليم|تعليمي|تعليمية|دراس|بحث|علمي|علمية|محاضرة|عرض\s+تقديمي|"
    r"وثائقي|إخبار|اخبار|خبر|صحفي|تقرير|دراسة\s+حالة|حالة\s+طبية|جراح|إسعاف|اسعاف|"
    r"تبرع\s+بالدم|بنك\s+الدم|رضاع|ولادة|حمل|فحص\s+طبي|أشعة|اشعة|مختبر|تحاليل|"
    r"وقاية|توعية|إرشاد|ارشاد|نشرة|متحف|فن|رسم|منحوت|تاريخ|جغراف|"
    r"medical|clinical|anatomy|educational|scientific|research|documentary|"
    r"news|report|lecture|textbook|biology|patient|surgery|first\s*aid|"
    r"blood\s*donation|breastfeed|pregnan|illustration|infographic|museum|art"
    r")"
)

_CATEGORY_LABELS = {
    eng.CATEGORY_EXPLICIT: "محتوى إباحي/جنسي صريح",
    eng.CATEGORY_GORE: "عنف مفرط/دماء/تشويه",
    eng.CATEGORY_URL: "رابط إلى محتوى إباحي أو ضار",
}
_CATEGORY_ICONS = {
    eng.CATEGORY_EXPLICIT: "🔞",
    eng.CATEGORY_GORE: "🩸",
    eng.CATEGORY_URL: "🔗",
}
_ACTION_LABELS = {
    "ban": "حذف الرسالة + حظر دائم",
    "ban_failed": "حذف الرسالة + تعذّر الحظر",
    "delete_only": "حذف الرسالة (الحظر التلقائي معطّل)",
    "review_delete": "حذف الرسالة + إضافة للمراجعة",
    "review_warn": "حذف الرسالة + إنذار + مراجعة",
    "review_only": "إضافة للمراجعة دون حذف",
    "delete_review_resolved": "حذف بعد المراجعة",
    "ban_review": "حذف + حظر بعد المراجعة",
}


def configure(load_bot_data, store=None, authorize=None, is_admin_check=None, has_permission=None):
    """يُستدعى مرة واحدة من bot.py بعد تعريف load_data."""
    global _STORE, _SEMAPHORE
    _RUNTIME["load_bot_data"] = load_bot_data
    if authorize is not None:
        _RUNTIME["authorize"] = authorize
    if is_admin_check is not None:
        _RUNTIME["is_admin"] = is_admin_check
    if has_permission is not None:
        _RUNTIME["has_permission"] = has_permission
    _STORE = store or eng.ContentGuardStore()
    _STORE.load()
    _SEMAPHORE = asyncio.Semaphore(_max_concurrency())
    return _STORE


def get_store():
    global _STORE, _SEMAPHORE
    if _STORE is None:
        configure(lambda: {"admins": []})
    if _SEMAPHORE is None:
        _SEMAPHORE = asyncio.Semaphore(_max_concurrency())
    return _STORE


def clear_pending(user_id=None):
    if user_id is None:
        _CG_PENDING.clear()
    else:
        _CG_PENDING.pop(user_id, None)


def has_pending(user_id):
    return user_id in _CG_PENDING


def _max_concurrency():
    try:
        return max(1, min(10, int(os.environ.get("CONTENT_GUARD_MAX_CONCURRENCY", "3"))))
    except (TypeError, ValueError):
        return 3


def _load_bot_data():
    fn = _RUNTIME.get("load_bot_data")
    if fn is None:
        return {"admins": [], "groups": {}}
    try:
        return fn() or {"admins": [], "groups": {}}
    except Exception:
        logging.exception("تعذّر تحميل بيانات البوت من وحدة حماية المحتوى")
        return {"admins": [], "groups": {}}


def _is_admin(user_id):
    try:
        hook = _RUNTIME.get("is_admin")
        if hook is not None:
            return bool(hook(user_id))
    except Exception:
        pass
    try:
        return int(user_id) in [int(x) for x in _load_bot_data().get("admins", [])]
    except Exception:
        return False


def _has_permission(user_id, permission):
    try:
        hook = _RUNTIME.get("has_permission")
        if hook is not None:
            return bool(hook(user_id, permission))
    except Exception:
        pass
    return _is_admin(user_id)


async def _authorize_group(user_id, gid, context=None):
    """هل يحق للمستخدم إدارة إعدادات هذه المجموعة (RBAC + مشرف تيليجرام فعلي)؟"""
    try:
        hook = _RUNTIME.get("authorize")
        if hook is not None:
            try:
                return bool(await hook(user_id, gid, context))
            except TypeError:
                return bool(await hook(user_id, gid))
    except Exception:
        return False
    return _is_admin(user_id)


# ---------------------------------------------------------------------------
# أدوات مساعدة
# ---------------------------------------------------------------------------
def _h(value):
    return html_lib.escape(str(value if value is not None else ""))


def _mention(user_id, name):
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return _h(name or "عضو")
    return f'<a href="tg://user?id={uid}">{_h(name or "عضو")}</a>'


def _truncate(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _spawn(coro):
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


async def _delete_after(message, delay):
    try:
        await asyncio.sleep(delay)
        await message.delete()
    except Exception:
        pass


def _scope_markup(reply_markup):
    """إذا كانت اللوحة مفتوحة لمجموعة محددة، تُلحق معرّف المجموعة بكل أزرار cg_."""
    if reply_markup is None:
        return None
    try:
        store = get_store()
        gid = store.current_chat()
        rows = getattr(reply_markup, "inline_keyboard", None)
        if not gid or not rows:
            return reply_markup
        new_rows = []
        for row in rows:
            new_row = []
            for b in row:
                cb = getattr(b, "callback_data", None)
                if cb and str(cb).startswith("cg_"):
                    new_row.append(InlineKeyboardButton(b.text, callback_data=f"G{gid}|{cb}"))
                else:
                    new_row.append(b)
            new_rows.append(new_row)
        return InlineKeyboardMarkup(new_rows)
    except Exception:
        return reply_markup


async def _safe_edit(message, text, reply_markup=None):
    reply_markup = _scope_markup(reply_markup)
    try:
        await message.edit_text(
            text, parse_mode="HTML", reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        try:
            await message.edit_text(text, reply_markup=reply_markup)
        except Exception:
            logging.exception("فشل تعديل رسالة لوحة حماية المحتوى")
    except Exception:
        logging.exception("فشل تعديل رسالة لوحة حماية المحتوى")


async def _safe_reply(message, text, reply_markup=None):
    reply_markup = _scope_markup(reply_markup)
    try:
        await message.reply_text(
            text, parse_mode="HTML", reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except Exception:
        try:
            await message.reply_text(text, reply_markup=reply_markup)
        except Exception:
            logging.exception("فشل إرسال رد لوحة حماية المحتوى")


def _back_kb(target="cg_menu", label="🔙 رجوع"):
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=target)]])


def _clamp_page(page, total_pages):
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    return max(0, min(page, max(0, total_pages - 1)))


def _page_slice(items, page, size):
    total_pages = max(1, (len(items) + size - 1) // size)
    page = _clamp_page(page, total_pages)
    return items[page * size: page * size + size], page, total_pages


def _settings_label(settings):
    preset = eng.SENSITIVITY_PRESETS.get(settings.get("sensitivity"), {})
    return preset.get("label", settings.get("sensitivity", "-"))


def _context_boost(text):
    """سياق طبي/تعليمي/إخباري: نرفع العتبة بدل الحظر الفوري."""
    return 0.08 if text and CONTEXT_HINTS.search(text) else 0.0


# ---------------------------------------------------------------------------
# استخراج الوسائط وتحميلها
# ---------------------------------------------------------------------------
def _file_size(obj):
    return int(getattr(obj, "file_size", 0) or 0)


def _mime(obj):
    return str(getattr(obj, "mime_type", "") or "").lower()


def _media_descriptors(msg, settings):
    """
    يعيد قائمة أوصاف الوسائط القابلة للفحص. لا يحمّل شيئاً هنا.
    kind: image | video | sticker | animation | document | custom_emoji
    """
    items = []
    max_media = int(settings.get("max_media_mb", 20)) * 1024 * 1024
    max_video = int(settings.get("max_video_mb", 20)) * 1024 * 1024
    scan_docs = bool(settings.get("scan_documents", True))

    if getattr(msg, "photo", None):
        photo = max(msg.photo, key=lambda p: _file_size(p))
        items.append({
            "kind": "image", "file_id": photo.file_id, "file_size": _file_size(photo),
            "max": max_media, "duration": 0,
        })
        return items

    video = getattr(msg, "video", None) or getattr(msg, "video_note", None)
    if video:
        item = {
            "kind": "video", "file_id": video.file_id, "file_size": _file_size(video),
            "max": max_video, "duration": int(getattr(video, "duration", 0) or 0),
            "mime": _mime(video),
        }
        thumb = getattr(video, "thumbnail", None) or getattr(video, "thumb", None)
        if thumb:
            item["thumbnail"] = thumb.file_id
            item["thumbnail_size"] = _file_size(thumb)
        items.append(item)
        return items

    animation = getattr(msg, "animation", None)
    if animation:
        item = {
            "kind": "animation", "file_id": animation.file_id, "file_size": _file_size(animation),
            "max": max_video, "duration": int(getattr(animation, "duration", 0) or 0),
            "mime": _mime(animation),
        }
        thumb = getattr(animation, "thumbnail", None) or getattr(animation, "thumb", None)
        if thumb:
            item["thumbnail"] = thumb.file_id
            item["thumbnail_size"] = _file_size(thumb)
        items.append(item)
        return items

    sticker = getattr(msg, "sticker", None)
    if sticker:
        is_animated = bool(getattr(sticker, "is_animated", False))
        is_video = bool(getattr(sticker, "is_video", False))
        thumb = getattr(sticker, "thumbnail", None) or getattr(sticker, "thumb", None)
        # ملصق فيديو (WEBM): نستخرج إطارات متعددة إن توفر ffmpeg، وإلا الصورة المصغّرة.
        if is_video:
            item = {
                "kind": "video_sticker", "file_id": sticker.file_id,
                "file_size": _file_size(sticker), "max": max_video,
                "duration": int(getattr(sticker, "duration", 0) or 0),
                "mime": "video/webm",
            }
            if thumb:
                item["thumbnail"] = thumb.file_id
                item["thumbnail_size"] = _file_size(thumb)
            items.append(item)
        elif is_animated and thumb:
            # TGS: الصورة المصغّرة التي يوفّرها تيليجرام هي الإطار التمثيلي المتاح بدون مكتبة Lottie.
            items.append({
                "kind": "sticker", "file_id": thumb.file_id, "file_size": _file_size(thumb),
                "max": max_media, "duration": 0, "animated": True,
            })
        else:
            items.append({
                "kind": "sticker", "file_id": sticker.file_id, "file_size": _file_size(sticker),
                "max": max_media, "duration": 0, "animated": is_animated,
                "mime": _mime(sticker),
            })
        return items

    document = getattr(msg, "document", None)
    if document and scan_docs:
        mime = _mime(document)
        if mime.startswith("image/"):
            items.append({
                "kind": "document", "file_id": document.file_id,
                "file_size": _file_size(document), "max": max_media, "duration": 0,
            })
        elif mime.startswith("video/"):
            item = {
                "kind": "document", "file_id": document.file_id,
                "file_size": _file_size(document), "max": max_video, "duration": 0,
                "mime": mime,
            }
            thumb = getattr(document, "thumbnail", None) or getattr(document, "thumb", None)
            if thumb:
                item["thumbnail"] = thumb.file_id
            items.append(item)
    return items


def _custom_emoji_ids(msg):
    ids = []
    for entities in (getattr(msg, "entities", None), getattr(msg, "caption_entities", None)):
        for entity in entities or []:
            etype = getattr(entity, "type", "")
            etype = getattr(etype, "value", etype)
            if str(etype) == "custom_emoji":
                cid = getattr(entity, "custom_emoji_id", None)
                if cid:
                    ids.append(cid)
    return list(dict.fromkeys(ids))[:5]


async def _download_bytes(context, file_id, max_bytes):
    try:
        tg_file = await context.bot.get_file(file_id)
        size = int(getattr(tg_file, "file_size", 0) or 0)
        if size and size > max_bytes:
            return None, "size"
        timeout = float(os.environ.get("CONTENT_GUARD_DOWNLOAD_TIMEOUT", "20") or 20)
        data = await asyncio.wait_for(tg_file.download_as_bytearray(), timeout=timeout)
        blob = bytes(data)
        if len(blob) > max_bytes:
            return None, "size"
        return blob, ""
    except asyncio.TimeoutError:
        return None, "timeout"
    except Exception as exc:
        logging.warning("تعذّر تحميل وسائط من تيليجرام: %s", exc)
        return None, "download"


_FFMPEG_CACHE = {"path": None, "checked": False}


def _ffmpeg_exe():
    if _FFMPEG_CACHE["checked"]:
        return _FFMPEG_CACHE["path"]
    _FFMPEG_CACHE["checked"] = True
    candidates = [
        os.environ.get("CONTENT_GUARD_FFMPEG"),
        os.environ.get("FFMPEG_BINARY"),
        shutil.which("ffmpeg"),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        path = candidate if os.path.exists(candidate) else shutil.which(candidate)
        if path and os.path.exists(path):
            _FFMPEG_CACHE["path"] = path
            return path
    try:
        import imageio_ffmpeg  # اختياري: يوفّر ffmpeg داخل بيئة Render
        _FFMPEG_CACHE["path"] = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        _FFMPEG_CACHE["path"] = None
    return _FFMPEG_CACHE["path"]


async def _run_ffmpeg(args, timeout):
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
    except Exception:
        return False
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
        return proc.returncode == 0
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return False


async def _extract_frames(blob, suffix, duration, max_frames):
    """يستخرج إطارات موزّعة على مدة الفيديو باستخدام ffmpeg إن توفر."""
    ffmpeg = _ffmpeg_exe()
    if not ffmpeg or not blob:
        return []
    max_frames = max(1, min(8, int(max_frames or 3)))
    tmp_dir = tempfile.mkdtemp(prefix="cg_frames_")
    input_path = os.path.join(tmp_dir, "input" + (suffix or ".bin"))
    try:
        with open(input_path, "wb") as fh:
            fh.write(blob)
        duration = int(duration or 0)
        frames = []
        timeout = float(os.environ.get("CONTENT_GUARD_FFMPEG_TIMEOUT", "12") or 12)
        if duration > 1:
            timestamps = [duration * (i + 0.5) / max_frames for i in range(max_frames)]
        else:
            timestamps = [i * 0.4 for i in range(max_frames)]
        for index, ts in enumerate(timestamps):
            out_path = os.path.join(tmp_dir, f"frame{index}.jpg")
            args = [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{max(0.0, float(ts)):.3f}", "-i", input_path,
                "-frames:v", "1", "-q:v", "4", out_path,
            ]
            if not await _run_ffmpeg(args, timeout):
                continue
            try:
                with open(out_path, "rb") as fh:
                    data = fh.read(4 * 1024 * 1024)
                if data:
                    frames.append(data)
            except OSError:
                continue
        return frames
    finally:
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass


async def _analyze_descriptor(context, item, max_frames):
    """يعيد (blobs, error, skipped_size) لوصف وسائط واحد."""
    kind = item["kind"]
    size = int(item.get("file_size", 0) or 0)
    max_bytes = int(item.get("max", 20 * 1024 * 1024))

    if kind in ("video", "animation", "video_sticker") or (kind == "document" and str(item.get("mime", "")).startswith("video/")):
        frames = []
        if size <= max_bytes and _ffmpeg_exe():
            blob, err = await _download_bytes(context, item["file_id"], max_bytes)
            if blob:
                mime = str(item.get("mime", ""))
                suffix = ".webm" if "webm" in mime or kind in ("animation", "video_sticker") else ".mp4"
                frames = await _extract_frames(blob, suffix, item.get("duration", 0), max_frames)
        if not frames and item.get("thumbnail"):
            blob, err = await _download_bytes(context, item["thumbnail"], 8 * 1024 * 1024)
            if blob:
                frames = [blob]
        return frames, ("" if frames else "video_unreadable"), (size > max_bytes)

    if size and size > max_bytes:
        # نجرّب الصورة المصغّرة إن وُجدت قبل التخلي عن الفحص.
        if item.get("thumbnail"):
            blob, err = await _download_bytes(context, item["thumbnail"], 8 * 1024 * 1024)
            if blob:
                return [blob], "", True
        return [], "size", True
    blob, err = await _download_bytes(context, item["file_id"], max_bytes)
    if not blob:
        if item.get("thumbnail"):
            blob, _ = await _download_bytes(context, item["thumbnail"], 8 * 1024 * 1024)
            if blob:
                return [blob], "", False
        return [], err or "download", False
    return [blob], "", False


async def _custom_emoji_blobs(context, msg, settings):
    if not settings.get("scan_custom_emoji", True):
        return []
    ids = _custom_emoji_ids(msg)
    if not ids:
        return []
    try:
        stickers = await context.bot.get_custom_emoji_stickers(ids)
    except Exception:
        return []
    blobs = []
    for sticker in stickers or []:
        thumb = getattr(sticker, "thumbnail", None) or getattr(sticker, "thumb", None)
        file_id = thumb.file_id if thumb else getattr(sticker, "file_id", None)
        if not file_id:
            continue
        blob, _ = await _download_bytes(context, file_id, 4 * 1024 * 1024)
        if blob:
            blobs.append(blob)
    return blobs[:3]


# ---------------------------------------------------------------------------
# الروابط
# ---------------------------------------------------------------------------
def _collect_urls(msg):
    text = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
    urls = list(eng.extract_urls(text))
    for entities in (getattr(msg, "entities", None), getattr(msg, "caption_entities", None)):
        for entity in entities or []:
            etype = getattr(entity, "type", "")
            etype = getattr(etype, "value", etype)
            if str(etype) == "text_link":
                link = getattr(entity, "url", None)
                if link:
                    urls.append(link)
    return list(dict.fromkeys(urls))[:5]


async def _analyze_urls(urls, store):
    best = {"score": 0.0, "reason": "", "host": "", "available": False, "error": ""}
    for url in urls:
        host = eng.url_host(url)
        if not host:
            continue
        if store.is_trusted_domain(host):
            continue
        score, reason = eng.classify_url_builtin(url)
        available = True
        if score < 0.5:
            external = await cgc.analyze_url_external(url)
            if external.available:
                if external.score > score:
                    score, reason = external.score, external.reason
            elif external.error:
                best["error"] = external.error
        if score > best["score"]:
            best = {
                "score": score, "reason": reason or "رابط مشبوه",
                "host": host, "available": available, "error": best.get("error", ""),
            }
    return best


# ---------------------------------------------------------------------------
# التحليل والتطبيق
# ---------------------------------------------------------------------------
def _best_decision(result, settings, text):
    boost = _context_boost(text)
    candidates = []
    if result.get("explicit", 0) > 0:
        candidates.append((eng.CATEGORY_EXPLICIT, result["explicit"], min(0.99, settings["explicit_threshold"] + boost)))
    if result.get("gore", 0) > 0:
        candidates.append((eng.CATEGORY_GORE, result["gore"], min(0.99, settings["gore_threshold"] + boost)))
    if result.get("url", 0) > 0:
        candidates.append((eng.CATEGORY_URL, result["url"], settings["url_threshold"]))

    high = [(cat, score, thr) for cat, score, thr in candidates if score >= thr]
    if high:
        cat, score, thr = max(high, key=lambda x: (x[1] - x[2], x[1]))
        return "violation", cat, score

    review_thr = settings.get("review_threshold", 0.55)
    uncertain = [(cat, score, thr) for cat, score, thr in candidates if score >= review_thr]
    if uncertain:
        cat, score, thr = max(uncertain, key=lambda x: x[1])
        return "review", cat, score
    return "clean", None, 0.0


async def _try_delete(msg):
    try:
        await msg.delete()
        return True
    except Exception:
        return False


async def _try_ban(context, chat_id, user_id):
    for _ in range(2):
        try:
            await context.bot.ban_chat_member(chat_id=chat_id, user_id=user_id, revoke_messages=True)
            return True, ""
        except RetryAfter as exc:
            wait = exc.retry_after
            wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
            await asyncio.sleep(wait + 1)
        except Exception as exc:
            return False, str(exc)[:200]
    return False, "RetryAfter"


async def _send_warning(context, chat_id, user_id, full_name):
    try:
        text = (
            f"⚠️ عذراً {_mention(user_id, full_name)}، تم حذف رسالتك مؤقتاً "
            "لاحتمال احتوائها على محتوى غير مناسب. سيراجعها المشرفون."
        )
        warn = await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
        _spawn(_delete_after(warn, 10))
    except Exception:
        logging.exception("تعذّر إرسال إنذار حماية المحتوى")


def _build_alert(log, *, review=False):
    category = log.get("category")
    icon = _CATEGORY_ICONS.get(category, "🛡️")
    username = f"@{_h(log['username'])}" if log.get("username") else "لا يوجد"
    if review:
        header = "🕵️ <b>محتوى بحاجة إلى مراجعة بشرية</b>"
        action = "أُضيفت إلى قائمة المراجعة (لم يُطبّق حظر تلقائي)"
    else:
        header = "🚨 <b>تنبيه حماية المحتوى</b>"
        action = _ACTION_LABELS.get(log.get("action"), log.get("action", "-"))
    lines = [
        header,
        "",
        f"{icon} <b>النوع:</b> {_h(_CATEGORY_LABELS.get(category, category))}",
        f"👤 <b>الاسم:</b> {_mention(log['user_id'], log.get('full_name') or 'عضو')}",
        f"🔗 <b>اليوزر:</b> {username}",
        f"🆔 <b>معرّف المستخدم:</b> <code>{log['user_id']}</code>",
        f"👥 <b>المجموعة:</b> {_h(log.get('chat_name', '-'))}",
        f"🆔 <b>معرّف المجموعة:</b> <code>{log.get('chat_id', '-')}</code>",
        f"📩 <b>معرّف الرسالة:</b> <code>{log.get('message_id', '-')}</code>",
        f"📊 <b>درجة الثقة:</b> {float(log.get('confidence', 0)) * 100:.1f}%",
        f"🔍 <b>سبب الكشف:</b> {_h(log.get('reason') or '-')}",
        f"⚖️ <b>الإجراء:</b> {_h(action)}",
        f"📅 <b>الوقت:</b> {_h(log.get('time', '-'))}",
    ]
    return "\n".join(lines)


async def _notify_admins(context, text):
    store = get_store()
    if not store.settings().get("notify_enabled", True):
        return
    # تقاطع صريح: مشرف مصرّح له حالياً في bot_data.json + مشترك صراحةً في إشعارات الحماية.
    authorized = set()
    for value in _load_bot_data().get("admins", []) or []:
        try:
            authorized.add(int(value))
        except (TypeError, ValueError):
            continue
    for admin_id in store.opted_in_admins():
        if int(admin_id) not in authorized:
            continue
        try:
            await context.bot.send_message(
                chat_id=int(admin_id), text=text, parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except (Forbidden, BadRequest):
            continue
        except Exception:
            logging.exception("تعذّر إرسال إشعار حماية المحتوى للمشرف %s", admin_id)


def _log_payload(msg, user, chat_id, first_name, category, score, reason, action):
    full_name = getattr(user, "full_name", None) or getattr(user, "first_name", None) or first_name or "عضو"
    return {
        "ts": time.time(),
        "time": eng.format_local(),
        "chat_id": chat_id,
        "chat_name": getattr(getattr(msg, "chat", None), "title", None) or str(chat_id),
        "user_id": getattr(user, "id", None),
        "username": getattr(user, "username", None),
        "full_name": full_name,
        "message_id": getattr(msg, "message_id", None),
        "category": category,
        "confidence": round(float(score), 3),
        "reason": _truncate(reason, 300),
        "action": action,
    }


async def _handle_violation(update, context, chat_id, user_id, first_name, category, score, reason, settings):
    msg = update.message
    delete_ok = await _try_delete(msg)
    ban_ok = False
    ban_error = ""
    if settings.get("auto_ban", True):
        ban_ok, ban_error = await _try_ban(context, chat_id, user_id)
        action = "ban" if ban_ok else "ban_failed"
    else:
        action = "delete_only"
    log = _log_payload(msg, update.effective_user, chat_id, first_name, category, score, reason, action)
    log["delete_ok"] = delete_ok
    log["ban_error"] = ban_error
    meta = {"score": round(float(score), 3), "reason": reason, "delete_ok": delete_ok}
    try:
        _, rec = get_store().register_violation(
            chat_id, user_id, category, action, score, getattr(msg, "message_id", None),
            meta=meta, log_entry=log,
        )
        log["total"] = rec.get("total", 1)
        get_store().log_scan(clean=False)
    except Exception:
        logging.exception("تعذّر حفظ مخالفة حماية المحتوى")
    await _notify_admins(context, _build_alert(log))
    return True


async def _handle_review(update, context, chat_id, user_id, first_name, category, score, reason, settings):
    policy = settings.get("review_policy", "delete_review")
    deleted = False
    if policy in ("delete_review", "warn_review"):
        deleted = await _try_delete(update.message)
    if policy == "warn_review":
        await _send_warning(context, chat_id, user_id, getattr(update.effective_user, "full_name", first_name))
    action = {"delete_review": "review_delete", "warn_review": "review_warn", "review_only": "review_only"}[policy]
    log = _log_payload(
        update.message, update.effective_user, chat_id, first_name,
        category, score, reason, action,
    )
    log["delete_ok"] = deleted
    try:
        item = get_store().add_review({
            "chat_id": chat_id,
            "chat_name": log["chat_name"],
            "user_id": user_id,
            "username": log.get("username"),
            "full_name": log.get("full_name"),
            "message_id": log.get("message_id"),
            "category": category,
            "confidence": round(float(score), 3),
            "reason": _truncate(reason, 300),
            "action": action,
            "deleted": deleted,
            "time": log["time"],
        })
        log["review_id"] = item.get("id")
        get_store().add_log(log)
        get_store().log_scan(clean=False)
        await _notify_admins(context, _build_alert(log, review=True))
    except Exception:
        logging.exception("تعذّر حفظ عنصر مراجعة حماية المحتوى")
    return deleted


async def _analyze_message(update, context, chat_id, user_id, settings):
    msg = update.message
    text = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
    urls = _collect_urls(msg)
    descriptors = _media_descriptors(msg, settings)
    custom_ids = _custom_emoji_ids(msg) if settings.get("scan_custom_emoji", True) else []
    if not urls and not descriptors and not custom_ids:
        return None

    result = {
        "explicit": 0.0, "gore": 0.0, "url": 0.0,
        "reason": "", "media_available": False, "media_error": "",
        "url_available": bool(urls), "url_error": "", "media_count": 0,
        "skipped_size": 0, "provider": cgc.provider_name(),
    }
    reasons = []

    image_blobs = []
    if descriptors:
        max_frames = int(settings.get("max_frames", 3))
        for item in descriptors:
            blobs, error, skipped = await _analyze_descriptor(context, item, max_frames)
            if skipped:
                result["skipped_size"] += 1
            if blobs:
                image_blobs.extend(blobs[:max_frames])
            elif error:
                result["media_error"] = error
        result["media_count"] = len(image_blobs)
    if custom_ids:
        image_blobs.extend(await _custom_emoji_blobs(context, msg, settings))

    if image_blobs:
        analysis = await cgc.analyze_images(image_blobs[: max(1, int(settings.get("max_frames", 3)) + 1)])
        result["explicit"] = analysis.explicit
        result["gore"] = analysis.gore
        result["media_available"] = analysis.available
        result["provider"] = analysis.provider
        if analysis.error:
            result["media_error"] = analysis.error
        if analysis.reason and analysis.reason != "لا إشارات قوية":
            reasons.append(analysis.reason)
    elif descriptors and not result["media_error"]:
        result["media_error"] = "media_unavailable"

    if urls:
        url_result = await _analyze_urls(urls, get_store())
        result["url"] = url_result["score"]
        result["url_available"] = bool(url_result["available"]) or bool(url_result["score"])
        if url_result.get("error"):
            result["url_error"] = url_result["error"]
        if url_result["score"]:
            reasons.append(url_result["reason"] or f"رابط غير موثوق: {url_result['host']}")

    result["reason"] = _truncate("، ".join(dict.fromkeys([r for r in reasons if r])), 400)
    return result


async def inspect_message(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, first_name: str, cfg=None):
    """
    نقطة الدخول من فلتر المجموعات. تعيد True إذا عالجت الرسالة (حذف/مراجعة)،
    وFalse لتمريرها لبقية الفلاتر.
    تُستخدم إعدادات المجموعة المحددة (chat_id) حصراً.
    """
    store = get_store()
    with store.use_chat(chat_id):
        return await _inspect_message_impl(update, context, chat_id, user_id, first_name, cfg)


async def _inspect_message_impl(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, first_name: str, cfg=None):
    global _PROVIDER_WARNED
    msg = getattr(update, "message", None)
    if not msg or not user_id:
        return False
    store = get_store()
    settings = store.settings()
    if not settings.get("enabled", False):
        return False
    if store.is_trusted(user_id):
        return False

    text = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
    urls = _collect_urls(msg)
    descriptors = _media_descriptors(msg, settings)
    custom_ids = _custom_emoji_ids(msg) if settings.get("scan_custom_emoji", True) else []
    if not urls and not descriptors and not custom_ids:
        return False

    message_id = getattr(msg, "message_id", None)
    key = f"{chat_id}:{message_id}" if message_id else None
    if key:
        if key in _INFLIGHT or store.is_processed(chat_id, message_id):
            return False
        _INFLIGHT.add(key)

    try:
        timeout = float(os.environ.get("CONTENT_GUARD_ANALYSIS_TIMEOUT", "35") or 35)
        async with _SEMAPHORE:
            result = await asyncio.wait_for(
                _analyze_message(update, context, chat_id, user_id, settings), timeout=timeout
            )
        if not result:
            return False

        status, category, score = _best_decision(result, settings, text)
        reason = result.get("reason") or ""
        if status == "clean":
            error = bool(
                (result.get("media_error") and result.get("media_available") is False and cgc.provider_status()["available"])
                or result.get("url_error")
            )
            store.log_scan(clean=not error, error=error)
            if result.get("media_error") and not cgc.provider_status()["available"] and not _PROVIDER_WARNED:
                _PROVIDER_WARNED = True
                logging.warning(
                    "حماية المحتوى مفعّلة لكن مزوّد تحليل الوسائط غير مضبوط؛ "
                    "سيتم فحص الروابط فقط حتى إضافة مفاتيح المزوّد."
                )
            return False

        if status == "violation":
            return await _handle_violation(
                update, context, chat_id, user_id, first_name, category, score, reason, settings
            )

        # مراجعة بشرية
        deleted = await _handle_review(
            update, context, chat_id, user_id, first_name, category, score, reason, settings
        )
        return bool(deleted)

    except asyncio.TimeoutError:
        logging.warning("انتهت مهلة فحص رسالة حماية المحتوى في المجموعة %s", chat_id)
        try:
            store.log_scan(clean=False, error=True)
        except Exception:
            pass
        return False
    except Exception:
        logging.exception("خطأ غير متوقع في حماية المحتوى")
        try:
            store.log_scan(clean=False, error=True)
        except Exception:
            pass
        return False
    finally:
        if key:
            _INFLIGHT.discard(key)
            try:
                store.mark_processed(chat_id, message_id)
            except Exception:
                logging.exception("تعذّر تسجيل معالجة رسالة حماية المحتوى")


# ---------------------------------------------------------------------------
# لوحة الإدارة
# ---------------------------------------------------------------------------
def _dashboard_text(store, notice=""):
    s = store.settings()
    st = store.stats()
    p = cgc.provider_status()
    state = "🟢 مفعّلة" if s.get("enabled") else "🔴 معطّلة"
    auto_ban = "🟢 مفعّل" if s.get("auto_ban") else "🔴 معطّل"
    notify = "🟢 مفعّلة" if s.get("notify_enabled") else "🔴 معطّلة"
    lines = [
        "🔞 <b>حماية المجموعة من المحتوى الإباحي والعنيف</b>",
        "",
        "نظام مستقل تماماً عن الكلمات المحظورة، يفحص الصور والفيديو والملصقات والروابط.",
        "",
        f"⚙️ <b>الحالة:</b> {state}",
        f"🧠 <b>مزوّد التحليل:</b> {_h(p['label'])}",
        f"🎚️ <b>الحساسية:</b> {_h(_settings_label(s))}",
        f"🚫 <b>الحظر التلقائي:</b> {auto_ban}",
        f"🔔 <b>الإشعارات:</b> {notify}",
        f"🧾 <b>سياسة المحتوى غير المؤكد:</b> {_h(eng.REVIEW_POLICIES.get(s.get('review_policy'), '-'))}",
        "",
        "📊 <b>الإحصائيات:</b>",
        f"• الفحوصات: {st.get('scans', 0)} • السليمة: {st.get('clean', 0)} • المخالفات: {st.get('violations_total', 0)}",
        f"• الأخطاء: {st.get('errors', 0)} • قائمة المراجعة: {st.get('review_pending', 0)}",
        f"• أعضاء موثوقون: {st.get('exceptions', 0)} • نطاقات موثوقة: {st.get('trusted_domains', 0)}",
        f"• مشرفون مشتركون بالإشعارات: {st.get('opted_in_admins', 0)}",
    ]
    if not p["available"]:
        lines += [
            "",
            "⚠️ <b>تنبيه:</b> لا يوجد مزوّد تحليل وسائط مضبوط. "
            "سيعمل فحص الروابط المعروفة فقط، ولن تُحظر صور/فيديو بناءً على تخمين. "
            "أضف مفاتيح المزوّد في متغيرات بيئة Render.",
        ]
    if notice:
        lines += ["", f"ℹ️ {notice}"]
    return "\n".join(lines)


def _dashboard_kb(store):
    s = store.settings()
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"{'🔴 إيقاف' if s.get('enabled') else '🟢 تفعيل'} الحماية",
            callback_data="cg_toggle_enabled",
        )],
        [
            InlineKeyboardButton(
                f"{'🔴 إيقاف' if s.get('auto_ban') else '🟢 تفعيل'} الحظر التلقائي",
                callback_data="cg_toggle_autoban",
            )
        ],
        [InlineKeyboardButton(
            f"{'🔴 إيقاف' if s.get('notify_enabled') else '🟢 تفعيل'} إشعارات المشرفين",
            callback_data="cg_toggle_notify",
        )],
        [InlineKeyboardButton(f"🎚️ الحساسية: {_settings_label(s)}", callback_data="cg_sens_menu")],
        [InlineKeyboardButton("🧾 سياسة المحتوى غير المؤكد", callback_data="cg_policy_menu")],
        [
            InlineKeyboardButton("⚠️ المخالفات", callback_data="cg_violations_0"),
            InlineKeyboardButton("🕵️ المراجعة", callback_data="cg_review_0"),
        ],
        [
            InlineKeyboardButton("📜 السجلات", callback_data="cg_logs_0"),
            InlineKeyboardButton("📊 إحصائيات", callback_data="cg_stats"),
        ],
        [InlineKeyboardButton("🤝 الاستثناءات الموثوقة", callback_data="cg_trusted")],
        [InlineKeyboardButton("⚙️ إعدادات متقدمة", callback_data="cg_advanced")],
        [InlineKeyboardButton(
            "🔔 إشتراكي في الإشعارات: " + ("🟢 مفعّل" if store.is_admin_opted_in(_cb_admin_id(store)) else "🔴 معطّل"),
            callback_data="cg_my_notify",
        )],
        [InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="main_menu")],
    ])


# نحتاج معرف المشرف الحالي لصياغة زر الاشتراك؛ نستخدم آخر مشرف تفاعل مع اللوحة.
_LAST_ADMIN = {"id": None}


def _cb_admin_id(store):
    """معرّف المشرف الحالي إن عُرف (للزر فقط)؛ لا يُستخدم في الإشعارات."""
    admin_id = _LAST_ADMIN.get("id")
    if admin_id is None:
        opted = store.opted_in_admins()
        admin_id = opted[0] if opted else 0
    return admin_id


def _sens_text():
    lines = [
        "🎚️ <b>حساسية الكشف</b>",
        "",
        "كلما زادت الحساسية قلّت العتبة وزادت فرص الكشف، مع احتمال مراجعة/حظر خاطئ أعلى.",
        "الحساسية المتوازنة هي الموصى بها.",
        "",
    ]
    for key, preset in eng.SENSITIVITY_PRESETS.items():
        lines.append(
            f"• <b>{_h(preset['label'])}</b> — إباحي {preset['explicit_threshold']:.2f}، "
            f"عنف {preset['gore_threshold']:.2f}، روابط {preset['url_threshold']:.2f}"
        )
    return "\n".join(lines)


def _sens_kb():
    rows = [
        [InlineKeyboardButton(p["label"], callback_data=f"cg_sens_{k}")]
        for k, p in eng.SENSITIVITY_PRESETS.items()
    ]
    rows.append([InlineKeyboardButton("🎛️ ضبط العتبات يدوياً", callback_data="cg_thresholds")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="cg_menu")])
    return InlineKeyboardMarkup(rows)


def _policy_text():
    lines = ["🧾 <b>سياسة المحتوى غير المؤكد</b>", ""]
    for key, label in eng.REVIEW_POLICIES.items():
        lines.append(f"• <b>{_h(label)}</b>")
    lines += [
        "",
        "المحتوى عالي الثقة يُحذف ويُحظر تلقائياً (إن كان الحظر مفعلاً) بغض النظر عن هذه السياسة.",
        "المحتوى غير المؤكد لا يُحظر تلقائياً أبداً.",
    ]
    return "\n".join(lines)


def _policy_kb():
    rows = []
    for key, label in eng.REVIEW_POLICIES.items():
        rows.append([InlineKeyboardButton(label, callback_data=f"cg_policy_{key}")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="cg_menu")])
    return InlineKeyboardMarkup(rows)


def _thresholds_text(store):
    s = store.settings()
    return "\n".join([
        "🎛️ <b>عتبات الكشف اليدوية</b>",
        "",
        f"🔞 الإباحي: <b>{s['explicit_threshold']:.2f}</b>",
        f"🩸 العنف: <b>{s['gore_threshold']:.2f}</b>",
        f"🔗 الروابط: <b>{s['url_threshold']:.2f}</b>",
        f"🕵️ المراجعة: <b>{s['review_threshold']:.2f}</b>",
        "",
        "القيم من 0.00 إلى 1.00. القيمة الأعلى = كشف أقل.",
    ])


def _thresholds_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔞 ضبط عتبة الإباحي", callback_data="cg_thr_explicit_threshold")],
        [InlineKeyboardButton("🩸 ضبط عتبة العنف", callback_data="cg_thr_gore_threshold")],
        [InlineKeyboardButton("🔗 ضبط عتبة الروابط", callback_data="cg_thr_url_threshold")],
        [InlineKeyboardButton("🕵️ ضبط عتبة المراجعة", callback_data="cg_thr_review_threshold")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="cg_sens_menu")],
    ])


def _advanced_text(store):
    s = store.settings()
    return "\n".join([
        "⚙️ <b>إعدادات متقدمة</b>",
        "",
        f"📦 أقصى حجم صورة/ملصق: <b>{s['max_media_mb']} MB</b>",
        f"🎬 أقصى حجم فيديو: <b>{s['max_video_mb']} MB</b>",
        f"🖼️ أقصى عدد إطارات: <b>{s['max_frames']}</b>",
        f"😀 فحص الملصقات المخصصة (إيموجي متحرك): {'🟢' if s.get('scan_custom_emoji') else '🔴'}",
        f"📄 فحص الملفات المصوّرة: {'🟢' if s.get('scan_documents') else '🔴'}",
        "",
        "يُنصح بإبقاء الحدود منخفضة على استضافة مجانية لتجنّب استهلاك الذاكرة.",
    ])


def _advanced_kb(store):
    s = store.settings()
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 تعديل أقصى حجم صورة", callback_data="cg_set_max_media_mb")],
        [InlineKeyboardButton("🎬 تعديل أقصى حجم فيديو", callback_data="cg_set_max_video_mb")],
        [InlineKeyboardButton("🖼️ تعديل أقصى عدد إطارات", callback_data="cg_set_max_frames")],
        [InlineKeyboardButton(
            f"{'🔴 إيقاف' if s.get('scan_custom_emoji') else '🟢 تفعيل'} فحص الملصقات المخصصة",
            callback_data="cg_toggle_custom_emoji",
        )],
        [InlineKeyboardButton(
            f"{'🔴 إيقاف' if s.get('scan_documents') else '🟢 تفعيل'} فحص الملفات المصوّرة",
            callback_data="cg_toggle_documents",
        )],
        [InlineKeyboardButton("🔙 رجوع", callback_data="cg_menu")],
    ])


def _trusted_text(store):
    st = store.stats()
    return "\n".join([
        "🤝 <b>الاستثناءات الموثوقة</b>",
        "",
        f"👤 أعضاء موثوقون: <b>{st.get('exceptions', 0)}</b>",
        f"🌐 نطاقات موثوقة مضافة: <b>{st.get('trusted_domains', 0)}</b>",
        f"🌍 نطاقات افتراضية (طبية/علمية/إخبارية): <b>{len(eng.DEFAULT_TRUSTED_DOMAINS)}</b>",
        "",
        "الأعضاء الموثوقون لا تُفحص وسائطهم/روابطهم بواسطة هذه الوحدة.",
        "النطاقات الموثوقة تُستثنى من فحص الروابط فقط.",
    ])


def _trusted_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👤 عرض/إزالة الأعضاء الموثوقين", callback_data="cg_tu_list")],
        [InlineKeyboardButton("➕ إضافة عضو موثوق", callback_data="cg_tu_add")],
        [InlineKeyboardButton("🌐 عرض/إزالة النطاقات المضافة", callback_data="cg_td_list")],
        [InlineKeyboardButton("➕ إضافة نطاق موثوق", callback_data="cg_td_add")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="cg_menu")],
    ])


def _trusted_users_page(store, page):
    users = store.list_exceptions()
    items, page, pages = _page_slice(users, page, _PAGE)
    lines = [f"👤 <b>الأعضاء الموثوقون</b> — صفحة {page + 1}/{pages}", ""]
    rows = []
    if not items:
        lines.append("لا يوجد أعضاء موثوقون بعد.")
    for item in items:
        uid = item["user_id"]
        lines.append(f"• <code>{uid}</code> — {_h(item.get('note') or '')} — {_h(item.get('added_at', ''))}")
        rows.append([InlineKeyboardButton(f"🗑 إزالة {uid}", callback_data=f"cg_tu_del_{uid}")])
    if pages > 1:
        rows.append([
            InlineKeyboardButton("⬅️", callback_data=f"cg_tu_list_{max(0, page - 1)}"),
            InlineKeyboardButton("➡️", callback_data=f"cg_tu_list_{min(pages - 1, page + 1)}"),
        ])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="cg_trusted")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _trusted_domains_page(store, page):
    domains = store.list_trusted_domains()
    items, page, pages = _page_slice(domains, page, _PAGE)
    lines = [f"🌐 <b>النطاقات الموثوقة المضافة</b> — صفحة {page + 1}/{pages}", ""]
    rows = []
    if not items:
        lines.append("لا توجد نطاقات مضافة بعد (النطاقات الافتراضية تعمل تلقائياً).")
    for offset, item in enumerate(items):
        dom = item["domain"]
        lines.append(f"• <code>{_h(dom)}</code> — {_h(item.get('note') or '')}")
        rows.append([InlineKeyboardButton(
            f"🗑 إزالة {dom}", callback_data=f"cg_td_del_{page}_{page * _PAGE + offset}"
        )])
    if pages > 1:
        rows.append([
            InlineKeyboardButton("⬅️", callback_data=f"cg_td_list_{max(0, page - 1)}"),
            InlineKeyboardButton("➡️", callback_data=f"cg_td_list_{min(pages - 1, page + 1)}"),
        ])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="cg_trusted")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _violations_page(store, page):
    records = store.violation_records(200)
    items, page, pages = _page_slice(records, page, _PAGE)
    lines = [f"⚠️ <b>سجل المخالفات</b> — صفحة {page + 1}/{pages}", ""]
    rows = []
    if not items:
        lines.append("لا توجد مخالفات مسجّلة.")
    for rec in items:
        uid = rec.get("user_id")
        cid = rec.get("chat_id")
        icon = _CATEGORY_ICONS.get(rec.get("last_category"), "•")
        lines.append(
            f"{icon} عضو <code>{uid}</code> في <code>{cid}</code> — "
            f"الإجمالي {rec.get('total', 0)} — آخر إجراء: {_h(_ACTION_LABELS.get(rec.get('last_action'), rec.get('last_action', '-')))}"
        )
        rows.append([InlineKeyboardButton(
            f"👤 {uid} — {rec.get('total', 0)} مخالفة",
            callback_data=f"cg_v_{cid}_{uid}",
        )])
    if pages > 1:
        rows.append([
            InlineKeyboardButton("⬅️", callback_data=f"cg_violations_{max(0, page - 1)}"),
            InlineKeyboardButton("➡️", callback_data=f"cg_violations_{min(pages - 1, page + 1)}"),
        ])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="cg_menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _violation_detail(store, chat_id, user_id):
    rec = store.get_violation(chat_id, user_id)
    if not rec:
        return "⚠️ لم يعد هذا السجل موجوداً.", _back_kb("cg_violations_0")
    lines = [
        "👤 <b>تفاصيل مخالفات عضو</b>",
        "",
        f"🆔 المستخدم: <code>{user_id}</code>",
        f"👥 المجموعة: <code>{chat_id}</code>",
        f"📊 الإجمالي: <b>{rec.get('total', 0)}</b>",
        f"🔞 إباحي: <b>{rec.get('explicit', 0)}</b> • 🩸 عنف: <b>{rec.get('gore', 0)}</b> • 🔗 روابط: <b>{rec.get('url', 0)}</b>",
        f"🕐 آخر مخالفة: {_h(eng.format_local(rec.get('last_at')))}",
        f"⚖️ آخر إجراء: {_h(_ACTION_LABELS.get(rec.get('last_action'), rec.get('last_action', '-')))}",
        f"📩 آخر رسالة: <code>{rec.get('last_message_id', '-')}</code>",
        f"📊 آخر ثقة: {float(rec.get('last_confidence', 0)) * 100:.1f}%",
    ]
    return "\n".join(lines), InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إضافة للاستثناءات الموثوقة", callback_data=f"cg_v_trust_{chat_id}_{user_id}")],
        [InlineKeyboardButton("🚫 حظر العضو من المجموعة", callback_data=f"cg_v_ban_{chat_id}_{user_id}")],
        [InlineKeyboardButton("🗑 حذف هذا السجل", callback_data=f"cg_v_del_{chat_id}_{user_id}")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="cg_violations_0")],
    ])


def _review_page(store, page):
    items_all = store.list_review("pending")
    items, page, pages = _page_slice(items_all, page, _PAGE)
    lines = [f"🕵️ <b>قائمة المراجعة البشرية</b> — صفحة {page + 1}/{pages}", ""]
    rows = []
    if not items:
        lines.append("لا توجد عناصر بانتظار المراجعة.")
    for item in items:
        icon = _CATEGORY_ICONS.get(item.get("category"), "•")
        lines.append(
            f"{icon} #{item.get('id')} — عضو <code>{item.get('user_id')}</code> — "
            f"{float(item.get('confidence', 0)) * 100:.0f}% — {_h(item.get('time', ''))}"
        )
        rows.append([InlineKeyboardButton(
            f"🕵️ مراجعة #{item.get('id')}", callback_data=f"cg_rv_{item.get('id')}"
        )])
    if pages > 1:
        rows.append([
            InlineKeyboardButton("⬅️", callback_data=f"cg_review_{max(0, page - 1)}"),
            InlineKeyboardButton("➡️", callback_data=f"cg_review_{min(pages - 1, page + 1)}"),
        ])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="cg_menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _review_detail(store, item):
    lines = [
        f"🕵️ <b>مراجعة العنصر #{item.get('id')}</b>",
        "",
        f"{_CATEGORY_ICONS.get(item.get('category'), '•')} <b>النوع:</b> {_h(_CATEGORY_LABELS.get(item.get('category'), item.get('category')))}",
        f"👤 <b>العضو:</b> {_mention(item.get('user_id'), item.get('full_name'))}",
        f"🔗 <b>اليوزر:</b> {('@' + _h(item.get('username'))) if item.get('username') else 'لا يوجد'}",
        f"🆔 <b>المستخدم:</b> <code>{item.get('user_id')}</code>",
        f"👥 <b>المجموعة:</b> {_h(item.get('chat_name') or item.get('chat_id'))}",
        f"🆔 <b>المجموعة:</b> <code>{item.get('chat_id')}</code>",
        f"📩 <b>الرسالة:</b> <code>{item.get('message_id')}</code>",
        f"📊 <b>الثقة:</b> {float(item.get('confidence', 0)) * 100:.1f}%",
        f"🔍 <b>السبب:</b> {_h(item.get('reason') or '-')}",
        f"⚖️ <b>الإجراء الأولي:</b> {_h(_ACTION_LABELS.get(item.get('action'), item.get('action', '-')))}",
        f"📅 <b>الوقت:</b> {_h(item.get('time', '-'))}",
    ]
    return "\n".join(lines), InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ محتوى سليم (إزالة من القائمة)", callback_data=f"cg_rv_ok_{item.get('id')}")],
        [InlineKeyboardButton("🗑 حذف الرسالة", callback_data=f"cg_rv_del_{item.get('id')}")],
        [InlineKeyboardButton("🚫 حذف + حظر العضو", callback_data=f"cg_rv_ban_{item.get('id')}")],
        [InlineKeyboardButton("🤝 اعتبار العضو موثوقاً", callback_data=f"cg_rv_trust_{item.get('id')}")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="cg_review_0")],
    ])


def _logs_page(store, page):
    logs = store.recent_logs(120)
    items, page, pages = _page_slice(logs, page, _PAGE)
    lines = [f"📜 <b>آخر أحداث حماية المحتوى</b> — صفحة {page + 1}/{pages}", ""]
    if not items:
        lines.append("لا توجد أحداث بعد.")
    for log in items:
        icon = _CATEGORY_ICONS.get(log.get("category"), "•")
        lines.append(
            f"{icon} {_h(log.get('time', ''))} — عضو <code>{log.get('user_id')}</code> — "
            f"{_h(_ACTION_LABELS.get(log.get('action'), log.get('action', '-')))} — "
            f"{float(log.get('confidence', 0)) * 100:.0f}%"
        )
    rows = []
    if pages > 1:
        rows.append([
            InlineKeyboardButton("⬅️", callback_data=f"cg_logs_{max(0, page - 1)}"),
            InlineKeyboardButton("➡️", callback_data=f"cg_logs_{min(pages - 1, page + 1)}"),
        ])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="cg_menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _stats_text(store):
    st = store.stats()
    s = st["settings"]
    lines = [
        "📊 <b>إحصائيات حماية المحتوى</b>",
        "",
        f"🔍 الفحوصات: <b>{st.get('scans', 0)}</b>",
        f"✅ السليمة: <b>{st.get('clean', 0)}</b>",
        f"⚠️ المخالفات: <b>{st.get('violations_total', 0)}</b>",
        f"🔞 إباحي: <b>{st.get('violations_by_category', {}).get(eng.CATEGORY_EXPLICIT, 0)}</b>",
        f"🩸 عنف: <b>{st.get('violations_by_category', {}).get(eng.CATEGORY_GORE, 0)}</b>",
        f"🔗 روابط: <b>{st.get('violations_by_category', {}).get(eng.CATEGORY_URL, 0)}</b>",
        f"🧑 أعضاء لديهم مخالفات: <b>{st.get('tracked_users', 0)}</b>",
        f"🕵️ مراجعة معلّقة: <b>{st.get('review_pending', 0)}</b>",
        f"❌ أخطاء التحليل: <b>{st.get('errors', 0)}</b>",
        f"🕐 آخر فحص: {_h(st.get('last_scan_at') or 'لا يوجد')}",
        "",
        f"🎚️ الحساسية: {_h(_settings_label(s))}",
        f"🔔 مشرفون مشتركون: <b>{st.get('opted_in_admins', 0)}</b>",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# معالج الأزرار
# ---------------------------------------------------------------------------
async def _audit_guard_change(context, user_id, gid, before, after):
    """يسجّل تغيير إعدادات حماية المحتوى في سجل تعديلات المالك ويرسل الإشعار."""
    try:
        import tenant as _tenant
        if before == after:
            return
        data = _load_bot_data()
        gname = (data.get("groups", {}) or {}).get(str(gid)) or (data.get("channels", {}) or {}).get(str(gid)) or f"#{gid}"
        actor = _LAST_ACTOR.get(user_id) or {}
        changes = _tenant.diff_group_configs({"settings": before or {}}, {"settings": after or {}})
        entries = _tenant.manager.record_audit(
            user_id, actor.get("name") or f"مشرف {user_id}", gid, gname,
            changes, change_type="content_guard", extra={"actor_username": actor.get("username", "")},
        )
        bot = getattr(context, "bot", None)
        if bot is None or not entries:
            return
        for owner_id in _tenant.manager.load_rbac().get("owners", []):
            for entry in entries[:5]:
                try:
                    await bot.send_message(chat_id=int(owner_id), text=_tenant.manager.format_audit_message(entry))
                except Exception:
                    pass
    except Exception:
        logging.exception("تعذّر تسجيل/إشعار تعديل إعدادات حماية المحتوى")


_LAST_ACTOR = {}


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    user_id = query.from_user.id
    raw = query.data or ""
    m = re.match(r"^(?:G(-?\d+)\|)?cg_(.*)$", raw, re.DOTALL)
    if not m:
        return
    gid, action = m.group(1), m.group(2)
    store = get_store()

    # صلاحية المجموعة المصرّح بها (RBAC + مشرف تيليجرام فعلي) عند فتح اللوحة من مجموعة محددة
    if gid is not None:
        allowed = False
        try:
            allowed = await _authorize_group(user_id, gid, context) and _has_permission(user_id, "manage_content_guard")
        except Exception:
            allowed = False
        if not allowed:
            try:
                await query.answer("⛔ غير مصرّح لك بإدارة حماية المحتوى لهذه المجموعة.", show_alert=True)
            except Exception:
                pass
            return
    elif not _is_admin(user_id):
        try:
            await query.answer("⛔ هذه اللوحة مخصصة لمشرفي البوت المصرّح لهم فقط.", show_alert=True)
        except Exception:
            pass
        return

    actor = getattr(query, "from_user", None)
    _LAST_ACTOR[user_id] = {
        "name": getattr(actor, "full_name", None) or getattr(actor, "first_name", None) or f"مشرف {user_id}",
        "username": getattr(actor, "username", "") or "",
    }
    before = store.settings(gid) if gid is not None else None
    orig_data = getattr(query, "data", raw)
    try:
        query.data = "cg_" + action
    except Exception:
        pass
    try:
        ctx = store.use_chat(gid) if gid is not None else nullcontext()
        with ctx:
            await _callback_impl(update, context)
            after = store.settings() if gid is not None else None
    finally:
        try:
            query.data = orig_data
        except Exception:
            pass
    if gid is not None:
        await _audit_guard_change(context, user_id, gid, before, after)


async def _callback_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    user_id = query.from_user.id
    if not _is_admin(user_id):
        try:
            await query.answer("⛔ هذه اللوحة مخصصة لمشرفي البوت المصرّح لهم فقط.", show_alert=True)
        except Exception:
            pass
        return
    try:
        await query.answer()
    except Exception:
        # قد يكون تم الرد على الاستعلام مسبقاً (مثلاً عند التوجيه من المعالج العام)
        pass
    _LAST_ADMIN["id"] = user_id
    clear_pending(user_id)
    store = get_store()
    # Read both unscoped cg_<action> and group-scoped G<chat_id>|cg_<action>
    # directly. Do not depend on mutating Telegram's CallbackQuery.data property.
    raw_data = query.data or ""
    action_match = re.match(r"^(?:G(-?\\d+)\\|)?cg_(.*)$", raw_data, re.DOTALL)
    if not action_match:
        return
    action = action_match.group(2)
    msg = query.message

    try:
        if action in ("menu", ""):
            await _safe_edit(msg, _dashboard_text(store), _dashboard_kb(store))
            return

        if action == "toggle_enabled":
            s = store.settings()
            store.update_setting("enabled", not s.get("enabled"))
            notice = "تم تفعيل الحماية." if not s.get("enabled") else "تم إيقاف الحماية."
            if not s.get("enabled") and not cgc.provider_status()["available"]:
                notice += " تنبيه: مزوّد تحليل الوسائط غير مضبوط، وسيعمل فحص الروابط فقط."
            await _safe_edit(msg, _dashboard_text(store, notice), _dashboard_kb(store))
            return

        if action == "toggle_autoban":
            s = store.settings()
            store.update_setting("auto_ban", not s.get("auto_ban"))
            await _safe_edit(msg, _dashboard_text(store, "تم تحديث إعداد الحظر التلقائي."), _dashboard_kb(store))
            return

        if action == "toggle_notify":
            s = store.settings()
            store.update_setting("notify_enabled", not s.get("notify_enabled"))
            await _safe_edit(msg, _dashboard_text(store, "تم تحديث إعداد الإشعارات."), _dashboard_kb(store))
            return

        if action == "my_notify":
            state, _ = store.toggle_admin_opt_in(user_id)
            notice = "تم تفعيل اشتراكك في إشعارات حماية المحتوى." if state else "تم إيقاف اشتراكك في إشعارات حماية المحتوى."
            await _safe_edit(msg, _dashboard_text(store, notice), _dashboard_kb(store))
            return

        if action == "sens_menu":
            await _safe_edit(msg, _sens_text(), _sens_kb())
            return

        m = re.match(r"^sens_(strict|balanced|relaxed)$", action)
        if m:
            store.update_setting("sensitivity", m.group(1))
            await _safe_edit(msg, _sens_text(), _sens_kb())
            return

        if action == "thresholds":
            await _safe_edit(msg, _thresholds_text(store), _thresholds_kb())
            return

        m = re.match(r"^thr_(explicit_threshold|gore_threshold|url_threshold|review_threshold)$", action)
        if m:
            _CG_PENDING[user_id] = {"action": "set_threshold", "key": m.group(1), "gid": store.current_chat()}
            await _safe_edit(
                msg,
                f"🎛️ أرسل القيمة الجديدة لعتبة <b>{_h(m.group(1))}</b> (بين 0 و1، مثال: 0.80).\n"
                "أرسل «إلغاء» للتراجع.",
                _back_kb("cg_thresholds"),
            )
            return

        if action == "policy_menu":
            await _safe_edit(msg, _policy_text(), _policy_kb())
            return

        m = re.match(r"^policy_(delete_review|warn_review|review_only)$", action)
        if m:
            store.update_setting("review_policy", m.group(1))
            await _safe_edit(msg, _policy_text(), _policy_kb())
            return

        if action == "advanced":
            await _safe_edit(msg, _advanced_text(store), _advanced_kb(store))
            return

        m = re.match(r"^set_(max_media_mb|max_video_mb|max_frames)$", action)
        if m:
            _CG_PENDING[user_id] = {"action": "set_limit", "key": m.group(1), "gid": store.current_chat()}
            await _safe_edit(
                msg,
                f"⚙️ أرسل قيمة جديدة لـ <b>{_h(m.group(1))}</b>.\n"
                f"({ 'بين 1 و50' if 'mb' in m.group(1) else 'بين 1 و8' })\n"
                "أرسل «إلغاء» للتراجع.",
                _back_kb("cg_advanced"),
            )
            return

        if action == "toggle_custom_emoji":
            s = store.settings()
            store.update_setting("scan_custom_emoji", not s.get("scan_custom_emoji"))
            await _safe_edit(msg, _advanced_text(store), _advanced_kb(store))
            return

        if action == "toggle_documents":
            s = store.settings()
            store.update_setting("scan_documents", not s.get("scan_documents"))
            await _safe_edit(msg, _advanced_text(store), _advanced_kb(store))
            return

        if action == "trusted":
            await _safe_edit(msg, _trusted_text(store), _trusted_kb())
            return

        if action == "tu_add":
            _CG_PENDING[user_id] = {"action": "add_user", "gid": store.current_chat()}
            await _safe_edit(
                msg,
                "👤 أرسل معرّف المستخدم الرقمي (ID) للعضو الموثوق.\n"
                "يمكنك إضافة ملاحظة بعده، مثال: <code>123456789 عضو هيئة طبية</code>\n"
                "أرسل «إلغاء» للتراجع.",
                _back_kb("cg_trusted"),
            )
            return

        if action == "td_add":
            _CG_PENDING[user_id] = {"action": "add_domain", "gid": store.current_chat()}
            await _safe_edit(
                msg,
                "🌐 أرسل النطاق الموثوق (مثال: <code>example.org</code>).\n"
                "سيُستثنى النطاق وكل نطاقاته الفرعية من فحص الروابط.\n"
                "أرسل «إلغاء» للتراجع.",
                _back_kb("cg_trusted"),
            )
            return

        if action == "tu_list":
            text, kb = _trusted_users_page(store, 0)
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^tu_list_(\d+)$", action)
        if m:
            text, kb = _trusted_users_page(store, int(m.group(1)))
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^tu_del_(\d+)$", action)
        if m:
            store.remove_exception(int(m.group(1)))
            text, kb = _trusted_users_page(store, 0)
            await _safe_edit(msg, "✅ تم حذف العضو من الاستثناءات.\n\n" + text, kb)
            return

        if action == "td_list":
            text, kb = _trusted_domains_page(store, 0)
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^td_list_(\d+)$", action)
        if m:
            text, kb = _trusted_domains_page(store, int(m.group(1)))
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^td_del_(\d+)_(\d+)$", action)
        if m:
            page_no = int(m.group(1))
            global_index = int(m.group(2))
            domains = store.list_trusted_domains()
            if 0 <= global_index < len(domains):
                store.remove_trusted_domain(domains[global_index]["domain"])
            text, kb = _trusted_domains_page(store, page_no)
            await _safe_edit(msg, "✅ تم حذف النطاق من الاستثناءات.\n\n" + text, kb)
            return

        m = re.match(r"^violations_(\d+)$", action)
        if m:
            text, kb = _violations_page(store, int(m.group(1)))
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^v_(-?\d+)_(\d+)$", action)
        if m:
            text, kb = _violation_detail(store, int(m.group(1)), int(m.group(2)))
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^v_del_(-?\d+)_(\d+)$", action)
        if m:
            store.delete_violation(int(m.group(1)), int(m.group(2)))
            text, kb = _violations_page(store, 0)
            await _safe_edit(msg, "✅ تم حذف السجل.\n\n" + text, kb)
            return

        m = re.match(r"^v_trust_(-?\d+)_(\d+)$", action)
        if m:
            store.add_exception(int(m.group(2)), note="من لوحة المخالفات")
            text, kb = _violation_detail(store, int(m.group(1)), int(m.group(2)))
            await _safe_edit(msg, "✅ تمت إضافة العضو للاستثناءات.\n\n" + text, kb)
            return

        m = re.match(r"^v_ban_(-?\d+)_(\d+)$", action)
        if m:
            chat_id, target = int(m.group(1)), int(m.group(2))
            ok, _ = await _try_ban(context, chat_id, target)
            text, kb = _violation_detail(store, chat_id, target)
            await _safe_edit(msg, ("✅ تم الحظر.\n\n" if ok else "⚠️ تعذّر الحظر (صلاحيات البوت؟).\n\n") + text, kb)
            return

        m = re.match(r"^review_(\d+)$", action)
        if m:
            text, kb = _review_page(store, int(m.group(1)))
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^rv_(\d+)$", action)
        if m:
            item = store.get_review(int(m.group(1)))
            if not item:
                await _safe_edit(msg, "⚠️ لم يعد هذا العنصر موجوداً.", _back_kb("cg_review_0"))
                return
            text, kb = _review_detail(store, item)
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^rv_ok_(\d+)$", action)
        if m:
            store.resolve_review(int(m.group(1)), "false_positive", user_id)
            text, kb = _review_page(store, 0)
            await _safe_edit(msg, "✅ تم اعتبار المحتوى سليماً وإزالته من المراجعة.\n\n" + text, kb)
            return

        m = re.match(r"^rv_del_(\d+)$", action)
        if m:
            item = store.get_review(int(m.group(1)))
            if item:
                try:
                    await context.bot.delete_message(item["chat_id"], item["message_id"])
                except Exception:
                    pass
                store.resolve_review(item["id"], "deleted", user_id)
            text, kb = _review_page(store, 0)
            await _safe_edit(msg, "🗑 تم تنفيذ الحذف (إن كانت الرسالة ما زالت موجودة).\n\n" + text, kb)
            return

        m = re.match(r"^rv_ban_(\d+)$", action)
        if m:
            item = store.get_review(int(m.group(1)))
            if item:
                try:
                    await context.bot.delete_message(item["chat_id"], item["message_id"])
                except Exception:
                    pass
                ok, _ = await _try_ban(context, item["chat_id"], item["user_id"])
                store.register_violation(
                    item["chat_id"], item["user_id"], item.get("category"),
                    "ban_review" if ok else "ban_failed",
                    item.get("confidence", 0), item.get("message_id"),
                    meta={"review_id": item.get("id"), "review": True},
                )
                store.resolve_review(item["id"], "banned" if ok else "ban_failed", user_id)
            text, kb = _review_page(store, 0)
            await _safe_edit(msg, "🚫 تم تنفيذ الحظر بعد المراجعة.\n\n" + text, kb)
            return

        m = re.match(r"^rv_trust_(\d+)$", action)
        if m:
            item = store.get_review(int(m.group(1)))
            if item:
                store.add_exception(item["user_id"], note="من قائمة المراجعة")
                store.resolve_review(item["id"], "trusted", user_id)
            text, kb = _review_page(store, 0)
            await _safe_edit(msg, "🤝 تمت إضافة العضو للاستثناءات وإزالة العنصر من المراجعة.\n\n" + text, kb)
            return

        m = re.match(r"^logs_(\d+)$", action)
        if m:
            text, kb = _logs_page(store, int(m.group(1)))
            await _safe_edit(msg, text, kb)
            return

        if action == "stats":
            await _safe_edit(msg, _stats_text(store), _back_kb("cg_menu"))
            return

        await _safe_edit(msg, "⚠️ إجراء غير معروف.", _back_kb("cg_menu"))
    except Exception:
        logging.exception("خطأ في معالج أزرار حماية المحتوى: %s", action)
        await _safe_edit(msg, "⚠️ حدث خطأ غير متوقع. حاول مرة أخرى.", _back_kb("cg_menu"))


# ---------------------------------------------------------------------------
# الإدخال النصي (استثناءات/حدود/عتبات)
# ---------------------------------------------------------------------------
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


async def handle_private_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user_id = update.effective_user.id
    pending = _CG_PENDING.get(user_id)
    if not pending:
        return False
    store = get_store()
    gid = pending.get("gid")
    if gid is not None:
        allowed = False
        try:
            allowed = await _authorize_group(user_id, gid, context) and _has_permission(user_id, "manage_content_guard")
        except Exception:
            allowed = False
        if not allowed:
            clear_pending(user_id)
            return False
    before = store.settings(gid) if gid is not None else None
    ctx = store.use_chat(gid) if gid is not None else nullcontext()
    with ctx:
        handled = await _handle_private_input_impl(update, context)
        after = store.settings() if gid is not None else None
    if gid is not None and handled:
        await _audit_guard_change(context, user_id, gid, before, after)
    return handled


async def _handle_private_input_impl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user_id = update.effective_user.id
    pending = _CG_PENDING.get(user_id)
    if not pending:
        return False
    if not _is_admin(user_id):
        clear_pending(user_id)
        return False
    msg = update.message
    raw = (msg.text or "").strip()
    action = pending.get("action")
    store = get_store()

    if raw in ("إلغاء", "الغاء", "cancel", "/cancel"):
        clear_pending(user_id)
        await _safe_reply(msg, "تم الإلغاء.", _back_kb("cg_menu"))
        return True

    if action == "add_user":
        match = re.match(r"^(\d+)\s*(.*)$", raw.translate(_DIGITS))
        if not match:
            await _safe_reply(msg, "❌ أرسل معرّفاً رقمياً صحيحاً، أو «إلغاء».", _back_kb("cg_trusted"))
            return True
        uid = int(match.group(1))
        note = match.group(2).strip()
        store.add_exception(uid, note=note)
        clear_pending(user_id)
        await _safe_reply(
            msg,
            f"✅ تمت إضافة <code>{uid}</code> إلى الأعضاء الموثوقين.\n\n" + _trusted_text(store),
            _trusted_kb(),
        )
        return True

    if action == "add_domain":
        domain = eng.normalize_host(raw)
        _, status = store.add_trusted_domain(domain)
        if status != "ok":
            await _safe_reply(msg, "❌ نطاق غير صالح. مثال صحيح: <code>example.org</code>", _back_kb("cg_trusted"))
            return True
        clear_pending(user_id)
        await _safe_reply(
            msg,
            f"✅ تمت إضافة النطاق <code>{_h(domain)}</code>.\n\n" + _trusted_text(store),
            _trusted_kb(),
        )
        return True

    if action == "set_limit":
        key = pending.get("key")
        try:
            value = int(raw.translate(_DIGITS))
        except ValueError:
            await _safe_reply(msg, "❌ أرسل رقماً صحيحاً أو «إلغاء».", _back_kb("cg_advanced"))
            return True
        _, status = store.update_setting(key, value)
        if status != "ok":
            await _safe_reply(msg, "❌ القيمة خارج النطاق المسموح.", _back_kb("cg_advanced"))
            return True
        clear_pending(user_id)
        await _safe_reply(msg, "✅ تم حفظ الإعداد.\n\n" + _advanced_text(store), _advanced_kb(store))
        return True

    if action == "set_threshold":
        key = pending.get("key")
        try:
            value = float(raw.translate(_DIGITS).replace(",", "."))
            if value > 1 and value <= 100:
                value = value / 100.0
        except ValueError:
            await _safe_reply(msg, "❌ أرسل قيمة بين 0 و1، مثال: 0.80", _back_kb("cg_thresholds"))
            return True
        _, status = store.update_setting(key, value)
        if status != "ok":
            await _safe_reply(msg, "❌ القيمة خارج النطاق (0 – 1).", _back_kb("cg_thresholds"))
            return True
        clear_pending(user_id)
        await _safe_reply(msg, "✅ تم حفظ العتبة.\n\n" + _thresholds_text(store), _thresholds_kb())
        return True

    clear_pending(user_id)
    return False


__all__ = [
    "configure", "get_store", "clear_pending", "has_pending",
    "inspect_message", "callback", "handle_private_input",
]
