"""Shortcut slash commands: registration and who may reach which alliance."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from cogs import shortcuts


def make_interaction(user_id=5):
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.guild_id = 1
    interaction.response.send_message = AsyncMock()
    return interaction


def run_with(monkeypatch, alliances, chosen):
    monkeypatch.setattr(shortcuts, "admin_alliances", lambda i: alliances)
    interaction, action = make_interaction(), AsyncMock()

    async def run():
        await shortcuts.Shortcuts(MagicMock())._with_alliance(interaction, chosen, action)
    asyncio.run(run())
    return interaction, action


def test_commands_are_registered():
    names = {c.name for c in shortcuts.Shortcuts(MagicMock()).get_app_commands()}
    assert names == {"members", "sync-members", "member-stats", "troop-tiers",
                     "event-results", "scout", "appointments"}


@pytest.mark.parametrize("alliances,chosen", [([], None), ([], 1), ([(1, "A")], 2)])
def test_other_alliances_and_non_admins_are_refused(monkeypatch, alliances, chosen):
    interaction, action = run_with(monkeypatch, alliances, chosen)
    action.assert_not_called()
    assert interaction.response.send_message.await_args.kwargs["ephemeral"]


@pytest.mark.parametrize("alliances,chosen", [([(1, "A")], None), ([(2, "B"), (1, "A")], 1)])
def test_the_only_or_named_alliance_is_used_directly(monkeypatch, alliances, chosen):
    interaction, action = run_with(monkeypatch, alliances, chosen)
    action.assert_awaited_once_with(interaction, 1, "A")


def test_several_alliances_ask_which_one(monkeypatch):
    interaction, action = run_with(monkeypatch, [(1, "A"), (2, "B")], None)
    action.assert_not_called()
    view = interaction.response.send_message.await_args.kwargs["view"]
    assert [o.label for o in view.select.options] == ["A", "B"]


@pytest.mark.parametrize("kingdoms,asks", [({1: 911, 2: 911}, False), ({1: 911, 2: 912}, True)])
def test_event_results_only_asks_when_kingdoms_differ(monkeypatch, kingdoms, asks):
    monkeypatch.setattr(shortcuts, "admin_alliances", lambda i: [(1, "A"), (2, "B")])
    monkeypatch.setattr(shortcuts, "our_kingdom", kingdoms.get)
    opened = AsyncMock()
    monkeypatch.setattr(shortcuts.InsightsView, "open_events", opened)
    interaction = make_interaction()

    async def run():
        cog = shortcuts.Shortcuts(MagicMock())
        await cog.event_results.callback(cog, interaction)
    asyncio.run(run())

    if asks:
        opened.assert_not_called()
        assert interaction.response.send_message.await_args.kwargs["view"].select
    else:
        opened.assert_awaited_once_with(interaction, [1, 2])
