import json
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import scrape_ufwc
import ufwc_live
import ufwc_espn


def row(number, day, home, away, goals):
    names = {"ITA": "Italy", "FRA": "France", "TUR": "Turkey", "BEL": "Belgium", "GER": "Germany"}
    return {
        "matchNumber": number,
        "matchDate": int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000),
        "home": {"name": {"en": names[home]}, "fifaCode": home, "confederation": "UEFA"},
        "away": {"name": {"en": names[away]}, "fifaCode": away, "confederation": "UEFA"},
        "goals": {"home": goals[0], "away": goals[1]},
    }


def event(day, opponent, goals, venue):
    return {
        "date": day, "opponent_code": opponent,
        "champ_goals": goals[0], "opp_goals": goals[1],
        "venue": venue, "competition": "UEFA Nations League",
    }


FRANCE = {
    "champion_code": "FRA",
    "gained": event("2026-09-25", "TUR", (1, 0), "Turkey"),
    "defences": [
        event("2026-09-28", "BEL", (1, 0), "Belgium"),
        event("2026-10-02", "ITA", (1, 1), "France"),
        event("2026-10-05", "BEL", (4, 1), "France"),
    ],
    "next": None,
}
ITALY = {
    "champion_code": "ITA",
    "gained": event("2026-11-12", "FRA", (3, 1), "Italy"),
    "defences": [],
    "next": None,
}


class NationsHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.base = root / "base.json"
        self.data = root / "output"
        self.initial = [
            row(1, "2026-06-01", "ITA", "FRA", (0, 1)),
            row(2, "2026-06-25", "TUR", "FRA", (2, 1)),
        ]
        self.saved = self.initial + [
            row(3, "2026-09-25", "TUR", "FRA", (0, 1)),
            row(4, "2026-09-28", "BEL", "FRA", (0, 1)),
            row(5, "2026-10-02", "FRA", "ITA", (1, 1)),
            row(6, "2026-10-05", "FRA", "BEL", (4, 1)),
        ]
        self.save(self.initial)
        for target, value in [
            ("scrape_ufwc.BASE", self.base),
            ("scrape_ufwc.CACHE", root / "cache.json"),
            ("scrape_ufwc.DATA", self.data),
            ("ufwc_live.API_KEY", ""),
        ]:
            mock = patch(target, value)
            mock.start()
            self.addCleanup(mock.stop)

    def save(self, rows):
        self.base.write_text(json.dumps({"matches": rows}), encoding="utf-8")

    def test_champion_change_keeps_previous_reign_across_rebuilds(self):
        with patch("scrape_ufwc.fetch_json", side_effect=URLError("offline")):
            with patch("ufwc_live._wiki_infobox", return_value=FRANCE):
                scrape_ufwc.main()
            with patch("ufwc_live._wiki_infobox", return_value=ITALY):
                scrape_ufwc.main()
                scrape_ufwc.main()
        matches = json.loads((self.data / "matches.json").read_text())
        self.assertEqual([m[1] for m in matches], [
            "2026-11-12", "2026-10-05", "2026-10-02", "2026-09-28",
            "2026-09-25", "2026-06-25", "2026-06-01",
        ])
        self.assertEqual(matches[0][2:6], ["Italy", "3-1", "France", "H"])
        self.assertEqual(matches[0][8], "Italy")
        self.assertEqual(len(json.loads(self.base.read_text())["matches"]), 7)

    def test_stale_api_keeps_saved_tail_and_accepts_historical_corrections(self):
        self.save(self.saved)
        corrected = deepcopy(self.initial)
        corrected[0]["goals"]["away"] = 2
        with patch("scrape_ufwc.fetch_json", return_value={"matches": corrected}):
            result = scrape_ufwc.load_matches()
        self.assertEqual(len(result), 6)
        self.assertEqual(result[0]["goals"]["away"], 2)
        self.assertEqual(result[-1]["matchNumber"], 6)

    def test_catching_up_api_deduplicates_timezone_shift_and_home_order(self):
        self.save(self.saved)
        official = self.initial + [row(3, "2026-09-24", "FRA", "TUR", (1, 0))]
        with patch("scrape_ufwc.fetch_json", return_value={"matches": official}):
            result = scrape_ufwc.load_matches()
        self.assertEqual(len(result), 6)
        self.assertEqual(result[2], official[2])
        self.assertEqual([m["matchNumber"] for m in result], [1, 2, 3, 4, 5, 6])

    def test_failed_extension_does_not_publish_or_overwrite_snapshot(self):
        before = self.base.read_bytes()
        self.data.mkdir()
        published = self.data / "matches.json"
        published.write_text("previous published dataset")
        with patch("scrape_ufwc.fetch_json", side_effect=URLError("offline")):
            with patch("ufwc_live._wiki_infobox", return_value=ITALY):
                with self.assertRaisesRegex(ValueError, "linaje"):
                    scrape_ufwc.main()
        self.assertEqual(self.base.read_bytes(), before)
        self.assertEqual(published.read_text(), "previous published dataset")

    def test_api_correction_cannot_attach_an_unrelated_saved_tail(self):
        self.save(self.saved)
        corrected = deepcopy(self.initial)
        corrected[-1]["goals"] = {"home": 1, "away": 2}
        with patch("scrape_ufwc.fetch_json", return_value={"matches": corrected}):
            # France now holds the title, so the first saved match is still valid.
            self.assertEqual(len(scrape_ufwc.load_matches()), 6)
        corrected[-1] = row(2, "2026-06-25", "ITA", "FRA", (2, 1))
        with patch("scrape_ufwc.fetch_json", return_value={"matches": corrected}):
            with self.assertRaisesRegex(ValueError, "linaje"):
                scrape_ufwc.load_matches()

    def test_empty_api_response_cannot_erase_history(self):
        before = self.base.read_bytes()
        with patch("scrape_ufwc.fetch_json", return_value={"matches": []}):
            with self.assertRaises(ValueError):
                scrape_ufwc.load_matches()
        self.assertEqual(self.base.read_bytes(), before)


class NextFixtureTests(unittest.TestCase):
    NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)
    CODES = {"Belgium": "BEL", "Germany": "GER"}
    MATCH = {
        "champion": "Belgium", "opponent": "Germany", "is_home": True,
        "kickoff_utc": "2027-03-25T19:45:00Z", "competition": "UEFA Nations League",
        "venue": "King Baudouin Stadium",
    }

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "next_match.json"

    def event(self, kickoff, status="STATUS_SCHEDULED", home=True):
        belgium = {"id": "459", "abbreviation": "BEL", "displayName": "Belgium"}
        germany = {"id": "481", "abbreviation": "GER", "displayName": "Germany"}
        return {
            "league": {"name": "UEFA Nations League"},
            "competitions": [{
                "date": kickoff, "status": {"type": {"name": status}},
                "competitors": [
                    {"homeAway": "home", "team": belgium if home else germany},
                    {"homeAway": "away", "team": germany if home else belgium},
                ],
                "venue": {"fullName": "King Baudouin Stadium"},
            }],
        }

    def test_espn_selects_earliest_valid_future_fixture(self):
        data = {"team": {"id": "459", "abbreviation": "BEL"}, "events": [
            self.event("2027-03-28T18:45Z", home=False),
            self.event("2026-11-15T19:45Z"),
            self.event("2027-01-05T19:45Z", "STATUS_CANCELED"),
            self.event("2027-03-25T19:45Z"),
        ]}
        with patch("scrape_ufwc.fetch_json", return_value=data) as fetch:
            fixture, checked = scrape_ufwc.load_espn_next("Belgium", "BEL",
                {"GER": "Germany"}, self.NOW)
        fetch.assert_called_once_with(scrape_ufwc.ESPN_SCHEDULE.format("459"))
        self.assertTrue(checked)
        self.assertEqual(fixture, {**self.MATCH, "opponent_code": "GER",
                                   "source": "ESPN", "verification": "live"})

    def test_espn_wrong_team_is_not_verified(self):
        with patch("scrape_ufwc.fetch_json", return_value={
            "team": {"id": "123", "abbreviation": "BEL"}, "events": []}):
            self.assertEqual(scrape_ufwc.load_espn_next("Belgium", "BEL", {}, self.NOW),
                             (None, False))

    def test_missing_sources_keep_only_same_champion_future_fixture(self):
        for cached, expected in [
            (self.MATCH, {**self.MATCH, "verification": "cached"}),
            ({**self.MATCH, "champion": "Italy"}, None),
            ({**self.MATCH, "kickoff_utc": "2026-11-15T19:45:00Z"}, None),
            ({**self.MATCH, "kickoff_utc": "unknown"}, None),
            ({**self.MATCH, "kickoff_utc": "2027-03-25T19:45:00"}, None),
            ({**self.MATCH, "opponent": "Belgium"}, None),
        ]:
            with self.subTest(cached=cached):
                self.path.write_text(json.dumps(cached))
                with patch("scrape_ufwc.load_espn_next", return_value=(None, False)), \
                     patch("scrape_ufwc.load_next", return_value=None):
                    self.assertEqual(scrape_ufwc.choose_next("Belgium", self.CODES,
                        None, self.path, self.NOW), expected)

    def test_confirmed_empty_schedule_does_not_restore_cached_fixture(self):
        self.path.write_text(json.dumps(self.MATCH))
        with patch("scrape_ufwc.load_espn_next", return_value=(None, True)), \
             patch("scrape_ufwc.load_next", return_value=None):
            self.assertIsNone(scrape_ufwc.choose_next("Belgium", self.CODES,
                None, self.path, self.NOW))

    def test_new_fixture_replaces_cached_date_and_wiki_midnight(self):
        self.path.write_text(json.dumps({**self.MATCH, "kickoff_utc": "2027-02-01T20:45:00Z"}))
        espn = {**self.MATCH, "source": "ESPN"}
        wiki = {**self.MATCH, "kickoff_utc": "2027-03-25T00:00:00Z"}
        with patch("scrape_ufwc.load_espn_next", return_value=(espn, True)):
            self.assertEqual(scrape_ufwc.choose_next("Belgium", self.CODES,
                wiki, self.path, self.NOW), espn)

    def test_wiki_cannot_attach_fixture_to_wrong_champion(self):
        wiki = {"champion_code": "ITA",
                "next": {"date": "2027-03-25", "opponent_code": "GER"}}
        self.assertIsNone(ufwc_live._wiki_next(wiki, "Belgium",
                                              {"ITA": "Italy", "GER": "Germany"}))

    def test_primary_401_labels_history_snapshot(self):
        self.path.write_text(json.dumps({"matches": [row(1, "2026-11-15",
            "BEL", "ITA", (4, 1))]}))
        status = {}
        with patch("scrape_ufwc.BASE", self.path), \
             patch("scrape_ufwc.fetch_json", side_effect=HTTPError("https://www.theufwc.com/api/matches",
                   401, "Unauthorized", None, None)):
            rows = scrape_ufwc.load_matches(status)
        self.assertEqual(rows[0]["matchNumber"], 1)
        self.assertEqual(status["history_source"], "saved_snapshot")
        self.assertIn("unavailable", status["history_warning"])


class ESPNResultsTests(unittest.TestCase):
    NOW = datetime(2027, 3, 31, tzinfo=timezone.utc)
    BASE = [row(1, "2026-11-15", "BEL", "ITA", (4, 1)),
            row(2, "2027-03-20", "BEL", "FRA", (2, 0))]
    IDS = {"BEL": "459", "GER": "481", "ITA": "162", "FRA": "478", "TUR": "465"}

    @classmethod
    def game(cls, ident, day, home, away, hs, aws, *,
             status="STATUS_FULL_TIME", completed=True, penalties=None):
        def side(code, position, score, winner, shootout=None):
            value = {"value": score, "displayValue": str(score)}
            if shootout is not None:
                value["shootoutScore"] = shootout
            return {"homeAway": position, "team": {"id": cls.IDS[code], "abbreviation": code},
                    "score": value, "winner": winner}
        if penalties:
            hw, aw = penalties[0] > penalties[1], penalties[1] > penalties[0]
        else:
            hw, aw = hs > aws, aws > hs
        return {"id": ident, "date": day + "T19:45Z", "league": {"slug": "uefa.nations"},
                "competitions": [{"status": {"type": {"name": status, "completed": completed}},
                    "competitors": [side(home, "home", hs, hw, penalties[0] if penalties else None),
                                    side(away, "away", aws, aw, penalties[1] if penalties else None)]}]}

    def run_results(self, schedules, rows=None, failure=False):
        status = {}
        def fetch(url):
            if failure:
                raise URLError("offline")
            team_id = url.split("/teams/")[1].split("/")[0]
            code = next(c for c, ident in self.IDS.items() if ident == team_id)
            return {"team": {"id": team_id, "abbreviation": code}, "events": schedules[code]}
        base = deepcopy(rows if rows is not None else self.BASE)
        extended = ufwc_espn.extend_results(base, fetch, self.NOW, status)
        self.assertEqual(base, rows if rows is not None else self.BASE)
        return extended, status

    def anchor(self):
        return self.game("anchor", "2027-03-20", "BEL", "FRA", 2, 0)

    def test_title_handoff_then_successor_defence_with_dup_seasons(self):
        transfer = self.game("transfer", "2027-03-25", "BEL", "GER", 0, 1)
        defence = self.game("defence", "2027-03-28", "GER", "BEL", 1, 1)
        # Later Belgium loss after the title has left must not be inserted.
        other = self.game("other", "2027-03-30", "BEL", "FRA", 1, 4)
        # Germany occurs earlier in the actual lineage.
        base = [row(0, "2026-01-01", "GER", "BEL", (0, 1))] + self.BASE
        result, status = self.run_results({"BEL": [other, transfer, self.anchor(), defence],
                                            "GER": [defence, transfer]}, base)
        self.assertEqual(len(result), len(base) + 2)
        self.assertEqual(ufwc_live._current_champion(result), "Germany")
        self.assertEqual(result[-1]["goals"]["home"], 1)
        self.assertEqual(status["results_verification"], "espn_anchor_matched")
        # Rebuild from its persisted tail also stays idempotent.
        again, _ = self.run_results({"GER": [defence, transfer]}, result)
        self.assertEqual(result, again)

    def test_anchor_mismatch_refuses_new_result(self):
        wrong = self.game("anchor", "2027-03-20", "BEL", "FRA", 0, 1)
        after = self.game("after", "2027-03-25", "BEL", "FRA", 1, 0)
        result, status = self.run_results({"BEL": [wrong, after]})
        self.assertEqual(result, self.BASE)
        self.assertEqual(status["results_verification"], "espn_unconfirmed")

    def test_missing_score_cannot_skip_a_match(self):
        valid = self.game("first", "2027-03-21", "BEL", "ITA", 1, 0)
        malformed = self.game("second", "2027-03-25", "BEL", "FRA", 2, 0)
        del malformed["competitions"][0]["competitors"][0]["score"]
        later = self.game("third", "2027-03-28", "BEL", "FRA", 1, 0)
        result, status = self.run_results({"BEL": [self.anchor(), valid, malformed, later]})
        self.assertEqual(result, self.BASE)
        self.assertEqual(status["results_verification"], "espn_unconfirmed")

    def test_unknown_competition_and_pending_result_fail_closed(self):
        for event in [self.game("later", "2027-03-25", "BEL", "FRA", 1, 0,
                                status="STATUS_SCHEDULED", completed=False),
                      self.game("later", "2027-03-25", "BEL", "FRA", 1, 0)]:
            if event["competitions"][0]["status"]["type"]["completed"]:
                event["league"]["slug"] = "uefa.women"
            result, status = self.run_results({"BEL": [self.anchor(), event]})
            self.assertEqual(result, self.BASE)
            self.assertEqual(status["results_verification"], "espn_unconfirmed")

    def test_espn_offline_does_not_claim_confirmation(self):
        result, status = self.run_results({}, failure=True)
        self.assertEqual(result, self.BASE)
        self.assertEqual(status["results_verification"], "espn_unconfirmed")

    def test_penalty_scores_required_before_title_changes(self):
        base = [row(0, "2026-01-01", "GER", "BEL", (0, 1))] + self.BASE
        shootout = self.game("pen", "2027-03-25", "BEL", "GER", 1, 1,
                            status="STATUS_FINAL_PEN", penalties=(3, 4))
        result, status = self.run_results({"BEL": [self.anchor(), shootout],
                                           "GER": [shootout]}, base)
        self.assertEqual(ufwc_live._current_champion(result), "Germany")
        self.assertEqual(result[-1]["penalties"], {"home": 3, "away": 4})
        del shootout["competitions"][0]["competitors"][1]["score"]["shootoutScore"]
        result, status = self.run_results({"BEL": [self.anchor(), shootout]}, base)
        self.assertEqual(result, base)
        self.assertEqual(status["results_verification"], "espn_unconfirmed")


if __name__ == "__main__":
    unittest.main()
