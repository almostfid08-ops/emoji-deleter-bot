V5 DEPLOYMENT NOTES

1) Upload the CONTENTS of this folder to the existing GitHub repository, replacing matching source files. Do not upload .env or any real secrets.
2) Keep the Render Start Command: python bot.py (or Procfile web: python bot.py).
3) Keep BOT_TOKEN and existing persistent-disk database path variables unchanged.
4) Set these Render Environment variables:
   CONTENT_GUARD_PROVIDER=openai
   OPENAI_API_KEY=<your secret key>
   OPENAI_MODERATION_MODEL=omni-moderation-latest
5) Keep the persistent disk attached and retain existing paths for bot_data.json, moderation_data.json, content_guard_data.json, and member_activity.json. tenant.py stores RBAC/audit/broadcast JSON alongside BOT_DATA_FILE.
6) Deploy latest commit and check Logs for the startup line showing OpenAI Omni Moderation available.
7) After migration, the owner must explicitly assign each legacy non-owner admin to the group Chat IDs they are allowed to manage. They are intentionally not given wildcard access.
8) Live API and Telegram moderation must be tested after deployment. Local tests do not prove a live API key, permissions, or Telegram behavior.
