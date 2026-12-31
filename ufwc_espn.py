"""Conservative, anchor-verified ESPN results fallback for mapped men's nations."""
from datetime import datetime, timezone

from ufwc_live import _build_row, _current_champion, _index, _iso_from_ms, _winner_name

# IDs directly observed in ESPN senior national-team schedules.
TEAM_IDS = {"BEL": "459", "GER": "481", "ITA": "162", "FRA": "478", "TUR": "465"}
SCHEDULE = "https://site.api.espn.com/apis/site/v2/sports/soccer/all/teams/{}/schedule"
# Only verified senior men's competitions. An unrecognized completed fixture
# is a reason to stop, not to silently skip a match and corrupt the lineage.
LEAGUES = {"uefa.nations", "uefa.euro", "uefa.euroq", "fifa.world",
           "fifa.friendly", "fifa.worldq.uefa"}
FINAL = {"STATUS_FINAL", "STATUS_FULL_TIME", "STATUS_FINAL_AET", "STATUS_FINAL_PEN"}
NON_MATCH = {"STATUS_CANCELED", "STATUS_CANCELLED", "STATUS_POSTPONED"}


def _integer(value):
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value >= 0 and value == int(value)):
        return int(value)
    raise ValueError("missing or non-integer score")


def _day(event):
    dt = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("fixture date without timezone")
    return dt.astimezone(timezone.utc)


def _result(event, current_code, team_id):
    """Return canonical result identity; no guessed goals or shootout scores."""
    if (event.get("league") or {}).get("slug") not in LEAGUES:
        raise ValueError("unrecognized senior competition")
    comp = event["competitions"][0]
    status = comp["status"]["type"]
    if status["name"] not in FINAL or status.get("completed") is not True:
        raise ValueError("match not confirmed final")
    sides = {c["homeAway"]: c for c in comp["competitors"]}
    if len(comp["competitors"]) != 2 or set(sides) != {"home", "away"}:
        raise ValueError("unexpected competitors")
    h, a = sides["home"], sides["away"]
    hc, ac = h["team"]["abbreviation"], a["team"]["abbreviation"]
    if (hc == ac or current_code not in (hc, ac)
            or str((h if hc == current_code else a)["team"]["id"]) != team_id):
        raise ValueError("result does not involve expected nation")
    hg, ag = _integer(h["score"]["value"]), _integer(a["score"]["value"])
    penalties = None
    hw, aw = h.get("winner"), a.get("winner")
    # ESPN's result winner can refer to an aggregate tie. For ordinary finals,
    # use goals of this individual match only. For a shootout, require actual
    # per-team shootout scores; never infer or invent them from winner flags.
    if status["name"] == "STATUS_FINAL_PEN":
        if hg != ag:
            raise ValueError("shootout result without tied match score")
        ph = _integer(h["score"].get("shootoutScore"))
        pa = _integer(a["score"].get("shootoutScore"))
        if ph == pa or hw != (ph > pa) or aw != (pa > ph):
            raise ValueError("ambiguous shootout winner")
        penalties = {"home": ph, "away": pa}
    return hc, ac, hg, ag, penalties


def _anchor_result(row):
    return (row["home"]["fifaCode"], row["away"]["fifaCode"],
            row["goals"]["home"], row["goals"]["away"], row.get("penalties"))


def _load_schedule(fetch, code, team_id, since, now):
    years = range(int(since[:4]), now.year + 1)
    if len(years) > 2:
        raise ValueError("anchor older than supported schedule window")
    events = {}
    for year in years:
        payload = fetch(SCHEDULE.format(team_id) + "?season=" + str(year))
        team = payload["team"]
        if str(team["id"]) != team_id or team["abbreviation"] != code:
            raise ValueError("schedule returned another team")
        if not isinstance(payload.get("events"), list):
            raise ValueError("missing schedule events")
        for e in payload["events"]:
            ident = e["id"]
            when = _day(e)
            # Ignore distant old data before parsing score/competition.
            if when.date().isoformat() < since:
                continue
            if ident in events:
                old = events[ident]
                if (old["date"] != e["date"] or old.get("competitions") != e.get("competitions")):
                    # Fresh feeds may include changing odds/ticket links;
                    # compare only scoreboard and status, not descriptive metadata.
                    def core(event):
                        c = event["competitions"][0]
                        return (event["date"], c["status"]["type"]["name"],
                                [(x["team"]["id"], x.get("score", {}).get("value"),
                                  x.get("score", {}).get("shootoutScore")) for x in c["competitors"]])
                    if core(old) != core(e):
                        raise ValueError("conflicting duplicate schedule event")
            events[ident] = e
    return sorted(events.values(), key=_day)


def extend_results(rows, fetch, now, status):
    if not rows:
        return rows
    original = list(rows)
    extended = list(rows)
    names, codes, confeds = _index(extended)
    champion = _current_champion(extended)
    added = 0
    def incomplete(message):
        status["results_verification"] = "espn_unconfirmed"
        status["results_warning"] = message
        print("::warning::" + message)

    # Work in a separate candidate list: a conflicting anchor or unsupported
    # result must not alter existing rows or skip ahead to a later match.
    try:
        for _ in range(11):
            code = codes.get(champion)
            team_id = TEAM_IDS.get(code)
            if team_id is None:
                incomplete("ESPN results not independently checked for the current national champion.")
                return extended
            anchor = extended[-1]
            since = _iso_from_ms(anchor["matchDate"])
            schedule = _load_schedule(fetch, code, team_id, since, now)
            ah, aa, hg, ag, pen = _anchor_result(anchor)
            candidates = []
            for event in schedule:
                if _day(event).date().isoformat() != since:
                    continue
                comp = event["competitions"][0]
                pair = {x["team"]["abbreviation"] for x in comp["competitors"]}
                if pair == {ah, aa}:
                    result = _result(event, code, team_id)
                    # Compare exact home/away, score and real penalties.
                    if result != (ah, aa, hg, ag, pen):
                        raise ValueError("last saved title result conflicts with ESPN")
                    candidates.append(event)
            if len(candidates) != 1:
                raise ValueError("last saved title match not uniquely confirmed by ESPN")
            cutoff = _day(candidates[0])
            changed = False
            for event in schedule:
                when = _day(event)
                if when <= cutoff or when > now:
                    continue
                comp = event["competitions"][0]
                st = comp["status"]["type"]
                if st["name"] in NON_MATCH:
                    continue
                if when.date().isoformat() == since:
                    raise ValueError("multiple national matches on anchor date")
                # A fixture in progress or still scheduled could precede later
                # matches; do not extend until its result is known.
                hc, ac, hs, aws, penalties = _result(event, code, team_id)
                if hc not in names or ac not in names:
                    raise ValueError("unknown opposing nation code")
                hn, an = names[hc], names[ac]
                new_champion = _winner_name(hn, an, hs, aws, penalties, champion)
                extended.append(_build_row(
                    match_no=extended[-1]["matchNumber"] + 1,
                    iso_dt=when.isoformat(),
                    home_ident=(hn, hc, confeds.get(hn, "Other")),
                    away_ident=(an, ac, confeds.get(an, "Other")),
                    home_goals=hs, away_goals=aws, penalties=penalties,
                ))
                added += 1
                if new_champion != champion:
                    champion = new_champion
                    changed = True
                    break
            if not changed:
                status["results_verification"] = "espn_anchor_matched"
                status.pop("results_warning", None)
                print(f"ESPN results: last title match independently confirmed; +{added}, champion {champion}.")
                return extended
        raise ValueError("maximum champion handoffs exceeded")
    except Exception as exc:
        incomplete("ESPN results not independently confirmed; previously saved lineage retained.")
        print(f"WARN: ESPN results fallback stopped: {exc}")
        return original
