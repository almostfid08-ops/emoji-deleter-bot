# -*- coding: utf-8 -*-
"""
واجهة ومعالجة الكلمات المحظورة داخل بوت تيليجرام:
  • لوحة إدارة كاملة (إضافة/تعديل/حذف/نقل/تفعيل/بحث/بدائل/إعدادات/إحصائيات/سجلات/تعارضات).
  • تنفيذ العقوبات: حظر فوري (A)، إنذار + كتم متدرج (B/C).
  • إشعارات خاصة لمشرفي البوت فقط (لا منشن لغير المصرّح لهم ولا كشف للمشرفين المخفيين).

يعتمد على moderation_engine.py (منطق الكشف والتخزين) وعلى واجهة البوت الأصلية
(تتم التهيئة عبر configure من bot.py).
"""
from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import os
import re
import time

from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import ContextTypes

import moderation_engine as eng

# ---------------------------------------------------------------------------
# التهيئة والحالة الوقتية
# ---------------------------------------------------------------------------
_STORE = None
_RUNTIME = {"load_bot_data": None, "save_bot_data": None}
_FW_PENDING = {}          # {user_id: {"action": ..., ...}} حالات انتظار إدخال نص من المشرف
_VIOLATION_LOCK = None    # قفل لضمان اتساق عدّادات المخالفات عند التزامن
_BG_TASKS = set()
_PAGE_SIZE = 8
_LOGS_PAGE_SIZE = 8
_PACK_CACHE = {"path": None, "mtime": None, "data": None}


def configure(load_bot_data, save_bot_data=None, store=None):
    """يُستدعى مرة واحدة من bot.py بعد تعريف load_data/save_data."""
    global _STORE, _VIOLATION_LOCK
    _RUNTIME["load_bot_data"] = load_bot_data
    _RUNTIME["save_bot_data"] = save_bot_data
    _STORE = store or eng.ModerationStore()
    _VIOLATION_LOCK = asyncio.Lock()
    _STORE.load()
    return _STORE


def get_store():
    global _STORE, _VIOLATION_LOCK
    if _STORE is None:
        configure(lambda: {"admins": []})
    if _VIOLATION_LOCK is None:
        _VIOLATION_LOCK = asyncio.Lock()
    return _STORE


def clear_pending(user_id=None):
    if user_id is None:
        _FW_PENDING.clear()
    else:
        _FW_PENDING.pop(user_id, None)


def has_pending(user_id) -> bool:
    return user_id in _FW_PENDING


def _load_bot_data():
    fn = _RUNTIME.get("load_bot_data")
    if fn is None:
        return {"admins": [], "groups": {}}
    try:
        return fn() or {"admins": [], "groups": {}}
    except Exception:
        logging.exception("تعذّر تحميل بيانات البوت من داخل وحدة الكلمات المحظورة")
        return {"admins": [], "groups": {}}


def _is_admin(user_id) -> bool:
    try:
        return int(user_id) in [int(x) for x in _load_bot_data().get("admins", [])]
    except Exception:
        return False


# ---------------------------------------------------------------------------
# أدوات مساعدة
# ---------------------------------------------------------------------------
def _h(value) -> str:
    return html_lib.escape(str(value if value is not None else ""))


def _mention(user_id, name) -> str:
    return f'<a href="tg://user?id={int(user_id)}">{_h(name or "عضو")}</a>'


def _truncate(text, limit):
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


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


async def _safe_edit(message, text, reply_markup=None):
    try:
        await message.edit_text(
            text, parse_mode="HTML", reply_markup=reply_markup,
            disable_web_page_preview=True
        )
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return
        try:
            await message.edit_text(text, reply_markup=reply_markup)
        except Exception:
            logging.exception("فشل تعديل رسالة لوحة الكلمات المحظورة")
    except Exception:
        logging.exception("فشل تعديل رسالة لوحة الكلمات المحظورة")


async def _safe_reply(message, text, reply_markup=None):
    try:
        await message.reply_text(
            text, parse_mode="HTML", reply_markup=reply_markup,
            disable_web_page_preview=True
        )
    except Exception:
        try:
            await message.reply_text(text, reply_markup=reply_markup)
        except Exception:
            logging.exception("فشل إرسال رد لوحة الكلمات المحظورة")


def _back_kb(target="fw_menu", label="🔙 رجوع"):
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
    start = page * size
    return items[start:start + size], page, total_pages


def _cat_label(cat):
    return f"{eng.CATEGORY_ICONS.get(cat, '')} {eng.CATEGORY_NAMES_AR.get(cat, cat)}"


def _status_icon(entry):
    return "🟢" if entry.get("enabled", True) else "🔴"


def _has_conflict(entry):
    return len(set(entry.get("supplied_categories", [entry.get("category")]))) > 1


def _guard_label(guard):
    return {
        "currency": "سياق اقتصادي/عملة (ريال)",
        "academic": "سياق أكاديمي (يُتجاوز عند وجود دليل دراسي واضح)",
    }.get(guard or "", "لا يوجد")


def _settings_text(store):
    s = store.load()["settings"]
    notify = "كل مخالفة" if s.get("notify_mode") == "all" else "المخالفات المتكررة فقط"
    return (
        "⚙️ <b>إعدادات العقوبات والإشعارات</b>\n\n"
        "🟡 <b>كلمات الإنذار (B):</b>\n"
        f"• عدد المخالفات قبل الكتم: <b>{s.get('b_limit')}</b>\n"
        f"• مدة الكتم المؤقت: <b>{s.get('b_mute_minutes')}</b> دقيقة\n\n"
        "⚽ <b>كلمات الرياضة/الخارج عن الموضوع (C):</b>\n"
        f"• عدد المخالفات قبل الكتم: <b>{s.get('c_limit')}</b>\n"
        f"• مدة الكتم المؤقت: <b>{s.get('c_mute_minutes')}</b> دقيقة\n\n"
        f"🔔 <b>إشعارات المشرفين (خاص):</b> {notify}\n\n"
        "ℹ️ عند بلوغ الحد يُكتم العضو مؤقتاً ثم تُعاد صلاحيته تلقائياً عند انتهاء المدة. "
        "العدّادات محفوظة في قاعدة البيانات ولا تُصفَّر بإعادة تشغيل البوت."
    )


def _settings_kb():
    s = get_store().load()["settings"]
    notify_label = "🔔 الإشعارات: كل مخالفة" if s.get("notify_mode") == "all" else "🔔 الإشعارات: المتكررة فقط"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🟡 حد الكتم (B): {s.get('b_limit')}", callback_data="fw_set_b_limit")],
        [InlineKeyboardButton(f"🟡 مدة الكتم (B): {s.get('b_mute_minutes')} دقيقة", callback_data="fw_set_b_mute")],
        [InlineKeyboardButton(f"⚽ حد الكتم (C): {s.get('c_limit')}", callback_data="fw_set_c_limit")],
        [InlineKeyboardButton(f"⚽ مدة الكتم (C): {s.get('c_mute_minutes')} دقيقة", callback_data="fw_set_c_mute")],
        [InlineKeyboardButton(notify_label, callback_data="fw_set_notify")],
        [InlineKeyboardButton("🔙 رجوع للوحة الكلمات", callback_data="fw_menu")],
    ])


def _dashboard_text(store):
    st = store.stats()
    lines = [
        "⛔ <b>مركز إدارة الكلمات المحظورة</b>",
        "",
        "نظام كشف عربي/لاتيني ذكي مع ثلاث فئات وعقوبات متدرجة:",
        f"🔴 <b>حظر فوري (A):</b> {st['by_category'].get(eng.CATEGORY_A, 0)} كلمة",
        f"🟡 <b>إنذار وعقوبات (B):</b> {st['by_category'].get(eng.CATEGORY_B, 0)} كلمة",
        f"⚽ <b>رياضة/خارج الموضوع (C):</b> {st['by_category'].get(eng.CATEGORY_C, 0)} كلمة",
        f"🟢 <b>المفعّل:</b> {sum(st['enabled_by_category'].values())} / {st['entries']}",
        "",
        f"📊 <b>إجمالي المخالفات المسجّلة:</b> {st['violations_total']}",
        f"🔇 <b>كتم مؤقت نشط الآن:</b> {st['active_mutes']}",
        f"📋 <b>سجل الإجراءات:</b> {st['logs']} عملية",
        "",
        "اختر القسم المطلوب من الأزرار أدناه. كل التغييرات تُحفظ فوراً وتُطبَّق دون إعادة تشغيل.",
    ]
    return "\n".join(lines)


def _dashboard_kb():
    rows = [
        [InlineKeyboardButton("🔴 كلمات الحظر الفوري", callback_data="fw_cat_A_0")],
        [InlineKeyboardButton("🟡 كلمات الإنذار والعقوبات", callback_data="fw_cat_B_0")],
        [InlineKeyboardButton("⚽ الرياضة والخارج عن الموضوع", callback_data="fw_cat_C_0")],
        [InlineKeyboardButton("➕ إضافة كلمة محظورة", callback_data="fw_add")],
        [InlineKeyboardButton("✏️ تعديل الكلمات", callback_data="fw_edit_list")],
        [InlineKeyboardButton("🗑 حذف الكلمات", callback_data="fw_del_list")],
        [InlineKeyboardButton("🔀 تغيير تصنيف كلمة", callback_data="fw_move_list")],
        [InlineKeyboardButton("🔎 بحث عن كلمة", callback_data="fw_search")],
        [InlineKeyboardButton("⚙️ إعدادات العقوبات", callback_data="fw_settings")],
        [InlineKeyboardButton("📊 إحصائيات المخالفات", callback_data="fw_stats")],
        [InlineKeyboardButton("📋 سجل الإجراءات الأخيرة", callback_data="fw_logs_0")],
        [InlineKeyboardButton("⚠️ التعارضات والتكرارات", callback_data="fw_conflicts")],
    ]
    pack = _load_pack()
    pack_state = get_store().load().get("pack", {})
    if pack and not pack_state.get("imported"):
        rows.append([InlineKeyboardButton(f"📦 الحزمة الرياضية المقترحة ({len(pack.get('terms', []))}) — بانتظار الاعتماد", callback_data="fw_pack")])
    rows.append([InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="main_menu")])
    return InlineKeyboardMarkup(rows)


def _category_chooser_kb(prefix, back="fw_menu"):
    def cb(cat):
        return f"cat_{cat}_0" if prefix == "cat" else f"{prefix}_{cat}"

    rows = [
        [InlineKeyboardButton("🔴 الحظر الفوري (A)", callback_data=f"fw_{cb('A')}")],
        [InlineKeyboardButton("🟡 الإنذار والعقوبات (B)", callback_data=f"fw_{cb('B')}")],
        [InlineKeyboardButton("⚽ الرياضة والخارج عن الموضوع (C)", callback_data=f"fw_{cb('C')}")],
        [InlineKeyboardButton("🔙 رجوع", callback_data=back)],
    ]
    return InlineKeyboardMarkup(rows)


def _list_mode(cat, mode):
    """يعيد (بادئة callback، نص الوصف). mode: cat | del | move"""
    if mode == "del":
        return f"del_list_{cat}", "وضع الحذف"
    if mode == "move":
        return f"move_list_{cat}", "وضع تغيير التصنيف"
    return f"cat_{cat}", "عرض الكلمات"


def _show_list(store, cat, page=0, mode="cat"):
    items = store.list_entries(category=cat)
    page_items, page, total_pages = _page_slice(items, page, _PAGE_SIZE)
    prefix, mode_label = _list_mode(cat, mode)
    title = _cat_label(cat)
    lines = [
        f"{eng.CATEGORY_ICONS.get(cat, '')} <b>{title}</b> — <i>{mode_label}</i>",
        "",
        f"📌 <b>العدد الكلي:</b> {len(items)}",
        "🟢 مفعّل   🔴 معطّل   ⚠️ تعارض تصنيف مورّد",
        "",
    ]
    if not page_items:
        lines.append("لا توجد كلمات في هذا التصنيف بعد.")
    else:
        start_idx = page * _PAGE_SIZE
        for i, e in enumerate(page_items, start_idx + 1):
            flags = " ⚠️" if _has_conflict(e) else ""
            variants = f" <i>(+{len(e.get('variants', []))} بديل)</i>" if e.get("variants") else ""
            lines.append(f"{i}. {_status_icon(e)} <code>{_h(e.get('term'))}</code>{variants}{flags}")
    if total_pages > 1:
        lines += ["", f"📄 الصفحة {page + 1} من {total_pages}"]

    rows = []
    for e in page_items:
        term = _h(_truncate(e.get("term", ""), 26))
        if mode == "del":
            rows.append([
                InlineKeyboardButton(f"🗑️ {term}", callback_data=f"fw_del_ask_{e['id']}"),
                InlineKeyboardButton(_status_icon(e), callback_data=f"fw_toggle_{e['id']}"),
            ])
        elif mode == "move":
            rows.append([InlineKeyboardButton(f"🔀 {term}  ({eng.CATEGORY_ICONS.get(e.get('category'), '')})", callback_data=f"fw_entry_{e['id']}")])
        else:
            rows.append([
                InlineKeyboardButton(f"✏️ {term}", callback_data=f"fw_entry_{e['id']}"),
                InlineKeyboardButton(_status_icon(e), callback_data=f"fw_toggle_{e['id']}"),
            ])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"fw_{prefix}_{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"fw_{prefix}_{page + 1}"))
    if nav:
        rows.append(nav)

    if mode == "del":
        rows.append([InlineKeyboardButton("🔙 اختيار تصنيف آخر", callback_data="fw_del_list")])
    elif mode == "move":
        rows.append([InlineKeyboardButton("🔙 اختيار تصنيف آخر", callback_data="fw_move_list")])
    else:
        rows.append([InlineKeyboardButton("➕ إضافة كلمة", callback_data="fw_add")])
    rows.append([InlineKeyboardButton("🏠 لوحة الكلمات", callback_data="fw_menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _detail_text(entry, notice=None):
    cat = entry.get("category")
    lines = []
    if notice:
        lines += [notice, ""]
    lines += [
        f"{eng.CATEGORY_ICONS.get(cat, '')} <b>{_h(entry.get('term'))}</b>",
        "",
        f"🆔 <b>المعرّف:</b> <code>{entry.get('id')}</code>",
        f"📂 <b>التصنيف الحالي:</b> {_cat_label(cat)}",
        f"الحالة: {_status_icon(entry)} {'مفعّلة' if entry.get('enabled', True) else 'معطّلة'}",
        f"🔤 <b>المفتاح المطبّع:</b> <code>{_h(eng.term_key(entry.get('term', '')))}</code>",
        f"🛡️ <b>ضابط السياق:</b> {_h(_guard_label(entry.get('guard')))}",
        f"📌 <b>التصنيفات المورّدة أصلاً:</b> {_h('، '.join(entry.get('supplied_categories', [cat])))}",
        f"📅 <b>أُنشئت:</b> {_h(entry.get('created_at', '-'))}",
        f"♻️ <b>آخر تعديل:</b> {_h(entry.get('updated_at', '-'))}",
        "",
    ]
    variants = entry.get("variants", [])
    if variants:
        lines.append(f"🧩 <b>الكلمات البديلة ({len(variants)}):</b>")
        for v in variants:
            lines.append(f"• <code>{_h(v)}</code>")
    else:
        lines.append("🧩 <b>الكلمات البديلة:</b> لا توجد")
    if _has_conflict(entry):
        lines += ["", "⚠️ <i>هذه الكلمة وردت في أكثر من تصنيف في القوائم المورّدة؛ طُبّقت أولوية A ثم B ثم C. يمكنك تغيير تصنيفها يدوياً.</i>"]
    return "\n".join(lines)


def _detail_kb(entry):
    eid = entry["id"]
    cat = entry.get("category")
    rows = [
        [
            InlineKeyboardButton("✏️ تعديل الكلمة", callback_data=f"fw_edit_{eid}"),
            InlineKeyboardButton("➕ إضافة بديل", callback_data=f"fw_var_add_{eid}"),
        ],
        [InlineKeyboardButton(
            "🔴 تعطيل الكلمة" if entry.get("enabled", True) else "🟢 تفعيل الكلمة",
            callback_data=f"fw_toggle_{eid}"
        )],
    ]
    variants = entry.get("variants", [])
    for idx, v in enumerate(variants):
        rows.append([InlineKeyboardButton(f"🗑️ حذف البديل: {_truncate(v, 28)}", callback_data=f"fw_var_del_{eid}_{idx}")])
    move_row = []
    for target in eng.CATEGORIES:
        if target != cat:
            move_row.append(InlineKeyboardButton(
                f"نقل إلى {eng.CATEGORY_ICONS.get(target, '')} {target}",
                callback_data=f"fw_move_{eid}_{target}"
            ))
    if move_row:
        rows.append(move_row)
    rows.append([InlineKeyboardButton("🗑️ حذف الكلمة نهائياً", callback_data=f"fw_del_ask_{eid}")])
    rows.append([
        InlineKeyboardButton("🔙 رجوع للقائمة", callback_data=f"fw_cat_{cat}_0"),
        InlineKeyboardButton("🏠 لوحة الكلمات", callback_data="fw_menu"),
    ])
    return InlineKeyboardMarkup(rows)


def _stats_text(store):
    st = store.stats()
    s = st["settings"]
    vc = st["violations_by_category"]
    return (
        "📊 <b>إحصائيات الكلمات المحظورة والمخالفات</b>\n\n"
        f"📚 <b>إجمالي الكلمات:</b> {st['entries']} (مفعّل: {sum(st['enabled_by_category'].values())})\n"
        f"🔴 A: {st['by_category'].get(eng.CATEGORY_A, 0)} (مفعّل {st['enabled_by_category'].get(eng.CATEGORY_A, 0)})\n"
        f"🟡 B: {st['by_category'].get(eng.CATEGORY_B, 0)} (مفعّل {st['enabled_by_category'].get(eng.CATEGORY_B, 0)})\n"
        f"⚽ C: {st['by_category'].get(eng.CATEGORY_C, 0)} (مفعّل {st['enabled_by_category'].get(eng.CATEGORY_C, 0)})\n\n"
        f"🚨 <b>إجمالي المخالفات:</b> {st['violations_total']}\n"
        f"• حظر فوري (A): {vc.get(eng.CATEGORY_A, 0)}\n"
        f"• إنذار/كتم (B): {vc.get(eng.CATEGORY_B, 0)}\n"
        f"• رياضة/خارج الموضوع (C): {vc.get(eng.CATEGORY_C, 0)}\n"
        f"👥 <b>الأعضاء أصحاب السوابق:</b> {st['tracked_users']}\n"
        f"🔇 <b>كتم مؤقت نشط الآن:</b> {st['active_mutes']}\n"
        f"📋 <b>عدد السجلات المحفوظة:</b> {st['logs']}\n\n"
        "⚙️ <b>الإعدادات الحالية:</b>\n"
        f"• B: الكتم بعد {s.get('b_limit')} مخالفة، لمدة {s.get('b_mute_minutes')} دقيقة.\n"
        f"• C: الكتم بعد {s.get('c_limit')} مخالفة، لمدة {s.get('c_mute_minutes')} دقيقة.\n"
        f"• الإشعارات: {'كل مخالفة' if s.get('notify_mode') == 'all' else 'المخالفات المتكررة فقط'}."
    )


def _log_line(log):
    cat = log.get("category", "")
    action = log.get("action_label") or log.get("action") or "-"
    user = log.get("full_name") or "عضو"
    uname = f" (@{log.get('username')})" if log.get("username") else ""
    return (
        f"{eng.CATEGORY_ICONS.get(cat, '•')} <b>{_h(log.get('detected', '-'))}</b> — {_h(action)}\n"
        f"   👤 {_h(user)}{_h(uname)} • 🆔 <code>{log.get('user_id', '-')}</code>\n"
        f"   👥 {_h(log.get('chat_name', '-'))} • 🕒 {_h(log.get('time', '-'))}"
    )


def _logs_page(store, page=0):
    logs = store.recent_logs(limit=eng.MAX_LOGS)
    page_logs, page, total_pages = _page_slice(logs, page, _LOGS_PAGE_SIZE)
    lines = ["📋 <b>سجل الإجراءات الأخيرة</b>", ""]
    if not page_logs:
        lines.append("لا توجد سجلات بعد.")
    else:
        for log in page_logs:
            lines.append(_log_line(log))
            lines.append("")
    if total_pages > 1:
        lines.append(f"📄 الصفحة {page + 1} من {total_pages}")
    rows = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ الأحدث", callback_data=f"fw_logs_{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("الأقدم ➡️", callback_data=f"fw_logs_{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🔙 رجوع للوحة الكلمات", callback_data="fw_menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _conflicts_text(store):
    info = store.find_duplicates_and_conflicts()
    imp_dups = info.get("import_duplicates", [])
    imp_conf = info.get("import_conflicts", [])
    dyn = info.get("dynamic_conflicts", [])
    lines = [
        "⚠️ <b>التعارضات والتكرارات في قوائم الكلمات</b>",
        "",
        f"🔁 <b>تكرارات داخل نفس التصنيف (استُوردت مرة واحدة):</b> {len(imp_dups)}",
        f"⚔️ <b>كلمات وردت في أكثر من تصنيف:</b> {len(imp_conf)}",
        f"🧭 <b>تعارضات حالية بعد التعديلات الإدارية:</b> {len(dyn)}",
        "",
    ]
    if dyn:
        lines.append("📌 <b>التعارضات الحالية:</b>")
        for c in dyn[:12]:
            state = "✅ عولجت إدارياً" if c.get("resolved") else "⚠️ مطبّق حسب الأولوية"
            lines.append(
                f"• <code>{_h(c.get('term'))}</code> — التصنيفات المورّدة: "
                f"{_h('، '.join(c.get('categories', [])))} — الحالي: {_h(c.get('chosen'))} ({state})"
            )
        if len(dyn) > 12:
            lines.append(f"… و {len(dyn) - 12} أخرى.")
        lines.append("")
    if imp_conf:
        lines.append("📜 <b>تعارضات الاستيراد الأولي (محفوظة كما وردت):</b>")
        for c in imp_conf[:12]:
            lines.append(
                f"• <code>{_h(c.get('term'))}</code> — {_h('، '.join(c.get('categories', [])))} "
                f"← طُبّق {_h(c.get('chosen'))}"
            )
        if len(imp_conf) > 12:
            lines.append(f"… و {len(imp_conf) - 12} أخرى.")
        lines.append("")
    if imp_dups:
        lines.append("🔁 <b>أمثلة على التكرارات:</b>")
        for d in imp_dups[:10]:
            lines.append(f"• <code>{_h(d.get('term'))}</code> ({_h(d.get('category'))})")
        if len(imp_dups) > 10:
            lines.append(f"… و {len(imp_dups) - 10} أخرى.")
        lines.append("")
    lines.append("ℹ️ لا تُحذف أي كلمة مورّدة بصمت؛ التعارضات محفوظة ويمكن حلّها بتغيير تصنيف الكلمة من قسم «تغيير تصنيف كلمة».")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# الحزمة الرياضية المقترحة (لا تُستورد إلا بموافقة المشرف)
# ---------------------------------------------------------------------------
def _pack_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "sports_starter_pack.json")


def _load_pack():
    path = _pack_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _PACK_CACHE["path"] == path and _PACK_CACHE["mtime"] == mtime and _PACK_CACHE["data"] is not None:
        return _PACK_CACHE["data"]
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("terms"), list):
            return None
    except Exception:
        logging.exception("تعذّر قراءة ملف الحزمة الرياضية المقترحة")
        return None
    _PACK_CACHE.update({"path": path, "mtime": mtime, "data": data})
    return data


def _pack_panel(store):
    pack = _load_pack()
    state = store.load().get("pack", {})
    if not pack:
        return "📦 <b>الحزمة الرياضية المقترحة</b>\n\nملف الحزمة غير موجود أو غير صالح.", _back_kb("fw_menu")
    terms = [t for t in pack.get("terms", []) if isinstance(t, str) and t.strip()]
    lines = [
        "📦 <b>الحزمة الرياضية المقترحة (Category C)</b>",
        "",
        "هذه قائمة إضافية مقترحة (لاعبون، أندية، منتخبات، مصطلحات كروية) لتوسيع تغطية "
        "قسم الرياضة والخارج عن الموضوع. <b>لم تُضف إلى قاعدة البيانات تلقائياً</b> التزاماً "
        "بعدم إدخال كلمات إضافية دون موافقتكم.",
        "",
        f"📌 <b>عدد المصطلحات المقترحة:</b> {len(terms)}",
        f"الحالة: {'✅ تم اعتمادها واستيرادها' if state.get('imported') else '⏳ بانتظار الاعتماد'}",
    ]
    if state.get("imported"):
        lines.append(f"📅 تاريخ الاستيراد: {_h(state.get('imported_at', '-'))}")
        lines.append(f"🧮 ما أُضيف فعلياً: {state.get('imported_count', 0)}")
    lines += [
        "",
        "عند الاعتماد ستُضاف المصطلحات غير الموجودة مسبقاً تحت التصنيف ⚽ C، وتُتخطّى "
        "المكررة مع عرض تقرير بذلك. يمكنك تعديل/تعطيل/حذف أي مصطلح بعد الاستيراد.",
    ]
    rows = []
    if not state.get("imported"):
        rows.append([InlineKeyboardButton("📥 اعتماد واستيراد الحزمة الآن", callback_data="fw_pack_import")])
    rows.append([InlineKeyboardButton("🔙 رجوع للوحة الكلمات", callback_data="fw_menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# الإشعارات الخاصة للمشرفين
# ---------------------------------------------------------------------------
async def _notify_admins(context, text, keyboard=None):
    data = _load_bot_data()
    for admin_id in data.get("admins", []):
        try:
            await context.bot.send_message(
                chat_id=int(admin_id),
                text=text,
                parse_mode="HTML",
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        except Exception:
            # مشرف لم يبدأ البوت/حظره: لا نوقف بقية الإشعارات
            pass


def _lift_action_keyboard(log):
    action = log.get("action")
    if action not in ("ban", "mute"):
        return None
    label = "♻️ إلغاء الحظر" if action == "ban" else "♻️ رفع الكتم"
    payload = f"fw_lift_{action}_{int(log['chat_id'])}_{int(log['user_id'])}"
    if len(payload.encode("utf-8")) > 64:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=payload)]])


async def _announce_release(context, chat_id, user_id, action, name=None):
    label = "حظرك" if action == "ban" else "الكتم عنك"
    text = (f"✅ تم إلغاء {label} عن {_mention(user_id, name or 'العضو')}.\n"
            "يرجى الالتزام بقوانين المجموعة وعدم تكرار المخالفة.")
    await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")


async def _group_admin_check(context, chat_id, user_id):
    try:
        member = await context.bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        return getattr(member, "status", None) in ("administrator", "creator", "owner")
    except Exception:
        return False


async def _lift_punishment_callback(query, context, action, chat_id, target_id):
    actor_id = query.from_user.id
    if not _is_admin(actor_id):
        await query.answer("هذه العملية لمشرفي البوت المصرّح لهم فقط.", show_alert=True)
        return
    if not await _group_admin_check(context, chat_id, actor_id):
        await query.answer("يجب أن تكون مشرفاً في هذه المجموعة أيضاً.", show_alert=True)
        return
    try:
        if action == "ban":
            await context.bot.unban_chat_member(chat_id=chat_id, user_id=target_id, only_if_banned=True)
        elif action == "mute":
            await context.bot.restrict_chat_member(
                chat_id=chat_id, user_id=target_id,
                permissions=ChatPermissions(can_send_messages=True),
            )
        else:
            await query.answer("إجراء غير معروف.", show_alert=True)
            return
        get_store().mark_manual_lift(chat_id, target_id, action)
        try:
            await _announce_release(context, chat_id, target_id, action)
        except Exception:
            logging.exception("تم رفع العقوبة لكن تعذر إرسال إشعار المجموعة")
        await query.answer("تم رفع العقوبة.", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
    except Exception as exc:
        logging.exception("تعذّر رفع العقوبة يدوياً")
        await query.answer("تعذّر رفع العقوبة. تحقق من صلاحيات البوت في المجموعة.", show_alert=True)


async def expiry_notice_loop(bot):
    """Notify groups once after Telegram's timed mute has expired."""
    while True:
        try:
            store = get_store()
            for item in store.expired_mutes_pending_notice():
                try:
                    await _announce_release(bot, item["chat_id"], item["user_id"], "mute")
                    store.mark_mute_expiry_notice_sent(item["chat_id"], item["user_id"], item["group"])
                except Exception:
                    logging.exception("تعذّر إرسال إشعار انتهاء الكتم للمجموعة %s", item["chat_id"])
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("خطأ في مهمة إشعارات انتهاء الكتم")
        await asyncio.sleep(20)


def _build_alert_html(log, category, *, delete_ok, punish_label, punish_ok, ban_attempted=False):
    username = f"@{_h(log['username'])}" if log.get("username") else "لا يوجد"
    if category == eng.CATEGORY_A:
        action_line = "🚫 حظر دائم من المجموعة" if log.get("action") == "ban" else "⚠️ تعذّر تطبيق الحظر (تم تسجيل المخالفة)"
    else:
        action_line = _h(log.get("action_label") or punish_label)
    if ban_attempted:
        confirm = f"حذف الرسالة: {'✅' if delete_ok else '❌'} • الحظر الدائم: {'✅ تأكيد من تيليجرام' if punish_ok else '❌ فشل/غير مؤكد'}"
    else:
        if log.get("action") == "mute":
            confirm = f"حذف الرسالة: {'✅' if delete_ok else '❌'} • الكتم المؤقت: {'✅ تأكيد من تيليجرام' if punish_ok else '❌ فشل/غير مؤكد'}"
        elif log.get("action") == "mute_failed":
            confirm = f"حذف الرسالة: {'✅' if delete_ok else '❌'} • الكتم المؤقت: ❌ فشل (صلاحيات البوت؟)"
        else:
            confirm = f"حذف الرسالة: {'✅' if delete_ok else '❌'} • الإنذار: ✅"
    lines = [
        "🚨 <b>تنبيه إشراف — مخالفة كلمات محظورة</b>",
        "",
        f"⚠️ <b>نوع المخالفة:</b> {_cat_label(category)}",
        "",
        f"👤 <b>الاسم الكامل:</b> {_mention(log['user_id'], log.get('full_name') or 'عضو')}",
        f"🔗 <b>اليوزر:</b> {username}",
        f"🆔 <b>معرّف المستخدم:</b> <code>{log['user_id']}</code>",
        f"👥 <b>المجموعة:</b> {_h(log.get('chat_name', '-'))}",
        f"🆔 <b>معرّف المجموعة:</b> <code>{log.get('chat_id', '-')}</code>",
        "",
        f"🚫 <b>الكلمة المكتشفة:</b> <code>{_h(log.get('detected', '-'))}</code>",
        f"🔤 <b>الصيغة المطبّعة للمطابقة:</b> <code>{_h(log.get('normalized', '-'))}</code>",
        "",
        "📩 <b>الرسالة الأصلية:</b>",
        _h(log.get("message", "-")),
        "",
        f"⚖️ <b>الإجراء المتخذ:</b> {action_line}",
        f"✅ <b>تأكيد التنفيذ:</b> {confirm}",
        f"📊 <b>عدد المخالفات:</b> {log.get('violation_count', '-')} / {log.get('limit', '-')} "
        f"(الإجمالي لهذا العضو: {log.get('total_violations', '-')})",
        f"📅 <b>الوقت:</b> {_h(log.get('time', '-'))}",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# تنفيذ العقوبات
# ---------------------------------------------------------------------------
async def _try_delete(msg):
    try:
        await msg.delete()
        return True
    except Exception:
        return False


async def _try_ban(context, chat_id, user_id):
    for attempt in range(2):
        try:
            await context.bot.ban_chat_member(chat_id=chat_id, user_id=user_id, revoke_messages=True)
            return True, ""
        except RetryAfter as e:
            wait = e.retry_after
            wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
            await asyncio.sleep(wait + 1)
        except Exception as e:
            return False, str(e)
    return False, "RetryAfter"


async def _try_mute(context, chat_id, user_id, minutes):
    for attempt in range(2):
        try:
            await context.bot.restrict_chat_member(
                chat_id=chat_id,
                user_id=user_id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=eng.mute_until_datetime(minutes),
            )
            return True, ""
        except RetryAfter as e:
            wait = e.retry_after
            wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
            await asyncio.sleep(wait + 1)
        except Exception as e:
            return False, str(e)
    return False, "RetryAfter"


async def _send_warning(context, chat_id, user_id, full_name, category, term, info, mute_failed=False):
    try:
        if info.get("muted"):
            reason = "موضوع رياضي/خارج عن الموضوع" if category == eng.CATEGORY_C else "كلمة محظورة"
            text = (
                f"🔇 عذراً {_mention(user_id, full_name)}، تم حذف رسالتك لاحتوائها على ({_h(reason)}).\n"
                f"🚫 الكلمة المكتشفة: <code>{_h(term)}</code>\n"
                f"⏱️ تم كتمك مؤقتاً لمدة <b>{info.get('minutes')}</b> دقيقة. ستعود صلاحيتك تلقائياً عند انتهاء المدة."
            )
        elif mute_failed:
            text = (
                f"⚠️ عذراً {_mention(user_id, full_name)}، تم حذف رسالتك لاحتوائها على كلمة محظورة "
                f"(<code>{_h(term)}</code>).\n"
                "تعذّر تطبيق الكتم التلقائي حالياً؛ سيتدخل مشرفو المجموعة."
            )
        else:
            reason = "موضوع رياضي/خارج عن الموضوع" if category == eng.CATEGORY_C else "كلمة محظورة"
            text = (
                f"⚠️ عذراً {_mention(user_id, full_name)}، يمنع استخدام ({_h(reason)}) في المجموعة.\n"
                f"🚫 الكلمة المكتشفة: <code>{_h(term)}</code>\n"
                f"📊 المخالفة <b>{info.get('active')}</b> من <b>{info.get('limit')}</b> — "
                f"عند بلوغ الحد سيتم كتمك تلقائياً لمدة {info.get('minutes')} دقيقة."
            )
        warn = await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
        _spawn(_delete_after(warn, 12 if info.get("muted") else 8))
    except Exception:
        logging.exception("تعذّر إرسال رسالة الإنذار للعضو")


def migrate_legacy_words(bot_data=None, save_bot_data=None):
    """
    ترحيل الكلمات المحظورة القديمة (bot_data.json: words العامة + words لكل مجموعة)
    إلى قاعدة النظام الجديد تحت التصنيف B. يُنفَّذ مرة واحدة فقط، والكلمات القديمة تبقى
    في bot_data.json للتوافق الخلفي دون أن تُفحص مرتين.
    """
    store = get_store()
    data = bot_data if isinstance(bot_data, dict) else _load_bot_data()
    collected = []
    for w in data.get("words", []) or []:
        if isinstance(w, str) and w.strip():
            collected.append(w.strip())
    group_settings = data.get("group_settings", {})
    if isinstance(group_settings, dict):
        for cfg in group_settings.values():
            if not isinstance(cfg, dict):
                continue
            for w in cfg.get("words", []) or []:
                if isinstance(w, str) and w.strip():
                    collected.append(w.strip())
    # إزالة التكرار مع الحفاظ على الترتيب
    unique = list(dict.fromkeys(collected))
    return store.migrate_legacy_words(unique)


async def open_dashboard(message):
    """يفتح لوحة الكلمات المحظورة في رسالة (يُستخدم أيضاً من زر «الكلمات المحظورة» القديم)."""
    store = get_store()
    await _safe_edit(message, _dashboard_text(store), _dashboard_kb())


async def enforce_message(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, first_name: str, cfg=None):
    """
    نقطة الدخول من فلتر المجموعات. تفحص نص الرسالة/التعليق وتطبّق العقوبة المناسبة.
    تعيد True إذا كانت الرسالة مخالفة (حُذفت/عولجت)، وFalse لتمريرها لبقية الفلاتر.
    """
    msg = getattr(update, "message", None)
    if not msg or not user_id:
        return False
    text = msg.text or msg.caption or ""
    if not text.strip():
        return False

    store = get_store()
    match = store.detect(text)
    if not match:
        return False

    category = match["category"]
    term = match.get("term") or match.get("matched_term") or "-"
    user = getattr(update, "effective_user", None)
    full_name = getattr(user, "full_name", None) or getattr(user, "first_name", None) or first_name or "عضو"
    username = getattr(user, "username", None)
    chat = getattr(update, "effective_chat", None)
    chat_name = getattr(chat, "title", None) or str(chat_id)
    original = _truncate(text, eng.MAX_MESSAGE_LOG)
    now_ts = time.time()
    time_str = eng.format_local(now_ts)

    # ================= A) حظر فوري =================
    if category == eng.CATEGORY_A:
        delete_ok = await _try_delete(msg)
        ban_ok, ban_error = await _try_ban(context, chat_id, user_id)
        info = store.register_violation(chat_id, user_id, eng.CATEGORY_A, mute_ok=False, now_ts=now_ts)
        log = {
            "ts": now_ts,
            "time": time_str,
            "chat_id": chat_id,
            "chat_name": chat_name,
            "user_id": user_id,
            "username": username,
            "full_name": full_name,
            "message": original,
            "detected": term,
            "normalized": match.get("key") or eng.term_key(term),
            "category": eng.CATEGORY_A,
            "violation_count": info.get("total", 1),
            "total_violations": info.get("total", 1),
            "limit": 0,
            "action": "ban" if ban_ok else "ban_failed",
            "action_label": "حظر دائم" if ban_ok else "تعذّر الحظر (تم تسجيل المخالفة)",
            "delete_ok": delete_ok,
            "punish_ok": ban_ok,
            "ban_error": _truncate(ban_error, 200),
        }
        try:
            store.add_log(log)
        except Exception:
            logging.exception("تعذّر حفظ سجل مخالفة الحظر الفوري")
        alert = _build_alert_html(
            log, eng.CATEGORY_A, delete_ok=delete_ok,
            punish_label="حظر دائم", punish_ok=ban_ok, ban_attempted=True
        )
        await _notify_admins(context, alert, _lift_action_keyboard(log) if ban_ok else None)
        return True

    # ================= B/C) حذف + إنذار + عقوبة متدرجة =================
    delete_ok = await _try_delete(msg)
    async with _VIOLATION_LOCK:
        preview = store.preview_violation(chat_id, user_id, category, now_ts=now_ts)
        mute_ok = False
        mute_error = ""
        if preview.get("should_mute"):
            mute_ok, mute_error = await _try_mute(context, chat_id, user_id, preview.get("minutes", 1))
        info = store.register_violation(chat_id, user_id, category, mute_ok=mute_ok, now_ts=now_ts)

    muted = bool(info.get("muted"))
    mute_failed = bool(preview.get("should_mute") and not mute_ok)
    if muted:
        action = "mute"
        action_label = f"حذف الرسالة + كتم مؤقت {info.get('minutes')} دقيقة"
    elif mute_failed:
        action = "mute_failed"
        action_label = "حذف الرسالة + إنذار (تعذّر الكتم التلقائي)"
    else:
        action = "warn"
        action_label = "حذف الرسالة + إنذار"

    log = {
        "ts": now_ts,
        "time": time_str,
        "chat_id": chat_id,
        "chat_name": chat_name,
        "user_id": user_id,
        "username": username,
        "full_name": full_name,
        "message": original,
        "detected": term,
        "normalized": match.get("key") or eng.term_key(term),
        "category": category,
        "violation_count": info.get("active", 0),
        "total_violations": info.get("total", 0),
        "limit": info.get("limit", 0),
        "action": action,
        "action_label": action_label,
        "delete_ok": delete_ok,
        "punish_ok": bool(muted),
        "mute_minutes": info.get("minutes", 0) if muted else 0,
        "mute_error": _truncate(mute_error, 200),
    }
    try:
        store.add_log(log)
    except Exception:
        logging.exception("تعذّر حفظ سجل المخالفة")

    await _send_warning(context, chat_id, user_id, full_name, category, term, info, mute_failed=mute_failed)

    notify_mode = info.get("notify_mode", "all")
    should_notify = (notify_mode == "all") or (info.get("total", 0) >= 2) or muted or mute_failed
    if should_notify:
        alert = _build_alert_html(
            log, category, delete_ok=delete_ok,
            punish_label=action_label, punish_ok=muted, ban_attempted=False
        )
        await _notify_admins(context, alert, _lift_action_keyboard(log) if muted else None)
    return True


# ---------------------------------------------------------------------------
# الإدخال النصي من المشرف (حالات الانتظار)
# ---------------------------------------------------------------------------
def _set_pending(user_id, action, **kwargs):
    _FW_PENDING[user_id] = {"action": action, **kwargs}


async def handle_private_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    يُستدعى من handle_private_message قبل الحالات الأصلية.
    يعيد True إذا استُهلكت الرسالة كإدخال للوحة الكلمات المحظورة.
    """
    user_id = update.effective_user.id
    pending = _FW_PENDING.get(user_id)
    if not pending:
        return False
    if not _is_admin(user_id):
        clear_pending(user_id)
        return False

    msg = update.message
    raw = (msg.text or "").strip()
    action = pending.get("action")
    store = get_store()

    if action == "add":
        category = pending.get("category")
        lines = [x.strip() for x in raw.splitlines() if x.strip()]
        if not lines:
            await _safe_reply(msg, "❌ أرسل كلمة واحدة على الأقل (سطر لكل كلمة/عبارة).", _back_kb("fw_menu"))
            return True
        report = store.add_entries_batch(lines, category, source="admin")
        clear_pending(user_id)
        added = report["added"]
        dups = report["duplicates"]
        invalid = report["invalid"]
        out = [
            f"✅ <b>نتيجة إضافة الكلمات إلى {_cat_label(category)}</b>",
            "",
            f"➕ <b>أُضيفت:</b> {len(added)}",
            f"🔁 <b>مكررة (تُخطّيت):</b> {len(dups)}",
            f"⚠️ <b>غير صالحة:</b> {len(invalid)}",
        ]
        if added:
            out += ["", "📌 <b>الكلمات المضافة:</b>"]
            out += [f"• <code>{_h(x)}</code>" for x in added[:25]]
            if len(added) > 25:
                out.append(f"… و {len(added) - 25} أخرى.")
        if dups:
            out += ["", "🔁 <b>أمثلة على المكرر:</b>"]
            for d in dups[:10]:
                ex = d.get("existing") or {}
                out.append(f"• <code>{_h(d.get('term'))}</code> — موجودة أصلاً: <code>{_h(ex.get('term', '-'))}</code>")
            if len(dups) > 10:
                out.append(f"… و {len(dups) - 10} أخرى.")
        if invalid:
            out += ["", "⚠️ <b>مرفوضة:</b> " + "، ".join(_h(x) for x in invalid[:10])]
        out += ["", "⚡ التغييرات مفعّلة فوراً دون إعادة تشغيل."]
        await _safe_reply(
            msg, "\n".join(out),
            InlineKeyboardMarkup([
                [InlineKeyboardButton(f"📂 عرض {_cat_label(category)}", callback_data=f"fw_cat_{category}_0")],
                [InlineKeyboardButton("🏠 لوحة الكلمات", callback_data="fw_menu")],
            ])
        )
        return True

    if action == "edit":
        entry_id = pending.get("id")
        new_term = raw.splitlines()[0].strip() if raw else ""
        if "\n" in raw:
            await _safe_reply(msg, "❌ أرسل كلمة/عبارة واحدة فقط في السطر (بدون أسطر متعددة).", _back_kb(f"fw_entry_{entry_id}"))
            return True
        entry, status, info = store.update_term(entry_id, new_term)
        if status == "ok":
            clear_pending(user_id)
            await _safe_reply(msg, _detail_text(entry, "✅ تم تعديل الكلمة بنجاح."), _detail_kb(entry))
        elif status == "duplicate":
            ex = (info or {}).get("term", "-")
            await _safe_reply(
                msg,
                f"⚠️ هذه الكلمة/الصيغة موجودة بالفعل ضمن: <code>{_h(ex)}</code>.\nأرسل صيغة أخرى أو اضغط رجوع للإلغاء.",
                _back_kb(f"fw_entry_{entry_id}")
            )
        elif status == "invalid_term":
            await _safe_reply(msg, "❌ كلمة غير صالحة. أرسل كلمة/عبارة تحتوي حروفاً أو أرقاماً (حتى 250 حرفاً).", _back_kb(f"fw_entry_{entry_id}"))
        else:
            clear_pending(user_id)
            await _safe_reply(msg, "⚠️ لم تعد الكلمة موجودة.", _back_kb("fw_menu"))
        return True

    if action == "add_variant":
        entry_id = pending.get("id")
        variant = raw.splitlines()[0].strip() if raw else ""
        if "\n" in raw:
            await _safe_reply(msg, "❌ أرسل صيغة بديلة واحدة فقط في السطر.", _back_kb(f"fw_entry_{entry_id}"))
            return True
        entry, status, info = store.add_variant(entry_id, variant)
        if status == "ok":
            clear_pending(user_id)
            await _safe_reply(msg, _detail_text(entry, "✅ تمت إضافة الصيغة البديلة."), _detail_kb(entry))
        elif status == "duplicate":
            ex = (info or {}).get("term", "-")
            await _safe_reply(
                msg,
                f"⚠️ هذه الصيغة موجودة بالفعل ضمن: <code>{_h(ex)}</code>.\nأرسل صيغة أخرى أو اضغط رجوع للإلغاء.",
                _back_kb(f"fw_entry_{entry_id}")
            )
        elif status == "invalid_term":
            await _safe_reply(msg, "❌ صيغة غير صالحة. أرسل كلمة/عبارة تحتوي حروفاً أو أرقاماً.", _back_kb(f"fw_entry_{entry_id}"))
        else:
            clear_pending(user_id)
            await _safe_reply(msg, "⚠️ لم تعد الكلمة موجودة.", _back_kb("fw_menu"))
        return True

    if action == "search":
        query = raw
        clear_pending(user_id)
        if not query:
            await _safe_reply(msg, "❌ أرسل كلمة للبحث عنها.", _back_kb("fw_menu"))
            return True
        results = store.list_entries(query=query)
        lines = [f"🔎 <b>نتائج البحث عن:</b> <code>{_h(query)}</code>", "", f"📌 <b>العدد:</b> {len(results)}", ""]
        rows = []
        if not results:
            lines.append("لا توجد نتائج مطابقة.")
        else:
            for e in results[:30]:
                flags = " ⚠️" if _has_conflict(e) else ""
                lines.append(
                    f"{eng.CATEGORY_ICONS.get(e.get('category'), '')} {_status_icon(e)} "
                    f"<code>{_h(e.get('term'))}</code>{flags} — <i>{_h(eng.CATEGORY_NAMES_AR.get(e.get('category'), ''))}</i>"
                )
                rows.append([InlineKeyboardButton(f"✏️ {_truncate(e.get('term', ''), 30)}", callback_data=f"fw_entry_{e['id']}")])
            if len(results) > 30:
                lines.append(f"… و {len(results) - 30} نتيجة أخرى (ضيّق البحث).")
        rows.append([InlineKeyboardButton("🔎 بحث جديد", callback_data="fw_search")])
        rows.append([InlineKeyboardButton("🏠 لوحة الكلمات", callback_data="fw_menu")])
        await _safe_reply(msg, "\n".join(lines), InlineKeyboardMarkup(rows))
        return True

    if action in ("set_b_limit", "set_c_limit", "set_b_mute", "set_c_mute"):
        key = {
            "set_b_limit": "b_limit", "set_c_limit": "c_limit",
            "set_b_mute": "b_mute_minutes", "set_c_mute": "c_mute_minutes",
        }[action]
        try:
            value = int(raw.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")))
        except ValueError:
            await _safe_reply(msg, "❌ أرسل رقماً صحيحاً موجباً، أو اضغط رجوع للإلغاء.", _back_kb("fw_settings"))
            return True
        updated, status = store.update_setting(key, value)
        if status != "ok":
            lo = eng.LIMIT_MIN if "limit" in key else eng.MUTE_MIN_MINUTES
            hi = eng.LIMIT_MAX if "limit" in key else eng.MUTE_MAX_MINUTES
            await _safe_reply(msg, f"❌ القيمة خارج النطاق المسموح ({lo} – {hi}). أرسل رقماً آخر.", _back_kb("fw_settings"))
            return True
        clear_pending(user_id)
        await _safe_reply(msg, "✅ تم حفظ الإعداد.\n\n" + _settings_text(store), _settings_kb())
        return True

    clear_pending(user_id)
    return False


# ---------------------------------------------------------------------------
# معالج أزرار لوحة الكلمات المحظورة (callback_data تبدأ بـ fw_)
# ---------------------------------------------------------------------------
async def moderation_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    user_id = query.from_user.id
    if not _is_admin(user_id):
        await query.answer("⛔ هذه اللوحة مخصصة لمشرفي البوت المصرّح لهم فقط.", show_alert=True)
        return

    clear_pending(user_id)
    store = get_store()
    action = (query.data or "")[3:]  # إزالة fw_
    msg = query.message

    lift_match = re.fullmatch(r"lift_(ban|mute)_(-?\d+)_(\d+)", action)
    if lift_match:
        await _lift_punishment_callback(
            query, context, lift_match.group(1), int(lift_match.group(2)), int(lift_match.group(3))
        )
        return

    await query.answer()
    try:
        if action == "menu":
            await _safe_edit(msg, _dashboard_text(store), _dashboard_kb())
            return

        # ---------- عرض قائمة تصنيف ----------
        m = re.match(r"^cat_([ABC])_(\d+)$", action)
        if m:
            text, kb = _show_list(store, m.group(1), int(m.group(2)), "cat")
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^del_list_([ABC])_(\d+)$", action)
        if m:
            text, kb = _show_list(store, m.group(1), int(m.group(2)), "del")
            await _safe_edit(msg, text, kb)
            return

        m = re.match(r"^move_list_([ABC])_(\d+)$", action)
        if m:
            text, kb = _show_list(store, m.group(1), int(m.group(2)), "move")
            await _safe_edit(msg, text, kb)
            return

        if action in ("edit_list", "del_list", "move_list"):
            titles = {
                "edit_list": ("✏️ <b>تعديل الكلمات</b>", "اختر التصنيف الذي تريد استعراض كلماته وتعديلها:", "cat"),
                "del_list": ("🗑 <b>حذف الكلمات</b>", "اختر التصنيف الذي تريد حذف كلمات منه:", "delcat"),
                "move_list": ("🔀 <b>تغيير تصنيف كلمة</b>", "اختر التصنيف الحالي للكلمة:", "movecat"),
            }
            title, desc, prefix = titles[action]
            await _safe_edit(msg, f"{title}\n\n{desc}", _category_chooser_kb(prefix))
            return

        m = re.match(r"^(delcat|movecat|addcat)_([ABC])$", action)
        if m:
            kind, cat = m.group(1), m.group(2)
            if kind == "addcat":
                _set_pending(user_id, "add", category=cat)
                await _safe_edit(
                    msg,
                    f"➕ <b>إضافة كلمة محظورة إلى {_cat_label(cat)}</b>\n\n"
                    "أرسل الآن الكلمة أو العبارة المطلوبة.\n"
                    "💡 يمكنك إرسال <b>عدة كلمات دفعة واحدة</b> (كلمة/عبارة في كل سطر) وسيتم استيرادها فوراً.\n\n"
                    "مثال:\n<code>كلمة أولى\nكلمة ثانية\nعبارة ممنوعة</code>\n\n"
                    "⚠️ لن تُقبل الكلمات المكررة أو الفارغة. اضغط رجوع للإلغاء.",
                    _back_kb("fw_menu")
                )
            elif kind == "delcat":
                text, kb = _show_list(store, cat, 0, "del")
                await _safe_edit(msg, text, kb)
            else:
                text, kb = _show_list(store, cat, 0, "move")
                await _safe_edit(msg, text, kb)
            return

        # ---------- إضافة ----------
        if action == "add":
            await _safe_edit(
                msg,
                "➕ <b>إضافة كلمة محظورة</b>\n\nاختر تصنيف الكلمة الجديدة:\n\n"
                "🔴 <b>A:</b> حظر فوري.\n🟡 <b>B:</b> حذف + إنذار + كتم متدرج.\n"
                "⚽ <b>C:</b> رياضة/خارج عن الموضوع (عقوبات متدرجة مستقلة).",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔴 الحظر الفوري (A)", callback_data="fw_addcat_A")],
                    [InlineKeyboardButton("🟡 الإنذار والعقوبات (B)", callback_data="fw_addcat_B")],
                    [InlineKeyboardButton("⚽ الرياضة والخارج عن الموضوع (C)", callback_data="fw_addcat_C")],
                    [InlineKeyboardButton("🔙 رجوع", callback_data="fw_menu")],
                ])
            )
            return

        # ---------- تفاصيل/تعديل/حذف/نقل ----------
        m = re.match(r"^entry_(\d+)$", action)
        if m:
            entry = store.get_entry(m.group(1))
            if not entry:
                await _safe_edit(msg, "⚠️ لم تعد هذه الكلمة موجودة.", _back_kb("fw_menu"))
                return
            await _safe_edit(msg, _detail_text(entry), _detail_kb(entry))
            return

        m = re.match(r"^toggle_(\d+)$", action)
        if m:
            entry = store.toggle_entry(m.group(1))
            if not entry:
                await _safe_edit(msg, "⚠️ لم تعد هذه الكلمة موجودة.", _back_kb("fw_menu"))
                return
            await _safe_edit(msg, _detail_text(entry, f"✅ تم {'تفعيل' if entry.get('enabled') else 'تعطيل'} الكلمة."), _detail_kb(entry))
            return

        m = re.match(r"^edit_(\d+)$", action)
        if m:
            entry = store.get_entry(m.group(1))
            if not entry:
                await _safe_edit(msg, "⚠️ لم تعد هذه الكلمة موجودة.", _back_kb("fw_menu"))
                return
            _set_pending(user_id, "edit", id=entry["id"])
            await _safe_edit(
                msg,
                f"✏️ <b>تعديل الكلمة:</b> <code>{_h(entry.get('term'))}</code>\n\n"
                "أرسل الآن الكلمة أو العبارة الجديدة (سطر واحد).\n"
                "💡 يمكنك أيضاً إضافة صيغ بديلة من صفحة الكلمة دون تغيير الأصل.",
                _back_kb(f"fw_entry_{entry['id']}")
            )
            return

        m = re.match(r"^var_add_(\d+)$", action)
        if m:
            entry = store.get_entry(m.group(1))
            if not entry:
                await _safe_edit(msg, "⚠️ لم تعد هذه الكلمة موجودة.", _back_kb("fw_menu"))
                return
            _set_pending(user_id, "add_variant", id=entry["id"])
            await _safe_edit(
                msg,
                f"➕ <b>إضافة صيغة بديلة للكلمة:</b> <code>{_h(entry.get('term'))}</code>\n\n"
                "أرسل الصيغة البديلة (مثال: صيغة شائعة أو خطأ إملائي متكرر). "
                "المحرّك يكتشف التمويه تلقائياً، لكن البدائل تزيد التغطية.",
                _back_kb(f"fw_entry_{entry['id']}")
            )
            return

        m = re.match(r"^var_del_(\d+)_(\d+)$", action)
        if m:
            removed, status = store.delete_variant(m.group(1), int(m.group(2)))
            entry = store.get_entry(m.group(1))
            if not entry:
                await _safe_edit(msg, "⚠️ لم تعد هذه الكلمة موجودة.", _back_kb("fw_menu"))
                return
            notice = f"✅ تم حذف الصيغة البديلة: <code>{_h(removed)}</code>." if status == "ok" else "⚠️ لم تعد الصيغة موجودة."
            await _safe_edit(msg, _detail_text(entry, notice), _detail_kb(entry))
            return

        m = re.match(r"^move_(\d+)_([ABC])$", action)
        if m:
            entry, status = store.set_category(m.group(1), m.group(2))
            if not entry:
                await _safe_edit(msg, "⚠️ لم تعد هذه الكلمة موجودة.", _back_kb("fw_menu"))
                return
            await _safe_edit(
                msg,
                _detail_text(entry, f"✅ تم نقل الكلمة إلى {_cat_label(m.group(2))}."),
                _detail_kb(entry)
            )
            return

        m = re.match(r"^del_ask_(\d+)$", action)
        if m:
            entry = store.get_entry(m.group(1))
            if not entry:
                await _safe_edit(msg, "⚠️ لم تعد هذه الكلمة موجودة.", _back_kb("fw_menu"))
                return
            await _safe_edit(
                msg,
                "⚠️ <b>تأكيد الحذف النهائي</b>\n\n"
                f"هل أنت متأكد من حذف الكلمة: <code>{_h(entry.get('term'))}</code> "
                f"من تصنيف {_cat_label(entry.get('category'))}؟\n\n"
                "لن تُحذف أي كلمة أخرى، ويمكنك إضافتها مجدداً لاحقاً.",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ نعم، احذف الكلمة", callback_data=f"fw_del_yes_{entry['id']}")],
                    [InlineKeyboardButton("❌ تراجع", callback_data=f"fw_entry_{entry['id']}")],
                ])
            )
            return

        m = re.match(r"^del_yes_(\d+)$", action)
        if m:
            entry = store.get_entry(m.group(1))
            if not entry:
                await _safe_edit(msg, "⚠️ لم تعد هذه الكلمة موجودة.", _back_kb("fw_menu"))
                return
            cat = entry.get("category")
            removed = store.delete_entry(entry["id"])
            if not removed:
                await _safe_edit(msg, "⚠️ لم تعد هذه الكلمة موجودة.", _back_kb("fw_menu"))
                return
            text, kb = _show_list(store, cat, 0, "cat")
            await _safe_edit(msg, f"✅ تم حذف الكلمة: <code>{_h(removed.get('term'))}</code>.\n\n" + text, kb)
            return

        # ---------- بحث ----------
        if action == "search":
            _set_pending(user_id, "search")
            await _safe_edit(
                msg,
                "🔎 <b>البحث عن كلمة محظورة</b>\n\nأرسل كلمة أو جزءاً من كلمة للبحث في جميع التصنيفات والبدائل.",
                _back_kb("fw_menu")
            )
            return

        # ---------- إعدادات ----------
        if action == "settings":
            await _safe_edit(msg, _settings_text(store), _settings_kb())
            return

        if action == "set_notify":
            current = store.load()["settings"].get("notify_mode", "all")
            store.update_setting("notify_mode", "repeat" if current == "all" else "all")
            await _safe_edit(msg, "✅ تم تحديث وضع الإشعارات.\n\n" + _settings_text(store), _settings_kb())
            return

        if action in ("set_b_limit", "set_c_limit", "set_b_mute", "set_c_mute"):
            prompts = {
                "set_b_limit": ("🟡 <b>حد الكتم لكلمات الإنذار (B)</b>", f"أرسل عدد المخالفات قبل الكتم ({eng.LIMIT_MIN}–{eng.LIMIT_MAX}):"),
                "set_c_limit": ("⚽ <b>حد الكتم لكلمات الرياضة (C)</b>", f"أرسل عدد المخالفات قبل الكتم ({eng.LIMIT_MIN}–{eng.LIMIT_MAX}):"),
                "set_b_mute": ("🟡 <b>مدة الكتم لكلمات الإنذار (B)</b>", f"أرسل المدة بالدقائق ({eng.MUTE_MIN_MINUTES}–{eng.MUTE_MAX_MINUTES}):"),
                "set_c_mute": ("⚽ <b>مدة الكتم لكلمات الرياضة (C)</b>", f"أرسل المدة بالدقائق ({eng.MUTE_MIN_MINUTES}–{eng.MUTE_MAX_MINUTES}):"),
            }
            title, desc = prompts[action]
            _set_pending(user_id, action)
            await _safe_edit(msg, f"{title}\n\n{desc}", _back_kb("fw_settings"))
            return

        # ---------- إحصائيات/سجلات/تعارضات/حزمة ----------
        if action == "stats":
            await _safe_edit(msg, _stats_text(store), _back_kb("fw_menu"))
            return

        m = re.match(r"^logs_(\d+)$", action)
        if m:
            text, kb = _logs_page(store, int(m.group(1)))
            await _safe_edit(msg, text, kb)
            return

        if action == "conflicts":
            await _safe_edit(msg, _conflicts_text(store), _back_kb("fw_menu"))
            return

        if action == "pack":
            text, kb = _pack_panel(store)
            await _safe_edit(msg, text, kb)
            return

        if action == "pack_import":
            pack = _load_pack()
            state = store.load().get("pack", {})
            if not pack:
                await _safe_edit(msg, "❌ ملف الحزمة الرياضية غير موجود أو غير صالح.", _back_kb("fw_menu"))
                return
            if state.get("imported"):
                text, kb = _pack_panel(store)
                await _safe_edit(msg, "ℹ️ تم اعتماد هذه الحزمة واستيرادها مسبقاً.\n\n" + text, kb)
                return
            report = store.import_suggested_pack(pack.get("terms", []))
            added = report["added"]
            dups = report["duplicates"]
            invalid = report["invalid"]
            lines = [
                "✅ <b>تم اعتماد الحزمة الرياضية المقترحة واستيرادها</b>",
                "",
                f"➕ <b>أُضيفت تحت التصنيف ⚽ C:</b> {len(added)}",
                f"🔁 <b>مكررة/موجودة مسبقاً (تُخطّيت):</b> {len(dups)}",
                f"⚠️ <b>غير صالحة:</b> {len(invalid)}",
            ]
            if added:
                lines += ["", "📌 <b>أمثلة:</b> " + "، ".join(_h(x) for x in added[:25])]
                if len(added) > 25:
                    lines.append(f"… و {len(added) - 25} أخرى.")
            if dups:
                lines += ["", "🔁 <b>أمثلة على المتخطّى:</b>"]
                for d in dups[:10]:
                    lines.append(f"• <code>{_h(d.get('term'))}</code> — موجودة ضمن <code>{_h(d.get('existing_term', '-'))}</code> ({_h(d.get('category', '-'))})")
                if len(dups) > 10:
                    lines.append(f"… و {len(dups) - 10} أخرى.")
            lines += ["", "⚡ جميع المصطلحات المضافة مفعّلة فوراً ويمكن إدارتها من قسم ⚽."]
            await _safe_edit(
                msg, "\n".join(lines),
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("⚽ عرض كلمات الرياضة", callback_data="fw_cat_C_0")],
                    [InlineKeyboardButton("🏠 لوحة الكلمات", callback_data="fw_menu")],
                ])
            )
            return

        # افتراضي
        await _safe_edit(msg, _dashboard_text(store), _dashboard_kb())
    except Exception:
        logging.exception("خطأ في معالج أزرار الكلمات المحظورة")
        try:
            await _safe_edit(msg, "⚠️ حدث خطأ غير متوقع أثناء تنفيذ العملية. حاول مرة أخرى.", _back_kb("fw_menu"))
        except Exception:
            pass


__all__ = [
    "configure", "get_store", "clear_pending", "has_pending", "migrate_legacy_words",
    "open_dashboard", "enforce_message", "handle_private_input", "moderation_callback",
    "expiry_notice_loop",
]
