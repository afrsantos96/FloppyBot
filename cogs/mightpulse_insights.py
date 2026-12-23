"""Member stats, troop tiers, event results and kingdom scouting from the MightPulse API.

Only endpoints open to free keys are used. Each player in a batch counts as one
request, so long updates wait out the per-minute limit.
"""

import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta

import discord

from .bot_level_mapping import parse_state
from .mightpulse_sync import (API_BASE, ApiError, _member_label, api_get,
                              get_alliance_setup, get_api_key, home_kingdom)
from .pimp_my_bot import theme

logger = logging.getLogger('alliance')

USERS_DB = "db/users.sqlite"
BATCH_SIZE = 50
PAGE_SIZE = 20
RATE_LIMIT_RETRIES = 3
GROWTH_WINDOW_DAYS = 25

STAT_METRICS = {
    "troop_power": "Troop power",
    "research_power": "Research power",
    "hero_total_power": "Hero power",
    "building_power": "Building power",
}
TROOP_TYPES = {"infantry": "Infantry", "cavalry": "Cavalry", "archer": "Archer"}
EVENT_NAMES = {
    "officer_project": "Officer Project",
    "armament_competition": "Armament Competition",
    "all_out": "All Out",
    "strongest_governor": "Strongest Governor",
}
KINGDOM_ROWS = (
    ("power", "Power"), ("power_rank", "Power rank"), ("player_count", "Players"),
    ("active_7d", "Active 7d"), ("active_players", "Active 30d"),
    ("alliance_count", "Alliances"), ("tc_pushers_7d", "TC pushers 7d"),
    ("power_gain_7d", "Power gain 7d"), ("kills", "Kills"), ("troop_power", "Troop power"),
    ("research_power", "Research"), ("hero_total", "Hero power"), ("age_days", "Age (days)"),
)

_bulk_lock = asyncio.Lock()


def require_key() -> str:
    key = get_api_key()
    if not key:
        raise ApiError("Add your MightPulse API key first: Sync from API, then Setup.")
    return key


def short_number(value) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-" if value in (None, "") else str(value)[:12]
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e4, "K")):
        if abs(value) >= size:
            return f"{value / (1e3 if suffix == 'K' else size):.1f}{suffix}"
    return str(int(value))


def members_of(alliance_id: int) -> dict:
    """{player ID: stored name}"""
    with closing(sqlite3.connect(USERS_DB, timeout=30.0)) as conn:
        return dict(conn.execute("SELECT fid, nickname FROM users WHERE alliance = ?",
                                 (str(alliance_id),)))


# ── batch player calls ───────────────────────────────────────────────────

def batch_entries(payload) -> tuple[dict, int]:
    """({player ID: entry}, number still being looked up) from a batch answer."""
    if not isinstance(payload, dict) or "players" not in payload:
        keys = ", ".join(sorted(payload)) if isinstance(payload, dict) else "nothing"
        logger.warning(f"MightPulse: batch answer without players, keys: {keys}")
        raise ApiError(f"MightPulse's answer had no player list (it contained: {keys[:200]}).")

    players = payload.get("players")
    if isinstance(players, dict):
        items = players.items()
    else:
        items = ((None, entry) for entry in players or [])

    found = {}
    for key, entry in items:
        if not isinstance(entry, dict):
            continue
        inner = entry.get("player") if isinstance(entry.get("player"), dict) else {}
        for candidate in (entry.get("governor_id"), inner.get("governor_id"),
                          entry.get("fid"), inner.get("fid"), key):
            if str(candidate or "").isdigit():
                found[int(candidate)] = entry
                break
    pending = payload.get("pending")
    return found, len(pending) if isinstance(pending, (list, dict)) else 0


async def fetch_batches(key: str, path: str, fids: list, query: str = "") -> tuple[dict, int]:
    entries, pending = {}, 0
    async with _bulk_lock:
        for start in range(0, len(fids), BATCH_SIZE):
            ids = ",".join(str(int(f)) for f in fids[start:start + BATCH_SIZE])
            payload = await api_get(key, f"{API_BASE}/{path}?ids={ids}&wait=30{query}",
                                    accept=(200, 202), retries=RATE_LIMIT_RETRIES)
            found, waiting = batch_entries(payload)
            entries.update(found)
            pending += waiting
    return entries, pending


# ── member stats ─────────────────────────────────────────────────────────

def _stats_db():
    conn = sqlite3.connect(USERS_DB, timeout=30.0)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mightpulse_stats ("
        "fid INTEGER NOT NULL, day TEXT NOT NULL, troop_power INTEGER, research_power INTEGER, "
        "hero_total_power INTEGER, building_power INTEGER, PRIMARY KEY (fid, day))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mightpulse_troops ("
        "fid INTEGER PRIMARY KEY, troops TEXT NOT NULL, day TEXT NOT NULL)")
    return conn


def stat_values(entry: dict) -> dict | None:
    stats = entry.get("stats")
    if not isinstance(stats, dict):
        return None
    values = {}
    for metric in STAT_METRICS:
        item = stats.get(metric)
        value = item.get("value") if isinstance(item, dict) else None
        values[metric] = int(value) if isinstance(value, (int, float)) else None
    return values if any(v is not None for v in values.values()) else None


def save_stats(entries: dict, day: date) -> int:
    saved = 0
    with closing(_stats_db()) as conn, conn:
        for fid, entry in entries.items():
            values = stat_values(entry)
            if values is None:
                continue
            conn.execute(
                f"INSERT OR REPLACE INTO mightpulse_stats (fid, day, {', '.join(STAT_METRICS)}) "
                f"VALUES (?, ?, ?, ?, ?, ?)",
                (fid, day.isoformat(), *values.values()))
            saved += 1
    return saved


def stat_ranking(alliance_id: int, metric: str) -> list[tuple]:
    """(fid, name, value, growth or None, baseline day), strongest first.
    Growth is measured from the newest snapshot about a month old, else the oldest one."""
    if metric not in STAT_METRICS:
        raise ValueError(metric)
    names = members_of(alliance_id)
    rows = []
    with closing(_stats_db()) as conn:
        for fid, name in names.items():
            history = conn.execute(
                f"SELECT day, {metric} FROM mightpulse_stats "
                f"WHERE fid = ? AND {metric} IS NOT NULL ORDER BY day", (fid,)).fetchall()
            if not history:
                continue
            day, value = history[-1]
            cutoff = (date.fromisoformat(day) - timedelta(days=GROWTH_WINDOW_DAYS)).isoformat()
            older = history[:-1]
            month_old = [h for h in older if h[0] <= cutoff]
            baseline = month_old[-1] if month_old else (older[0] if older else None)
            rows.append((fid, name, value,
                         value - baseline[1] if baseline else None,
                         baseline[0] if baseline else None))
    return sorted(rows, key=lambda r: -r[2])


def stat_lines(rows: list[tuple]) -> list[str]:
    lines = []
    for place, (fid, name, value, growth, _) in enumerate(rows, 1):
        change = ""
        if growth is not None:
            change = f"  ({'+' if growth >= 0 else '-'}{short_number(abs(growth))})"
        lines.append(f"`{place:>2}.` {_member_label(fid, name)} **{short_number(value)}**{change}")
    return lines


async def update_stats(alliance_id: int) -> str:
    key = require_key()
    fids = list(await asyncio.to_thread(members_of, alliance_id))
    if not fids:
        raise ApiError("This alliance has no members yet.")
    entries, pending = await fetch_batches(key, "players/stats", fids)
    saved = await asyncio.to_thread(save_stats, entries, date.today())
    note = f"Stats updated for {saved} of {len(fids)} members."
    if pending:
        note += f" {pending} are still being collected, so update again in a few minutes."
    return note


# ── troop tiers ──────────────────────────────────────────────────────────

def troop_values(entry: dict) -> dict | None:
    troops = entry.get("troops")
    if not isinstance(troops, dict):
        inner = entry.get("player")
        troops = inner.get("troops") if isinstance(inner, dict) else None
    if not isinstance(troops, dict):
        return None
    values = {}
    for kind in TROOP_TYPES:
        item = troops.get(kind)
        if isinstance(item, dict) and isinstance(item.get("tier"), int):
            level = item.get("truegold_level")
            values[kind] = [item["tier"], level if isinstance(level, int) else 0]
    return values or None


def save_troops(entries: dict, day: date) -> int:
    saved = 0
    with closing(_stats_db()) as conn, conn:
        for fid, entry in entries.items():
            values = troop_values(entry)
            if values:
                conn.execute("INSERT OR REPLACE INTO mightpulse_troops VALUES (?, ?, ?)",
                             (fid, json.dumps(values), day.isoformat()))
                saved += 1
    return saved


def troop_label(value) -> str:
    if not value:
        return "?"
    tier, truegold = value
    return f"T{tier} TG{truegold}" if truegold else f"T{tier}"


def troop_ranking(alliance_id: int, sort_by: str) -> list[tuple]:
    """(fid, name, {type: [tier, truegold level]}), best in `sort_by` first."""
    names = members_of(alliance_id)
    with closing(_stats_db()) as conn:
        stored = dict(conn.execute("SELECT fid, troops FROM mightpulse_troops"))
    rows = [(fid, name, json.loads(stored[fid])) for fid, name in names.items() if fid in stored]
    return sorted(rows, key=lambda r: r[2].get(sort_by, [0, 0]), reverse=True)


def troop_summary(rows: list[tuple]) -> str:
    parts = []
    for kind, label in TROOP_TYPES.items():
        tiers = [r[2][kind][0] for r in rows if kind in r[2]]
        if tiers:
            parts.append(f"{label}: {tiers.count(max(tiers))} at T{max(tiers)}")
    return " · ".join(parts)


def troop_lines(rows: list[tuple]) -> list[str]:
    return [
        f"{_member_label(fid, name)}: "
        + " · ".join(f"{label[:3]} {troop_label(troops.get(kind))}"
                     for kind, label in TROOP_TYPES.items())
        for fid, name, troops in rows
    ]


async def update_troops(alliance_id: int) -> str:
    key = require_key()
    fids = list(await asyncio.to_thread(members_of, alliance_id))
    if not fids:
        raise ApiError("This alliance has no members yet.")
    entries, pending = await fetch_batches(key, "players", fids, "&include=troops")
    saved = await asyncio.to_thread(save_troops, entries, date.today())
    note = f"Troop tiers updated for {saved} of {len(fids)} members."
    if pending:
        note += f" {pending} are still being collected, so update again in a few minutes."
    return note


# ── event results ────────────────────────────────────────────────────────

def _first_list(payload, *required) -> list:
    """The first list of objects carrying all `required` keys, wherever it sits."""
    queue = [payload]
    while queue:
        node = queue.pop(0)
        if isinstance(node, list):
            matches = [i for i in node if isinstance(i, dict) and all(k in i for k in required)]
            if matches:
                return matches
            queue.extend(node)
        elif isinstance(node, dict):
            queue.extend(node.values())
    return []


def parse_event_list(payload) -> list[dict]:
    """[{'event', 'date_key', 'name'}], in the API's order (newest first)."""
    events, seen = [], set()
    for item in _first_list(payload, "date_key"):
        date_key = str(item.get("date_key") or "")
        event = str(item.get("event_id") or "").split(":")[0] or str(item.get("slug") or "") \
            or str(item.get("event") or "")
        if not event or not date_key or (event, date_key) in seen:
            continue
        seen.add((event, date_key))
        name = str(item.get("name") or EVENT_NAMES.get(event) or event)
        events.append({"event": event, "date_key": date_key, "name": name})
    return events


def event_placements(payload, members: dict) -> list[tuple]:
    """(board name, [(rank, score, fid, name)]) for every board our members appear on."""
    boards = payload.get("boards") if isinstance(payload, dict) else None
    if not isinstance(boards, list):
        raise ApiError("MightPulse's answer had no leaderboard.")
    result = []
    for board in boards:
        if not isinstance(board, dict):
            continue
        rows = []
        for row in board.get("rows") or []:
            fid = row.get("governor_id") if isinstance(row, dict) else None
            if str(fid or "").isdigit() and int(fid) in members:
                rows.append((row.get("rank"), row.get("score"), int(fid), members[int(fid)]))
        if rows:
            result.append((str(board.get("name") or board.get("key") or "Ranking"), rows))
    return result


def placement_lines(boards: list[tuple]) -> list[str]:
    lines = []
    for name, rows in boards:
        lines.append(f"**{name}**")
        lines.extend(f"`#{rank}` {_member_label(fid, member)} {short_number(score)}"
                     for rank, score, fid, member in rows)
    return lines


def full_boards(payload, members: dict, our_kid: int) -> list[tuple]:
    """(board name, lines) for every board with everyone on it; our members are bold."""
    result = []
    for board in payload.get("boards") or []:
        if not isinstance(board, dict):
            continue
        lines = []
        for row in board.get("rows") or []:
            if not isinstance(row, dict):
                continue
            prefix = f"`#{row.get('rank')}`"
            score = short_number(row.get("score"))
            fid = row.get("governor_id")
            if fid is None and row.get("kingdom") is not None:  # kingdom-against-kingdom board
                who = f"Kingdom #{row['kingdom']}"
                if row["kingdom"] == our_kid:
                    who = f"**{who}**"
                lines.append(f"{prefix} {who} {score}")
                continue
            current = row.get("current") if isinstance(row.get("current"), dict) else {}
            name = discord.utils.escape_markdown(str(current.get("nick_name") or fid or "?"))
            if str(fid or "").isdigit() and int(fid) in members:
                name = f"**{name}**"
            tag = f" [{current['alliance_abbr']}]" if current.get("alliance_abbr") else ""
            kid = current.get("kingdom")
            where = f" #{kid}" if kid and kid != our_kid else ""
            lines.append(f"{prefix} {name}{tag}{where} {score}")
        if lines:
            result.append((str(board.get("name") or board.get("key") or "Ranking"), lines))
    return result


def our_kingdom(alliance_id: int) -> int:
    setup = get_alliance_setup(alliance_id)
    kid = (setup or {}).get("kid") or home_kingdom(alliance_id)
    if not kid:
        raise ApiError("Set this alliance's kingdom first: Sync from API, then Setup.")
    return int(kid)


NO_BOARDS = {404: "MightPulse has no saved leaderboard for this yet."}


async def fetch_event_list(alliance_id: int) -> list[dict]:
    key, kid = require_key(), our_kingdom(alliance_id)
    payload = await api_get(key, f"{API_BASE}/kingdoms/{kid}/event-scores", messages=NO_BOARDS)
    events = parse_event_list(payload)
    if not events:
        raise ApiError("MightPulse has no saved events for this kingdom yet.")
    return events


async def fetch_event_results(alliance_ids: list, event: dict) -> tuple[list, list]:
    """(our members' placements, the whole kingdom's boards) from one request.
    The alliances must share a kingdom."""
    key, kid = require_key(), our_kingdom(alliance_ids[0])
    payload = await api_get(
        key, f"{API_BASE}/kingdoms/{kid}/event-scores/{event['event']}/{event['date_key']}?board=all",
        messages=NO_BOARDS)
    members = {}
    for alliance_id in alliance_ids:
        members.update(await asyncio.to_thread(members_of, alliance_id))
    return event_placements(payload, members), full_boards(payload, members, kid)


# ── kingdom scouting ─────────────────────────────────────────────────────

def kingdom_object(payload) -> dict:
    if isinstance(payload, dict):
        for candidate in (payload.get("kingdom"), payload.get("data"), payload):
            if isinstance(candidate, dict) and any(k in candidate for k, _ in KINGDOM_ROWS):
                return candidate
    raise ApiError("MightPulse's answer had no kingdom details.")


def comparison_table(ours: dict, theirs: dict, our_kid: int, their_kid: int) -> str:
    lines = [f"{'':<14}{'#' + str(our_kid):>10}{'#' + str(their_kid):>10}"]
    for key, label in KINGDOM_ROWS:
        if ours.get(key) is None and theirs.get(key) is None:
            continue
        lines.append(f"{label:<14}{short_number(ours.get(key)):>10}{short_number(theirs.get(key)):>10}")
    return "```\n" + "\n".join(lines) + "\n```"


async def scout(alliance_id: int, their_kid: int) -> discord.Embed:
    key, our_kid = require_key(), our_kingdom(alliance_id)
    missing = {404: "MightPulse doesn't know that kingdom."}

    async def get(path):
        return await api_get(key, f"{API_BASE}/{path}", messages=missing)

    ours = kingdom_object(await get(f"kingdoms/{our_kid}"))
    theirs = kingdom_object(await get(f"kingdoms/{their_kid}"))
    text = comparison_table(ours, theirs, our_kid, their_kid)
    try:
        ranks = await get(f"kingdoms/{their_kid}/ranks?board=alliance_power&limit=5")
        top = _first_list(ranks, "score")[:5]
    except ApiError as e:
        logger.info(f"MightPulse scouting: no alliance ranking for {their_kid}: {e}")
        top = []
    if top:
        text += f"\n**Strongest alliances in #{their_kid}**\n" + "\n".join(
            f"`{i}.` [{a.get('abbr', '?')}] {discord.utils.escape_markdown(str(a.get('name', '')))} "
            f"{short_number(a.get('score'))}" for i, a in enumerate(top, 1))
    return discord.Embed(title=f"{theme.searchIcon} Scouting: #{our_kid} vs #{their_kid}",
                         description=text[:4096], color=theme.emColor1)


# ── views ────────────────────────────────────────────────────────────────

class _OwnedView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=900)
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author_id

    def button(self, label, callback, *, emoji=None, style=discord.ButtonStyle.secondary,
               disabled=False, row=1):
        item = discord.ui.Button(label=label, emoji=emoji, style=style,
                                 disabled=disabled, row=row)
        item.callback = callback
        self.add_item(item)


async def share(interaction: discord.Interaction, embed: discord.Embed):
    try:
        await interaction.channel.send(embed=embed)
    except discord.HTTPException as e:
        await interaction.response.send_message(
            f"{theme.deniedIcon} I couldn't post here: {e}", ephemeral=True)
        return
    await interaction.response.send_message(
        f"{theme.verifiedIcon} Posted in this channel.", ephemeral=True)


class ReportView(_OwnedView):
    """A paged list with Share, plus optional sorting and updating.

    `load(choice)` returns (title, header, lines); `update()` returns a note."""

    def __init__(self, author_id, load, *, choices=None, update=None):
        super().__init__(author_id)
        self.load = load
        self.choices = choices or {}
        self.choice = next(iter(self.choices), None)
        self.update = update
        self.page = 0
        self.title, self.header, self.lines = "", "", []
        self.refresh()

    def refresh(self):
        self.title, self.header, self.lines = self.load(self.choice)
        pages = max(1, -(-len(self.lines) // PAGE_SIZE))
        self.page = min(self.page, pages - 1)
        self.clear_items()
        if self.choices:
            select = discord.ui.Select(row=0, options=[
                discord.SelectOption(label=label, value=value, default=value == self.choice)
                for value, label in self.choices.items()])
            select.callback = self._on_choice
            self.add_item(select)
        if pages > 1:
            self.button(None, self._on_prev, emoji=theme.prevIcon, disabled=self.page == 0)
            self.button(None, self._on_next, emoji=theme.nextIcon,
                        disabled=self.page >= pages - 1)
        if self.update:
            self.button("Update Now", self._on_update, emoji=theme.retryIcon,
                        style=discord.ButtonStyle.success)
        self.button("Share", self._on_share, emoji=theme.announceIcon,
                    style=discord.ButtonStyle.primary, disabled=not self.lines)

    def embed(self) -> discord.Embed:
        shown = self.lines[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE]
        body = "\n".join(shown) or "Nothing to show yet."
        embed = discord.Embed(title=self.title, description=f"{self.header}\n\n{body}".strip()[:4096],
                              color=theme.emColor1)
        if len(self.lines) > PAGE_SIZE:
            embed.set_footer(text=f"Page {self.page + 1}/{-(-len(self.lines) // PAGE_SIZE)}")
        return embed

    async def _redraw(self, interaction):
        self.refresh()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_choice(self, interaction):
        select = next(c for c in self.children if isinstance(c, discord.ui.Select))
        self.choice, self.page = select.values[0], 0
        await self._redraw(interaction)

    async def _on_prev(self, interaction):
        self.page = max(0, self.page - 1)
        await self._redraw(interaction)

    async def _on_next(self, interaction):
        self.page += 1
        await self._redraw(interaction)

    async def _on_update(self, interaction):
        await interaction.response.defer()
        await interaction.followup.send(
            f"{theme.hourglassIcon} Asking MightPulse. Large alliances take a minute or two.",
            ephemeral=True)
        try:
            note = await self.update()
        except ApiError as e:
            await interaction.followup.send(f"{theme.deniedIcon} {e}", ephemeral=True)
            return
        self.page = 0
        self.refresh()
        await interaction.edit_original_response(embed=self.embed(), view=self)
        await interaction.followup.send(f"{theme.verifiedIcon} {note}", ephemeral=True)

    async def _on_share(self, interaction):
        await share(interaction, self.embed())


class ShareView(_OwnedView):
    def __init__(self, author_id, embed):
        super().__init__(author_id)
        self.shared = embed
        self.button("Share", self._on_share, emoji=theme.announceIcon,
                    style=discord.ButtonStyle.primary, row=0)

    async def _on_share(self, interaction):
        await share(interaction, self.shared)


class EventResultView(ReportView):
    """One event, switchable between our members and the whole kingdom."""

    def __init__(self, author_id, event, alliance, ours, everyone):
        self.event, self.alliance = event, alliance
        self.ours, self.boards = ours, everyone
        self.whole_kingdom = False
        super().__init__(author_id, self._content)

    def _content(self, choice):
        when = self.event["date_key"].replace("_", " to ")
        if self.whole_kingdom:
            if not self.boards:
                return (f"{theme.medalIcon} {self.event['name']}", f"{when}. No leaderboard saved.", [])
            name, lines = self.boards[int(choice or 0)]
            return (f"{theme.medalIcon} {self.event['name']}: whole kingdom",
                    f"{when}. **{name}**. Your members are in bold.", lines)
        header = f"{when}. Only members in the kingdom's leaderboards are listed."
        if not self.ours:
            header += "\n\nNone of your members placed."
        return (f"{theme.medalIcon} {self.event['name']}: {self.alliance}", header,
                placement_lines(self.ours))

    def refresh(self):
        self.choices = {}
        if self.whole_kingdom and len(self.boards) > 1:
            self.choices = {str(i): name[:100] for i, (name, _) in enumerate(self.boards[:25])}
        if self.choice not in self.choices:
            self.choice = next(iter(self.choices), None)
        super().refresh()
        self.button("My Alliance" if self.whole_kingdom else "Whole Kingdom", self._on_scope,
                    emoji=theme.membersIcon if self.whole_kingdom else theme.globeIcon)

    async def _on_scope(self, interaction):
        self.whole_kingdom = not self.whole_kingdom
        self.page = 0
        await self._redraw(interaction)


class EventPickView(_OwnedView):
    def __init__(self, author_id, alliance_ids, name, events):
        super().__init__(author_id)
        self.alliance_ids, self.name = alliance_ids, name
        self.events = events[:25]
        self.select = discord.ui.Select(placeholder="Pick an event", options=[
            discord.SelectOption(label=e["name"][:100], value=str(i),
                                 description=e["date_key"].replace("_", " to ")[:100])
            for i, e in enumerate(self.events)])
        self.select.callback = self._on_pick
        self.add_item(self.select)

    async def _on_pick(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        event = self.events[int(self.select.values[0])]
        try:
            ours, everyone = await fetch_event_results(self.alliance_ids, event)
        except ApiError as e:
            await interaction.followup.send(f"{theme.deniedIcon} {e}", ephemeral=True)
            return
        view = EventResultView(self.author_id, event, self.name, ours, everyone)
        await interaction.followup.send(embed=view.embed(), view=view, ephemeral=True)


class ScoutModal(discord.ui.Modal):
    def __init__(self, author_id, alliance_id):
        super().__init__(title="Scout a Kingdom")
        self.author_id = author_id
        self.alliance_id = alliance_id
        self.kid_input = discord.ui.TextInput(
            label="Opponent kingdom number", placeholder="e.g. 912", max_length=5)
        self.add_item(self.kid_input)

    async def on_submit(self, interaction: discord.Interaction):
        kid = parse_state(self.kid_input.value.strip())
        if kid is None:
            await interaction.response.send_message(
                f"{theme.deniedIcon} Enter the kingdom number, digits only.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            embed = await scout(self.alliance_id, kid)
        except ApiError as e:
            await interaction.followup.send(f"{theme.deniedIcon} {e}", ephemeral=True)
            return
        await interaction.followup.send(embed=embed, view=ShareView(self.author_id, embed),
                                        ephemeral=True)


class InsightsView(_OwnedView):
    """Ephemeral menu opened from Manage Members."""

    def __init__(self, members_view):
        super().__init__(members_view.author_id)
        self.alliance_id = int(members_view.alliance_id)
        self.name = members_view.alliance_name
        primary = discord.ButtonStyle.primary
        self.button("Member Stats", self.open_stats, emoji=theme.chartIcon, style=primary, row=0)
        self.button("Troop Tiers", self.open_troops, emoji=theme.trainingIcon, style=primary, row=0)
        self.button("Event Results", self.open_events, emoji=theme.medalIcon, style=primary, row=0)
        self.button("Scout Kingdom", self._on_scout, emoji=theme.searchIcon, style=primary, row=0)

    def embed(self) -> discord.Embed:
        return discord.Embed(
            title=f"{theme.chartIcon} Insights: {self.name}",
            description=(
                "**Member Stats:** troop, research, hero and building power, with growth.\n"
                "**Troop Tiers:** highest infantry, cavalry and archer tier per member.\n"
                "**Event Results:** which members placed in kingdom events.\n"
                "**Scout Kingdom:** compare another kingdom with yours.\n\n"
                "Results are only visible to you until you press **Share**."),
            color=theme.emColor1)

    def _load_stats(self, metric):
        rows = stat_ranking(self.alliance_id, metric)
        since = [r[4] for r in rows if r[4]]
        if not rows:
            header = "No stats saved yet. Press **Update Now**."
        elif since:
            header = f"Change in brackets is since {min(since)} or later."
        else:
            header = "Growth appears after an update on a later day."
        return (f"{theme.chartIcon} {STAT_METRICS[metric]}: {self.name}", header, stat_lines(rows))

    def _load_troops(self, sort_by):
        rows = troop_ranking(self.alliance_id, sort_by)
        header = troop_summary(rows) or "No troop tiers saved yet. Press **Update Now**."
        return (f"{theme.trainingIcon} Troop Tiers: {self.name}", header, troop_lines(rows))

    async def _open(self, interaction, view):
        await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True)

    async def open_stats(self, interaction):
        await self._open(interaction, ReportView(
            self.author_id, self._load_stats, choices=STAT_METRICS,
            update=lambda: update_stats(self.alliance_id)))

    async def open_troops(self, interaction):
        await self._open(interaction, ReportView(
            self.author_id, self._load_troops,
            choices={k: f"Sort by {v}" for k, v in TROOP_TYPES.items()},
            update=lambda: update_troops(self.alliance_id)))

    async def open_events(self, interaction, alliance_ids=None):
        """`alliance_ids` lists several same-kingdom alliances to show together."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            events = await fetch_event_list(self.alliance_id)
        except ApiError as e:
            await interaction.followup.send(f"{theme.deniedIcon} {e}", ephemeral=True)
            return
        await interaction.followup.send(
            "Which event?", view=EventPickView(
                self.author_id, alliance_ids or [self.alliance_id], self.name, events), ephemeral=True)

    async def _on_scout(self, interaction):
        await interaction.response.send_modal(ScoutModal(self.author_id, self.alliance_id))
