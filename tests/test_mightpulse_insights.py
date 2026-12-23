"""MightPulse insights: batch parsing, stats growth, troop tiers, events, scouting and views."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import date
from unittest.mock import MagicMock

import pytest

from cogs import mightpulse_insights as insights
from cogs import mightpulse_sync as sync


@pytest.fixture(autouse=True)
def databases(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "db").mkdir()
    with closing(sqlite3.connect("db/users.sqlite")) as conn, conn:
        conn.execute("CREATE TABLE users (fid INTEGER PRIMARY KEY, nickname TEXT, alliance TEXT)")
        conn.executemany("INSERT INTO users VALUES (?, ?, ?)",
                         [(1, "Ann", "1"), (2, "Bob", "1"), (3, "Other", "2")])
    with closing(sqlite3.connect("db/alliance.sqlite")) as conn, conn:
        conn.execute("CREATE TABLE alliance_list (alliance_id INTEGER PRIMARY KEY, name TEXT, kid INTEGER)")
        conn.execute("INSERT INTO alliance_list VALUES (1, 'Nightmare', 911)")
    sync.set_api_key("kss_test")


def stats_entry(troop, **extra):
    return {"stats": {"troop_power": {"value": troop, "rank": 1}, "master_power": None}, **extra}


@pytest.mark.parametrize("players", [
    [{"governor_id": 1}, {"player": {"governor_id": 2}}],
    {"1": {}, "2": {"nick_name": "Bob"}},
])
def test_batch_entries_accepts_a_list_or_a_map(players):
    found, pending = insights.batch_entries({"players": players, "pending": [{"id": 9}]})
    assert sorted(found) == [1, 2] and pending == 1


def test_batch_entries_refuses_an_unknown_shape():
    with pytest.raises(sync.ApiError):
        insights.batch_entries({"ok": True})


def test_stats_growth_uses_the_month_old_snapshot():
    insights.save_stats({1: stats_entry(100)}, date(2027, 1, 1))
    insights.save_stats({1: stats_entry(150)}, date(2027, 2, 1))
    insights.save_stats({1: stats_entry(170)}, date(2027, 2, 20))
    insights.save_stats({1: stats_entry(200), 2: stats_entry(500), 3: stats_entry(900)},
                        date(2027, 3, 5))
    rows = insights.stat_ranking(1, "troop_power")
    assert [(r[0], r[2], r[3], r[4]) for r in rows] == [
        (2, 500, None, None), (1, 200, 50, "2027-02-01")]
    assert "(+50)" in insights.stat_lines(rows)[1]
    assert insights.stat_ranking(1, "research_power") == []


def test_players_without_stats_are_not_saved():
    assert insights.save_stats({1: {"stats": None}, 2: {}}, date(2027, 1, 1)) == 0


def test_troops_are_saved_and_ranked():
    troops = lambda tier, tg: {"infantry": {"tier": tier, "truegold": tg > 0, "truegold_level": tg},
                               "cavalry": None}
    assert insights.save_troops({1: {"troops": troops(10, 0)},
                                 2: {"player": {"troops": troops(11, 4)}}}, date(2027, 1, 1)) == 2
    rows = insights.troop_ranking(1, "infantry")
    assert [r[0] for r in rows] == [2, 1]
    assert insights.troop_lines(rows)[0] == "Bob: Inf T11 TG4 · Cav ? · Arc ?"
    assert insights.troop_summary(rows) == "Infantry: 1 at T11"


def test_event_list_and_placements():
    events = insights.parse_event_list({"ok": True, "events": [
        {"event_id": "all_out:2026-11-01_2026-11-02", "date_key": "2026-11-01_2026-11-02", "name": "All Out"},
        {"slug": "officer_project", "date_key": "2026-10-01_2026-10-02"},
        {"date_key": "2026-10-01_2026-10-02"},
    ]})
    assert [(e["event"], e["name"]) for e in events] == [
        ("all_out", "All Out"), ("officer_project", "Officer Project")]

    boards = insights.event_placements({"boards": [
        {"name": "Overall", "rows": [{"rank": 1, "score": 5000, "governor_id": 99},
                                     {"rank": 7, "score": 1250400, "governor_id": 2},
                                     {"rank": 8, "score": 1, "governor_id": None}]},
        {"key": "stage_1", "rows": []},
    ]}, insights.members_of(1))
    assert boards == [("Overall", [(7, 1250400, 2, "Bob")])]
    assert insights.placement_lines(boards) == ["**Overall**", "`#7` Bob 1.3M"]


def test_scouting_compares_two_kingdoms(monkeypatch):
    async def fake(key, url, **kwargs):
        if "ranks" in url:
            return {"rows": [{"abbr": "BIG", "name": "Big", "score": 2_000_000_000}]}
        kid = 911 if url.endswith("/911") else 912
        return {"ok": True, "kingdom": {"kid": kid, "power": kid * 1_000_000, "active_7d": 50}}
    monkeypatch.setattr(insights, "api_get", fake)
    text = asyncio.run(insights.scout(1, 912)).description
    assert "#911" in text and "912.0M" in text and "[BIG] Big 2.0B" in text


def test_update_stats_batches_by_fifty(monkeypatch):
    with closing(sqlite3.connect("db/users.sqlite")) as conn, conn:
        conn.executemany("INSERT INTO users VALUES (?, 'x', '1')", [(i,) for i in range(100, 160)])
    sizes = []

    async def fake(key, url, **kwargs):
        ids = url.split("ids=")[1].split("&")[0].split(",")
        sizes.append(len(ids))
        assert kwargs["retries"] > 0
        return {"players": [dict(stats_entry(10), governor_id=int(i)) for i in ids]}
    monkeypatch.setattr(insights, "api_get", fake)
    note = asyncio.run(insights.update_stats(1))
    assert sizes == [50, 12] and "62 of 62" in note


def test_views_build_and_page():
    async def run():
        parent = MagicMock(author_id=5, alliance_id=1, alliance_name="Nightmare")
        menu = insights.InsightsView(parent)
        menu.to_components()
        empty = insights.ReportView(5, menu._load_stats, choices=insights.STAT_METRICS)
        assert [c.label for c in empty.children if getattr(c, "label", None) == "Share"]
        assert "No stats saved" in empty.embed().description
        big = insights.ReportView(5, lambda _: ("T", "H", [f"line {i}" for i in range(45)]),
                                  update=lambda: None)
        big.to_components()
        assert "Page 1/3" == big.embed().footer.text
        insights.ReportView(5, menu._load_troops, choices={"infantry": "Sort by Infantry"}).to_components()
        insights.EventPickView(5, [1], "Nightmare", [{"event": "all_out", "date_key": "a_b", "name": "All Out"}]).to_components()

    asyncio.run(run())


def test_rate_limit_delay():
    assert sync._retry_delay("12") == 12 and sync._retry_delay(None) == 60
    assert sync._retry_delay("9999") == 65


def test_event_view_switches_to_the_whole_kingdom():
    payload = {"boards": [
        {"name": "Overall", "rows": [
            {"rank": r, "score": 1000 - r, "governor_id": 2 if r == 30 else 500 + r,
             "current": {"nick_name": "Bob" if r == 30 else f"P{r}", "kingdom": 911, "alliance_abbr": "NMR"}}
            for r in range(1, 46)]},
        {"name": "Kingdoms", "rows": [{"rank": 1, "kingdom": 912, "score": 50},
                                      {"rank": 2, "kingdom": 911, "score": 40}]},
    ]}
    members = insights.members_of(1)
    everyone = insights.full_boards(payload, members, 911)
    assert everyone[0][1][29] == "`#30` **Bob** [NMR] 970"
    assert everyone[1][1] == ["`#1` Kingdom #912 50", "`#2` **Kingdom #911** 40"]
    cross = insights.full_boards({"boards": [{"rows": [
        {"rank": 1, "score": 5, "governor_id": 7, "current": {"nick_name": "Far", "kingdom": 912}}]}]},
        members, 911)
    assert cross[0][1] == ["`#1` Far #912 5"]

    async def run():
        view = insights.EventResultView(
            5, {"name": "All Out", "date_key": "a_b"}, "Nightmare",
            insights.event_placements(payload, members), everyone)
        labels = lambda: [getattr(c, "label", None) for c in view.children]
        assert "Whole Kingdom" in labels() and "Nightmare" in view.embed().title
        assert not any(type(c).__name__ == "Select" for c in view.children)

        view.whole_kingdom = True
        view.refresh()
        view.to_components()
        assert "My Alliance" in labels() and view.embed().footer.text == "Page 1/3"
        select = next(c for c in view.children if type(c).__name__ == "Select")
        assert [o.label for o in select.options] == ["Overall", "Kingdoms"]
        view.choice = "1"
        view.refresh()
        assert "Kingdom #912" in view.embed().description

        view.whole_kingdom = False
        view.refresh()
        assert "Nightmare" in view.embed().title and view.choice is None

    asyncio.run(run())
