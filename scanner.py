"""
scanner.py — Daily match scanner
Fetches all today's matches, enriches each with full player data, 
runs predictions, and stores results.
"""

import logging
import time
from datetime import date
from typing import Optional

from data_fetcher import (
    TennisAPIClient, extract_age, extract_surface_win_pct,
    extract_surface_titles, extract_serve_stats, extract_form_and_rest,
    extract_h2h_counts, normalise_surface, normalise_tier, normalise_round
)
from predictor import (
    TennisPredictionEngine, PlayerProfile, MatchContext, PredictionResult
)
from pre_filter import select_top_matches, scores_to_dicts

logger = logging.getLogger(__name__)

engine = TennisPredictionEngine()


def _estimate_ranking_from_odds(odds: Optional[float]) -> Optional[int]:
    """
    Rough ranking estimate from decimal odds when currentRank is null.
    Tight odds (1.1-1.5) → top-50 player; long odds (3.0+) → rank 150+.
    """
    if not odds or odds <= 1:
        return None
    if odds <= 1.20:  return 5
    if odds <= 1.40:  return 20
    if odds <= 1.60:  return 40
    if odds <= 1.80:  return 65
    if odds <= 2.20:  return 100
    if odds <= 2.80:  return 140
    if odds <= 3.50:  return 180
    return 220


def _estimate_ranking_from_seed(seed_str: Optional[str]) -> Optional[int]:
    """Convert tournament seed string to approximate world ranking."""
    if not seed_str:
        return None
    seed_str = seed_str.strip().upper()
    if seed_str in ("WC", "Q", "LL", "PR", "ALT"):
        return None   # special entries — no useful info
    try:
        seed = int(seed_str)
        # Seed 1 ≈ rank 1-5, seed 2 ≈ rank 3-8, etc.
        # Use a lookup for top seeds, formula for rest
        seed_to_rank = {1: 4, 2: 7, 3: 11, 4: 14, 5: 18, 6: 22, 7: 26, 8: 30}
        return seed_to_rank.get(seed, max(30, seed * 5))
    except ValueError:
        return None


def build_player_profile(
    client: TennisAPIClient,
    tour: str,
    player_id: int,
    player_name: str,
    surface: str,
    odds: Optional[float],
    h2h_wins: int,
    h2h_losses: int,
    seed: Optional[str] = None,
) -> PlayerProfile:
    """Fetch all data for a player and assemble a PlayerProfile."""

    logger.info(f"  Fetching data for {player_name} ({player_id})...")

    profile = client.get_player_profile(tour, player_id) or {}
    time.sleep(0.25)

    surface_summary = client.get_player_surface_summary(tour, player_id)
    time.sleep(0.25)

    match_stats_raw = client.get_player_match_stats(tour, player_id)
    time.sleep(0.25)

    past_matches_raw = client.get_player_past_matches(tour, player_id)
    time.sleep(0.25)

    # ── Extract ranking — try multiple sources ────────────────────────────────
    api_rank = profile.get("currentRank")
    if api_rank:
        ranking = int(api_rank)
    else:
        # Fallback chain: seed → odds → default 200
        seed_rank = _estimate_ranking_from_seed(seed)
        odds_rank = _estimate_ranking_from_odds(odds)
        ranking = seed_rank or odds_rank or 200
        if ranking != 200:
            logger.info(f"    (ranking from {'seed' if seed_rank else 'odds'}: ~{ranking})")

    ranking_points = float(profile.get("points") or max(10, 8000 - ranking * 35))
    age = extract_age(profile)

    surf_win_pct = extract_surface_win_pct(surface_summary, surface)
    titles = extract_surface_titles(profile, surface)

    serve_data = extract_serve_stats(match_stats_raw)
    form_data = extract_form_and_rest(past_matches_raw, player_id)

    # ── Ranking-adjusted defaults for missing serve/surface data ─────────────
    # When the API returns no serve stats, use ranking-scaled estimates so
    # top players don't get the same neutral defaults as journeymen.
    # Assumption: top-10 players ~68% 1st serve, drop to ~62% at rank 100+.
    if serve_data["serve_pct"] == 0.63:  # still at default
        serve_pct_est = max(0.60, 0.68 - (ranking - 1) * 0.00055)
        serve_data["serve_pct"] = round(serve_pct_est, 3)

    if serve_data["ace_per_set"] == 2.5:  # still at default
        ace_est = max(1.2, 3.5 - (ranking - 1) * 0.012)
        serve_data["ace_per_set"] = round(ace_est, 2)

    # Surface win % default: assume top players win ~70% on any surface,
    # declining to ~50% at rank 100, ~42% at rank 200+
    if surf_win_pct == 0.60:  # still at default
        surf_est = max(0.40, 0.70 - (ranking - 1) * 0.0018)
        surf_win_pct = round(surf_est, 3)

    logger.info(
        f"    → rank={ranking} | surf_win={surf_win_pct:.0%} | "
        f"form={form_data['recent_wins']}W-{form_data['recent_losses']}L | "
        f"rest={form_data['days_since_last_match']}d"
    )

    return PlayerProfile(
        name=player_name,
        ranking=ranking,
        ranking_points=ranking_points,
        age=age,
        recent_wins=form_data["recent_wins"],
        recent_losses=form_data["recent_losses"],
        surface_win_pct=surf_win_pct,
        h2h_wins=h2h_wins,
        h2h_losses=h2h_losses,
        serve_pct=serve_data["serve_pct"],
        ace_per_set=serve_data["ace_per_set"],
        break_points_saved_pct=serve_data["bp_saved_pct"],
        break_points_converted_pct=serve_data["bp_converted_pct"],
        days_since_last_match=form_data["days_since_last_match"],
        titles_on_surface=titles,
        odds=odds,
    )


def scan_today(
    api_key: str,
    tours: list[str],
    use_pre_filter: bool = True,
    top_n: int = 4,
) -> dict:
    """
    Main entry point. Scans all today's singles matches across given tours.

    Args:
        api_key:         RapidAPI key
        tours:           e.g. ["atp", "wta"]
        use_pre_filter:  If True, score all fixtures cheaply first and only
                         enrich the top_n matches (saves ~91% API calls).
        top_n:           How many matches to fully enrich (default 4).

    Returns a dict with keys:
        predictions      — list of full prediction dicts
        filter_scores    — list of pre-filter score dicts for all fixtures
        scan_date        — ISO date string
        api_calls_saved  — estimated calls saved by pre-filter
    """
    client = TennisAPIClient(api_key)
    all_predictions = []
    all_filter_scores = []
    scan_date = date.today().isoformat()

    logger.info(f"=== Scanning matches for {scan_date} | Tours: {tours} ===")
    if use_pre_filter:
        logger.info(f"    Pre-filter ON — selecting top {top_n} matches per tour")

    for tour in tours:
        logger.info(f"\n── {tour.upper()} ──────────────────────────────")
        fixtures = client.get_todays_fixtures(tour)

        if not fixtures:
            logger.info(f"No {tour.upper()} fixtures today.")
            continue

        logger.info(f"Found {len(fixtures)} {tour.upper()} fixtures")

        # ── Pre-filter: score all fixtures, select top N ──────────────────
        if use_pre_filter and len(fixtures) > top_n:
            fixtures_to_enrich, match_scores = select_top_matches(
                fixtures, tour=tour, n=top_n
            )
            all_filter_scores.extend(scores_to_dicts(match_scores))
            skipped = len(fixtures) - len(fixtures_to_enrich)
            saved   = skipped * 8   # ~8 API calls per skipped match
            logger.info(
                f"Pre-filter: {len(fixtures)} → {len(fixtures_to_enrich)} matches "
                f"(~{saved} API calls saved)"
            )
        else:
            fixtures_to_enrich = fixtures
            # Still score them for dashboard display, even if not filtering
            _, match_scores = select_top_matches(fixtures, tour=tour, n=len(fixtures))
            all_filter_scores.extend(scores_to_dicts(match_scores))

        logger.info(f"Enriching {len(fixtures_to_enrich)} matches...")

        for i, fixture in enumerate(fixtures_to_enrich, 1):
            try:
                p1_info = fixture.get("player1") or {}
                p2_info = fixture.get("player2") or {}
                p1_id = fixture.get("player1Id") or p1_info.get("id")
                p2_id = fixture.get("player2Id") or p2_info.get("id")
                p1_name = p1_info.get("name") or f"Player {p1_id}"
                p2_name = p2_info.get("name") or f"Player {p2_id}"

                if not p1_id or not p2_id:
                    logger.warning(f"Skipping fixture {fixture.get('id')} — missing player IDs")
                    continue

                logger.info(f"\n[{i}/{len(fixtures)}] {p1_name} vs {p2_name}")

                # ── Context from fixture ──────────────────────────────────────
                surface = normalise_surface(fixture)
                tier = normalise_tier(fixture)
                round_label, best_of = normalise_round(fixture)
                tournament_name = fixture.get("tournament", {}).get("name", "Unknown")

                # ── Odds from fixture (already embedded) ──────────────────────
                def parse_odds(val):
                    try:
                        v = float(val)
                        return v if v > 1 else None
                    except (TypeError, ValueError):
                        return None

                odd1 = parse_odds(fixture.get("odd1"))
                odd2 = parse_odds(fixture.get("odd2"))

                # ── H2H (from fixture embed first, then full call) ────────────
                h2h_embed = fixture.get("h2h") or {}
                p1_h2h_w, p1_h2h_l = extract_h2h_counts(h2h_embed, p1_id, p2_id)

                if p1_h2h_w == 0 and p1_h2h_l == 0:
                    h2h_full = client.get_h2h(tour, p1_id, p2_id)
                    time.sleep(0.25)
                    if h2h_full:
                        p1_h2h_w, p1_h2h_l = extract_h2h_counts(h2h_full, p1_id, p2_id)

                # ── Seeds from fixture (used as ranking proxy) ────────────────
                seed1 = fixture.get("seed1")
                seed2 = fixture.get("seed2")

                # ── Build player profiles ─────────────────────────────────────
                p1 = build_player_profile(
                    client, tour, p1_id, p1_name,
                    surface, odd1, p1_h2h_w, p1_h2h_l, seed=seed1
                )
                p2 = build_player_profile(
                    client, tour, p2_id, p2_name,
                    surface, odd2, p1_h2h_l, p1_h2h_w,  # swapped for p2
                    seed=seed2
                )

                # ── Run prediction ────────────────────────────────────────────
                context = MatchContext(
                    surface=surface,
                    tournament_tier=tier,
                    round_of_match=round_label,
                    best_of=best_of,
                )
                pred = engine.predict(p1, p2, context)

                # ── Assemble result ───────────────────────────────────────────
                result = {
                    "fixture_id": fixture.get("id"),
                    "tour": tour.upper(),
                    "tournament": tournament_name,
                    "surface": surface,
                    "tier": tier,
                    "round": round_label,
                    "best_of": best_of,
                    "scan_date": scan_date,

                    # Players
                    "player1_name": p1_name,
                    "player2_name": p2_name,
                    "player1_ranking": p1.ranking,
                    "player2_ranking": p2.ranking,
                    "player1_odds": odd1,
                    "player2_odds": odd2,

                    # Prediction output
                    "recommended_pick": pred.recommended_pick,
                    "win_probability": pred.win_probability,
                    "player1_probability": pred.player1_probability,
                    "player2_probability": pred.player2_probability,
                    "confidence_label": pred.confidence_label,
                    "confidence_score": pred.confidence_score,
                    "is_value_bet": pred.is_value_bet,
                    "value_edge": pred.value_edge,
                    "kelly_stake_pct": pred.kelly_stake_pct,
                    "predicted_sets": pred.predicted_sets,
                    "key_factors": pred.key_factors,
                    "factor_breakdown": pred.factor_breakdown,
                    "created_at": pred.created_at,
                }

                all_predictions.append(result)
                logger.info(
                    f"  ✓ Pick: {pred.recommended_pick} | "
                    f"{pred.win_probability}% | {pred.confidence_label}"
                    + (" | VALUE ✓" if pred.is_value_bet else "")
                )

                # Pause between matches to respect rate limits
                time.sleep(0.5)

            except Exception as e:
                logger.exception(f"Error processing fixture {fixture.get('id')}: {e}")
                continue

    total_fixtures   = sum(1 for s in all_filter_scores)
    total_enriched   = len(all_predictions)
    api_calls_saved  = (total_fixtures - total_enriched) * 8 if use_pre_filter else 0

    logger.info(
        f"\n=== Scan complete: {total_enriched} predictions | "
        f"~{api_calls_saved} API calls saved by pre-filter ==="
    )

    return {
        "predictions":     all_predictions,
        "filter_scores":   all_filter_scores,
        "scan_date":       scan_date,
        "api_calls_saved": api_calls_saved,
        "total_fixtures":  total_fixtures,
        "enriched_count":  total_enriched,
    }