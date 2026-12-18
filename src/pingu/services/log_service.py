"""
Servers auto-upload to logs.tf after every round via the server owner's
plugin — Pingu never uploads anything. This service just finds which
already-uploaded logs most likely belong to a given match, by overlapping
the log's player list against the match's roster within a time window
starting at the match's start timestamp.

Scans from the drafted roster's SteamIDs (db.players), never the hoster —
the hoster is an admin role and may not have played at all.
"""

import asyncio
import re
import time
import logging
import aiohttp

import pingu.db.players as players_db
import pingu.db.signups as signups_db
import pingu.db.match_logs as match_logs_db

log = logging.getLogger("log_service")

LOGSTF_API_BASE = "https://logs.tf/api/v1"
MATCH_WINDOW_SECONDS = 4 * 60 * 60   # generous — covers multi-map mixes and late conclude
# A log belongs to a match when enough of the match's MAIN players (subs
# ignored) appear in it. "Enough" is dynamic: up to BUFFER_MAX players may
# be missing, shrinking for small groups (see _allowed_missing). With 18
# countable players that's 14/18 = hit, 13/18 = no hit; 17 countable ->
# 13/17 hits, etc. Players with no linked SteamID are dropped from BOTH
# sides of the fraction, not counted as misses.
BUFFER_MAX = 4
MIN_COUNTABLE_PLAYERS = 9            # fewer linked main players than this = too little evidence to attach anything
REQUEST_TIMEOUT = 8


STEAM64_BASE = 76561197960265728


def _to_steamid64(raw) -> str | None:
    """
    Normalises any SteamID format to a SteamID64 string. logs.tf's JSON
    keys its `players` by SteamID3 ("[U:1:12345]") while the roster comes
    from the DB as SteamID64 -- comparing them directly never matched,
    which made every log score 0 overlap. Handles SteamID3, legacy
    "STEAM_0:X:Y", and SteamID64 (as str or int); returns None if it
    can't be parsed.
    """
    s = str(raw).strip()
    if s.isdigit():
        return s
    m = re.fullmatch(r"\[U:1:(\d+)\]", s)
    if m:
        return str(STEAM64_BASE + int(m.group(1)))
    m = re.fullmatch(r"STEAM_[0-5]:([01]):(\d+)", s)
    if m:
        return str(STEAM64_BASE + int(m.group(2)) * 2 + int(m.group(1)))
    return None


def _allowed_missing(countable: int) -> int:
    """Players allowed to be absent from the log: 4 normally, fewer for
    small groups so a handful of coincidental matches can't pass
    (12 countable -> 3, 9 countable -> 2)."""
    return min(BUFFER_MAX, countable // 4)


def _main_roster_user_ids(match, accepted) -> list:
    """
    Discord user IDs of the match's MAIN players -- subs excluded.
      oPUG / 6s oPUG: the first 2 accepted per class (both teams).
      mix / 6s mix:   the first accepted per class (mix team), plus any
                      @mentioned users in the host team's roster text
                      (plain-text names can't be resolved and are skipped).
      fresh pug:      the first 18 (12 for 6s) accepted, in join order.
    `accepted` must already be in acceptance order.
    """
    mtype = match["type"]
    ids = []

    if mtype in ("fresh_pug", "6s_fresh_pug"):
        cap = 12 if mtype == "6s_fresh_pug" else 18
        ids = [r["user_id"] for r in accepted][:cap]
    else:
        per_class_cap = 2 if mtype in ("opug", "6s_opug") else 1
        taken = {}
        for r in accepted:
            cls = r["class_name"]
            if taken.get(cls, 0) < per_class_cap:
                taken[cls] = taken.get(cls, 0) + 1
                ids.append(r["user_id"])
        if mtype in ("mix", "6s_mix") and match["host_roster"]:
            ids += [int(m) for m in re.findall(r"<@!?(\d+)>", match["host_roster"])]

    return list(dict.fromkeys(ids))   # de-dupe, keep order


async def find_and_attach_logs(match, session: aiohttp.ClientSession = None) -> list[dict]:
    """
    Looks up candidate logs for `match` (a db row from db.matches), scores
    them, saves qualifying ones to match_logs, and returns the list of
    saved rows (as dicts) for the caller to build a summary from. Never
    raises — a failed lookup just means no logs get attached, and the
    hoster can /addlog manually.
    """
    close_session = False
    if session is None:
        session = aiohttp.ClientSession()
        close_session = True

    try:
        accepted = await signups_db.get_accepted_signups(match["id"])
        main_ids = _main_roster_user_ids(match, accepted)
        steamids = await players_db.get_steamids_for_users(main_ids)
        countable = len(steamids)
        log.info(
            f"log_service: match #{match['id']}: {len(main_ids)} main players, "
            f"{countable} with a linked SteamID"
        )
        if countable < MIN_COUNTABLE_PLAYERS:
            log.info(
                f"log_service: only {countable} countable players for match "
                f"#{match['id']} (need {MIN_COUNTABLE_PLAYERS}), skipping"
            )
            return []
        needed = countable - _allowed_missing(countable)

        window_start = match["timestamp"]
        window_end = window_start + MATCH_WINDOW_SECONDS

        candidate_dates = {}   # log_id -> date from the search results (may be None)
        # Search from a handful of players, not the whole roster — cheaper,
        # and any one of them appearing is enough to surface the log.
        for steamid in list(steamids.values())[:5]:
            for log_id, date in await _query_logs_by_player(session, steamid):
                candidate_dates.setdefault(log_id, date)

        log.info(f"log_service: {len(candidate_dates)} candidate logs found for match #{match['id']}")

        # The search results already carry each log's date, so drop
        # anything clearly outside the window BEFORE downloading its full
        # JSON -- before, every candidate was fetched (60+ requests per
        # match), and logs.tf was refusing most of them. Newest first.
        candidate_log_ids = [
            lid for lid, date in sorted(candidate_dates.items(), reverse=True)
            if date is None or window_start <= date <= window_end
        ]
        log.info(
            f"log_service: {len(candidate_log_ids)} of {len(candidate_dates)} candidates "
            f"fall in the match window for #{match['id']}"
        )

        saved = []
        checked = 0
        for log_id in candidate_log_ids:
            details = await _fetch_log(session, log_id)
            if not details:
                continue
            checked += 1
            if not (window_start <= details["date"] <= window_end):
                log.info(
                    f"log_service: log {log_id} outside match window for #{match['id']} "
                    f"(log date={details['date']}, window={window_start}-{window_end})"
                )
                continue

            overlap = _roster_overlap(details["players"], {_to_steamid64(v) for v in steamids.values()} - {None})
            confidence = overlap / countable
            if overlap < needed:
                if overlap == 0:
                    log.info(
                        f"log_service: zero overlap sample -- log keys "
                        f"{sorted(details['players'])[:3]} vs roster "
                        f"{sorted(str(v) for v in steamids.values())[:3]}"
                    )
                log.info(
                    f"log_service: log {log_id} matched {overlap}/{countable} "
                    f"(need {needed}) -- below bar for match #{match['id']}"
                )
                continue

            row_id = await match_logs_db.add_log(
                match_id=match["id"],
                logs_tf_log_id=str(log_id),
                logs_tf_url=f"https://logs.tf/{log_id}",
                map_name=details.get("map_name"),
                score_red=details.get("score_red"),
                score_blu=details.get("score_blu"),
                damage_red=details.get("damage_red"),
                damage_blu=details.get("damage_blu"),
                confidence=confidence,
                added_by="auto",
            )
            saved.append({"id": row_id, "logs_tf_url": f"https://logs.tf/{log_id}", **details})

        if not saved:
            log.info(
                f"log_service: {len(candidate_log_ids)} in-window candidates, "
                f"{checked} fetched successfully, 0 qualified for match #{match['id']}"
            )

        return saved
    except Exception as e:
        log.warning(f"log_service: lookup failed for match #{match['id']}: {e}")
        return []
    finally:
        if close_session:
            await session.close()


async def _query_logs_by_player(session, steamid64) -> list[tuple]:
    """Returns (log_id, date) for recent logs.tf logs a SteamID64 appears in."""
    try:
        async with session.get(
            f"{LOGSTF_API_BASE}/log",
            params={"player": steamid64, "limit": 20},
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                log.warning(f"log_service: player query for {steamid64} returned HTTP {resp.status}")
                return []
            data = await resp.json()
            return [(entry["id"], entry.get("date")) for entry in data.get("logs", [])]
    except Exception as e:
        log.warning(f"log_service: player query failed for {steamid64}: {e}")
        return []


async def _fetch_log(session, log_id) -> dict | None:
    """Fetches a single log and extracts the fields we care about."""
    try:
        for attempt in (1, 2):
            async with session.get(f"https://logs.tf/json/{log_id}", timeout=REQUEST_TIMEOUT) as resp:
                if resp.status == 429 and attempt == 1:
                    await asyncio.sleep(1.5)   # rate limited -- back off once, then retry
                    continue
                if resp.status != 200:
                    log.warning(f"log_service: log {log_id} fetch returned HTTP {resp.status}")
                    return None
                data = await resp.json()
                break
    except Exception as e:
        log.warning(f"log_service: fetch failed for log {log_id}: {e}")
        return None

    players = data.get("players", {})
    teams = data.get("teams", {})

    damage_red = teams.get("Red", {}).get("dmg")
    damage_blu = teams.get("Blue", {}).get("dmg")
    score_red = teams.get("Red", {}).get("score")
    score_blu = teams.get("Blue", {}).get("score")

    return {
        "date": data.get("info", {}).get("date", int(time.time())),
        "map_name": data.get("info", {}).get("map"),
        "score_red": score_red,
        "score_blu": score_blu,
        "damage_red": damage_red,
        "damage_blu": damage_blu,
        "players": set(players.keys()),  # steamids as they key the players dict
    }


def _roster_overlap(log_players: set, roster_steamids: set) -> int:
    # Both sides are normalised to SteamID64 strings first: the log's keys
    # are SteamID3 ("[U:1:N]") and the roster may be str or int SteamID64.
    log64 = {_to_steamid64(p) for p in log_players} - {None}
    roster64 = {_to_steamid64(r) for r in roster_steamids} - {None}
    return len(log64 & roster64)