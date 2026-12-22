# V5 OpenAI + Multi-tenant validation report

## Included implementation
- Preserves the supplied V4 multi-tenant bot, RBAC, audit, and broadcast implementation.
- Makes OpenAI `omni-moderation-latest` the sole media-classification provider.
- Uses `POST https://api.openai.com/v1/moderations` with image data URLs.
- Maps `sexual` to explicit-content score and `violence/graphic` to graphic-violence score.
- Keeps URL reputation checking separate (Google Safe Browsing / configured URL provider).
- Removes legacy-admin automatic wildcard group assignment; owners must explicitly assign each legacy admin's groups.

## Local checks performed
- `py_compile` passed for bot.py, tenant.py, moderation.py, moderation_engine.py, content_guard.py, content_guard_engine.py, content_guard_classifier.py.
- 4 focused OpenAI provider unit tests passed (provider selection, key status, image payload/model normalization, category-score mapping, missing-key handling).

## Not performed
- No live OpenAI API request was made because no API secret was supplied (and secrets must not be included in the archive).
- No live Telegram/Render deployment test was performed.
- The original V4 `tests/` directory was not among the uploaded files in this conversation, so the claimed 88-test suite could not be rerun here.

## Required Render environment
- `CONTENT_GUARD_PROVIDER=openai`
- `OPENAI_API_KEY=<secret set in Render Environment only>`
- `OPENAI_MODERATION_MODEL=omni-moderation-latest`
- Keep `BOT_TOKEN` and existing persistent-disk database paths unchanged.

## Migration note
Legacy non-owner admins are retained but start with no allowed groups. The owner must assign each admin's permitted group Chat IDs in the admin-management panel. This prevents legacy wildcard access from crossing group boundaries.
