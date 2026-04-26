"""
pre_filter.py — Match Pre-Filter Bot
─────────────────────────────────────
Uses ONLY data already embedded in the fixture response (zero extra API calls)
to score every match and select the top N highest-quality ones for full
enrichment by the main prediction engine.

Scoring factors (all from fixture embed — no extra calls needed):
  1. Data confidence   30% — player IDs valid, no wildcard/qualifier entries
  2. Odds quality      25% — odds present + spread in the predictable sweet spot
  3. H2H depth         20% — number of career meetings already in the fixture
  4. Tournament tier   15% — Grand Slam > 1000 > 500 > 250
  5. Surface           5%  — clay > hard > indoor > grass (predictability order)
  6. Round             5%  — later rounds = better known players

Integration: call  select_top_matches(fixtures, n=4)  before the enrichment
loop in scanner.py. It returns the filtered list, a score breakdown for each
match, and a summary log you can display on the dashboard.
"""

import logging
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)

# ── Scoring tables ────────────────────────────────────────────────────────────

TIER_SCORES = {
    "grand_slam": 100,
    "atp1000":     85,
    "atp500":      65,
    "atp250":      40,
}

SURFACE_SCORES = {
    "clay":   100,   # most specialist-driven → most predictable
    "hard":    80,
    "indoor":  70,
    "grass":   50,   # small historical sample → least predictable
}

ROUND_SCORES = {
    "F":   100,
    "SF":   90,
    "QF":   80,
    "R16":  65,
    "R32":  45,
    "R64":  30,
    "R128": 15,
}

# Player entry types that signal missing/unreliable data
UNCERTAIN_ENTRIES = {"WC", "Q", "LL", "PR", "ALT", "SE"}

# Odds sweet-spot: favourite between 1.35 and 2.50 means competitive but not random
ODDS_MIN_FAVOURITE = 1.20   # below this → result is near-certain (boring)
ODDS_MAX_FAVOURITE = 2.60   # above this → too unpredictable, ranking gap too wide
ODDS_IDEAL_LOW     = 1.35
ODDS_IDEAL_HIGH    = 2.10


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class MatchScore:
    fixture_id:        int
    tour:              str
    player1_name:      str
    player2_name:      str
    tournament:        str
    surface:           str
    tier:              str
    round_label:       str

    # Score components (each 0–100)
    data_confidence:   float = 0.0
    odds_quality:      float = 0.0
    h2h_depth:         float = 0.0
    tier_score:        float = 0.0
    surface_score:     float = 0.0
    round_score:       float = 0.0

    # Final weighted score
    total_score:       float = 0.0
    rank_tiebreak:     float = 0.0   # secondary sort when scores tie (no odds)

    # Flags
    has_odds:          bool  = False
    h2h_meetings:      int   = 0
    p1_rank_est:       Optional[int] = None
    p2_rank_est:       Optional[int] = None
    disqualified:      bool  = False
    disqualify_reason: str   = ""

    # Keep original fixture for scanner to use
    fixture:           dict  = field(default_factory=dict, repr=False)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _is_doubles(p1_name: str, p2_name: str, fixture: dict) -> bool:
    """
    Detect doubles matches. Signs:
      - Player name contains '/' (e.g. 'Siegemund/Zvonareva')
      - fixture has a playerGroup or matchType field set to doubles
      - round name contains the word 'doubles'
    """
    if p1_name and "/" in p1_name:
        return True
    if p2_name and "/" in p2_name:
        return True
    group = (
        fixture.get("playerGroup") or
        fixture.get("matchType") or
        fixture.get("type") or ""
    ).lower()
    if "double" in group:
        return True
    round_obj = fixture.get("round") or {}
    round_name = round_obj.get("name", "") if isinstance(round_obj, dict) else str(round_obj)
    if "double" in round_name.lower():
        return True
    return False


def _ranking_tiebreak_score(p1_rank: Optional[int], p2_rank: Optional[int]) -> float:
    """
    Secondary sort key used when primary scores tie (e.g. no odds available).
    Lower combined rank = higher score. Range: 0-100.
    A match between rank-1 and rank-5 scores ~100; rank-200 vs rank-200 scores 0.
    """
    r1 = p1_rank if p1_rank else 250
    r2 = p2_rank if p2_rank else 250
    combined = r1 + r2
    score = max(0.0, 100.0 - (combined - 2) / 4.98)
    return round(score, 2)


def _parse_odds(val) -> Optional[float]:
    try:
        v = float(val)
        return v if v > 1.01 else None
    except (TypeError, ValueError):
        return None


def _is_uncertain_entry(entry: Optional[str]) -> bool:
    if not entry:
        return False
    return str(entry).strip().upper() in UNCERTAIN_ENTRIES


def _rank_from_odds(odds: Optional[float]) -> Optional[int]:
    if not odds or odds <= 1:
        return None
    if odds <= 1.20: return 5
    if odds <= 1.40: return 20
    if odds <= 1.60: return 40
    if odds <= 1.80: return 65
    if odds <= 2.20: return 100
    if odds <= 2.80: return 140
    if odds <= 3.50: return 180
    return 220


def _rank_from_seed(seed) -> Optional[int]:
    if not seed:
        return None
    s = str(seed).strip().upper()
    if s in UNCERTAIN_ENTRIES:
        return None
    try:
        n = int(s)
        table = {1: 4, 2: 7, 3: 11, 4: 14, 5: 18, 6: 22, 7: 26, 8: 30}
        return table.get(n, max(30, n * 5))
    except ValueError:
        return None


def _best_rank_estimate(profile_rank, seed, odds) -> Optional[int]:
    if profile_rank:
        try:
            return int(profile_rank)
        except (TypeError, ValueError):
            pass
    return _rank_from_seed(seed) or _rank_from_odds(odds)


# ── Scoring functions — one per factor ───────────────────────────────────────

def score_data_confidence(
    p1_id, p2_id,
    p1_entry, p2_entry,
    p1_rank_est, p2_rank_est,
) -> tuple[float, str]:
    """
    30% weight.
    Full marks when both players are ranked players (no WC/Q/LL) and
    both IDs resolve to a believable ATP/WTA ranking.
    """
    # Hard disqualify if player IDs missing
    if not p1_id or not p2_id:
        return 0.0, "missing player IDs"

    # Penalise uncertain entry types
    uncertain_penalty = 0
    notes = []
    if _is_uncertain_entry(p1_entry):
        uncertain_penalty += 35
        notes.append(f"P1 is {p1_entry}")
    if _is_uncertain_entry(p2_entry):
        uncertain_penalty += 35
        notes.append(f"P2 is {p2_entry}")

    # Rank-based confidence: both inside top 150 = full marks
    rank_score = 100.0
    if p1_rank_est and p1_rank_est > 200:
        rank_score -= 25
    elif p1_rank_est and p1_rank_est > 150:
        rank_score -= 12
    if p2_rank_est and p2_rank_est > 200:
        rank_score -= 25
    elif p2_rank_est and p2_rank_est > 150:
        rank_score -= 12

    final = max(0.0, rank_score - uncertain_penalty)
    reason = "; ".join(notes) if notes else "clean"
    return final, reason


def score_odds_quality(odd1: Optional[float], odd2: Optional[float]) -> tuple[float, str]:
    """
    25% weight.
    Odds present = base 50pts. Favourite in the ideal range = bonus to 100.
    Extreme odds (huge favourite) = low score — boring/obvious match.
    Missing odds = 0.
    """
    if not odd1 or not odd2:
        return 0.0, "no odds"

    favourite_odds = min(odd1, odd2)
    underdog_odds  = max(odd1, odd2)

    # Disqualify extreme mismatches (odds gap > 6x)
    if underdog_odds / favourite_odds > 6:
        return 10.0, f"extreme mismatch ({favourite_odds:.2f}/{underdog_odds:.2f})"

    if favourite_odds < ODDS_MIN_FAVOURITE:
        score = 20.0   # near certainty — not interesting
        label = f"heavy favourite ({favourite_odds:.2f})"
    elif ODDS_IDEAL_LOW <= favourite_odds <= ODDS_IDEAL_HIGH:
        score = 100.0  # ideal competitive range
        label = f"ideal range ({favourite_odds:.2f}/{underdog_odds:.2f})"
    elif favourite_odds <= ODDS_MAX_FAVOURITE:
        # Linear interpolation between ideal and max
        t = (favourite_odds - ODDS_IDEAL_HIGH) / (ODDS_MAX_FAVOURITE - ODDS_IDEAL_HIGH)
        score = 100.0 - t * 40.0
        label = f"acceptable ({favourite_odds:.2f}/{underdog_odds:.2f})"
    else:
        score = 30.0
        label = f"wide spread ({favourite_odds:.2f}/{underdog_odds:.2f})"

    return round(score, 1), label


def score_h2h_depth(h2h_embed: dict) -> tuple[float, str]:
    """
    20% weight.
    More career meetings = richer historical signal.
    0 meetings = 0pts, 3+ = meaningful, 10+ = excellent.
    """
    if not h2h_embed:
        return 0.0, "no H2H data"

    p1w = int(h2h_embed.get("player1AllWins") or 0)
    p2w = int(h2h_embed.get("player2AllWins") or 0)
    total = p1w + p2w

    if total == 0:
        return 5.0, "no meetings"
    if total == 1:
        return 25.0, "1 meeting"
    if total <= 3:
        return 50.0, f"{total} meetings"
    if total <= 6:
        return 70.0, f"{total} meetings"
    if total <= 10:
        return 85.0, f"{total} meetings"
    return 100.0, f"{total} meetings (deep rivalry)"


def score_tier(tier: str) -> float:
    """15% weight."""
    return float(TIER_SCORES.get(tier, 30))


def score_surface(surface: str) -> float:
    """5% weight."""
    return float(SURFACE_SCORES.get(surface, 60))


def score_round(round_label: str) -> float:
    """5% weight."""
    return float(ROUND_SCORES.get(round_label, 30))


# ── Main scoring function ─────────────────────────────────────────────────────

WEIGHTS = {
    "data_confidence": 0.30,
    "odds_quality":    0.25,
    "h2h_depth":       0.20,
    "tier":            0.15,
    "surface":         0.05,
    "round":           0.05,
}


def score_fixture(fixture: dict, tour: str) -> MatchScore:
    """Score a single fixture using only embedded data (zero extra API calls)."""
    from data_fetcher import normalise_surface, normalise_tier, normalise_round

    p1_info  = fixture.get("player1") or {}
    p2_info  = fixture.get("player2") or {}
    p1_id    = fixture.get("player1Id") or p1_info.get("id")
    p2_id    = fixture.get("player2Id") or p2_info.get("id")
    p1_name  = p1_info.get("name") or f"Player {p1_id}"
    p2_name  = p2_info.get("name") or f"Player {p2_id}"
    p1_entry = fixture.get("entry1") or p1_info.get("entry")
    p2_entry = fixture.get("entry2") or p2_info.get("entry")
    seed1    = fixture.get("seed1")
    seed2    = fixture.get("seed2")

    surface     = normalise_surface(fixture)
    tier        = normalise_tier(fixture)
    round_label, _ = normalise_round(fixture)
    tournament  = fixture.get("tournament", {}).get("name", "Unknown")

    odd1 = _parse_odds(fixture.get("odd1"))
    odd2 = _parse_odds(fixture.get("odd2"))

    h2h_embed = fixture.get("h2h") or {}

    # Rank estimates purely from fixture data
    p1_rank = _best_rank_estimate(
        p1_info.get("currentRank"), seed1, odd1)
    p2_rank = _best_rank_estimate(
        p2_info.get("currentRank"), seed2, odd2)

    # ── Score each factor ─────────────────────────────────────────────────────
    dc_score, dc_note   = score_data_confidence(p1_id, p2_id, p1_entry, p2_entry, p1_rank, p2_rank)
    oq_score, oq_note   = score_odds_quality(odd1, odd2)
    h2h_score, h2h_note = score_h2h_depth(h2h_embed)
    t_score             = score_tier(tier)
    s_score             = score_surface(surface)
    r_score             = score_round(round_label)

    total = (
        dc_score  * WEIGHTS["data_confidence"] +
        oq_score  * WEIGHTS["odds_quality"]    +
        h2h_score * WEIGHTS["h2h_depth"]       +
        t_score   * WEIGHTS["tier"]            +
        s_score   * WEIGHTS["surface"]         +
        r_score   * WEIGHTS["round"]
    )

    # ── Ranking tiebreak score (used when odds absent) ───────────────────────
    rank_tb = _ranking_tiebreak_score(p1_rank, p2_rank)

    ms = MatchScore(
        fixture_id       = fixture.get("id", 0),
        tour             = tour.upper(),
        player1_name     = p1_name,
        player2_name     = p2_name,
        tournament       = tournament,
        surface          = surface,
        tier             = tier,
        round_label      = round_label,
        data_confidence  = round(dc_score, 1),
        odds_quality     = round(oq_score, 1),
        h2h_depth        = round(h2h_score, 1),
        tier_score       = round(t_score, 1),
        surface_score    = round(s_score, 1),
        round_score      = round(r_score, 1),
        total_score      = round(total, 2),
        rank_tiebreak    = round(rank_tb, 2),
        has_odds         = bool(odd1 and odd2),
        h2h_meetings     = int((h2h_embed.get("player1AllWins") or 0)) +
                           int((h2h_embed.get("player2AllWins") or 0)),
        p1_rank_est      = p1_rank,
        p2_rank_est      = p2_rank,
        fixture          = fixture,
    )

    # Hard disqualify: missing player IDs
    if not p1_id or not p2_id:
        ms.disqualified      = True
        ms.disqualify_reason = "missing player IDs"

    # Hard disqualify: doubles match
    if _is_doubles(p1_name, p2_name, fixture):
        ms.disqualified      = True
        ms.disqualify_reason = "doubles match"

    return ms


# ── Public API ────────────────────────────────────────────────────────────────

def select_top_matches(
    all_fixtures: list[dict],
    tour: str,
    n: int = 4,
) -> tuple[list[dict], list[MatchScore]]:
    """
    Score every fixture using only embedded data, return the top N
    as a filtered fixture list ready for the main enrichment loop.

    Returns:
        selected_fixtures  — list of raw fixture dicts (top N)
        all_scores         — list of MatchScore for every fixture (for dashboard)
    """
    scores: list[MatchScore] = []

    for fx in all_fixtures:
        ms = score_fixture(fx, tour)
        scores.append(ms)

    # Sort: non-disqualified first, then by total_score descending.
    # rank_tiebreak breaks ties when odds are absent (common in Challengers/ITFs)
    # so that Sinner (rank ~1) beats an unknown rank-200 player with the same score.
    ranked = sorted(
        [s for s in scores if not s.disqualified],
        key=lambda s: (s.total_score, s.rank_tiebreak),
        reverse=True,
    )
    disqualified = [s for s in scores if s.disqualified]

    selected = ranked[:n]

    # ── Log summary ───────────────────────────────────────────────────────────
    logger.info(f"\n{'─'*55}")
    logger.info(f"  PRE-FILTER: {len(all_fixtures)} fixtures → top {n} selected")
    logger.info(f"{'─'*55}")
    for i, ms in enumerate(ranked, 1):
        marker = "★ SELECTED" if i <= n else "  skipped "
        logger.info(
            f"  {marker} [{i:2}] {ms.player1_name} vs {ms.player2_name}"
            f"  score={ms.total_score:.1f}"
            f"  | tier={ms.tier_score:.0f} odds={ms.odds_quality:.0f}"
            f"  h2h={ms.h2h_depth:.0f} data={ms.data_confidence:.0f}"
        )
    if disqualified:
        logger.info(f"  Disqualified: {len(disqualified)} fixtures (missing IDs)")
    logger.info(f"{'─'*55}\n")

    selected_fixtures = [ms.fixture for ms in selected]
    all_scores_sorted = ranked + disqualified   # ranked first, then disq

    return selected_fixtures, all_scores_sorted


def scores_to_dicts(scores: list[MatchScore]) -> list[dict]:
    """Convert MatchScore objects to plain dicts for JSON / dashboard."""
    return [
        {
            "fixture_id":       s.fixture_id,
            "tour":             s.tour,
            "player1_name":     s.player1_name,
            "player2_name":     s.player2_name,
            "tournament":       s.tournament,
            "surface":          s.surface,
            "tier":             s.tier,
            "round":            s.round_label,
            "total_score":      s.total_score,
            "data_confidence":  s.data_confidence,
            "odds_quality":     s.odds_quality,
            "h2h_depth":        s.h2h_depth,
            "tier_score":       s.tier_score,
            "surface_score":    s.surface_score,
            "round_score":      s.round_score,
            "has_odds":         s.has_odds,
            "h2h_meetings":     s.h2h_meetings,
            "p1_rank_est":      s.p1_rank_est,
            "p2_rank_est":      s.p2_rank_est,
            "disqualified":     s.disqualified,
            "disqualify_reason":s.disqualify_reason,
            "rank_tiebreak":    s.rank_tiebreak,
        }
        for s in scores
    ]