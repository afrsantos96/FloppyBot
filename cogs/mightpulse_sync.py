"""Sync alliance members from the MightPulse API (https://api.mightpulse.com).

One roster request returns a whole alliance. A sync adds new members and updates
names, Town Center levels, kingdoms and power. Members missing from the roster
are only reported; an admin removes them from the sync panel.
"""

import asyncio
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote

import aiohttp
import discord
from discord.ext import commands, tasks

from . import alliance_power_changes
from .alliance import KINGDOM_CHECK_UNAVAILABLE, kingdom_lock_reason, resolve_alliance_kid
from .alliance_member_edit import apply_member_edit, enqueue_catchups, is_placeholder_name
from .alliance_member_operations import _member_action_log_embed, _post_alliance_log
from .bot_level_mapping import parse_furnace_level, parse_state
from .permission_handler import PermissionManager
from .pimp_my_bot import theme

logger = logging.getLogger('alliance')

API_BASE = "https://api.mightpulse.com/v1"
SETTINGS_DB = "db/settings.sqlite"
USERS_DB = "db/users.sqlite"
ALLIANCE_DB = "db/alliance.sqlite"

SYNC_EVERY = timedelta(days=30)
RETRY_AFTER_FAILURE = timedelta(days=1)
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=100)


class ApiError(Exception):
    """A sync that can't go ahead; the message is shown to the admin."""


# ── API ──────────────────────────────────────────────────────────────────

STATUS_MESSAGES = {
    202: "MightPulse is still looking this alliance up. Try again in a minute.",
    401: "MightPulse rejected the API key. Check it under Setup.",
    403: "Your MightPulse key isn't allowed to read this.",
    404: "MightPulse doesn't know this alliance. Check the kingdom number and the tag "
         "(tags are case-sensitive).",
    429: "MightPulse's rate limit is used up. Try again later.",
}


def roster_url(kid: int, tag: str) -> str:
    return f"{API_BASE}/alliances/{int(kid)}/{quote(tag, safe='')}?include=info,roster"


def _positive_int(value):
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def parse_roster(payload) -> tuple[list[dict], int | None]:
    """(members, expected member count) from a roster answer."""
    if not isinstance(payload, dict):
        raise ApiError("MightPulse sent an answer the bot couldn't read.")

    info = payload.get("alliance") if isinstance(payload.get("alliance"), dict) else {}
    roster = payload.get("roster")
    candidates = (
        payload.get("members"),
        roster,
        roster.get("members") if isinstance(roster, dict) else None,
        info.get("members"),
    )
    raw = next((c for c in candidates if isinstance(c, list)), None)
    if raw is None:
        logger.warning(f"MightPulse: no member list in answer, keys: {sorted(payload)}")
        raise ApiError("MightPulse's answer had no member list "
                          f"(it contained: {', '.join(sorted(payload))[:200]}).")

    members = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        fid = _positive_int(entry.get("governor_id")) or _positive_int(entry.get("fid"))
        if fid is None:
            continue
        level = entry.get("town_center_level")
        kid = entry.get("kid")
        members[fid] = {
            "fid": fid,
            "nickname": str(entry.get("nick_name") or "").strip() or None,
            "furnace_lv": parse_furnace_level(str(level)) if _positive_int(level) else None,
            "kid": parse_state(str(kid)) if _positive_int(kid) else None,
            "power": _positive_int(entry.get("power")),
        }
    # An empty roster would make every stored member look like they had left.
    if not members:
        raise ApiError("MightPulse returned an empty member list, so nothing was changed.")
    return list(members.values()), _positive_int(info.get("count"))


def _retry_delay(header) -> float:
    """Seconds to wait after a 429; the per-minute bucket never needs much over a minute."""
    try:
        return min(max(float(header), 1.0), 65.0)
    except (TypeError, ValueError):
        return 60.0


async def api_get(key: str, url: str, *, messages: dict | None = None,
                  accept: tuple = (200,), retries: int = 0):
    """GET a MightPulse URL and return its JSON; `retries` waits out rate limits."""
    headers = {"Accept": "application/json", "Authorization": f"Bearer {key}"}
    messages = {**STATUS_MESSAGES, **(messages or {})}
    for attempt in range(retries + 1):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, timeout=REQUEST_TIMEOUT) as response:
                    if response.status == 429 and attempt < retries:
                        delay = _retry_delay(response.headers.get("Retry-After"))
                    elif response.status not in accept:
                        raise ApiError(messages.get(
                            response.status, f"MightPulse answered with error {response.status}."))
                    else:
                        return await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            logger.warning(f"MightPulse request failed: {e}")
            raise ApiError("Couldn't reach MightPulse. Try again later.") from e
        await asyncio.sleep(delay)


async def fetch_roster(key: str, kid: int, tag: str) -> tuple[list[dict], int | None]:
    return parse_roster(await api_get(key, roster_url(kid, tag)))


# ── storage ──────────────────────────────────────────────────────────────

def _settings_db():
    conn = sqlite3.connect(SETTINGS_DB, timeout=30.0)
    conn.execute("CREATE TABLE IF NOT EXISTS mightpulse_config (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mightpulse_alliances ("
        "alliance_id INTEGER PRIMARY KEY, kid INTEGER NOT NULL, tag TEXT NOT NULL, "
        "last_sync TEXT, last_attempt TEXT)")
    return conn


def get_api_key() -> str:
    with closing(_settings_db()) as conn:
        row = conn.execute("SELECT value FROM mightpulse_config WHERE key = 'api_key'").fetchone()
    return row[0] if row else ""


def set_api_key(key: str) -> None:
    with closing(_settings_db()) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO mightpulse_config VALUES ('api_key', ?)", (key,))


def get_alliance_setup(alliance_id: int) -> dict | None:
    with closing(_settings_db()) as conn:
        row = conn.execute(
            "SELECT kid, tag, last_sync, last_attempt FROM mightpulse_alliances "
            "WHERE alliance_id = ?", (int(alliance_id),)).fetchone()
    return dict(zip(("kid", "tag", "last_sync", "last_attempt"), row)) if row else None


def set_alliance_setup(alliance_id: int, kid: int, tag: str) -> None:
    with closing(_settings_db()) as conn, conn:
        conn.execute(
            "INSERT INTO mightpulse_alliances (alliance_id, kid, tag) VALUES (?, ?, ?) "
            "ON CONFLICT(alliance_id) DO UPDATE SET kid = excluded.kid, tag = excluded.tag",
            (int(alliance_id), int(kid), tag))


def _mark(alliance_id: int, column: str, when: datetime) -> None:
    with closing(_settings_db()) as conn, conn:
        conn.execute(f"UPDATE mightpulse_alliances SET {column} = ? WHERE alliance_id = ?",
                     (when.isoformat(timespec="seconds"), int(alliance_id)))


def is_due(setup: dict, now: datetime) -> bool:
    """Monthly runs start counting from the first successful manual sync."""
    if not setup.get("last_sync"):
        return False
    if now - datetime.fromisoformat(setup["last_sync"]) < SYNC_EVERY:
        return False
    attempt = setup.get("last_attempt")
    return not attempt or now - datetime.fromisoformat(attempt) >= RETRY_AFTER_FAILURE


def due_alliances(now: datetime) -> list[int]:
    with closing(_settings_db()) as conn:
        ids = [r[0] for r in conn.execute("SELECT alliance_id FROM mightpulse_alliances")]
    return [aid for aid in ids if is_due(get_alliance_setup(aid), now)]


def alliance_name(alliance_id: int) -> str | None:
    with closing(sqlite3.connect(ALLIANCE_DB, timeout=30.0)) as conn:
        row = conn.execute("SELECT name FROM alliance_list WHERE alliance_id = ?",
                           (int(alliance_id),)).fetchone()
    return row[0] if row else None


def home_kingdom(alliance_id: int) -> int | None:
    with closing(sqlite3.connect(ALLIANCE_DB, timeout=30.0)) as conn:
        row = conn.execute("SELECT kid FROM alliance_list WHERE alliance_id = ?",
                           (int(alliance_id),)).fetchone()
    return row[0] if row else None


# ── applying a roster ────────────────────────────────────────────────────

@dataclass
class SyncResult:
    added: list = field(default_factory=list)      # (fid, name)
    updated: list = field(default_factory=list)    # (fid, name)
    unchanged: int = 0
    missing: list = field(default_factory=list)    # {'fid', 'nickname'}
    elsewhere: list = field(default_factory=list)  # (fid, name, other alliance name)
    rejected: list = field(default_factory=list)   # (fid, name), kingdom lock
    catchup_fids: list = field(default_factory=list)
    roster_size: int = 0
    partial: bool = False


def _save_power(conn, fid: int, old, new, when: str) -> None:
    conn.execute("UPDATE users SET power = ?, power_updated_at = ? WHERE fid = ?",
                 (new, when, fid))
    conn.commit()
    alliance_power_changes.record_change(fid, "power", old, new, when)


def apply_roster(alliance_id: int, members: list[dict], expected: int | None = None) -> SyncResult:
    ok, locked_kid = resolve_alliance_kid(alliance_id)
    if not ok:
        raise ApiError(KINGDOM_CHECK_UNAVAILABLE)

    result = SyncResult(roster_size=len(members),
                        partial=expected is not None and len(members) < expected)
    now = datetime.now().isoformat(timespec="seconds")
    alliance = str(alliance_id)

    with closing(sqlite3.connect(USERS_DB, timeout=30.0)) as conn:
        for member in members:
            fid = member["fid"]
            name = member["nickname"]
            row = conn.execute(
                "SELECT nickname, alliance, power FROM users WHERE fid = ?", (fid,)).fetchone()

            if row and str(row[1]) != alliance:
                other = alliance_name(row[1]) if str(row[1] or "").isdigit() else None
                if other:
                    result.elsewhere.append((fid, name or row[0], other))
                    continue
                # Its alliance was deleted; drop the stale row and add it afresh.
                conn.execute("DELETE FROM users WHERE fid = ?", (fid,))
                conn.commit()
                row = None

            if row is None:
                name = name or f"Player {fid}"
                if kingdom_lock_reason(locked_kid, member["kid"]):
                    result.rejected.append((fid, name))
                    continue
                conn.execute(
                    "INSERT INTO users (fid, nickname, furnace_lv, kid, stove_lv_content, "
                    "alliance, power, power_updated_at) VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
                    (fid, name, member["furnace_lv"] or 0, member["kid"], alliance,
                     member["power"], now if member["power"] else None))
                conn.commit()
                result.added.append((fid, name))
                result.catchup_fids.append(fid)
                continue

            old_name, _, old_power = row
            changed = apply_member_edit(
                fid, nickname=name, furnace_lv=member["furnace_lv"],
                kid=member["kid"], alliance_id=alliance_id)
            if member["power"] and member["power"] != old_power:
                _save_power(conn, fid, old_power, member["power"], now)
                changed.append("power")
            if "state" in changed:
                result.catchup_fids.append(fid)
            if changed:
                result.updated.append((fid, name or old_name))
            else:
                result.unchanged += 1

        in_roster = {m["fid"] for m in members}
        result.missing = [
            {"fid": fid, "nickname": nick or ""}
            for fid, nick in conn.execute(
                "SELECT fid, nickname FROM users WHERE alliance = ? "
                "ORDER BY nickname COLLATE NOCASE", (alliance,))
            if fid not in in_roster
        ]
    return result


def remove_members(alliance_id: int, fids: list[int]) -> int:
    with closing(sqlite3.connect(USERS_DB, timeout=30.0)) as conn, conn:
        marks = ",".join("?" * len(fids))
        return conn.execute(f"DELETE FROM users WHERE alliance = ? AND fid IN ({marks})",
                            (str(alliance_id), *fids)).rowcount


def _names(entries, limit: int = 600) -> str:
    """Comma list of names that stays well inside an embed."""
    shown, used = [], 0
    for index, text in enumerate(entries):
        if used + len(text) > limit:
            return f"{', '.join(shown)} and {len(entries) - index} more"
        shown.append(text)
        used += len(text) + 2
    return ", ".join(shown)


def _member_label(fid, name) -> str:
    return f"`{fid}`" if not name or is_placeholder_name(name, fid) else discord.utils.escape_markdown(name)


def report_embed(name: str, result: SyncResult) -> discord.Embed:
    lines = [f"**{result.roster_size}** members in the MightPulse roster.", ""]
    lines.append(f"{theme.addIcon} **Added:** {len(result.added)}")
    if result.added:
        lines.append(_names([_member_label(*m) for m in result.added]))
    lines.append(f"{theme.verifiedIcon} **Updated:** {len(result.updated)}")
    lines.append(f"{theme.infoIcon} **Unchanged:** {result.unchanged}")
    if result.missing:
        lines.append(f"\n{theme.warnIcon} **No longer in the roster ({len(result.missing)}):**")
        lines.append(_names([_member_label(m['fid'], m['nickname']) for m in result.missing]))
    if result.elsewhere:
        lines.append(f"\n{theme.warnIcon} **Listed under another alliance, not moved "
                     f"({len(result.elsewhere)}):**")
        lines.append(_names([f"{_member_label(f, n)} ({other})"
                             for f, n, other in result.elsewhere]))
    if result.rejected:
        lines.append(f"\n{theme.deniedIcon} **Not added, outside the locked kingdom "
                     f"({len(result.rejected)}):**")
        lines.append(_names([_member_label(*m) for m in result.rejected]))
    if result.partial:
        lines.append(f"\n{theme.warnIcon} The roster looked incomplete, so removing is turned off.")
    return discord.Embed(title=f"{theme.retryIcon} Sync: {name}",
                         description="\n".join(lines)[:4096], color=theme.emColor1)


# ── panel ────────────────────────────────────────────────────────────────

class SetupModal(discord.ui.Modal):
    def __init__(self, panel: "SyncPanelView", is_global: bool):
        super().__init__(title="MightPulse Setup")
        self.panel = panel
        setup = get_alliance_setup(panel.alliance_id) or {}
        kid = setup.get("kid") or home_kingdom(panel.alliance_id)
        self.kid_input = discord.ui.TextInput(
            label="Kingdom number", placeholder="e.g. 911",
            default=str(kid) if kid else None, max_length=5)
        self.tag_input = discord.ui.TextInput(
            label="Alliance tag (case-sensitive)", placeholder="The short tag shown in game",
            default=setup.get("tag"), max_length=10)
        self.add_item(self.kid_input)
        self.add_item(self.tag_input)
        self.key_input = None
        if is_global:
            self.key_input = discord.ui.TextInput(
                label="API key (shared by all alliances)", required=False, max_length=200,
                placeholder="Leave empty to keep the saved key" if get_api_key()
                else "Starts with kss_")
            self.add_item(self.key_input)

    async def on_submit(self, interaction: discord.Interaction):
        kid = parse_state(self.kid_input.value.strip())
        tag = self.tag_input.value.strip().strip("[]")
        if kid is None or not tag:
            await interaction.response.send_message(
                f"{theme.deniedIcon} Enter a kingdom number (digits only) and the alliance tag.",
                ephemeral=True)
            return
        await asyncio.to_thread(set_alliance_setup, self.panel.alliance_id, kid, tag)
        if self.key_input is not None and self.key_input.value.strip():
            await asyncio.to_thread(set_api_key, self.key_input.value.strip())
        self.panel.build()
        await interaction.response.edit_message(embed=self.panel.embed(), view=self.panel)


class SyncPanelView(discord.ui.View):
    """Ephemeral panel opened from Manage Members."""

    def __init__(self, members_view):
        super().__init__(timeout=900)
        self.members_view = members_view
        self.alliance_id = int(members_view.alliance_id)
        self.name = members_view.alliance_name
        self.missing: list = []
        self.build()

    def build(self):
        self.clear_items()
        ready = bool(get_api_key() and get_alliance_setup(self.alliance_id))
        sync_btn = discord.ui.Button(label="Sync Now", emoji=theme.retryIcon,
                                     style=discord.ButtonStyle.success, disabled=not ready)
        sync_btn.callback = self._on_sync
        self.add_item(sync_btn)
        setup_btn = discord.ui.Button(label="Setup", emoji=theme.settingsIcon,
                                      style=discord.ButtonStyle.secondary)
        setup_btn.callback = self._on_setup
        self.add_item(setup_btn)
        if self.missing:
            remove_btn = discord.ui.Button(
                label=f"Remove {len(self.missing)} Missing", emoji=theme.minusIcon,
                style=discord.ButtonStyle.danger)
            remove_btn.callback = self._on_remove
            self.add_item(remove_btn)

    def embed(self) -> discord.Embed:
        setup = get_alliance_setup(self.alliance_id)
        last = setup.get("last_sync") if setup else None
        lines = [
            "Adds new members and updates names, Town Center levels, kingdoms and power "
            "from MightPulse. After the first sync it also runs once a month.",
            "",
            f"**Kingdom:** {setup['kid'] if setup else 'not set'}",
            f"**Alliance tag:** {setup['tag'] if setup else 'not set'}",
            f"**API key:** {'saved' if get_api_key() else 'not set (a global admin adds it in Setup)'}",
            f"**Last sync:** {last.replace('T', ' ') if last else 'never'}",
        ]
        return discord.Embed(title=f"{theme.retryIcon} Sync from API: {self.name}",
                             description="\n".join(lines), color=theme.emColor1)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.members_view.author_id

    async def _on_setup(self, interaction: discord.Interaction):
        _, is_global = PermissionManager.is_admin(interaction.user.id)
        await interaction.response.send_modal(SetupModal(self, is_global))

    async def _on_sync(self, interaction: discord.Interaction):
        await interaction.response.defer()
        cog = self.members_view.cog.bot.get_cog("MightPulseSync")
        try:
            result = await cog.sync_alliance(self.alliance_id)
        except ApiError as e:
            await interaction.followup.send(f"{theme.deniedIcon} {e}", ephemeral=True)
            return
        self.missing = [] if result.partial else result.missing
        self.build()
        await interaction.edit_original_response(
            embed=report_embed(self.name, result), view=self)
        if result.added or result.updated:
            await _post_alliance_log(self.members_view.cog.bot, self.alliance_id,
                                     report_embed(self.name, result))
        await self.members_view.reload_all()

    async def _on_remove(self, interaction: discord.Interaction):
        confirm = discord.ui.View(timeout=120)
        yes = discord.ui.Button(label=f"Yes, remove {len(self.missing)}",
                                style=discord.ButtonStyle.danger)
        yes.callback = self._on_remove_confirmed
        no = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        no.callback = self._on_remove_cancelled
        confirm.add_item(yes)
        confirm.add_item(no)
        confirm.interaction_check = self.interaction_check
        await interaction.response.edit_message(
            embed=discord.Embed(
                title=f"{theme.warnIcon} Remove these members from {self.name}?",
                description=_names([_member_label(m['fid'], m['nickname']) for m in self.missing],
                                   limit=3500),
                color=theme.emColor2),
            view=confirm)

    async def _on_remove_cancelled(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_remove_confirmed(self, interaction: discord.Interaction):
        rows, self.missing = self.missing, []
        removed = 0
        if rows:
            removed = await asyncio.to_thread(
                remove_members, self.alliance_id, [m['fid'] for m in rows])
        self.build()
        await interaction.response.edit_message(
            embed=discord.Embed(title=f"{theme.verifiedIcon} Members Removed",
                                description=f"Removed **{removed}** member(s) from **{self.name}**.",
                                color=theme.emColor1),
            view=self)
        if removed:
            bot = self.members_view.cog.bot
            await _post_alliance_log(bot, self.alliance_id, _member_action_log_embed(
                f"{theme.trashIcon} Removed after Sync", self.name, interaction.user, rows))
            await self.members_view.reload_all()


# ── cog ──────────────────────────────────────────────────────────────────

class MightPulseSync(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()
        self.monthly_sync.start()

    def cog_unload(self):
        self.monthly_sync.cancel()

    async def sync_alliance(self, alliance_id: int) -> SyncResult:
        async with self._lock:
            setup = await asyncio.to_thread(get_alliance_setup, alliance_id)
            key = await asyncio.to_thread(get_api_key)
            if not setup or not key:
                raise ApiError("Run Setup first: the kingdom, alliance tag and API key are needed.")
            await asyncio.to_thread(_mark, alliance_id, "last_attempt", datetime.now())
            members, expected = await fetch_roster(key, setup["kid"], setup["tag"])
            for member in members:
                member["kid"] = member["kid"] or setup["kid"]
            result = await asyncio.to_thread(apply_roster, alliance_id, members, expected)
            await asyncio.to_thread(_mark, alliance_id, "last_sync", datetime.now())
        logger.info(
            f"MightPulse sync, alliance {alliance_id}: {result.roster_size} in roster, "
            f"{len(result.added)} added, {len(result.updated)} updated, "
            f"{len(result.missing)} missing")
        enqueue_catchups(self.bot, result.catchup_fids)
        return result

    async def _notify(self, alliance_id: int, embed: discord.Embed) -> None:
        """Monthly results go to the alliance's log channel, else to the bot owner."""
        with closing(sqlite3.connect(SETTINGS_DB, timeout=30.0)) as conn:
            try:
                row = conn.execute("SELECT channel_id FROM alliance_logs WHERE alliance_id = ?",
                                   (alliance_id,)).fetchone()
            except sqlite3.OperationalError:
                row = None
        try:
            channel = self.bot.get_channel(int(row[0])) if row and row[0] else None
            if channel is None:
                owner_id = PermissionManager.get_owner_id()
                if not owner_id:
                    return
                channel = self.bot.get_user(owner_id) or await self.bot.fetch_user(owner_id)
            await channel.send(embed=embed)
        except discord.HTTPException as e:
            logger.warning(f"MightPulse sync: could not send the report: {e}")

    @tasks.loop(hours=6)
    async def monthly_sync(self):
        for alliance_id in await asyncio.to_thread(due_alliances, datetime.now()):
            name = await asyncio.to_thread(alliance_name, alliance_id)
            if not name:
                continue
            try:
                result = await self.sync_alliance(alliance_id)
                embed = report_embed(name, result)
                if result.missing:
                    embed.set_footer(text="To remove them: Manage Members > Sync from API > Sync Now.")
            except ApiError as e:
                embed = discord.Embed(
                    title=f"{theme.deniedIcon} Monthly sync failed: {name}",
                    description=f"{e}\nThe bot tries again tomorrow.", color=theme.emColor2)
            except Exception:
                # One broken alliance must not stop the loop for good.
                logger.exception(f"MightPulse monthly sync failed for alliance {alliance_id}")
                continue
            await self._notify(alliance_id, embed)
            await self._snapshot_stats(alliance_id)

    async def _snapshot_stats(self, alliance_id: int) -> None:
        """Keep a monthly stats snapshot so Member Stats can show growth."""
        # Imported here: mightpulse_insights imports this module.
        from .mightpulse_insights import update_stats
        try:
            await update_stats(alliance_id)
        except ApiError as e:
            logger.warning(f"MightPulse monthly stats for alliance {alliance_id}: {e}")
        except Exception:
            logger.exception(f"MightPulse monthly stats failed for alliance {alliance_id}")

    @monthly_sync.before_loop
    async def before_monthly_sync(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(MightPulseSync(bot))
