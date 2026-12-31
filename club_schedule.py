"""Complement football-data's competition-limited feed with ESPN's all-club schedule.

ESPN's public endpoint is not a guaranteed API contract. Reject malformed or
ambiguous results instead of interpreting them as a draw or skipping a title.
Team IDs are explicitly mapped and learned only from an overlapping fixture.
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

MAP_PATH = Path("data/espn_team_map.json")
BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer/all/teams"


def load_map():
    return json.loads(MAP_PATH.read_text("utf-8"))


def save_map(names):
    MAP_PATH.write_text(json.dumps(names, ensure_ascii=False, indent=2, sort_keys=True) + "\n", "utf-8")


def id_for(club, names):
    ids = [team_id for team_id, name in names.items() if name == club]
    if len(ids) != 1:
        raise ValueError(f"No unique ESPN team ID for {club}")
    return ids[0]


def kickoff(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def schedule(team_id, season=None, fixtures=False):
    params = {}
    if season is not None:
        params["season"] = season
    if fixtures:
        params["fixture"] = "true"
    url = f"{BASE}/{team_id}/schedule?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "UFCC/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=25) as response:
        payload = json.load(response)
    if str(payload.get("team", {}).get("id")) != team_id or not isinstance(payload.get("events"), list):
        raise ValueError("Invalid ESPN schedule or wrong team")
    return payload["events"]


def _team(item, names, champion_id, champion):
    team = item["team"]
    tid = str(team["id"])
    if tid == champion_id:
        name = champion
    else:
        name = names.get(tid, team["displayName"])
    if not name or not tid:
        raise ValueError("Unnamed team")
    return {"id": tid, "name": name, "crest": None}


def _score(item):
    value = item.get("score", {}).get("value")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0 or int(value) != value:
        raise ValueError("Missing or invalid final score")
    return int(value)


def parse_event(event, champion_id, champion, names, *, finished):
    league = event["league"]
    if "friendly" in (league["slug"] + " " + league["name"]).lower():
        return None
    if len(event["competitions"]) != 1:
        raise ValueError("Ambiguous competition")
    comp = event["competitions"][0]
    status = comp["status"]["type"]
    if finished:
        if status.get("completed") is not True or status.get("state") != "post":
            return None
    elif status.get("state") != "pre" or status.get("name") != "STATUS_SCHEDULED":
        return None
    teams = {x["homeAway"]: x for x in comp["competitors"]}
    if len(comp["competitors"]) != 2 or set(teams) != {"home", "away"}:
        raise ValueError("Ambiguous home/away")
    h, a = teams["home"], teams["away"]
    home, away = _team(h, names, champion_id, champion), _team(a, names, champion_id, champion)
    if len({home["id"], away["id"]}) != 2 or champion_id not in {home["id"], away["id"]}:
        raise ValueError("Event does not belong to champion")
    iso = kickoff(event["date"]).isoformat().replace("+00:00", "Z")
    m = {
        "id": str(event["id"]), "utcDate": iso,
        "homeTeam": home, "awayTeam": away,
        "competition": {"name": league["name"]},
        "venue": (comp.get("venue") or {}).get("fullName", ""),
        "source_url": f"https://www.espn.com/soccer/match/_/gameId/{event['id']}",
    }
    if not finished:
        for record, team in ((h, home), (a, away)):
            logos = record["team"].get("logos") or []
            valid = [logo.get("href") for logo in logos if str(logo.get("href", "")).startswith("https://a.espncdn.com/")]
            team["crest"] = valid[0] if valid else None
    if finished:
        hg, ag = _score(h), _score(a)
        # Match the existing UFCC API convention: a declared penalty winner
        # can take the title even when the goals are level.
        if hg > ag:
            winner = "HOME_TEAM"
        elif ag > hg:
            winner = "AWAY_TEAM"
        elif h.get("winner") is True and a.get("winner") is False:
            winner = "HOME_TEAM"
        elif a.get("winner") is True and h.get("winner") is False:
            winner = "AWAY_TEAM"
        elif h.get("winner") is False and a.get("winner") is False:
            winner = "DRAW"
        else:
            raise ValueError("Unclear tied-match outcome")
        if (h.get("winner") is True and winner != "HOME_TEAM") or (a.get("winner") is True and winner != "AWAY_TEAM"):
            raise ValueError("Winner conflicts with score")
        m["score"] = {"fullTime": {"home": hg, "away": ag}, "winner": winner}
    return m


def fetch_results(champion, names, since, today, anchor=None):
    tid = id_for(champion, names)
    # European season spans July–June. Include the current calendar year too
    # when necessary, for a champion playing a calendar-year competition.
    start = date.fromisoformat(since)
    years = list(range(start.year - (start.month < 7), today.year - (today.month < 7) + 1))
    if today.month < 7:
        years.append(None)
    by_id = {}
    saw_anchor = False
    for year in years:
        for event in schedule(tid, season=year):
            day = kickoff(event["date"]).date()
            if day < start or day > today:
                continue
            row = parse_event(event, tid, champion, names, finished=True)
            if row:
                if day == start:
                    if anchor is not None:
                        _, home, away, hg, ag, _ = anchor
                        expected_side = "homeTeam" if home == champion else "awayTeam"
                        if (_champion_side(row, champion) != expected_side
                                or row["score"]["fullTime"] != {"home": hg, "away": ag}):
                            raise ValueError("ESPN last match disagrees with stored score or home/away")
                    saw_anchor = True
                else:
                    by_id[row["id"]] = row
    if not saw_anchor:
        raise ValueError("ESPN schedule did not contain the last recorded match date")
    return sorted(by_id.values(), key=lambda row: row["utcDate"])


def fetch_next(champion, names, now):
    tid = id_for(champion, names)
    rows = []
    for event in schedule(tid, fixtures=True):
        if kickoff(event["date"]) <= now:
            continue
        row = parse_event(event, tid, champion, names, finished=False)
        if row:
            rows.append(row)
    return min(rows, key=lambda row: row["utcDate"], default=None)


def _day(m):
    return kickoff(m["utcDate"]).date()


def _champion_side(m, champion):
    sides = [side for side in ("homeTeam", "awayTeam") if m[side]["name"] == champion]
    if len(sides) != 1:
        raise ValueError(f"Match does not contain {champion}")
    return sides[0]


def merge_results(primary, supplemental, champion, names):
    """Merge BEFORE applying boxing transfers; a conflict stops the update.

    Same club/sides, near-identical kickoff and identical score/winner are
    required to treat two providers' matches as the same official match.
    A single team cannot play two senior official matches at the same time.
    Keep the primary provider's canonical names, learn supplemental IDs.
    """
    per_day = {}
    for m in supplemental:
        if _day(m) in per_day:
            raise ValueError("More than one ESPN fixture on the same UTC date")
        per_day[_day(m)] = m
    seen_primary = set()
    for m in primary:
        day = _day(m)
        if day in seen_primary:
            raise ValueError("More than one primary fixture on the same UTC date")
        seen_primary.add(day)
        side = _champion_side(m, champion)
        other = per_day.get(day)
        if other:
            if (
                _champion_side(other, champion) != side
                or abs((kickoff(other["utcDate"]) - kickoff(m["utcDate"])).total_seconds()) > 3600
                or other["score"]["fullTime"] != m["score"]["fullTime"]
                or other["score"]["winner"] != m["score"]["winner"]
            ):
                raise ValueError(f"Sources disagree on {day}; waiting for verification")
            for key in ("homeTeam", "awayTeam"):
                tid, canonical = other[key]["id"], m[key]["name"]
                previous = names.get(tid)
                if previous is not None and previous != canonical:
                    raise ValueError(f"Conflicting team names for ESPN ID {tid}: {previous}, {canonical}")
                names[tid] = canonical
        per_day[day] = m
    # Preserve names and IDs for an ESPN-only opponent, so a cup upset can
    # continue following the new champion without needing a football-data ID.
    for m in supplemental:
        if _day(m) not in seen_primary:
            for key in ("homeTeam", "awayTeam"):
                names.setdefault(m[key]["id"], m[key]["name"])
    return [per_day[d] for d in sorted(per_day)]


def historical_tail(last, today):
    """Use the original UFCC lineage if the all-competition feed is unavailable.

    Match the stored last result, not its sequence number (historical counts
    can differ). Accept only a consecutive, strictly dated chain following it.
    Never silently jump over a missing or ambiguous row.
    """
    from scrape_lineage import extract_all_rows, parse_date, parse_score
    last_date, last_home, last_away, last_hg, last_ag, champion = last
    year = date.fromisoformat(last_date).year // 10 * 10
    url = f"https://www.stevesfootballstats.uk/ufcc_full_results_{year}_-_{year + 10}.html"
    req = urllib.request.Request(url, headers={"User-Agent": "UFCC/1.0"})
    with urllib.request.urlopen(req, timeout=25) as response:
        rows = extract_all_rows(response.read().decode("utf-8", errors="replace"))
    records = [r for r in rows if len(r) >= 9 and r[0].strip().isdigit()]
    matches = [
        r for r in records
        if parse_date(r[1]) == last_date and (r[3], r[5]) == (last_home, last_away)
        and parse_score(r[4])[:2] == (last_hg, last_ag)
    ]
    if len(matches) != 1:
        raise ValueError("Original lineage does not uniquely confirm the last stored match")
    start = records.index(matches[0])
    rows_out = []
    number = int(matches[0][0])
    previous_date = last_date
    for r in records[start + 1:]:
        day = parse_date(r[1])
        hg, ag, result = parse_score(r[4])
        home, away = r[3], r[5]
        if not day or day <= previous_date or int(r[0]) != number + 1 or result not in {"H", "A", "D"}:
            raise ValueError("Original lineage has an incomplete or ambiguous result")
        if day > today.isoformat():
            break
        if champion not in (home, away):
            raise ValueError("Original lineage would break the current reign")
        winner = home if result == "H" else away if result == "A" else champion
        rows_out.append({
            "id": f"historical-{r[0]}", "utcDate": day + "T12:00:00Z",
            "homeTeam": {"name": home}, "awayTeam": {"name": away},
            "score": {"fullTime": {"home": hg, "away": ag},
                      "winner": {"H": "HOME_TEAM", "A": "AWAY_TEAM", "D": "DRAW"}[result]},
            "competition": {"name": r[7]}, "venue": r[8], "source_url": url,
        })
        if winner != champion:
            break
        previous_date, number = day, int(r[0])
    return rows_out
