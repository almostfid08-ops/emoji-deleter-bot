# Group Callback Fix

## Root cause
`content_guard._callback_impl` used an over-escaped regular expression for group-scoped callback data. The pattern expected literal backslashes before `d` and `|`, so callbacks in the form `G-100...|cg_menu` were not parsed when the callback wrapper could not mutate `CallbackQuery.data`.

## Change
Corrected the parser to accept both `cg_<action>` and `G<chat_id>|cg_<action>`. No RBAC rules, group settings, moderation policy, or other features were changed.

## Validation
- Python syntax compilation for the main bot modules.
- Three focused parser tests: unscoped callback, group-scoped negative Telegram chat ID, and group-scoped action.
- No live Telegram/Render test was performed.
