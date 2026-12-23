"""MightPulse roster sync: parsing, applying to the members table, and the monthly schedule."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from cogs import mightpulse_sync as sync


@pytest.fixture(autouse=True)
def databases(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "db").mkdir()
    with closing(sqlite3.connect("db/users.sqlite")) as conn, conn:
        conn.execute(
            "CREATE TABLE users (fid INTEGER PRIMARY KEY, nickname TEXT, furnace_lv INTEGER DEFAULT 0, "
            "kid INTEGER, stove_lv_content TEXT, alliance TEXT, power INTEGER, power_updated_at TEXT, "
            "state_mismatch_at TEXT)")
    with closing(sqlite3.connect("db/alliance.sqlite")) as conn, conn:
        conn.execute("CREATE TABLE alliance_list (alliance_id INTEGER PRIMARY KEY, name TEXT, "
                     "kid INTEGER, state_locked INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO alliance_list VALUES (1, 'Nightmare', 911, 0)")
        conn.execute("INSERT INTO alliance_list VALUES (2, 'Other', 911, 0)")


def add_user(fid, nickname, alliance="1", furnace_lv=30, kid=911, power=100):
    with closing(sqlite3.connect("db/users.sqlite")) as conn, conn:
        conn.execute("INSERT INTO users (fid, nickname, furnace_lv, kid, alliance, power) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (fid, nickname, furnace_lv, kid, alliance, power))


def user(fid):
    with closing(sqlite3.connect("db/users.sqlite")) as conn:
        return conn.execute("SELECT nickname, furnace_lv, kid, alliance, power FROM users WHERE fid = ?",
                            (fid,)).fetchone()


def member(fid, nickname="Name", furnace_lv=30, kid=911, power=100):
    return {"fid": fid, "nickname": nickname, "furnace_lv": furnace_lv, "kid": kid, "power": power}


def test_parse_roster_reads_the_documented_fields():
    members, expected = sync.parse_roster({
        "ok": True,
        "alliance": {"count": 2},
        "members": [{"governor_id": 111, "uid": 5, "nick_name": " Ann ", "town_center_level": 35,
                     "kid": 911, "power": 1234}],
    })
    assert expected == 2
    assert members == [member(111, "Ann", 35, 911, 1234)]


@pytest.mark.parametrize("payload", [
    {"roster": [{"fid": 111}]},
    {"roster": {"members": [{"fid": 111}]}},
    {"alliance": {"members": [{"fid": "111"}]}},
])
def test_parse_roster_accepts_other_wrappers(payload):
    members, _ = sync.parse_roster(payload)
    assert [m["fid"] for m in members] == [111]
    assert members[0]["nickname"] is None and members[0]["furnace_lv"] is None


@pytest.mark.parametrize("payload", [None, {}, {"members": []}, {"members": [{"uid": 9}]}])
def test_parse_roster_refuses_answers_without_members(payload):
    with pytest.raises(sync.RosterError):
        sync.parse_roster(payload)


def test_roster_url_escapes_the_tag():
    assert sync.roster_url(911, "a/b ?") == (
        "https://api.mightpulse.com/v1/alliances/911/a%2Fb%20%3F?include=info,roster")


def test_apply_adds_updates_and_reports_leavers_without_removing_them():
    add_user(1, "Old Name", power=50)
    add_user(2, "Gone")
    add_user(3, "Same")
    result = sync.apply_roster(1, [member(1, "New Name", 35, power=200), member(3, "Same"),
                                   member(4, "Fresh")])

    assert result.added == [(4, "Fresh")]
    assert result.updated == [(1, "New Name")]
    assert result.unchanged == 1
    assert result.missing == [{"fid": 2, "nickname": "Gone"}]
    assert result.catchup_fids == [4]
    assert user(1) == ("New Name", 35, 911, "1", 200)
    assert user(4) == ("Fresh", 30, 911, "1", 100)
    assert user(2) is not None


def test_apply_keeps_stored_values_the_api_left_out():
    add_user(1, "Keep", furnace_lv=40, power=900)
    result = sync.apply_roster(1, [member(1, None, None, None, None)])
    assert result.unchanged == 1
    assert user(1) == ("Keep", 40, 911, "1", 900)


def test_apply_does_not_move_members_of_another_alliance():
    add_user(1, "Theirs", alliance="2")
    add_user(2, "Orphan", alliance="99")
    result = sync.apply_roster(1, [member(1, "Theirs"), member(2, "Orphan")])
    assert result.elsewhere == [(1, "Theirs", "Other")]
    assert user(1)[3] == "2"
    assert result.added == [(2, "Orphan")] and user(2)[3] == "1"


def test_apply_respects_a_locked_kingdom():
    with closing(sqlite3.connect("db/alliance.sqlite")) as conn, conn:
        conn.execute("UPDATE alliance_list SET state_locked = 1 WHERE alliance_id = 1")
    result = sync.apply_roster(1, [member(1, "In"), member(2, "Out", kid=912)])
    assert result.rejected == [(2, "Out")]
    assert user(2) is None


def test_short_roster_is_flagged_as_partial():
    assert sync.apply_roster(1, [member(1)], expected=5).partial
    assert not sync.apply_roster(1, [member(1)], expected=1).partial


def test_remove_members_only_touches_that_alliance():
    add_user(1, "Mine")
    add_user(2, "Theirs", alliance="2")
    assert sync.remove_members(1, [1, 2]) == 1
    assert user(1) is None and user(2) is not None


def test_monthly_schedule():
    now = datetime(2027, 3, 1)
    ago = lambda days: (now - timedelta(days=days)).isoformat()
    assert not sync.is_due({"last_sync": None, "last_attempt": None}, now)
    assert not sync.is_due({"last_sync": ago(29), "last_attempt": ago(29)}, now)
    assert sync.is_due({"last_sync": ago(30), "last_attempt": ago(30)}, now)
    assert not sync.is_due({"last_sync": ago(40), "last_attempt": ago(0)}, now)


def test_sync_alliance_records_success_only_when_the_fetch_works(monkeypatch):
    async def run():
        monkeypatch.setattr(sync.tasks.Loop, "start", lambda self: None)
        cog = sync.MightPulseSync(MagicMock(get_cog=lambda name: None))
        sync.set_alliance_setup(1, 911, "NMR")
        sync.set_api_key("kss_test")

        async def failing(*args):
            raise sync.RosterError("nope")
        monkeypatch.setattr(sync, "fetch_roster", failing)
        with pytest.raises(sync.RosterError):
            await cog.sync_alliance(1)
        assert sync.get_alliance_setup(1)["last_sync"] is None

        async def working(key, kid, tag):
            assert (key, kid, tag) == ("kss_test", 911, "NMR")
            return [member(7, "Seven", kid=None)], 1
        monkeypatch.setattr(sync, "fetch_roster", working)
        result = await cog.sync_alliance(1)
        assert result.added == [(7, "Seven")]
        assert user(7)[2] == 911
        assert sync.get_alliance_setup(1)["last_sync"]

    asyncio.run(run())


def test_manage_members_has_the_sync_button_and_panel():
    from cogs.alliance_member_operations import ManageMembersView

    async def run():
        cog = MagicMock(level_mapping={})
        view = ManageMembersView([(1, "Ann", 30, 911)], 1, "Nightmare", cog, author_id=5,
                                 alliances=[(1, "Nightmare"), (2, "Other")])
        assert "Sync from API" in [getattr(c, "label", None) for c in view.children]
        view.to_components()  # raises if a row is overfull

        panel = sync.SyncPanelView(view)
        buttons = {c.label: c for c in panel.children}
        assert buttons["Sync Now"].disabled
        assert len(sync.SetupModal(panel, is_global=True).children) == 3
        assert len(sync.SetupModal(panel, is_global=False).children) == 2
        assert sync.SetupModal(panel, is_global=False).kid_input.default == "911"

        sync.set_alliance_setup(1, 911, "NMR")
        sync.set_api_key("kss_test")
        panel.missing = [{"fid": 1, "nickname": "Ann"}]
        panel.build()
        buttons = {c.label: c for c in panel.children}
        assert not buttons["Sync Now"].disabled and "Remove 1 Missing" in buttons
        assert "NMR" in panel.embed().description and "kss_test" not in panel.embed().description

        add_user(1, "Ann")
        add_user(2, "Bob")
        await view.reload_all()
        assert [m["fid"] for m in view.all_members] == [1, 2]

    asyncio.run(run())


def test_report_fits_in_an_embed_for_a_full_alliance():
    result = sync.SyncResult(
        roster_size=100, added=[(i, "A" * 30) for i in range(100)],
        missing=[{"fid": i, "nickname": "B" * 30} for i in range(100)],
        elsewhere=[(i, "C" * 30, "Other") for i in range(100)],
        rejected=[(i, "D" * 30) for i in range(100)], partial=True)
    assert len(sync.report_embed("Nightmare", result).description) < 4096
