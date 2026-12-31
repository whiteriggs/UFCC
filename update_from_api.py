"""
Actualización incremental del linaje UFCC con football-data.org (API v4).

Lee el campeón actual de ufcc.db, pide sus partidos FINISHED desde la última
fecha en BD, los inserta aplicando la regla "boxing" y actualiza reigns.
Si el campeón cambia, vuelve a empezar con el nuevo (hasta MAX_CHAMPION_SWAPS).

Auth: header `X-Auth-Token` con $FOOTBALL_DATA_KEY.
Cobertura free: PL, ELC, BL1, SA, PD, FL1, PPL, DED, BSA, CL, EC, WC.
Si el campeón cae fuera de esas ligas, el script lo loggea y añades su id
manualmente a data/api_team_map.json.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import club_schedule

DB_PATH = Path("ufcc.db")
TEAM_MAP_PATH = Path("data/api_team_map.json")
CRESTS_DIR = Path("crests")
API_BASE = "https://api.football-data.org/v4"
API_KEY = os.environ.get("FOOTBALL_DATA_KEY", "").strip()
MAX_CHAMPION_SWAPS = 10
TIMEOUT = 30
USER_AGENT = "ufcc-updater/1.0 (+personal project)"

FREE_TIER_COMPETITIONS = [
    "PD",   # La Liga
    "PL",   # Premier League
    "ELC",  # Championship
    "BL1",  # Bundesliga
    "SA",   # Serie A
    "FL1",  # Ligue 1
    "PPL",  # Primeira Liga
    "DED",  # Eredivisie
    "BSA",  # Brasileirão
    "CL",   # Champions League
    "EC",   # Eurocopa
    "WC",   # Mundial
]


# ---------------------- HTTP ----------------------

def api_get(path: str, params: dict[str, str | int] | None = None) -> dict:
    if not API_KEY:
        raise RuntimeError("FOOTBALL_DATA_KEY no está definida.")
    url = f"{API_BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "X-Auth-Token": API_KEY,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"HTTP {e.code} en {path}: {body}") from None


# ---------------------- Team mapping ----------------------

def load_team_map() -> dict[str, int]:
    if TEAM_MAP_PATH.exists():
        return json.loads(TEAM_MAP_PATH.read_text("utf-8"))
    return {}


def save_team_map(m: dict[str, int]) -> None:
    TEAM_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    TEAM_MAP_PATH.write_text(
        json.dumps(m, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        "utf-8",
    )


def _norm(s: str) -> str:
    return s.lower().replace(".", "").replace(",", "").strip()


def resolve_team_id(name: str, team_map: dict[str, int]) -> int | None:
    if name in team_map:
        return team_map[name]
    print(f"  · buscando team_id para '{name}'...")
    target = _norm(name)
    for code in FREE_TIER_COMPETITIONS:
        try:
            data = api_get(f"/competitions/{code}/teams")
        except RuntimeError as e:
            print(f"  · WARN: {code} → {e}")
            time.sleep(6)
            continue
        for t in data.get("teams", []):
            for c in (t.get("name"), t.get("shortName"), t.get("tla")):
                if c and _norm(c) == target:
                    team_id = int(t["id"])
                    team_map[name] = team_id
                    save_team_map(team_map)
                    print(f"  · cacheado '{name}' → {team_id} via {code}")
                    return team_id
        time.sleep(6)  # 10 req/min en free
    print(f"  · WARN: '{name}' no está en ninguna competición del free tier")
    return None


# ---------------------- Crest download ----------------------

def _safe_filename(url: str) -> str:
    path = urllib.parse.urlparse(url).path
    name = path.rsplit("/", 1)[-1] or "crest"
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)


def _download(url: str, dest: Path) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        if not data:
            return False
        dest.write_bytes(data)
        return True
    except Exception as exc:
        print(f"  · WARN crest download failed {url}: {exc}")
        return False


def upsert_club(con: sqlite3.Connection, name: str, crest_url: str | None) -> None:
    """Asegura que el club existe en `clubs` y descarga su crest si falta."""
    cur = con.cursor()
    cur.execute("SELECT crest_url, crest_path FROM clubs WHERE name = ?", (name,))
    row = cur.fetchone()
    crest_path: str | None = None
    if crest_url:
        CRESTS_DIR.mkdir(exist_ok=True)
        fname = _safe_filename(crest_url)
        dest = CRESTS_DIR / fname
        if dest.exists() and dest.stat().st_size > 0:
            crest_path = str(dest)
        elif _download(crest_url, dest):
            crest_path = str(dest)
            print(f"  · crest descargado: {name} → {fname}")
    if row is None:
        cur.execute(
            "INSERT INTO clubs (name, crest_url, crest_path) VALUES (?, ?, ?)",
            (name, crest_url, crest_path),
        )
        print(f"  · club nuevo en BD: {name}")
    else:
        existing_url, existing_path = row
        new_url = crest_url or existing_url
        new_path = crest_path or existing_path
        if new_url != existing_url or new_path != existing_path:
            cur.execute(
                "UPDATE clubs SET crest_url = ?, crest_path = ? WHERE name = ?",
                (new_url, new_path, name),
            )


# ---------------------- DB helpers ----------------------

def current_champion_state(con: sqlite3.Connection) -> tuple[str, str, int]:
    cur = con.cursor()
    cur.execute(
        "SELECT champion_after, date_iso, match_no FROM matches "
        "ORDER BY match_no DESC LIMIT 1"
    )
    row = cur.fetchone()
    if not row:
        sys.exit("ERROR: ufcc.db sin partidos.")
    return row[0], row[1], int(row[2])


def insert_match_and_update_reign(
    con: sqlite3.Connection,
    *,
    match_no: int,
    date_iso: str,
    date_raw: str,
    home: str,
    away: str,
    home_goals: int,
    away_goals: int,
    result: str,
    competition: str,
    venue: str,
    champion_before: str,
    champion_after: str,
    source_url: str,
) -> None:
    cur = con.cursor()
    score = f"{home_goals}-{away_goals}"
    cur.execute(
        """
        INSERT INTO matches (
            match_no, date_raw, date_iso, home, away, score,
            home_goals, away_goals, result, competition, venue,
            champion_after, source_url
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            match_no, date_raw, date_iso, home, away, score,
            home_goals, away_goals, result, competition, venue,
            champion_after, source_url,
        ),
    )
    new_match_id = cur.lastrowid

    if champion_after == champion_before:
        cur.execute(
            "SELECT id, matches_held FROM reigns "
            "WHERE club = ? ORDER BY id DESC LIMIT 1",
            (champion_before,),
        )
        r = cur.fetchone()
        if r is None:
            cur.execute(
                """
                INSERT INTO reigns (
                    club, start_match_id, end_match_id, matches_held,
                    started_on, ended_on
                ) VALUES (?, ?, ?, 1, ?, ?)
                """,
                (champion_before, new_match_id, new_match_id, date_iso, date_iso),
            )
        else:
            reign_id, held = r
            cur.execute(
                "UPDATE reigns SET end_match_id = ?, matches_held = ?, "
                "ended_on = ? WHERE id = ?",
                (new_match_id, held + 1, date_iso, reign_id),
            )
    else:
        cur.execute(
            """
            INSERT INTO reigns (
                club, start_match_id, end_match_id, matches_held,
                started_on, ended_on
            ) VALUES (?, ?, ?, 1, ?, ?)
            """,
            (champion_after, new_match_id, new_match_id, date_iso, date_iso),
        )


# ---------------------- Match processing ----------------------

def fetch_finished_matches(team_id: int, since_iso: str) -> list[dict]:
    today = date.today()
    since = date.fromisoformat(since_iso) + timedelta(days=1)
    if since > today:
        return []
    data = api_get(
        f"/teams/{team_id}/matches",
        {
            "dateFrom": since.isoformat(),
            "dateTo": today.isoformat(),
            "status": "FINISHED",
        },
    )
    matches = data.get("matches", [])
    matches.sort(key=lambda m: m["utcDate"])
    return matches


def fetch_next_scheduled_match(team_id: int) -> dict | None:
    """Próximo partido SCHEDULED/TIMED del equipo, dentro de los siguientes 120 días."""
    today = date.today()
    horizon = today + timedelta(days=120)
    data = api_get(
        f"/teams/{team_id}/matches",
        {
            "dateFrom": today.isoformat(),
            "dateTo": horizon.isoformat(),
            "status": "SCHEDULED,TIMED",
        },
    )
    matches = data.get("matches", [])
    if not matches:
        return None
    matches.sort(key=lambda m: m["utcDate"])
    return matches[0]


def scheduled_to_payload(m: dict, champion: str) -> dict:
    home = m["homeTeam"]["name"]
    away = m["awayTeam"]["name"]
    iso_dt = m["utcDate"]
    competition = (m.get("competition") or {}).get("name", "")
    venue = m.get("venue") or ""
    return {
        "champion": champion,
        "kickoff_utc": iso_dt,
        "home": home,
        "away": away,
        "home_crest": m["homeTeam"].get("crest"),
        "away_crest": m["awayTeam"].get("crest"),
        "competition": competition,
        "venue": venue,
        "is_home": home == champion,
        "opponent": away if home == champion else home,
        "opponent_crest": m["awayTeam"].get("crest") if home == champion else m["homeTeam"].get("crest"),
    }


def match_to_row(m: dict, champion: str) -> dict:
    home = m["homeTeam"]["name"]
    away = m["awayTeam"]["name"]
    home_crest = m["homeTeam"].get("crest")
    away_crest = m["awayTeam"].get("crest")
    full = m["score"].get("fullTime") or {}
    hg, ag = full.get("home"), full.get("away")
    if type(hg) is not int or type(ag) is not int or min(hg, ag) < 0:
        raise ValueError("Partido finalizado sin marcador válido")
    if champion not in (home, away):
        raise ValueError("Partido ajeno al campeón vigente")
    winner_code = m["score"].get("winner")
    if winner_code == "HOME_TEAM" and hg >= ag:
        result, winner = "H", home
    elif winner_code == "AWAY_TEAM" and ag >= hg:
        result, winner = "A", away
    elif winner_code == "DRAW" and hg == ag:
        result, winner = "D", champion
    else:
        raise ValueError("Resultado final incoherente")
    league = (m.get("competition") or {}).get("name", "")
    venue = m.get("venue") or ""
    iso_dt = m["utcDate"]
    d = datetime.fromisoformat(iso_dt.replace("Z", "+00:00")).date()
    return {
        "home": home,
        "away": away,
        "home_crest": home_crest,
        "away_crest": away_crest,
        "home_goals": hg,
        "away_goals": ag,
        "result": result,
        "competition": league,
        "venue": venue,
        "date_iso": d.isoformat(),
        "date_raw": f"{d.day}/{d.month}/{d.year}",
        "winner": winner,
        "source_url": m.get("source_url") or f"https://www.football-data.org/match/{m['id']}",
    }


# ---------------------- Main loop ----------------------

NEXT_MATCH_PATH = Path("docs/data/next_match.json")


def should_skip_run() -> bool:
    """
    Heurística para saltarse runs innecesarios del cron:
      - Si FORCE_UPDATE=1 está en env → no saltar.
      - Si estamos en la primera media hora → no saltar (chequeo horario base).
      - Si no hay next_match.json → no saltar (puede ser primera vez).
      - Si next_match.json es null/sin kickoff (campeón sin partido próximo,
        fin de temporada) → saltar; el chequeo horario ya basta.
      - Si HAY next_match y AHORA está en la ventana [kickoff+95min, kickoff+5h]
        → no saltar (estamos esperando el resultado o reescalado tras prórroga).
      - En cualquier otro caso → saltar (exit 0 sin tocar API).
    """
    if os.environ.get("FORCE_UPDATE") == "1":
        return False
    now = datetime.now(timezone.utc)
    # Colchón por si algún run llega fuera de la ventana del partido: GitHub
    # retrasa los schedules a menudo 10-20 min. El chequeo de verdad es la
    # ventana de abajo; el cron diario llega ya con FORCE_UPDATE=1.
    if now.minute < 30:
        return False
    if not NEXT_MATCH_PATH.exists():
        return False
    try:
        data = json.loads(NEXT_MATCH_PATH.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not data or not data.get("kickoff_utc"):
        # No hay próximo partido conocido (p.ej. campeón en parón / fin de
        # temporada). El chequeo horario ya se cubrió con `now.minute < 5`,
        # así que aquí saltamos para no quemar la cuota de la API.
        return True
    try:
        kickoff = datetime.fromisoformat(data["kickoff_utc"].replace("Z", "+00:00"))
    except Exception:
        return False
    window_start = kickoff + timedelta(minutes=95)   # tras 90' + un margen mínimo
    window_end = kickoff + timedelta(hours=5)        # prórroga, penaltis, retrasos
    return not (window_start <= now <= window_end)


def run() -> int:
    if should_skip_run():
        print("Skip: fuera de ventana de polling y no toca chequeo horario.")
        return 0
    team_map = load_team_map()
    espn_names = club_schedule.load_map()
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA foreign_keys = ON")
    try:
        total_added = 0
        for swap in range(MAX_CHAMPION_SWAPS + 1):
            champion, last_date, last_no = current_champion_state(con)
            print(f"[{swap}] campeón vigente: {champion} (último partido {last_date}, #{last_no})")
            primary = []
            team_id = resolve_team_id(champion, team_map) if API_KEY else None
            if team_id is not None:
                try:
                    primary = fetch_finished_matches(team_id, last_date)
                    # Preserve the exact database name for the champion even
                    # if the provider has renamed its team.
                    for match in primary:
                        for side in ("homeTeam", "awayTeam"):
                            if match[side].get("id") == team_id:
                                match[side]["name"] = champion
                except (RuntimeError, OSError, ValueError) as exc:
                    print(f"  · WARN football-data: {exc}")
                    primary = []
            last = con.execute(
                "SELECT date_iso, home, away, home_goals, away_goals, champion_after "
                "FROM matches ORDER BY match_no DESC LIMIT 1").fetchone()
            try:
                supplemental = club_schedule.fetch_results(
                    champion, espn_names, last_date, date.today(), anchor=last)
            except club_schedule.ScheduleConflict:
                # A contradictory ESPN anchor is evidence of a conflict, not
                # an outage. Do not mask it by switching to another source.
                raise
            except (OSError, ValueError, KeyError) as exc:
                print(f"  · WARN ESPN: {exc}; comprobando linaje original")
                try:
                    matches = club_schedule.historical_tail(last, date.today())
                except (OSError, ValueError, KeyError) as error:
                    raise RuntimeError(f"No hay cobertura completa del campeón: {error}") from None
                matches = club_schedule.verify_historical_tail(primary, matches, champion)
            else:
                matches = club_schedule.merge_results(primary, supplemental, champion, espn_names)
            if matches and NEXT_MATCH_PATH.exists():
                try:
                    pending = json.loads(NEXT_MATCH_PATH.read_text("utf-8"))
                    if pending and pending.get("champion") == champion:
                        expected = club_schedule.kickoff(pending["kickoff_utc"]).date()
                        days = {club_schedule.kickoff(m["utcDate"]).date() for m in matches}
                        if date.fromisoformat(last_date) < expected < max(days) and expected not in days:
                            raise RuntimeError(f"No se confirma el partido previsto del {expected}; no saltamos partidos")
                except (ValueError, KeyError, TypeError):
                    pass
            print(f"  · {len(matches)} match(es) nuevo(s) desde {last_date}")
            if not matches:
                break

            changed_champion = False
            for m in matches:
                row = match_to_row(m, champion)
                next_no = last_no + 1
                cur = con.cursor()
                cur.execute(
                    "SELECT 1 FROM matches WHERE date_iso = ? AND home = ? AND away = ?",
                    (row["date_iso"], row["home"], row["away"]),
                )
                if cur.fetchone():
                    print(f"  · duplicado, salto: {row['date_iso']} {row['home']}-{row['away']}")
                    continue

                insert_match_and_update_reign(
                    con,
                    match_no=next_no,
                    date_iso=row["date_iso"],
                    date_raw=row["date_raw"],
                    home=row["home"],
                    away=row["away"],
                    home_goals=row["home_goals"],
                    away_goals=row["away_goals"],
                    result=row["result"],
                    competition=row["competition"],
                    venue=row["venue"],
                    champion_before=champion,
                    champion_after=row["winner"],
                    source_url=row["source_url"],
                )
                upsert_club(con, row["home"], row["home_crest"])
                upsert_club(con, row["away"], row["away_crest"])
                con.commit()
                total_added += 1
                print(
                    f"  + #{next_no} {row['date_iso']} "
                    f"{row['home']} {row['home_goals']}-{row['away_goals']} {row['away']} "
                    f"[{row['result']}] → {row['winner']}"
                )
                last_no = next_no
                if row["winner"] != champion:
                    changed_champion = True
                    print(f"  ! cambio de campeón: {champion} → {row['winner']}")
                    break

            if not changed_champion:
                break

        club_schedule.save_map(espn_names)
        print(f"Total partidos añadidos: {total_added}")

        # Próximo partido del campeón vigente.
        # Cuidado: si el partido anterior aún está dentro de su ventana de
        # polling (kickoff … kickoff+6h) y no hemos añadido ningún partido
        # nuevo, NO sobrescribimos next_match.json. Si lo hiciéramos, el
        # próximo run cargaría el siguiente fixture (varios días después)
        # y should_skip_run() saltaría hasta el chequeo horario, perdiendo
        # la actualización rápida del resultado.
        next_path = Path("docs/data/next_match.json")
        next_path.parent.mkdir(parents=True, exist_ok=True)
        preserve_existing = False
        if total_added == 0 and next_path.exists():
            try:
                existing = json.loads(next_path.read_text(encoding="utf-8"))
                if existing and existing.get("kickoff_utc"):
                    prev_kickoff = datetime.fromisoformat(
                        existing["kickoff_utc"].replace("Z", "+00:00")
                    )
                    now_utc = datetime.now(timezone.utc)
                    if prev_kickoff <= now_utc <= prev_kickoff + timedelta(hours=6):
                        preserve_existing = True
                        print(
                            "Mantengo next_match.json: aún en ventana del partido anterior "
                            f"({existing.get('home')} vs {existing.get('away')})."
                        )
            except Exception:
                pass

        if not preserve_existing:
            champion, _, _ = current_champion_state(con)
            team_id = resolve_team_id(champion, team_map) if API_KEY else None
            candidates = []
            if team_id is not None:
                try:
                    m = fetch_next_scheduled_match(team_id)
                    if m:
                        for side in ("homeTeam", "awayTeam"):
                            if m[side].get("id") == team_id:
                                m[side]["name"] = champion
                        candidates.append(m)
                except (RuntimeError, OSError, ValueError) as exc:
                    print(f"WARN próximo partido football-data: {exc}")
            espn_ok = True
            try:
                m = club_schedule.fetch_next(champion, espn_names, datetime.now(timezone.utc))
                if m:
                    candidates.append(m)
            except (OSError, ValueError, KeyError) as exc:
                espn_ok = False
                print(f"WARN próximo partido ESPN: {exc}")
            now = datetime.now(timezone.utc)
            candidates = [m for m in candidates if club_schedule.kickoff(m["utcDate"]) > now]
            payload = scheduled_to_payload(min(candidates, key=lambda m: club_schedule.kickoff(m["utcDate"])), champion) if candidates else None
            # Keep a still-future known cup fixture during a provider outage
            # rather than jumping to a later league game.
            if next_path.exists():
                try:
                    existing = json.loads(next_path.read_text(encoding="utf-8"))
                    if existing and existing.get("champion") == champion:
                        if (not espn_ok and club_schedule.kickoff(existing["kickoff_utc"]) > now
                                and (payload is None or club_schedule.kickoff(existing["kickoff_utc"]) < club_schedule.kickoff(payload["kickoff_utc"]))):
                            payload = existing
                        elif (payload and payload["home"] == existing.get("home")
                              and payload["away"] == existing.get("away")
                              and club_schedule.kickoff(payload["kickoff_utc"]) == club_schedule.kickoff(existing["kickoff_utc"])):
                            for field in ("home_crest", "away_crest", "opponent_crest"):
                                payload[field] = existing.get(field) or payload.get(field)
                except (ValueError, KeyError, TypeError):
                    pass
            if payload:
                print(f"Próximo partido: {payload['kickoff_utc']} {payload['home']} vs {payload['away']}")
            next_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) if payload else "null",
                encoding="utf-8",
            )

        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(run())
