"""
data_fetcher.py — Tennis API client
Fetches today's fixtures + all player data needed for prediction.
API: tennis-api-atp-wta-itf on RapidAPI (matchstat.com)
"""

import os
import time
import logging
from datetime import datetime, date, timezone
from typing import Optional
import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://tennis-api-atp-wta-itf.p.rapidapi.com/tennis/v2"

ROUND_MAP = {
    1: "Final", 2: "Semi-Final", 3: "Quarter-Final",
    4: "R16", 5: "R32", 6: "R64", 7: "R128",
    8: "R16", 9: "R32"          # some APIs use alternate IDs
}

SURFACE_MAP = {
    "clay": "clay", "hard": "hard", "grass": "grass",
    "indoor hard": "indoor", "carpet": "indoor",
    "indoor": "indoor", "hardcourt": "hard"
}

TIER_MAP = {
    "Grand Slam": "grand_slam",
    "Masters 1000": "atp1000", "1000": "atp1000",
    "500": "atp500", "250": "atp250",
    "WTA 1000": "atp1000", "WTA 500": "atp500", "WTA 250": "atp250",
    "Premier Mandatory": "atp1000", "Premier 5": "atp1000",
    "Premier": "atp500",
}


class TennisAPIClient:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.headers = {
            "X-RapidAPI-Key": api_key,
            "X-RapidAPI-Host": "tennis-api-atp-wta-itf.p.rapidapi.com"
        }
        self._request_count = 0

    def _get(self, path: str, params: dict = None, retries: int = 2) -> Optional[dict | list]:
        url = f"{BASE_URL}/{path}"
        for attempt in range(retries + 1):
            try:
                self._request_count += 1
                resp = requests.get(url, headers=self.headers, params=params or {}, timeout=12)
                if resp.status_code == 429:
                    logger.warning("Rate limited — sleeping 3s")
                    time.sleep(3)
                    continue
                if resp.status_code == 200:
                    return resp.json()
                # 404 is expected for players with no H2H history — downgrade to debug
                level = logger.debug if resp.status_code == 404 else logger.warning
                level(f"API {resp.status_code} for {path}: {resp.text[:120]}")
                return None
            except requests.RequestException as e:
                logger.error(f"Request error [{attempt+1}]: {e}")
                if attempt < retries:
                    time.sleep(1)
        return None

    # ── Fixtures ──────────────────────────────────────────────────────────────

    def get_todays_fixtures(self, tour: str) -> list[dict]:
        """Fetch all today's singles fixtures for a tour (atp / wta)."""
        today_str = date.today().isoformat()
        results = []

        page = 1
        while True:
            data = self._get(
                f"{tour}/fixtures/{today_str}",
                params={
                    "include": "round,tournament,tournament.court,tournament.rank,h2h",
                    "filter": "PlayerGroup:singles",
                    "pageSize": 50,
                    "pageNo": page,
                }
            )
            if not data:
                break

            # API may return a list or {"data": [...], "hasNextPage": bool}
            if isinstance(data, list):
                results.extend(data)
                break
            elif isinstance(data, dict):
                items = data.get("data", [])
                results.extend(items)
                if not data.get("hasNextPage"):
                    break
                page += 1
            else:
                break

            time.sleep(0.3)   # polite pacing

        logger.info(f"Fetched {len(results)} {tour.upper()} fixtures for {today_str}")
        return results

    # ── Player data ───────────────────────────────────────────────────────────

    def get_player_profile(self, tour: str, player_id: int) -> Optional[dict]:
        """Full profile including ranking, surface points, form."""
        return self._get(
            f"{tour}/player/profile/{player_id}",
            params={"include": "form,ranking"}
        )

    def get_player_surface_summary(self, tour: str, player_id: int) -> Optional[dict]:
        """Win/loss breakdown by surface."""
        return self._get(f"{tour}/player/surface-summary/{player_id}")

    def get_player_match_stats(self, tour: str, player_id: int) -> Optional[dict]:
        """Aggregate serve/return stats."""
        return self._get(f"{tour}/player/match-stats/{player_id}")

    def get_player_past_matches(self, tour: str, player_id: int, page: int = 1) -> Optional[dict | list]:
        """Recent past matches (for form and fatigue calculation)."""
        return self._get(
            f"{tour}/player/past-matches/{player_id}",
            params={"pageSize": 10, "pageNo": page}
        )

    # ── H2H ──────────────────────────────────────────────────────────────────

    def get_h2h(self, tour: str, p1_id: int, p2_id: int) -> Optional[dict]:
        """Full head-to-head record between two players."""
        return self._get(f"{tour}/h2h/info/{p1_id}/{p2_id}")

    # ── Rankings ──────────────────────────────────────────────────────────────

    def get_rankings(self, tour: str) -> Optional[list]:
        return self._get(f"{tour}/rankings")


# ── Data extraction helpers ───────────────────────────────────────────────────

def extract_age(profile: dict) -> float:
    try:
        bday = profile.get("birthday", "")
        if bday:
            bday_dt = datetime.fromisoformat(bday.replace("Z", "+00:00"))
            today = datetime.now(timezone.utc)
            age = (today - bday_dt).days / 365.25
            return round(age, 1)
    except Exception:
        pass
    return 26.0  # default / unknown


# Surface ALIASES — API returns different string names across endpoints
SURFACE_ALIASES = {
    "clay": ["clay"],
    "grass": ["grass"],
    "hard": ["hard", "outdoor hard", "hardcourt", "hard court"],
    "indoor": ["indoor", "indoor hard", "carpet", "ihard"],
}


def extract_surface_win_pct(surface_summary: Optional[dict | list], surface: str) -> float:
    """Extract win % from surface summary. Handles all known field name variants."""
    if not surface_summary:
        return 0.60

    rows = surface_summary if isinstance(surface_summary, list) else surface_summary.get("data", [])
    if not rows:
        return 0.60

    aliases = SURFACE_ALIASES.get(surface.lower(), [surface.lower()])

    for row in rows:
        # Try every possible field name the API might use for surface name
        name = (
            row.get("surface") or row.get("courtName") or
            row.get("name") or row.get("court") or ""
        ).lower().strip()

        if any(alias in name or name in alias for alias in aliases):
            wins   = int(row.get("wins")   or row.get("w")   or row.get("matchWins")   or 0)
            losses = int(row.get("losses") or row.get("l")   or row.get("matchLosses") or 0)
            total  = wins + losses
            if total >= 3:   # need at least 3 matches to be meaningful
                return round(wins / total, 3)
            elif total > 0:
                return round(wins / total, 3)

    # Nothing matched — return neutral default
    return 0.60


def extract_surface_titles(profile: dict, surface: str) -> int:
    """
    Estimate titles on a surface. The profile gives ranking POINTS and
    tournament COUNT per surface. We can't get exact title counts from this
    endpoint but we use a heuristic: points / typical title points per surface.
    """
    surf_lower = surface.lower()
    # Typical ATP ranking points for winning on each surface tier
    # We use a rough "tournaments played" field divided by a conservative factor
    try:
        if surf_lower == "clay":
            pts   = int(profile.get("clayPoints")    or 0)
            tours = int(profile.get("clayTournament") or 0)
        elif surf_lower == "grass":
            pts   = int(profile.get("grassPoints")    or 0)
            tours = int(profile.get("grassTournament") or 0)
        elif surf_lower in ("hard", "hardcourt"):
            pts   = int(profile.get("hardPoints")    or 0)
            tours = int(profile.get("hardTournament") or 0)
        elif surf_lower == "indoor":
            pts   = int(profile.get("ihardPoints")    or 0)
            tours = int(profile.get("ihardTournament") or 0)
        else:
            return 0

        if pts == 0 and tours == 0:
            return 0
        # Each title earns ≥250 pts; rough estimate
        title_est = max(0, (pts // 500)) if pts > 0 else max(0, tours // 5)
        return min(title_est, 30)  # cap at 30 to avoid absurd numbers
    except Exception:
        return 0


def extract_serve_stats(match_stats: Optional[dict | list]) -> dict:
    """
    Pull serve % and aces from match stats endpoint.
    Tries every known field name variant the API might return.
    """
    default = {"serve_pct": 0.63, "ace_per_set": 2.5,
               "bp_saved_pct": 0.62, "bp_converted_pct": 0.42}
    if not match_stats:
        return default

    # API returns a list or wrapped dict
    if isinstance(match_stats, list):
        rows = match_stats
    elif isinstance(match_stats, dict):
        rows = match_stats.get("data") or match_stats.get("stats") or [match_stats]
    else:
        return default

    if not rows:
        return default

    stats = rows[0] if isinstance(rows, list) and rows else rows

    def safe_pct(val, fallback):
        """Convert any percentage representation to a 0–1 float."""
        if val is None:
            return fallback
        try:
            v = float(str(val).replace("%", "").strip())
            # If value looks like "63.5" treat as percent, if "0.635" as fraction
            return round(v / 100.0 if v > 1.5 else v, 4)
        except (TypeError, ValueError):
            return fallback

    def safe_float(val, fallback):
        if val is None:
            return fallback
        try:
            return round(float(str(val).strip()), 3)
        except (TypeError, ValueError):
            return fallback

    return {
        "serve_pct": safe_pct(
            stats.get("firstServeIn") or stats.get("first_serve_pct") or
            stats.get("fsIn") or stats.get("firstServe") or
            stats.get("fs_in") or stats.get("1stServeIn"), 0.63),

        "ace_per_set": safe_float(
            stats.get("acesPerSet") or stats.get("aces_per_set") or
            stats.get("apSet") or stats.get("acePerSet") or
            stats.get("aces"), 2.5),

        "bp_saved_pct": safe_pct(
            stats.get("bpSaved") or stats.get("bp_saved") or
            stats.get("bpS") or stats.get("breakPointsSaved") or
            stats.get("bpSavedPct"), 0.62),

        "bp_converted_pct": safe_pct(
            stats.get("bpConverted") or stats.get("bp_converted") or
            stats.get("bpC") or stats.get("breakPointsConverted") or
            stats.get("bpConvertedPct"), 0.42),
    }


def extract_form_and_rest(past_matches: Optional[dict | list], player_id: int) -> dict:
    """
    Count recent wins/losses and days since last match.
    Per API docs: in the Game archive, player1 is ALWAYS the winner.
    So we compare player1Id == player_id to determine a win.
    """
    default = {"recent_wins": 5, "recent_losses": 5, "days_since_last_match": 2}
    if not past_matches:
        return default

    rows = past_matches if isinstance(past_matches, list) else past_matches.get("data", [])
    if not rows:
        return default

    wins, losses = 0, 0
    last_match_date = None

    for match in rows[:10]:
        result_str = (match.get("result") or "").strip()
        winner_id = match.get("player1Id")

        # Only count completed matches (result is not empty string)
        if result_str and winner_id is not None:
            if winner_id == player_id:
                wins += 1
            else:
                losses += 1

        # Track most recent match date
        if not last_match_date:
            raw_date = match.get("date") or match.get("matchDate") or match.get("datetime")
            if raw_date:
                try:
                    dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                    last_match_date = dt.date()
                except Exception:
                    pass

    # If we got no usable data, fall back to neutral defaults
    if wins + losses == 0:
        wins, losses = 5, 5

    days_rest = 2
    if last_match_date:
        days_rest = (date.today() - last_match_date).days

    return {
        "recent_wins": wins,
        "recent_losses": losses,
        "days_since_last_match": max(0, days_rest)
    }


def extract_h2h_counts(h2h_data: Optional[dict], p1_id: int, p2_id: int) -> tuple[int, int]:
    """
    Return (p1_wins, p2_wins) from H2H data.
    API auto-swaps so player1AllWins always matches the first requested player ID.
    """
    if not h2h_data:
        return 0, 0

    if "player1AllWins" in h2h_data:
        p1w = int(h2h_data.get("player1AllWins") or 0)
        p2w = int(h2h_data.get("player2AllWins") or 0)
        return p1w, p2w

    return 0, 0


def normalise_surface(fixture: dict) -> str:
    """Extract and normalise surface name from fixture."""
    try:
        court_name = (
            fixture.get("tournament", {}).get("court", {}).get("name") or
            fixture.get("courtName") or
            "hard"
        ).lower()
        for key, val in SURFACE_MAP.items():
            if key in court_name:
                return val
    except Exception:
        pass
    return "hard"


def normalise_tier(fixture: dict) -> str:
    """Extract tournament tier from fixture."""
    try:
        rank_name = (
            fixture.get("tournament", {}).get("rank", {}).get("name") or
            fixture.get("rankName") or
            "atp250"
        )
        for key, val in TIER_MAP.items():
            if key.lower() in rank_name.lower():
                return val
    except Exception:
        pass
    return "atp250"


def normalise_round(fixture: dict) -> tuple[str, int]:
    """Return (round_label, best_of)."""
    round_id = None
    round_name = ""
    try:
        round_id = fixture.get("roundId") or fixture.get("round", {}).get("id")
        round_name = fixture.get("round", {}).get("name") or ""
    except Exception:
        pass

    label = ROUND_MAP.get(round_id, "R32") if round_id else "R32"
    if round_name:
        name_lower = round_name.lower()
        if "final" in name_lower and "semi" not in name_lower and "quarter" not in name_lower:
            label = "F"
        elif "semi" in name_lower:
            label = "SF"
        elif "quarter" in name_lower:
            label = "QF"

    # Grand Slams → best of 5 for ATP, 3 for WTA
    best_of = 3
    try:
        rank_name = fixture.get("tournament", {}).get("rank", {}).get("name", "")
        if "Grand Slam" in rank_name:
            best_of = 5
    except Exception:
        pass

    return label, best_of