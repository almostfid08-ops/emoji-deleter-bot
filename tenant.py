# -*- coding: utf-8 -*-
"""
نظام تعدد المجموعات (Multi-Tenant) + الصلاحيات (RBAC) + سجل التعديلات + سجل الإذاعات.

ملفات مستقلة (JSON) بجانب ملف بيانات البوت:
    rbac_data.json          — المشرفون، أدوارهم، صلاحياتهم، والمجموعات المسموح لهم بها
    audit_log.json          — سجل تعديلات الإعدادات (للمالك فقط، غير قابل للحذف من المشرفين)
    broadcast_history.json  — سجل الإذاعات ومحتواها ونتائجها لإعادة الاستخدام

كل الكتابات ذرّية (كتابة لملف مؤقت ثم os.replace) ومحمية بقفل لمنع تضارب التعديلات المتزامنة.
لا توجد أي مفاتيح API أو رموز هنا.
"""
import copy
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime

# ---------------------------------------------------------------------------
# الأدوار والصلاحيات
# ---------------------------------------------------------------------------
ROLE_OWNER = "owner"
ROLE_ADMIN = "admin"
ROLE_MODERATOR = "moderator"

ROLE_LABELS = {
    ROLE_OWNER: "👑 المشرف الرئيسي (المالك)",
    ROLE_ADMIN: "🛡️ مشرف إدارة",
    ROLE_MODERATOR: "🔹 مشرف محدود",
}

# ترتيب العرض مهم في الواجهة
PERMISSIONS = {
    "manage_group_settings": "⚙️ تعديل إعدادات المجموعات (إشعارات/حماية/مخالفات)",
    "manage_filters": "🧹 إدارة الفلاتر (كلمات/روابط/ملصقات/إيموجي/مسح/تاغ/صامت/استغاثة)",
    "manage_content_guard": "🔞 إدارة حماية المحتوى الإباحي والعنيف",
    "manage_force_sub": "📢 إدارة الاشتراك الإجباري",
    "broadcast": "📣 استخدام نظام الإذاعة",
}

# صلاحيات المشرف الرئيسي ثابتة وكاملة دائماً
OWNER_PERMISSIONS = list(PERMISSIONS.keys()) + [
    "manage_admins", "manage_global_settings", "view_audit",
]

ROLE_DEFAULT_PERMISSIONS = {
    ROLE_OWNER: list(OWNER_PERMISSIONS),
    ROLE_ADMIN: [
        "manage_group_settings", "manage_filters", "manage_content_guard",
        "manage_force_sub", "broadcast",
    ],
    ROLE_MODERATOR: ["broadcast"],
}

# الصلاحيات التي لا يمكن منحها إلا للمالك
OWNER_ONLY_PERMISSIONS = {"manage_admins", "manage_global_settings", "view_audit"}

WILDCARD = "*"

# حد أقصى لعدد السجلات المحفوظة (حماية لحجم الملف على القرص الدائم)
MAX_AUDIT_ENTRIES = 5000
MAX_BROADCAST_ENTRIES = 300


def _now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _now_ts():
    return int(time.time())


def _atomic_write_json(path, payload):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        pass
    except Exception:
        # ملف تالف: نحتفظ بنسخة منه ولا نوقف البوت
        try:
            os.replace(path, path + ".corrupt." + str(int(time.time())))
        except Exception:
            pass
    return copy.deepcopy(default)


def _as_id(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class TenantManager:
    """مدير مركزي لصلاحيات المشرفين وسجل التعديلات وسجل الإذاعات."""

    def __init__(self, data_file="bot_data.json"):
        self._lock = threading.RLock()
        self._rbac_path = "rbac_data.json"
        self._audit_path = "audit_log.json"
        self._broadcast_path = "broadcast_history.json"
        self._rbac = None
        self._audit = None
        self._broadcast = None
        self._data_file = data_file

    # ------------------------------------------------------------------
    # الإعداد والمسارات
    # ------------------------------------------------------------------
    def configure(self, data_file):
        """يحدّد مجلد التخزين بجانب ملف بيانات البوت (Data File)."""
        with self._lock:
            if data_file and os.path.abspath(data_file) != os.path.abspath(self._data_file or ""):
                self._data_file = data_file
                directory = os.path.dirname(os.path.abspath(data_file)) or "."
                self._rbac_path = os.path.join(directory, "rbac_data.json")
                self._audit_path = os.path.join(directory, "audit_log.json")
                self._broadcast_path = os.path.join(directory, "broadcast_history.json")
                self._rbac = None
                self._audit = None
                self._broadcast = None

    @property
    def rbac_path(self):
        return self._rbac_path

    @property
    def audit_path(self):
        return self._audit_path

    @property
    def broadcast_path(self):
        return self._broadcast_path

    # ------------------------------------------------------------------
    # RBAC
    # ------------------------------------------------------------------
    def _new_rbac(self):
        return {
            "version": 1,
            "owners": [],
            "admins": {},
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }

    def _normalize_admin(self, uid, raw, role, added_by=None, name=None, username=None,
                         permissions=None, allowed_groups=None, added_at=None):
        raw = raw or {}
        role = role if role in ROLE_LABELS else ROLE_ADMIN
        if permissions is None and isinstance(raw.get("permissions"), list):
            permissions = raw.get("permissions")
        if allowed_groups is None and isinstance(raw.get("allowed_groups"), list):
            allowed_groups = raw.get("allowed_groups")
        if role == ROLE_OWNER:
            perms = list(OWNER_PERMISSIONS)
            groups = [WILDCARD]
        else:
            perms = [p for p in (permissions or []) if p in PERMISSIONS]
            if permissions is None:
                perms = list(ROLE_DEFAULT_PERMISSIONS.get(role, []))
            if allowed_groups is None:
                groups = []
            elif allowed_groups == WILDCARD or WILDCARD in allowed_groups:
                groups = [WILDCARD]
            else:
                groups = sorted({str(g) for g in allowed_groups if str(g).strip()})
        return {
            "id": uid,
            "name": name or raw.get("name") or f"مشرف {uid}",
            "username": username if username is not None else raw.get("username") or "",
            "role": role,
            "permissions": perms,
            "allowed_groups": groups,
            "added_at": added_at or raw.get("added_at") or _now_iso(),
            "added_by": added_by if added_by is not None else raw.get("added_by"),
            "updated_at": _now_iso(),
        }

    def _ensure_rbac_schema(self, db):
        db.setdefault("version", 1)
        db.setdefault("created_at", _now_iso())
        db.setdefault("updated_at", _now_iso())
        if not isinstance(db.get("admins"), dict):
            db["admins"] = {}
        owners = []
        for value in db.get("owners", []) or []:
            uid = _as_id(value)
            if uid is not None and uid not in owners:
                owners.append(uid)
        # أي مالك مسجل يُعدّ حسابه أيضاً ضمن admins بدور owner
        for uid in owners:
            entry = self._normalize_admin(uid, db["admins"].get(str(uid)), ROLE_OWNER, name=f"المالك {uid}")
            entry["added_at"] = (db["admins"].get(str(uid)) or {}).get("added_at") or entry["added_at"]
            db["admins"][str(uid)] = entry
        db["owners"] = owners
        # تنظيف الحسابات غير الصالحة
        cleaned = {}
        for key, raw in db["admins"].items():
            uid = _as_id(key)
            if uid is None or not isinstance(raw, dict):
                continue
            role = raw.get("role") if raw.get("role") in ROLE_LABELS else ROLE_ADMIN
            if uid in owners:
                role = ROLE_OWNER
            cleaned[str(uid)] = self._normalize_admin(uid, raw, role)
            if uid in owners:
                cleaned[str(uid)]["permissions"] = list(OWNER_PERMISSIONS)
                cleaned[str(uid)]["allowed_groups"] = [WILDCARD]
        db["admins"] = cleaned
        return db

    def load_rbac(self):
        with self._lock:
            if self._rbac is None:
                db = _read_json(self._rbac_path, self._new_rbac())
                self._rbac = self._ensure_rbac_schema(db)
            return self._rbac

    def save_rbac(self, db=None):
        with self._lock:
            if db is not None:
                self._rbac = self._ensure_rbac_schema(db)
            self._rbac["updated_at"] = _now_iso()
            _atomic_write_json(self._rbac_path, self._rbac)

    def ensure_initialized(self, bot_data, initial_owners=None):
        """
        الترحيل الآمن: المشرفون الرئيسيون (INITIAL_ADMINS) يصبحون مالكين.
        بقية المشرفين القدامى يحتفظون بدور admin وصلاحيات الإدارة، لكن لا تُمنح لهم
        أي مجموعة تلقائياً؛ على المالك إسناد مجموعاتهم صراحةً لمنع تسرب الصلاحيات
        بين مجموعات مختلفة. لا يُحذف أي مشرف من البيانات القديمة.
        """
        with self._lock:
            db = self.load_rbac()
            changed = False
            owners = list(db.get("owners", []))
            for value in (initial_owners or []):
                uid = _as_id(value)
                if uid is not None and uid not in owners:
                    owners.append(uid)
                    changed = True
            for value in (bot_data or {}).get("admins", []) or []:
                uid = _as_id(value)
                if uid is None:
                    continue
                if uid in owners:
                    if uid not in owners:
                        owners.append(uid)
                    continue
                if str(uid) not in db["admins"]:
                    db["admins"][str(uid)] = self._normalize_admin(
                        uid, None, ROLE_ADMIN, permissions=list(ROLE_DEFAULT_PERMISSIONS[ROLE_ADMIN]),
                        allowed_groups=[], added_by="legacy_migration",
                    )
                    changed = True
            if owners != db.get("owners"):
                db["owners"] = owners
                changed = True
            # ضمان وجود سجلات المالكين
            for uid in owners:
                if str(uid) not in db["admins"]:
                    db["admins"][str(uid)] = self._normalize_admin(uid, None, ROLE_OWNER, name=f"المالك {uid}")
                    changed = True
            if changed:
                self.save_rbac(db)
            return db

    def sync_legacy_admins(self, bot_data):
        """يزامن إضافات/حذوفات bot_data['admins'] مع RBAC دون المساس بالمالكين."""
        self.ensure_initialized(bot_data)
        with self._lock:
            db = self.load_rbac()
            legacy = {_as_id(x) for x in (bot_data or {}).get("admins", []) or []}
            legacy.discard(None)
            owners = set(db.get("owners", []))
            changed = False
            # أي مشرف قديم غير موجود في RBAC يُضاف دون مجموعات مسموحة تلقائياً؛
            # يجب على المالك تعيين مجموعاته صراحةً.
            for uid in legacy - owners:
                if str(uid) not in db["admins"]:
                    db["admins"][str(uid)] = self._normalize_admin(
                        uid, None, ROLE_ADMIN, permissions=list(ROLE_DEFAULT_PERMISSIONS[ROLE_ADMIN]),
                        allowed_groups=[], added_by="legacy_sync",
                    )
                    changed = True
            # المالك موجود دائماً
            for uid in owners:
                if uid not in legacy:
                    legacy.add(uid)
            if changed:
                self.save_rbac(db)
            return db

    def is_owner(self, user_id):
        uid = _as_id(user_id)
        return uid is not None and uid in self.load_rbac().get("owners", [])

    def is_admin(self, user_id):
        uid = _as_id(user_id)
        if uid is None:
            return False
        if uid in self.load_rbac().get("owners", []):
            return True
        return str(uid) in self.load_rbac().get("admins", {})

    def get_admin(self, user_id):
        uid = _as_id(user_id)
        if uid is None:
            return None
        db = self.load_rbac()
        entry = db["admins"].get(str(uid))
        if entry and uid in db.get("owners", []):
            entry = dict(entry)
            entry["role"] = ROLE_OWNER
            entry["permissions"] = list(OWNER_PERMISSIONS)
            entry["allowed_groups"] = [WILDCARD]
        return dict(entry) if entry else None

    def role(self, user_id):
        entry = self.get_admin(user_id)
        return entry["role"] if entry else None

    def list_admins(self):
        """كل الحسابات: المالكون أولاً ثم المشرفون."""
        db = self.load_rbac()
        owners = db.get("owners", [])
        result = []
        for uid in owners:
            entry = db["admins"].get(str(uid))
            if entry:
                e = dict(entry)
                e["role"] = ROLE_OWNER
                e["permissions"] = list(OWNER_PERMISSIONS)
                e["allowed_groups"] = [WILDCARD]
                result.append(e)
        for key, entry in db["admins"].items():
            uid = _as_id(key)
            if uid in owners:
                continue
            result.append(dict(entry))
        return result

    def add_admin(self, user_id, name="", username="", role=ROLE_ADMIN, permissions=None,
                  allowed_groups=None, added_by=None, bot_data=None):
        uid = _as_id(user_id)
        if uid is None:
            return None, "invalid_id"
        if role not in (ROLE_ADMIN, ROLE_MODERATOR):
            return None, "invalid_role"
        with self._lock:
            db = self.load_rbac()
            if str(uid) in db["admins"]:
                return None, "exists"
            entry = self._normalize_admin(
                uid, None, role, added_by=added_by, name=name or f"مشرف {uid}",
                username=username or "", permissions=permissions, allowed_groups=allowed_groups,
            )
            db["admins"][str(uid)] = entry
            self.save_rbac(db)
        if bot_data is not None and uid not in bot_data.setdefault("admins", []):
            bot_data["admins"].append(uid)
        return entry, "ok"

    def update_admin(self, user_id, bot_data=None, **fields):
        """تعديل اسم/دور/صلاحيات/مجموعات مشرف. المشرف الرئيسي محمي من التعديل."""
        uid = _as_id(user_id)
        if uid is None:
            return None, "invalid_id"
        with self._lock:
            db = self.load_rbac()
            if uid in db.get("owners", []):
                return None, "owner_protected"
            key = str(uid)
            if key not in db["admins"]:
                return None, "not_found"
            raw = dict(db["admins"][key])
            role = fields.get("role", raw.get("role", ROLE_ADMIN))
            if role not in (ROLE_ADMIN, ROLE_MODERATOR):
                return None, "invalid_role"
            perms = fields.get("permissions", raw.get("permissions"))
            perms = [p for p in (perms or []) if p in PERMISSIONS]
            groups = fields.get("allowed_groups", raw.get("allowed_groups"))
            entry = self._normalize_admin(
                uid, raw, role, added_by=raw.get("added_by"),
                name=fields.get("name", raw.get("name")),
                username=fields.get("username", raw.get("username")),
                permissions=perms, allowed_groups=groups, added_at=raw.get("added_at"),
            )
            db["admins"][key] = entry
            self.save_rbac(db)
        return dict(entry), "ok"

    def set_role(self, user_id, role, bot_data=None):
        if role == ROLE_OWNER:
            return None, "invalid_role"
        perms = list(ROLE_DEFAULT_PERMISSIONS.get(role, []))
        return self.update_admin(user_id, bot_data=bot_data, role=role, permissions=perms)

    def toggle_permission(self, user_id, permission, bot_data=None):
        if permission not in PERMISSIONS:
            return None, "invalid_permission"
        uid = _as_id(user_id)
        entry = self.get_admin(uid)
        if not entry:
            return None, "not_found"
        if entry["role"] == ROLE_OWNER:
            return None, "owner_protected"
        perms = list(entry.get("permissions", []))
        if permission in perms:
            perms.remove(permission)
        else:
            perms.append(permission)
        return self.update_admin(uid, bot_data=bot_data, permissions=perms)

    def set_allowed_groups(self, user_id, groups, bot_data=None):
        uid = _as_id(user_id)
        entry = self.get_admin(uid)
        if not entry:
            return None, "not_found"
        if entry["role"] == ROLE_OWNER:
            return None, "owner_protected"
        return self.update_admin(uid, bot_data=bot_data, allowed_groups=groups)

    def toggle_allowed_group(self, user_id, gid, bot_data=None):
        uid = _as_id(user_id)
        entry = self.get_admin(uid)
        if not entry:
            return None, "not_found"
        if entry["role"] == ROLE_OWNER:
            return None, "owner_protected"
        groups = list(entry.get("allowed_groups", []))
        if groups == [WILDCARD]:
            # التحويل من «كل المجموعات» إلى قائمة صريحة تبدأ بكل المجموعات الحالية ما عدا الملغى
            groups = []
        gid = str(gid)
        if gid in groups:
            groups.remove(gid)
        else:
            groups.append(gid)
        return self.update_admin(uid, bot_data=bot_data, allowed_groups=groups)

    def set_all_groups(self, user_id, enabled, bot_data=None):
        uid = _as_id(user_id)
        entry = self.get_admin(uid)
        if not entry:
            return None, "not_found"
        if entry["role"] == ROLE_OWNER:
            return None, "owner_protected"
        groups = [WILDCARD] if enabled else []
        return self.update_admin(uid, bot_data=bot_data, allowed_groups=groups)

    def remove_admin(self, user_id, bot_data=None):
        uid = _as_id(user_id)
        if uid is None:
            return False, "invalid_id"
        with self._lock:
            db = self.load_rbac()
            if uid in db.get("owners", []):
                return False, "owner_protected"
            key = str(uid)
            if key not in db["admins"]:
                return False, "not_found"
            db["admins"].pop(key, None)
            self.save_rbac(db)
        if bot_data is not None:
            try:
                bot_data.get("admins", []).remove(uid)
            except ValueError:
                pass
        # إزالة اشتراك الإشعارات إن وجد (اختياري وآمن — دون إنشاء قاعدة إن لم تكن مهيأة)
        try:
            import content_guard
            store = getattr(content_guard, "_STORE", None)
            if store is not None and store.is_admin_opted_in(uid):
                store.toggle_admin_opt_in(uid)
        except Exception:
            pass
        return True, "ok"

    # ------------------------------------------------------------------
    # فحص الصلاحيات
    # ------------------------------------------------------------------
    def has_permission(self, user_id, permission):
        entry = self.get_admin(user_id)
        if not entry:
            return False
        if entry["role"] == ROLE_OWNER:
            return True
        if permission in OWNER_ONLY_PERMISSIONS:
            return False
        return permission in entry.get("permissions", [])

    def allowed_groups(self, user_id):
        """
        مجموعة معرّفات المجموعات/القنوات المصرّح بها لهذا المشرف.
        None = كل المجموعات (المالك أو مشرف بصلاحية '*').
        """
        entry = self.get_admin(user_id)
        if not entry:
            return set()
        if entry["role"] == ROLE_OWNER:
            return None
        groups = entry.get("allowed_groups", [])
        if WILDCARD in groups:
            return None
        return {str(g) for g in groups}

    def is_group_granted(self, user_id, chat_id):
        allowed = self.allowed_groups(user_id)
        if allowed is None:
            return self.is_admin(user_id)
        return str(chat_id) in allowed

    # ------------------------------------------------------------------
    # سجل التعديلات (Audit Log) — للمالك فقط
    # ------------------------------------------------------------------
    def _new_audit(self):
        return {"version": 1, "entries": [], "next_id": 1}

    def load_audit(self):
        with self._lock:
            if self._audit is None:
                db = _read_json(self._audit_path, self._new_audit())
                db.setdefault("version", 1)
                if not isinstance(db.get("entries"), list):
                    db["entries"] = []
                db.setdefault("next_id", len(db["entries"]) + 1)
                self._audit = db
            return self._audit

    def record_audit(self, actor_id, actor_name, group_id, group_name, changes,
                     change_type="edit", extra=None):
        """
        يضيف سجلاً واحداً لكل تعديل (أو لكل مجموعة تغييرات) ويعيد قائمة السجلات المضافة.
        changes: قائمة من dict {field,label,old,new}
        """
        if not changes:
            return []
        added = []
        with self._lock:
            db = self.load_audit()
            now_iso = _now_iso()
            now_ts = _now_ts()
            for change in changes:
                entry = {
                    "id": int(db.get("next_id", 1)),
                    "ts": now_ts,
                    "time": now_iso,
                    "actor_id": _as_id(actor_id),
                    "actor_name": str(actor_name or "غير معروف"),
                    "group_id": str(group_id) if group_id is not None else None,
                    "group_name": str(group_name or (group_id if group_id is not None else "-")),
                    "change_type": change_type,
                    "field": change.get("field"),
                    "label": change.get("label") or change.get("field"),
                    "old": change.get("old"),
                    "new": change.get("new"),
                }
                if extra:
                    entry.update(extra)
                db["entries"].append(entry)
                db["next_id"] = entry["id"] + 1
                added.append(entry)
            if len(db["entries"]) > MAX_AUDIT_ENTRIES:
                db["entries"] = db["entries"][-MAX_AUDIT_ENTRIES:]
            _atomic_write_json(self._audit_path, db)
        return added

    def list_audit(self, limit=50):
        with self._lock:
            entries = list(self.load_audit().get("entries", []))
            return entries[-limit:] if limit else entries

    def format_audit_message(self, entry):
        """نص إشعار المالك عند تعديل الإعدادات."""
        actor = entry.get("actor_name") or "غير معروف"
        username = entry.get("actor_username") or ""
        if username:
            actor = f"{actor} (@{username.lstrip('@')})"
        old = entry.get("old")
        new = entry.get("new")
        def _fmt(v):
            if v is None:
                return "—"
            if isinstance(v, bool):
                return "مفعّل ✅" if v else "معطّل ⛔"
            if isinstance(v, (list, dict, tuple)):
                try:
                    s = json.dumps(v, ensure_ascii=False)
                except Exception:
                    s = str(v)
                return s if len(s) <= 400 else s[:400] + "…"
            s = str(v)
            return s if len(s) <= 400 else s[:400] + "…"
        lines = [
            "⚠️ تعديل جديد في إعدادات البوت",
            "",
            f"👤 المشرف: {actor}",
            f"🆔 ID: {entry.get('actor_id')}",
            f"👥 المجموعة: {entry.get('group_name')}",
            "",
            "⚙️ التعديل:",
            f"{entry.get('label') or entry.get('field')}",
            "",
            f"📌 الحالة السابقة: {_fmt(old)}",
            f"📌 الحالة الجديدة: {_fmt(new)}",
            "",
            f"🕒 الوقت: {entry.get('time')}",
        ]
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # سجل الإذاعات
    # ------------------------------------------------------------------
    def _new_broadcast_db(self):
        return {"version": 1, "next_id": 1, "history": []}

    def load_broadcasts(self):
        with self._lock:
            if self._broadcast is None:
                db = _read_json(self._broadcast_path, self._new_broadcast_db())
                db.setdefault("version", 1)
                if not isinstance(db.get("history"), list):
                    db["history"] = []
                db.setdefault("next_id", len(db["history"]) + 1)
                self._broadcast = db
            return self._broadcast

    def save_broadcast(self, entry):
        with self._lock:
            db = self.load_broadcasts()
            now_iso = _now_iso()
            rec = dict(entry or {})
            rec["id"] = int(db.get("next_id", 1))
            rec.setdefault("created_at", now_iso)
            rec.setdefault("ts", _now_ts())
            rec["updated_at"] = now_iso
            db["history"].append(rec)
            db["next_id"] = rec["id"] + 1
            if len(db["history"]) > MAX_BROADCAST_ENTRIES:
                db["history"] = db["history"][-MAX_BROADCAST_ENTRIES:]
            _atomic_write_json(self._broadcast_path, db)
            return dict(rec)

    def get_broadcast(self, hist_id):
        hid = _as_id(hist_id)
        with self._lock:
            for rec in reversed(self.load_broadcasts().get("history", [])):
                if _as_id(rec.get("id")) == hid:
                    return copy.deepcopy(rec)
            return None

    def update_broadcast(self, hist_id, **fields):
        hid = _as_id(hist_id)
        with self._lock:
            db = self.load_broadcasts()
            for rec in db.get("history", []):
                if _as_id(rec.get("id")) == hid:
                    rec.update(fields)
                    rec["updated_at"] = _now_iso()
                    _atomic_write_json(self._broadcast_path, db)
                    return dict(rec)
            return None

    def list_broadcasts(self, limit=20):
        with self._lock:
            hist = list(self.load_broadcasts().get("history", []))
            return hist[-limit:] if limit else hist


# نسخة واحدة مشتركة
manager = TenantManager()


def configure(data_file):
    manager.configure(data_file)


# ---------------------------------------------------------------------------
# فروق إعدادات المجموعة (لتسجيل كل تغيير في سجل التعديلات)
# ---------------------------------------------------------------------------
FIELD_LABELS = {
    "emojis": "الإيموجيات المحظورة",
    "words": "الكلمات المحظورة",
    "banned_links": "الروابط المحظورة",
    "block_all_links": "حظر جميع الروابط",
    "block_stickers": "حظر الملصقات",
    "block_animated_stickers": "حظر الملصقات المتحركة",
    "silent_mode.enabled": "الوضع الصامت",
    "silent_mode.start_time": "بدء الوضع الصامت",
    "silent_mode.end_time": "انتهاء الوضع الصامت",
    "silent_mode.until_timestamp": "مدة الوضع الصامت المؤقت",
    "silent_mode.custom_message": "رسالة الوضع الصامت",
    "rescue_mode.enabled": "نداء الاستغاثة",
    "rescue_mode.keyword": "كلمة نداء الاستغاثة",
    "rescue_mode.threshold": "عدد نداءات الاستغاثة",
    "rescue_mode.duration_minutes": "مدة الاستغاثة",
    "rescue_mode.message": "رسالة نداء الاستغاثة",
    "settings.clean_service": "حذف رسائل الخدمة",
    "settings.strikes_enabled": "نظام المخالفات",
    "settings.strikes_limit": "عدد المخالفات قبل الكتم",
    "settings.strikes_minutes": "مدة الكتم",
    "settings.block_whispers": "منع الهمسات",
    "settings.block_premium_stickers": "منع ملصقات الحسابات المميزة",
    "settings.notify_join_leave": "إشعارات الانضمام والمغادرة",
    "settings.group_welcome": "رسالة الترحيب بالمجموعة",
    "purge_commands": "أوامر مسح الرسائل",
    "allowed_inline_bots": "بوتات الإنلاين المسموحة",
    "tag_calls": "كلمات نداء التاغ",
    "tag_require_mention": "اشتراط منشن البوت للتاغ",
    "force_sub.enabled": "الاشتراك الإجباري",
    "settings.notify_enabled": "إشعارات حماية المحتوى",
    "settings.auto_ban": "الحظر التلقائي لحماية المحتوى",
    "settings.enabled": "تفعيل حماية المحتوى",
    "settings.sensitivity": "حساسية حماية المحتوى",
    "settings.review_policy": "سياسة مراجعة المحتوى",
    "settings.explicit_threshold": "عتبة المحتوى الإباحي",
    "settings.gore_threshold": "عتبة المحتوى العنيف",
    "settings.url_threshold": "عتبة الروابط",
    "settings.review_threshold": "عتبة المراجعة",
    "settings.scan_custom_emoji": "فحص الملصقات المخصصة",
    "settings.scan_documents": "فحص الملفات",
    "force_sub.enabled": "تفعيل الاشتراك الإجباري",
    "force_sub.channel_id": "قناة الاشتراك الإجباري",
    "force_sub.channel_title": "اسم قناة الاشتراك الإجباري",
    "force_sub.channel_username": "معرّف قناة الاشتراك الإجباري",
    "force_sub.invite_link": "رابط دعوة قناة الاشتراك الإجباري",
    "admin.name": "اسم المشرف",
    "admin.role": "دور المشرف",
    "admin.permissions": "صلاحيات المشرف",
    "admin.allowed_groups": "المجموعات المسموح بها للمشرف",
}


def _diff_values(old, new, prefix=""):
    import math
    changes = []
    if isinstance(old, dict) and isinstance(new, dict):
        keys = list(old.keys()) + [k for k in new.keys() if k not in old]
        for key in keys:
            path = f"{prefix}.{key}" if prefix else str(key)
            o = old.get(key)
            n = new.get(key)
            if isinstance(o, dict) and isinstance(n, dict):
                changes.extend(_diff_values(o, n, path))
            elif o != n:
                changes.append({"field": path, "label": FIELD_LABELS.get(path, path),
                                "old": copy.deepcopy(o), "new": copy.deepcopy(n)})
    elif old != new:
        changes.append({"field": prefix or "value",
                        "label": FIELD_LABELS.get(prefix, prefix or "value"),
                        "old": copy.deepcopy(old), "new": copy.deepcopy(new)})
    return changes


def diff_group_configs(old_cfg, new_cfg):
    """يعيد قائمة التغييرات بين نسختين من إعدادات مجموعة."""
    try:
        return _diff_values(old_cfg or {}, new_cfg or {})
    except Exception:
        return []
