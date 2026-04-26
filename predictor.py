"""
Tennis Match Prediction Engine
Uses a weighted multi-factor scoring model with calibrated probability outputs.
Factors: Rankings, Form, H2H, Surface, Fatigue, Age, Serve stats, Break points
"""

import math
import json
import random
from dataclasses import dataclass, asdict
from typing import Optional
from datetime import datetime


@dataclass
class PlayerProfile:
    name: str
    ranking: int                    # ATP world ranking
    ranking_points: float           # ATP points
    age: float                      # years
    recent_wins: int                # wins in last 10 matches
    recent_losses: int              # losses in last 10 matches
    surface_win_pct: float          # win % on specific surface (0-1)
    h2h_wins: int                   # head-to-head wins vs opponent
    h2h_losses: int                 # head-to-head losses vs opponent
    serve_pct: float                # first serve % in (0-1)
    ace_per_set: float              # average aces per set
    break_points_saved_pct: float   # BP saved % (0-1)
    break_points_converted_pct: float  # BP converted % (0-1)
    days_since_last_match: int      # fatigue/rest
    titles_on_surface: int          # titles won on this surface
    odds: Optional[float] = None    # bookmaker decimal odds


@dataclass
class MatchContext:
    surface: str      # hard, clay, grass, indoor
    tournament_tier: str  # grand_slam, atp1000, atp500, atp250
    round_of_match: str   # R128, R64, R32, R16, QF, SF, F
    best_of: int          # 3 or 5 sets


@dataclass
class PredictionResult:
    player1_name: str
    player2_name: str
    recommended_pick: str
    win_probability: float      # probability of recommended pick winning
    player1_probability: float
    player2_probability: float
    confidence_score: float     # 0-100
    confidence_label: str       # High / Medium / Low
    is_value_bet: bool
    value_edge: float           # edge over bookmaker implied prob (%)
    kelly_stake_pct: float      # Kelly criterion stake recommendation
    key_factors: list           # list of factor strings driving prediction
    factor_breakdown: dict      # detailed score breakdown per factor
    predicted_sets: str         # e.g. "2-1"
    surface: str
    tournament_tier: str
    created_at: str


class TennisPredictionEngine:

    SURFACE_WEIGHTS = {
        "clay":    {"ranking": 0.22, "form": 0.22, "h2h": 0.14, "surface": 0.18, "serve": 0.06, "break": 0.10, "fatigue": 0.05, "age": 0.03},
        "grass":   {"ranking": 0.20, "form": 0.18, "h2h": 0.13, "surface": 0.15, "serve": 0.16, "break": 0.08, "fatigue": 0.06, "age": 0.04},
        "hard":    {"ranking": 0.25, "form": 0.20, "h2h": 0.14, "surface": 0.12, "serve": 0.12, "break": 0.09, "fatigue": 0.05, "age": 0.03},
        "indoor":  {"ranking": 0.23, "form": 0.20, "h2h": 0.14, "surface": 0.10, "serve": 0.15, "break": 0.10, "fatigue": 0.05, "age": 0.03},
    }

    TIER_PRESSURE_BONUS = {
        "grand_slam": 0.06,
        "atp1000":    0.04,
        "atp500":     0.02,
        "atp250":     0.01,
    }

    ROUND_PRESSURE = {
        "F":    1.00,
        "SF":   0.80,
        "QF":   0.60,
        "R16":  0.40,
        "R32":  0.20,
        "R64":  0.10,
        "R128": 0.05,
    }

    def _ranking_score(self, p: PlayerProfile, max_rank=500) -> float:
        """Higher score for lower-ranked (better) player. Log-scaled."""
        clamped = min(p.ranking, max_rank)
        score = (1 - math.log(clamped + 1) / math.log(max_rank + 1)) * 100
        # bonus for ranking points momentum
        points_bonus = min(p.ranking_points / 10000, 1.0) * 5
        return score + points_bonus

    def _form_score(self, p: PlayerProfile) -> float:
        """Recent form over last 10 matches."""
        total = p.recent_wins + p.recent_losses
        if total == 0:
            return 50.0
        win_rate = p.recent_wins / total
        return win_rate * 100

    def _h2h_score(self, p: PlayerProfile) -> float:
        """Head-to-head advantage score."""
        total = p.h2h_wins + p.h2h_losses
        if total == 0:
            return 50.0
        # Weight H2H more when sample size is larger
        h2h_rate = p.h2h_wins / total
        confidence_factor = min(total / 10, 1.0)
        return (h2h_rate * confidence_factor + 0.5 * (1 - confidence_factor)) * 100

    def _surface_score(self, p: PlayerProfile) -> float:
        """Surface-specific performance."""
        base = p.surface_win_pct * 100
        title_bonus = min(p.titles_on_surface * 3, 15)
        return base + title_bonus

    def _serve_score(self, p: PlayerProfile) -> float:
        """Serve quality composite: first serve % + aces."""
        serve_component = p.serve_pct * 60
        ace_component = min(p.ace_per_set / 5, 1.0) * 25
        bp_saved_component = p.break_points_saved_pct * 15
        return serve_component + ace_component + bp_saved_component

    def _break_point_score(self, p: PlayerProfile) -> float:
        """Clutch / pressure point performance."""
        # Saved is defensive, converted is offensive
        score = (p.break_points_saved_pct * 0.45 + p.break_points_converted_pct * 0.55) * 100
        return score

    def _fatigue_score(self, p: PlayerProfile) -> float:
        """More rest = better. Penalise very fresh (rusty) and very fatigued."""
        days = p.days_since_last_match
        if days <= 0:
            return 40.0  # played same day
        if days <= 1:
            return 60.0
        if days <= 3:
            return 85.0  # optimal rest
        if days <= 7:
            return 75.0
        if days <= 14:
            return 65.0
        return 55.0  # too long off, may be rusty

    def _age_score(self, p: PlayerProfile, context: MatchContext) -> float:
        """Peak tennis age is ~24-28. Long matches hurt older players more."""
        age = p.age
        if age < 20:
            base = 65 + (age - 17) * 5
        elif age <= 28:
            base = 80 + (age - 20) * 2.5
        elif age <= 32:
            base = 100 - (age - 28) * 3
        else:
            base = 88 - (age - 32) * 5

        # Best-of-5 penalises older players more
        if context.best_of == 5 and age > 30:
            base -= (age - 30) * 2

        return max(base, 40)

    def _tier_ranking_bonus(self, p: PlayerProfile, context: MatchContext) -> float:
        """Top players perform better in big tournaments."""
        pressure_bonus = self.TIER_PRESSURE_BONUS.get(context.tournament_tier, 0.01)
        round_factor = self.ROUND_PRESSURE.get(context.round_of_match, 0.3)
        # Only elite players (top 10) get the bonus
        if p.ranking <= 10:
            return pressure_bonus * round_factor * 15
        elif p.ranking <= 30:
            return pressure_bonus * round_factor * 8
        return 0.0

    def compute_raw_scores(self, p: PlayerProfile, context: MatchContext) -> dict:
        weights = self.SURFACE_WEIGHTS.get(context.surface, self.SURFACE_WEIGHTS["hard"])

        factors = {
            "ranking": self._ranking_score(p),
            "form":    self._form_score(p),
            "h2h":     self._h2h_score(p),
            "surface": self._surface_score(p),
            "serve":   self._serve_score(p),
            "break":   self._break_point_score(p),
            "fatigue": self._fatigue_score(p),
            "age":     self._age_score(p, context),
        }

        weighted_score = sum(factors[k] * weights[k] for k in factors)
        tier_bonus = self._tier_ranking_bonus(p, context)
        final_score = weighted_score + tier_bonus

        return {"raw": factors, "weights": weights, "final": final_score}

    def calibrate_probability(self, score1: float, score2: float) -> tuple:
        """
        Convert raw scores to calibrated win probabilities using logistic scaling.
        Scaling factor 10 (was 12) gives slightly wider separation — avoids
        too many borderline 50/50 outputs when data is sparse but ranking differs.
        """
        diff = score1 - score2
        # Tighter logistic scale = more decisive separation
        prob1 = 1 / (1 + math.exp(-diff / 10))
        prob2 = 1 - prob1
        # Enforce a minimum 2% difference so we never return exactly 50/50
        if abs(prob1 - prob2) < 0.02:
            prob1 = 0.51 if score1 >= score2 else 0.49
            prob2 = 1 - prob1
        return round(prob1 * 100, 1), round(prob2 * 100, 1)

    def implied_probability(self, odds: float) -> float:
        """Convert decimal odds to implied probability %."""
        if not odds or odds <= 1:
            return None
        return round((1 / odds) * 100, 1)

    def kelly_stake(self, win_prob: float, odds: float) -> float:
        """Kelly Criterion: f = (bp - q) / b where b=odds-1, p=win_prob, q=1-p."""
        if not odds or odds <= 1:
            return 0.0
        b = odds - 1
        p = win_prob / 100
        q = 1 - p
        kelly = (b * p - q) / b
        # Use fractional Kelly (25%) for risk management
        fractional = kelly * 0.25
        return max(0.0, round(fractional * 100, 1))

    def build_key_factors(self, p1: PlayerProfile, p2: PlayerProfile,
                          s1: dict, s2: dict, context: MatchContext) -> list:
        """Generate human-readable key factors driving the prediction."""
        factors = []

        # Ranking gap
        rank_gap = abs(p1.ranking - p2.ranking)
        if rank_gap >= 50:
            better = p1 if p1.ranking < p2.ranking else p2
            factors.append(f"Ranking gap of {rank_gap} spots strongly favours {better.name} (#{better.ranking})")
        elif rank_gap >= 20:
            better = p1 if p1.ranking < p2.ranking else p2
            factors.append(f"{better.name} holds a notable ranking edge (#{better.ranking} vs #{p1.ranking if better == p2 else p2.ranking})")

        # Form
        f1_rate = p1.recent_wins / max(p1.recent_wins + p1.recent_losses, 1)
        f2_rate = p2.recent_wins / max(p2.recent_wins + p2.recent_losses, 1)
        if abs(f1_rate - f2_rate) >= 0.3:
            better = p1 if f1_rate > f2_rate else p2
            worse = p2 if better == p1 else p1
            rate = f1_rate if better == p1 else f2_rate
            factors.append(f"{better.name} in excellent recent form ({int(rate*10)}/10 wins), {worse.name} struggling")
        elif abs(f1_rate - f2_rate) >= 0.2:
            better = p1 if f1_rate > f2_rate else p2
            rate = f1_rate if better == p1 else f2_rate
            factors.append(f"{better.name} has stronger recent form ({int(rate*10)}/10 wins)")

        # H2H
        h2h_total = p1.h2h_wins + p1.h2h_losses
        if h2h_total >= 3:
            if p1.h2h_wins > p1.h2h_losses * 2:
                factors.append(f"H2H record heavily favours {p1.name} ({p1.h2h_wins}-{p1.h2h_losses})")
            elif p2.h2h_wins > p2.h2h_losses * 2:
                factors.append(f"H2H record heavily favours {p2.name} ({p2.h2h_wins}-{p2.h2h_losses})")
            elif p1.h2h_wins > p1.h2h_losses:
                factors.append(f"{p1.name} leads H2H {p1.h2h_wins}-{p1.h2h_losses}")
            elif p2.h2h_wins > p2.h2h_losses:
                factors.append(f"{p2.name} leads H2H {p2.h2h_wins}-{p2.h2h_losses}")

        # Surface
        surf_diff = abs(p1.surface_win_pct - p2.surface_win_pct)
        if surf_diff >= 0.15:
            better = p1 if p1.surface_win_pct > p2.surface_win_pct else p2
            pct = int((p1.surface_win_pct if better == p1 else p2.surface_win_pct) * 100)
            factors.append(f"{better.name} is a specialist on {context.surface} ({pct}% surface win rate)")
        if p1.titles_on_surface > p2.titles_on_surface + 2:
            factors.append(f"{p1.name} has {p1.titles_on_surface} titles on {context.surface} vs {p2.titles_on_surface} for {p2.name}")
        elif p2.titles_on_surface > p1.titles_on_surface + 2:
            factors.append(f"{p2.name} has {p2.titles_on_surface} titles on {context.surface} vs {p1.titles_on_surface} for {p1.name}")

        # Serve dominance
        if context.surface in ["grass", "indoor"]:
            if p1.serve_pct > p2.serve_pct + 0.08 or p1.ace_per_set > p2.ace_per_set + 2:
                factors.append(f"{p1.name} has a significant serve advantage (key on {context.surface})")
            elif p2.serve_pct > p1.serve_pct + 0.08 or p2.ace_per_set > p1.ace_per_set + 2:
                factors.append(f"{p2.name} has a significant serve advantage (key on {context.surface})")

        # Fatigue
        days_diff = abs(p1.days_since_last_match - p2.days_since_last_match)
        if days_diff >= 2:
            more_rested = p1 if p1.days_since_last_match > p2.days_since_last_match else p2
            factors.append(f"{more_rested.name} had more recovery time ({more_rested.days_since_last_match} days rest)")

        # Age in long matches
        if context.best_of == 5 and abs(p1.age - p2.age) >= 5:
            younger = p1 if p1.age < p2.age else p2
            older = p2 if younger == p1 else p1
            factors.append(f"Best-of-5: {younger.name} ({younger.age:.0f}) has a physical edge over {older.name} ({older.age:.0f})")

        if not factors:
            factors.append("Closely matched contest — slight statistical edge drives the pick")

        return factors[:5]  # return top 5 factors

    def predict_sets(self, prob: float, best_of: int) -> str:
        """Rough set score prediction based on win probability."""
        if best_of == 3:
            if prob >= 75:
                return "2-0"
            elif prob >= 60:
                return "2-1"
            else:
                return "2-1"
        else:  # best of 5
            if prob >= 80:
                return "3-0"
            elif prob >= 70:
                return "3-1"
            elif prob >= 55:
                return "3-2"
            else:
                return "3-2"

    def predict(self, p1: PlayerProfile, p2: PlayerProfile, context: MatchContext) -> PredictionResult:
        s1 = self.compute_raw_scores(p1, context)
        s2 = self.compute_raw_scores(p2, context)

        prob1, prob2 = self.calibrate_probability(s1["final"], s2["final"])

        pick = p1 if prob1 >= prob2 else p2
        pick_prob = prob1 if pick == p1 else prob2
        pick_odds = p1.odds if pick == p1 else p2.odds

        # Confidence: based on probability gap
        gap = abs(prob1 - prob2)
        if gap >= 20:
            conf_label = "High"
            conf_score = min(95, 70 + gap)
        elif gap >= 10:
            conf_label = "Medium"
            conf_score = 55 + gap
        else:
            conf_label = "Low"
            conf_score = 40 + gap

        # Value bet analysis
        implied = self.implied_probability(pick_odds)
        is_value = False
        edge = 0.0
        if implied:
            edge = round(pick_prob - implied, 1)
            is_value = edge > 4  # require at least 4% edge

        kelly = self.kelly_stake(pick_prob, pick_odds) if pick_odds else 0.0

        key_factors = self.build_key_factors(p1, p2, s1, s2, context)

        factor_breakdown = {
            p1.name: {k: round(s1["raw"][k], 1) for k in s1["raw"]},
            p2.name: {k: round(s2["raw"][k], 1) for k in s2["raw"]},
            "weights": s1["weights"],
            "final_scores": {p1.name: round(s1["final"], 2), p2.name: round(s2["final"], 2)}
        }

        predicted_sets = self.predict_sets(pick_prob, context.best_of)

        return PredictionResult(
            player1_name=p1.name,
            player2_name=p2.name,
            recommended_pick=pick.name,
            win_probability=pick_prob,
            player1_probability=prob1,
            player2_probability=prob2,
            confidence_score=round(conf_score, 1),
            confidence_label=conf_label,
            is_value_bet=is_value,
            value_edge=edge,
            kelly_stake_pct=kelly,
            key_factors=key_factors,
            factor_breakdown=factor_breakdown,
            predicted_sets=predicted_sets,
            surface=context.surface,
            tournament_tier=context.tournament_tier,
            created_at=datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
        )