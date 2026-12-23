# :crown: Kingshot Discord Bot

Kingshot Discord Bot that supports alliance management, event reminders and attendance tracking, gift code redemption, minister appointment planning and more. This bot is free, open source and self-hosted. It is specifically designed for [Kingshot](https://www.centurygames.com/games/kingshot/).

## 🚀 Getting Started

To get started with the bot, head over to the [wiki](https://github.com/kingshot-project/Kingshot-Discord-Bot/wiki) for instructions and other information.

If you have any issues with the bot, head over to the [common issues](https://github.com/kingshot-project/Kingshot-Discord-Bot/wiki/Getting-Help) page or join our [discord server](https://discord.gg/apYByj6K2m) for support.

## 🌐 Minister Scheduling Web Portal (optional)

The "Online Manage Portal" button under Minister Scheduling opens a small web page where admins can assign minister slots, including manually-typed names for members who aren't registered with the bot. It's disabled unless configured via environment variables:

| Variable | Required | Description |
|---|---|---|
| `PORTAL_ENABLED` | no | Set to `0` to disable the portal entirely. Defaults on. |
| `PORTAL_PORT` | no | Internal port the portal listens on. Defaults to `8090`. |
| `PORTAL_BASE_URL` | yes | Public URL admins reach the portal at, e.g. `https://portal.example.com`. Used to build the one-time links sent in Discord. |
| `PORTAL_SIGNING_SECRET` | yes | Random secret used to sign portal links/sessions. Generate one with `openssl rand -hex 32` and keep it stable across restarts. |

The portal binds to `127.0.0.1` in the provided `docker-compose.yml` — put a reverse proxy (nginx, Caddy, etc.) in front to terminate TLS on your domain and forward to it. If `PORTAL_BASE_URL`/`PORTAL_SIGNING_SECRET` aren't set, the portal simply doesn't start; every other bot feature works normally.

## 🤖 Auto Schedule (optional)

A separate schedule from Appointment, filled automatically: governors post free-text requests (in any language/format) in a configured channel, and the "Generate Schedule" button reads all of them, uses Google's Gemini API to extract each person's name/speedup amount/preferred time, then deterministically assigns everyone exactly one of the 48 daily slots (highest speedup amount gets first pick on contested slots).

| Variable | Required | Description |
|---|---|---|
| `GEMINI_API_KEY` | yes, for this feature only | A free API key from [Google AI Studio](https://aistudio.google.com/apikey). Without it, every other bot feature (including the Appointment schedule and the web portal) still works normally — only Generate Schedule will show an error until it's set. |

This is unrelated to a Claude subscription — Claude Pro doesn't grant API access, so this feature uses Gemini's free tier instead.

## 🔁 Alliance roster sync (optional)

**Manage Members → Sync from API** pulls an alliance's roster from [MightPulse](https://api.mightpulse.com/). It adds new members and updates names, Town Center levels, kingdoms and power. Members no longer in the roster are listed, and only removed if an admin confirms.

Open **Setup** there to enter the kingdom number, alliance tag and (global admins only) your MightPulse API key. After the first successful sync it repeats every 30 days and reports to the alliance's log channel, or to the bot owner by DM if none is set.

**Manage Members → Insights** uses the same key and only endpoints open to free keys: member power stats with growth (snapshotted by the monthly sync), troop tiers, members' placements in kingdom events, and a side-by-side comparison with another kingdom. Stats and troop updates cost one request per member.

Admins can also jump straight to these screens with `/members`, `/sync-members`, `/member-stats`, `/troop-tiers`, `/event-results`, `/scout` and `/appointments`.
