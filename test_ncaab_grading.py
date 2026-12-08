"""Offline NCAAB scoreboard regressions against the real settlement store."""
from datetime import datetime, timezone
import json
import shutil
import subprocess

import pytest

import history_store
import result_collector as rc
from history_store import HistoryStore, game_key
from test_result_collector import event, game


NOW = datetime(2026, 11, 26, tzinfo=timezone.utc)
PITT_START = "2026-11-24T18:30:00Z"
DUQ_STARTS = ("2026-11-25T00:30:00Z", "2026-11-25T01:15:00Z")


@pytest.fixture
def store(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(history_store, "datetime", Clock)
    return HistoryStore("sqlite:///:memory:")


def add_game(store, away, home, start, labels=()):
    matchup = f"{away} vs {home}"
    for side, label in (("away", away), ("home", home), *labels):
        store.insert_snapshot(dict(sport="NCAAB", matchup=matchup, event_start_utc=start,
                                   observed_at_utc="2026-11-01T00:00:00Z", market="Spread",
                                   selection_side=side, selection=label, best_line="-3.5"))
    return game_key("NCAAB", matchup, start)


def final(event_id="401906806", away="OU", home="PITT", start=PITT_START,
          scores=(68, 79), neutral=True):
    payload = event(event_id=event_id, away=away, home=home, date=start, scores=scores)
    if neutral is not None:
        payload["competitions"][0]["neutralSite"] = neutral
    return rc.parse_event(payload, "NCAAB")


def collect(store, *events):
    return rc.collect_results(store, lambda sport, date: events, now=NOW)


def test_reversed_neutral_initial_correction_and_idempotency(store):
    add_game(store, "PITT", "OKLA", PITT_START)
    provider = final()
    assert collect(store, provider)["new_results_recorded"] == 1
    original, = store.results()
    assert (original["away_score"], original["home_score"]) == (79, 68)
    assert provider["away_score"] == 68  # no mutation of shared ESPN data
    corrected = final(scores=(69, 81))
    assert collect(store, corrected)["corrected_results_updated"] == 1
    repeat = collect(store, corrected)
    assert repeat["new_results_recorded"] == repeat["corrected_results_updated"] == 0
    row, = store.results()
    assert (row["away_score"], row["home_score"]) == (81, 69)
    assert row["settled_at_utc"] == original["settled_at_utc"]
    assert row["external_event_id"] == "401906806"
    assert row["result_source"] == "espn_scoreboard" and row["source_status"] == "final"
    assert collect(store, final(event_id="other"))["unmatched_skipped"] == 1
    assert store.results() == [row]


@pytest.mark.parametrize("flag", [None, False, "true", 1])
def test_reversal_requires_explicit_neutral_boolean(store, flag):
    add_game(store, "PITT", "OKLA", PITT_START)
    assert collect(store, final(neutral=flag))["unmatched_skipped"] == 1
    assert not store.results()


def test_reversal_preserves_time_sport_and_ambiguity_guards(store):
    add_game(store, "PITT", "OKLA", PITT_START)
    assert collect(store, final(start="2026-11-25T06:30:01Z"))["unmatched_skipped"] == 1
    assert collect(store, final(), final("other", "PITT", "OU"))["ambiguous_skipped"] == 1
    with pytest.raises(ValueError, match="conflicting duplicate"):
        collect(store, final(), final(neutral=False))
    assert not store.results()
    nba = game(sport="NBA", away_team="PITT", home_team="OU", event_start_utc=PITT_START)
    assert rc.match_stored_game(nba, [dict(final(), sport="NBA")])["status"] == "unmatched"


@pytest.mark.parametrize("source,espn", [("DET", "DETM"), ("TARL", "TAR"),
                                         ("JAC", "JAX"), ("HP", "HPU")])
def test_alias_is_exact_and_ncaab_only(source, espn):
    stored = game(sport="NCAAB", away_team=source, home_team="PITT", event_start_utc=PITT_START)
    provider = final(away=espn, neutral=False)
    provider["away"]["name"] = "Titans"
    assert rc.match_stored_game(stored, [provider])["status"] == "matched"
    assert rc.normalize_team("NBA", source) != rc.normalize_team("NBA", espn)
    for invalid in (source + "X", "Titans"):
        assert rc.match_stored_game(dict(stored, away_team=invalid), [provider])["status"] == "unmatched"


def test_labels_are_cleaned_only_for_identity_and_keep_old_conflicts(store):
    add_game(store, "LSUNO", "MASSL", PITT_START,
             [("away", "LSUNO (-3.5)"), ("home", "MASSL (+4)"), ("home", "MASSL (+3.5)")])
    before = store.snapshots()
    provider = final(away="NOLA", home="UML", neutral=False)
    assert collect(store, provider)["new_results_recorded"] == 1
    assert collect(store, provider)["matched_finals"] == 1
    assert store.snapshots() == before
    store.insert_snapshot(dict(before[0], selection_side="away", selection="OTHER (-3.5)",
                               observed_at_utc="2026-10-01T00:00:00Z"))
    assert collect(store, provider)["incomplete_identity_skipped"] == 1
    assert store.recently_settled_games(NOW)[0]["away_team"] is None


def _pglite_identities(sql, snapshots):
    """Optional local integration test. Make @electric-sql/pglite available on NODE_PATH."""
    node = shutil.which("node")
    if not node or subprocess.run(
        [node, "-e", "require.resolve('@electric-sql/pglite')"], capture_output=True
    ).returncode:
        pytest.skip("embedded PostgreSQL requires Node and @electric-sql/pglite")
    script = """
        const { PGlite } = require('@electric-sql/pglite');
        const { sql, snapshots } = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
        (async () => {
            const db = new PGlite();
            await db.query('CREATE TEMP TABLE snapshots AS SELECT * FROM jsonb_to_recordset($1::jsonb) ' +
                'AS s(game_key text, sport text, market text, selection_side text, selection text, best_line text)',
                [JSON.stringify(snapshots)]);
            const read = async () => (await db.query('SELECT * FROM snapshots ORDER BY game_key, selection')).rows;
            const before = await read();
            const { rows } = await db.query(sql);
            require('node:assert/strict').deepEqual(await read(), before);
            await db.close();
            console.log(JSON.stringify(rows));
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """
    run = subprocess.run([node, "-e", script], input=json.dumps(dict(sql=sql, snapshots=snapshots)),
                         text=True, stdout=subprocess.PIPE, check=True, timeout=60)
    return json.loads(run.stdout)


@pytest.mark.parametrize("engine", ["sqlite", "pglite"])
def test_multiline_spreads_preserve_identity_qualifiers_and_raw_labels(store, engine):
    clean = add_game(store, "LSUNO", "MASSL", PITT_START, [
        ("away", "LSUNO \n (-3.5)"), ("home", "MASSL \n (-1.5)"), ("home", "MASSL \n (-2.5)"),
    ])
    qualified = add_game(store, "Miami (OH)", "PITT", PITT_START,
                         [("away", "Miami (OH) \n (+4.5)")])
    conflict = add_game(store, "Miami (OH)", "MASSL", PITT_START,
                        [("away", "Miami (FL) \n (-3.5)"), ("home", "OTHER \n (-2.5)")])
    before = store.snapshots()
    assert {r["selection"] for r in before if r["game_key"] == clean} == {
        "LSUNO", "LSUNO \n (-3.5)", "MASSL", "MASSL \n (-1.5)", "MASSL \n (-2.5)",
    }
    sql = store._game_identity_query("SELECT DISTINCT game_key FROM snapshots")
    rows = store.rows(store.execute(sql)) if engine == "sqlite" else _pglite_identities(sql, before)
    assert {r["game_key"]: (r["away_team"], r["home_team"]) for r in rows} == {
        clean: ("LSUNO", "MASSL"), qualified: ("Miami (OH)", "PITT"), conflict: (None, None),
    }
    assert store.snapshots() == before


def duq_final():
    return final("401920414", "DUQ", "HPU", "2026-11-25T01:45:00Z", (70, 75))


def test_old_school_qualifier_conflict_is_not_a_line(store):
    add_game(store, "Miami (OH)", "PITT", PITT_START, [("away", "Miami (FL) (-3.5)")])
    assert store.unresolved_games(NOW, lookback_days=14)[0]["away_team"] is None
    assert collect(store, final(away="Miami (OH)"))["incomplete_identity_skipped"] == 1
    assert not store.results()


def test_multiple_existing_owners_are_reported_without_rewriting_either(store):
    for start in DUQ_STARTS:
        add_game(store, "DUQ", "HP", start)
        store.record_game_result("NCAAB", "DUQ vs HP", start, 69, 75,
                                 external_event_id="401920414", settled_at_utc="2026-11-25T05:00:00Z")
    before = store.results()
    summary = collect(store, duq_final())
    assert summary["collision_skipped"] == 2
    assert summary["corrected_results_updated"] == 0
    assert store.results() == before


@pytest.mark.parametrize("starts", [DUQ_STARTS, DUQ_STARTS[::-1]])
def test_two_pending_keys_never_choose_nearest_or_first(store, starts):
    keys = [add_game(store, "DUQ", "HP", start) for start in starts]
    for _ in range(2):
        summary = collect(store, duq_final())
        assert summary["collision_skipped"] == summary["by_sport"]["NCAAB"]["collision_skipped"] == 2
        assert summary["collisions"]["401920414"] == {"candidates": sorted(keys), "owners": []}
        assert summary["new_results_recorded"] == summary["matched_finals"] == 0
        report = rc.format_summary(summary)
        assert "401920414" in report and all(key in report for key in keys)
        assert not store.results()


def test_aging_out_does_not_break_collision_tie(store):
    keys = [add_game(store, "DUQ", "HP", start) for start in DUQ_STARTS]
    now = datetime(2026, 12, 9, 1, tzinfo=timezone.utc)
    summary = rc.collect_results(store, lambda sport, date: [duq_final()], now=now)
    assert summary["unresolved_checked"] == summary["collision_skipped"] == 1
    assert summary["collisions"]["401920414"]["candidates"] == sorted(keys)
    assert not store.results()


def test_ambiguous_key_cannot_silently_release_shared_final(store):
    for start in DUQ_STARTS:
        add_game(store, "DUQ", "HP", start)
    other = final("other", "DUQ", "HPU", "2026-11-24T13:00:00Z")
    summary = collect(store, other, duq_final())
    assert summary["ambiguous_skipped"] == summary["collision_skipped"] == 1
    assert not store.results()


@pytest.mark.parametrize("recent", [False, True])
def test_existing_event_binding_blocks_other_key_even_outside_corrections(store, recent):
    owner, duplicate = [add_game(store, "DUQ", "HP", start) for start in DUQ_STARTS]
    settled = "2026-11-25T05:00:00Z"
    store.record_game_result("NCAAB", "DUQ vs HP", DUQ_STARTS[0], 69, 75,
                             external_event_id="401920414", settled_at_utc=settled)
    now = NOW if recent else datetime(2026, 11, 28, tzinfo=timezone.utc)
    summary = rc.collect_results(store, lambda sport, date: [duq_final()], now=now)
    assert summary["collision_skipped"] == 1
    assert summary["corrected_results_updated"] == int(recent)
    assert summary["collisions"]["401920414"]["owners"] == [owner]
    assert duplicate in summary["collisions"]["401920414"]["candidates"]
    row, = store.results()
    assert row["game_key"] == owner and row["settled_at_utc"] == settled
    assert row["away_score"] == (70 if recent else 69)
