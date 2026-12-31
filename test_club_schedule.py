import copy
import json
import sqlite3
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
                                  {"homeAway": "away", "team": {"id": away, "displayName": "Opponent"},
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
