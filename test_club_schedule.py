import copy
import json
import sqlite3
import shutil
import tempfile
from pathlib import Path
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

import club_schedule as cs
import update_from_api as updater

PSG = "Paris Saint-Germain FC"
NAMES = {"160": PSG, "7084": "Mamelodi Sundowns", "134087": "Saint-Pierre Milizac FC"}


def event(event_id, day, away, hg, ag, *, slug="fifa.intercontinental_cup", name="FIFA Intercontinental Cup"):
    return {"id": event_id, "date": day + "T16:00Z", "league": {"slug": slug, "name": name},
            "competitions": [{"status": {"type": {"state": "post", "completed": True,
                                                     "name": "STATUS_FULL_TIME"}},
                              "venue": {"fullName": "Stadium"},
                              "competitors": [
                                  {"homeAway": "home", "team": {"id": "160", "displayName": "Paris Saint-Germain"},
                                   "score": {"value": hg}, "winner": hg > ag},
                                  {"homeAway": "away", "team": {"id": away, "displayName": NAMES.get(away, "Opponent")},
                                   "score": {"value": ag}, "winner": ag > hg}]}]}


class ClubScheduleTests(unittest.TestCase):
    def row(self, e):
        return cs.parse_event(e, "160", PSG, NAMES, finished=True)

    def test_intercontinental_cup_and_french_cup(self):
        first = event("401931554", "2026-12-16", "7084", 2, 0)
        second = event("401937577", "2026-12-19", "134087", 6, 0,
                       slug="fra.coupe_de_france", name="Coupe de France")
        for item in second["competitions"][0]["competitors"]:
            item["homeAway"] = "away" if item["homeAway"] == "home" else "home"
        a, b = [updater.match_to_row(self.row(x), PSG) for x in (first, second)]
        self.assertEqual((a["home"], a["away"], a["home_goals"], a["away_goals"], a["winner"]),
                         (PSG, "Mamelodi Sundowns", 2, 0, PSG))
        self.assertEqual((b["home"], b["away"], b["home_goals"], b["away_goals"], b["winner"]),
                         ("Saint-Pierre Milizac FC", PSG, 0, 6, PSG))
        self.assertTrue(b["source_url"].endswith("401937577"))

    def test_friendly_excluded(self):
        self.assertIsNone(self.row(event("1", "2026-12-19", "7084", 0, 2,
                                         slug="club.friendly", name="Club Friendly")))

    def test_invalid_or_nonfinal_score_is_not_draw(self):
        e = event("1", "2026-12-19", "7084", 0, 0)
        e["competitions"][0]["competitors"][0]["score"] = {}
        with self.assertRaises(ValueError):
            self.row(e)
        e["competitions"][0]["status"]["type"]["completed"] = False
        self.assertIsNone(self.row(e))

    def test_championship_loss_and_penalties(self):
        loser = self.row(event("1", "2026-12-19", "7084", 0, 2))
        self.assertEqual(updater.match_to_row(loser, PSG)["winner"], "Mamelodi Sundowns")
        e = event("2", "2026-12-19", "7084", 1, 1)
        e["competitions"][0]["competitors"][1]["winner"] = True
        self.assertEqual(updater.match_to_row(self.row(e), PSG)["winner"], "Mamelodi Sundowns")

    def test_order_dedup_and_learn_opponent(self):
        names = {"160": PSG}
        e = event("1", "2026-12-16", "7084", 2, 0)
        cup = cs.parse_event(e, "160", PSG, names, finished=True)
        other = self.row(event("2", "2026-12-19", "134087", 6, 0))
        primary = copy.deepcopy(cup)
        primary["homeTeam"]["id"] = 524
        primary["awayTeam"] = {"id": 8030, "name": "Mamelodi Sundowns FC"}
        primary.pop("source_url")
        rows = cs.merge_results([primary], [other, cup], PSG, names)
        self.assertEqual(rows, [primary, other])
        self.assertEqual(names["7084"], "Mamelodi Sundowns FC")
        self.assertEqual(names["134087"], "Saint-Pierre Milizac FC")

    def test_conflicting_sources_refuse_to_advance(self):
        row = self.row(event("1", "2026-12-16", "7084", 2, 0))
        primary = copy.deepcopy(row)
        primary["score"]["fullTime"]["away"] = 1
        with self.assertRaises(ValueError):
            cs.merge_results([primary], [row], PSG, NAMES.copy())

    def test_unanchored_schedule_rejected(self):
        with patch.object(cs, "schedule", return_value=[event("1", "2026-12-16", "7084", 2, 0)]):
            with self.assertRaisesRegex(ValueError, "last recorded"):
                cs.fetch_results(PSG, NAMES, "2026-12-12", date(2026, 12, 31))

    def test_anchored_schedule_chronological_idempotent(self):
        e1 = event("anchor", "2026-12-12", "7084", 1, 0)
        e2 = event("next", "2026-12-16", "7084", 2, 0)
        with patch.object(cs, "schedule", return_value=[e2, e1, e2]):
            self.assertEqual([x["id"] for x in cs.fetch_results(PSG, NAMES, "2026-12-12", date(2026, 12, 31))], ["next"])
            self.assertEqual(cs.fetch_results(PSG, NAMES, "2026-12-16", date(2026, 12, 31)), [])

    def test_same_score_and_kickoff_but_different_rival_rejected(self):
        names = {"160": PSG}
        e = event("one", "2026-12-19", "999", 2, 0)
        e["competitions"][0]["competitors"][1]["team"]["displayName"] = "Marseille"
        espn = cs.parse_event(e, "160", PSG, names, finished=True)
        primary = copy.deepcopy(espn)
        primary["homeTeam"]["id"] = 524
        primary["awayTeam"] = {"id": 546, "name": "Racing Club de Lens"}
        with self.assertRaisesRegex(cs.ScheduleConflict, "Sources disagree"):
            cs.merge_results([primary], [espn], PSG, names)
        self.assertEqual(names, {"160": PSG})

    def test_map_updates_are_atomic_on_later_conflict(self):
        names = {"160": PSG}
        first = cs.parse_event(event("one", "2026-12-16", "7084", 2, 0),
                               "160", PSG, names, finished=True)
        second = cs.parse_event(event("two", "2026-12-19", "999", 2, 0),
                                "160", PSG, names, finished=True)
        p1, p2 = copy.deepcopy(first), copy.deepcopy(second)
        p1["awayTeam"]["name"] = "Mamelodi Sundowns FC"
        p2["awayTeam"]["name"] = "Marseille"
        with self.assertRaises(cs.ScheduleConflict):
            cs.merge_results([p1, p2], [first, second], PSG, names)
        self.assertEqual(names, {"160": PSG})

    def test_normalization_accepts_verified_orthography_but_not_reserves(self):
        self.assertTrue(cs._compatible_names("Saint-Pierre Milizac FC", "Saint Pierre Milizac"))
        self.assertTrue(cs._compatible_names("FC Córdoba", "Cordoba CF"))
        self.assertFalse(cs._compatible_names("Paris FC", "Paris Saint-Germain FC"))
        self.assertFalse(cs._compatible_names("FC Barcelona", "FC Barcelona B"))
        self.assertFalse(cs._compatible_names("Lens", "Marseille"))

    def test_anchor_wrong_rival_rejected_even_when_score_matches(self):
        e = event("wrong", "2026-12-12", "7084", 2, 0)
        anchor = ("2026-12-12", PSG, "Paris FC", 2, 0, PSG)
        with patch.object(cs, "schedule", return_value=[e]):
            with self.assertRaisesRegex(cs.ScheduleConflict, "stored opponent"):
                cs.fetch_results(PSG, NAMES, anchor[0], date(2026, 12, 31), anchor)

    def test_two_different_anchor_day_events_rejected_even_if_identical_scores(self):
        e1 = event("one", "2026-12-12", "7084", 2, 0)
        e2 = event("two", "2026-12-12", "134087", 2, 0)
        anchor = ("2026-12-12", PSG, "Mamelodi Sundowns", 2, 0, PSG)
        with patch.object(cs, "schedule", return_value=[e1, e2]):
            with self.assertRaisesRegex(cs.ScheduleConflict, "Multiple distinct"):
                cs.fetch_results(PSG, NAMES, anchor[0], date(2026, 12, 31), anchor)

    def test_repeated_same_anchor_id_is_not_a_second_fixture(self):
        e = event("one", "2026-12-12", "7084", 2, 0)
        anchor = ("2026-12-12", PSG, "Mamelodi Sundowns FC", 2, 0, PSG)
        copy_of_event = copy.deepcopy(e)
        copy_of_event["competitions"][0]["venue"]["fullName"] = "Another spelling"
        with patch.object(cs, "schedule", return_value=[e, copy_of_event]):
            self.assertEqual(cs.fetch_results(PSG, NAMES, anchor[0], date(2026, 12, 31), anchor), [])

    def test_same_anchor_id_conflicting_score_rejected(self):
        e1 = event("one", "2026-12-12", "7084", 2, 0)
        e2 = event("one", "2026-12-12", "7084", 3, 0)
        anchor = ("2026-12-12", PSG, "Mamelodi Sundowns", 2, 0, PSG)
        with patch.object(cs, "schedule", return_value=[e1, e2]):
            with self.assertRaisesRegex(cs.ScheduleConflict, "Conflicting ESPN copies"):
                cs.fetch_results(PSG, NAMES, anchor[0], date(2026, 12, 31), anchor)

    def test_historical_overlap_checks_rival_score_and_winner_not_kickoff(self):
        primary = self.row(event("1", "2026-12-16", "7084", 2, 0))
        historical = copy.deepcopy(primary)
        historical["utcDate"] = "2026-12-16T12:00Z"
        historical["awayTeam"]["name"] = "Mamelodi Sundowns FC"
        self.assertEqual(cs.verify_historical_tail([primary], [historical], PSG), [historical])
        for key in ("rival", "score", "winner"):
            wrong = copy.deepcopy(historical)
            if key == "rival":
                wrong["awayTeam"]["name"] = "Marseille"
            elif key == "score":
                wrong["score"]["fullTime"]["away"] = 1
            else:
                wrong["score"]["winner"] = "DRAW"
            with self.subTest(key=key), self.assertRaises(cs.ScheduleConflict):
                cs.verify_historical_tail([primary], [wrong], PSG)

    def test_historical_tail_cannot_skip_primary_match_before_or_after_it(self):
        historical = self.row(event("h", "2026-12-16", "7084", 2, 0))
        for day in ("2026-12-15", "2026-12-19"):
            primary = self.row(event("p", day, "134087", 2, 0))
            with self.subTest(day=day), self.assertRaises(cs.ScheduleConflict):
                cs.verify_historical_tail([primary], [historical], PSG)
        with self.assertRaises(cs.ScheduleConflict):
            cs.verify_historical_tail([historical], [], PSG)

    def test_historical_transfer_ignores_later_former_holder_match(self):
        loss = self.row(event("h", "2026-12-16", "7084", 0, 2))
        later = self.row(event("p", "2026-12-19", "134087", 1, 0))
        self.assertEqual(cs.verify_historical_tail([loss, later], [loss], PSG), [loss])

    def test_updater_anchor_conflict_does_not_fall_back_or_change_database(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "ufcc.db"
            shutil.copyfile(updater.DB_PATH, db)
            before = db.read_bytes()
            with (patch.object(updater, "DB_PATH", db),
                  patch.object(updater, "should_skip_run", return_value=False),
                  patch.object(updater, "API_KEY", ""),
                  patch.object(cs, "fetch_results", side_effect=cs.ScheduleConflict("wrong rival")),
                  patch.object(cs, "historical_tail") as fallback,
                  patch.object(cs, "save_map") as save):
                with self.assertRaises(cs.ScheduleConflict):
                    updater.run()
                fallback.assert_not_called()
                save.assert_not_called()
            self.assertEqual(db.read_bytes(), before)

    def test_updater_fallback_conflict_does_not_change_database(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "ufcc.db"
            shutil.copyfile(updater.DB_PATH, db)
            before = db.read_bytes()
            primary = self.row(event("p", "2026-12-20", "7084", 2, 0))
            historical = self.row(event("h", "2026-12-20", "134087", 2, 0))
            with (patch.object(updater, "DB_PATH", db),
                  patch.object(updater, "should_skip_run", return_value=False),
                  patch.object(updater, "API_KEY", "test"),
                  patch.object(updater, "resolve_team_id", return_value=524),
                  patch.object(updater, "fetch_finished_matches", return_value=[primary]),
                  patch.object(cs, "fetch_results", side_effect=OSError("ESPN offline")),
                  patch.object(cs, "historical_tail", return_value=[historical]),
                  patch.object(cs, "save_map") as save):
                with self.assertRaises(cs.ScheduleConflict):
                    updater.run()
                save.assert_not_called()
            self.assertEqual(db.read_bytes(), before)

    def test_next_fixture_uses_all_competitions(self):
        def fixture(day, id, slug):
            e = event(id, day, "7084", 0, 0, slug=slug)
            e["competitions"][0]["status"]["type"] = {"state": "pre", "name": "STATUS_SCHEDULED"}
            return e
        with patch.object(cs, "schedule", return_value=[
            fixture("2027-01-09", "cup", "fra.coupe_de_france"),
            fixture("2027-01-16", "league", "fra.1"),
        ]):
            self.assertEqual(cs.fetch_next(PSG, NAMES, datetime(2026, 12, 31, tzinfo=timezone.utc))["id"], "cup")

    def test_historical_anchor_and_chain(self):
        html = ("<table><tr><td>5459</td><td>12/12/2026</td><td></td><td>" + PSG +
                "</td><td>2-0</td><td>Paris FC</td><td></td><td>Ligue 1</td><td></td></tr>"
                "<tr><td>5460</td><td>16/12/2026</td><td></td><td>" + PSG +
                "</td><td>2-0</td><td>Mamelodi Sundowns</td><td></td><td>Cup</td><td></td></tr></table>")
        from io import BytesIO
        with patch.object(cs.urllib.request, "urlopen", return_value=BytesIO(html.encode())):
            rows = cs.historical_tail(("2026-12-12", PSG, "Paris FC", 2, 0, PSG), date(2026, 12, 31))
            self.assertEqual(len(rows), 1)
        with patch.object(cs.urllib.request, "urlopen", return_value=BytesIO(html.replace("5460", "5461").encode())):
            with self.assertRaisesRegex(ValueError, "ambiguous result"):
                cs.historical_tail(("2026-12-12", PSG, "Paris FC", 2, 0, PSG), date(2026, 12, 31))


if __name__ == "__main__":
    unittest.main()
