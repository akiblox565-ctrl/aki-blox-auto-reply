# AKI BLOX Auto Reply

Gemini-powered YouTube comment reply service with Telegram controls.

## Features
- Reads comments on the connected YouTube channel.
- Drafts short replies in the viewer's language with Gemini.
- Replies at a conservative rate (maximum 3 per scan by default).
- Telegram commands: /status, /pause, /resume, /check, /id.
- Automatic replies start OFF.

## Render deployment
This repository includes render.yaml. Create a Render Web Service from this repository, using the Python runtime, build command `pip install -r requirements.txt`, and start command `gunicorn app:app --workers 1 --threads 4 --timeout 120`.

Set the variables listed in .env.example in Render Environment. Never commit API keys, bot tokens, OAuth secrets, or refresh tokens.

## YouTube OAuth setup
1. Deploy once to obtain the Render service URL.
2. Set `GOOGLE_REDIRECT_URI` to `https://YOUR-SERVICE.onrender.com/auth/callback`.
3. Add that exact URI to the Google OAuth Web Client's Authorized redirect URIs.
4. Open `https://YOUR-SERVICE.onrender.com/auth/start`, sign in to the Google account that owns the channel, and approve access.
5. Copy the refresh token shown once into Render as `YOUTUBE_REFRESH_TOKEN`. Never share it.
6. Restart/redeploy the service.

If the OAuth consent screen is in Testing mode, add the channel-owning Google account as a test user.

## Telegram setup
Open the bot and send `/id`. Put the returned numeric chat ID into Render as `TELEGRAM_ADMIN_ID`. Then use /status, /pause, /resume, and /check.

## Safety and limitations
- Automatic replies are OFF by default. Test with /check before enabling.
- Keep rate limits low; do not send repetitive or unsolicited replies.
- The SQLite duplicate-tracking file is on Render's ephemeral filesystem on the Free plan and may reset after restarts. The app also checks visible replies on comment threads, but a persistent database is recommended for long-term use.
- Render Free services may sleep. Free quotas and Gemini model availability/rate limits can change.
- YouTube API quota and Google OAuth testing/verification requirements apply.
