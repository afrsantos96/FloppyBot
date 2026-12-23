"""Slash commands that jump straight to screens otherwise reached through /settings."""

from dataclasses import dataclass

import discord
from discord import app_commands
from discord.ext import commands

from .mightpulse_insights import InsightsView, ScoutModal, ShareView, our_kingdom, scout
from .mightpulse_sync import ApiError, SyncPanelView
from .permission_handler import PermissionManager
from .pimp_my_bot import theme


@dataclass
class _Target:
    """What the sync and insight screens need to know about where they were opened."""
    author_id: int
    alliance_id: int
    alliance_name: str
    cog: commands.Cog

    async def reload_all(self):
        """No member list is open, so there is nothing to redraw."""


def admin_alliances(interaction: discord.Interaction) -> list[tuple]:
    alliances, _ = PermissionManager.get_admin_alliances(interaction.user.id, interaction.guild_id)
    return alliances


def share_a_kingdom(alliances: list[tuple]) -> bool:
    try:
        return len({our_kingdom(aid) for aid, _ in alliances}) == 1
    except ApiError:
        return False  # an alliance has no kingdom set


async def _deny(interaction, text):
    await interaction.response.send_message(f"{theme.deniedIcon} {text}", ephemeral=True)


class _AlliancePicker(discord.ui.View):
    def __init__(self, author_id, alliances, action):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.names = dict(alliances[:25])
        self.action = action
        self.select = discord.ui.Select(placeholder="Pick an alliance", options=[
            discord.SelectOption(label=name[:100], value=str(aid))
            for aid, name in self.names.items()])
        self.select.callback = self._on_pick
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author_id

    async def _on_pick(self, interaction: discord.Interaction):
        aid = int(self.select.values[0])
        await self.action(interaction, aid, self.names[aid])


class Shortcuts(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def alliance_autocomplete(self, interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=name[:100], value=aid)
                for aid, name in admin_alliances(interaction)
                if current.lower() in name.lower()][:25]

    async def _with_alliance(self, interaction, alliance, action):
        """Run `action(interaction, id, name)` for the named alliance, asking if unclear.
        Only alliances this admin may manage are ever passed on."""
        alliances = admin_alliances(interaction)
        if not alliances:
            await _deny(interaction, "Only bot admins can use this command.")
            return
        if alliance is not None:
            names = dict(alliances)
            if alliance not in names:
                await _deny(interaction, "You can't manage that alliance. Pick one from the list.")
                return
            await action(interaction, alliance, names[alliance])
            return
        if len(alliances) == 1:
            await action(interaction, *alliances[0])
            return
        await interaction.response.send_message(
            view=_AlliancePicker(interaction.user.id, alliances, action), ephemeral=True)

    def _target(self, interaction, alliance_id, name) -> _Target:
        return _Target(interaction.user.id, alliance_id, name, self)

    async def _insight(self, interaction, alliance, screen: str):
        async def open_screen(inner, aid, name):
            menu = InsightsView(self._target(inner, aid, name))
            await getattr(menu, screen)(inner)
        await self._with_alliance(interaction, alliance, open_screen)

    @app_commands.command(name="members", description="Manage an alliance's members")
    @app_commands.autocomplete(alliance=alliance_autocomplete)
    @app_commands.guild_only()
    async def members(self, interaction: discord.Interaction, alliance: int = None):
        async def open_screen(inner, aid, _name):
            await inner.response.defer(ephemeral=True, thinking=True)
            cog = self.bot.get_cog("AllianceMemberOperations")
            await cog.show_manage_members_for(inner, aid)
        await self._with_alliance(interaction, alliance, open_screen)

    @app_commands.command(name="sync-members", description="Sync alliance members from MightPulse")
    @app_commands.autocomplete(alliance=alliance_autocomplete)
    @app_commands.guild_only()
    async def sync_members(self, interaction: discord.Interaction, alliance: int = None):
        async def open_screen(inner, aid, name):
            panel = SyncPanelView(self._target(inner, aid, name))
            await inner.response.send_message(embed=panel.embed(), view=panel, ephemeral=True)
        await self._with_alliance(interaction, alliance, open_screen)

    @app_commands.command(name="member-stats", description="Member power rankings and growth")
    @app_commands.autocomplete(alliance=alliance_autocomplete)
    @app_commands.guild_only()
    async def member_stats(self, interaction: discord.Interaction, alliance: int = None):
        await self._insight(interaction, alliance, "open_stats")

    @app_commands.command(name="troop-tiers", description="Highest troop tiers per member")
    @app_commands.autocomplete(alliance=alliance_autocomplete)
    @app_commands.guild_only()
    async def troop_tiers(self, interaction: discord.Interaction, alliance: int = None):
        await self._insight(interaction, alliance, "open_troops")

    @app_commands.command(name="event-results", description="Members who placed in kingdom events")
    @app_commands.autocomplete(alliance=alliance_autocomplete)
    @app_commands.guild_only()
    async def event_results(self, interaction: discord.Interaction, alliance: int = None):
        # Events are kingdom-wide, so alliances in one kingdom can be listed together.
        alliances = admin_alliances(interaction)
        if alliance is None and len(alliances) > 1 and share_a_kingdom(alliances):
            names = " + ".join(name for _, name in alliances)
            menu = InsightsView(self._target(interaction, alliances[0][0], names[:100]))
            await menu.open_events(interaction, [aid for aid, _ in alliances])
            return
        await self._insight(interaction, alliance, "open_events")

    @app_commands.command(name="scout", description="Compare another kingdom with yours")
    @app_commands.describe(kingdom="Kingdom number to scout (leave empty to be asked)")
    @app_commands.autocomplete(alliance=alliance_autocomplete)
    @app_commands.guild_only()
    async def scout_kingdom(self, interaction: discord.Interaction,
                            kingdom: app_commands.Range[int, 1, 99999] = None,
                            alliance: int = None):
        async def open_screen(inner, aid, _name):
            if kingdom is None:
                await inner.response.send_modal(ScoutModal(inner.user.id, aid))
                return
            await inner.response.defer(ephemeral=True, thinking=True)
            try:
                embed = await scout(aid, kingdom)
            except ApiError as e:
                await inner.followup.send(f"{theme.deniedIcon} {e}", ephemeral=True)
                return
            await inner.followup.send(embed=embed, view=ShareView(inner.user.id, embed),
                                      ephemeral=True)

        # Alliances in the same kingdom give the same comparison, so don't ask which one.
        alliances = admin_alliances(interaction)
        if alliance is None and len(alliances) > 1 and share_a_kingdom(alliances):
            alliance = alliances[0][0]
        await self._with_alliance(interaction, alliance, open_screen)

    @app_commands.command(name="appointments", description="Open the Appointment schedule menu")
    @app_commands.guild_only()
    async def appointments(self, interaction: discord.Interaction):
        is_admin, _ = PermissionManager.is_admin(interaction.user.id)
        if not is_admin:
            await _deny(interaction, "Only bot admins can use this command.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.bot.get_cog("MinisterMenu").show_minister_channel_menu(interaction)


async def setup(bot):
    await bot.add_cog(Shortcuts(bot))
