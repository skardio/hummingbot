from __future__ import annotations

from math import erfc, sqrt
from typing import Any

import pandas as pd

from .analyzer import EuroAnalyzer
from .generator import CombinationGenerator, Strategy, smart_spread_candidate_count, spread_metrics
from .prizes import PRIZE_CATEGORIES, prize_category, ticket_matches
from .rules import euro_pool_size

STRATEGIES: tuple[Strategy, ...] = ("random", "hot", "cold", "smart-spread")


def _mean_hac_ci(
    values: list[float],
    max_lags: int | None = None,
) -> tuple[float, float, list[float], int]:
    if not values:
        return 0.0, 0.0, [0.0, 0.0], 0
    sample_count = len(values)
    mean = sum(values) / sample_count
    variance = sum((value - mean) ** 2 for value in values) / sample_count
    if sample_count < 2:
        return mean, variance, [mean, mean], 0

    lags = min(
        max_lags if max_lags is not None else max(1, int(4 * (sample_count / 100) ** (2 / 9))),
        sample_count - 1,
    )
    centered = [value - mean for value in values]
    long_run_variance = sum(value * value for value in centered) / sample_count
    for lag in range(1, lags + 1):
        covariance = sum(
            centered[index] * centered[index - lag]
            for index in range(lag, sample_count)
        ) / sample_count
        long_run_variance += 2 * (1 - lag / (lags + 1)) * covariance
    long_run_variance = max(0.0, long_run_variance)
    margin = 1.96 * sqrt(long_run_variance / sample_count)
    return mean, variance, [mean - margin, mean + margin], lags


def run_walk_forward_backtest(
    draws: pd.DataFrame,
    combinations_per_strategy: int = 10,
    seeds: int = 5,
    seed: int = 2026,
    minimum_training_draws: int = 208,
) -> dict[str, Any]:
    if combinations_per_strategy <= 0 or seeds <= 0 or minimum_training_draws <= 0:
        raise ValueError("combinations, seeds and minimum_training_draws must be positive")
    ordered = draws.sort_values("draw_date").reset_index(drop=True)
    if len(ordered) <= minimum_training_draws:
        raise ValueError("Not enough draws for the requested minimum training period")

    per_draw: dict[Strategy, list[float]] = {strategy: [] for strategy in STRATEGIES}
    category_counts: dict[Strategy, dict[tuple[int, int], int]] = {
        strategy: {category: 0 for category in PRIZE_CATEGORIES}
        for strategy in STRATEGIES
    }
    set_metrics: dict[Strategy, list[dict[str, Any]]] = {
        strategy: [] for strategy in STRATEGIES
    }

    for target_index in range(minimum_training_draws, len(ordered)):
        history = ordered.iloc[:target_index].copy()
        target = ordered.iloc[target_index]
        target_main = tuple(int(target[f"main_{index}"]) for index in range(1, 6))
        target_euro = tuple(int(target[f"euro_{index}"]) for index in range(1, 3))
        pool_size = euro_pool_size(pd.Timestamp(target["draw_date"]).date())
        analyzer = EuroAnalyzer(draws=history)
        totals: dict[Strategy, list[float]] = {strategy: [] for strategy in STRATEGIES}

        for seed_offset in range(seeds):
            strategy_seed = seed + target_index * 10_007 + seed_offset * 100_003
            for strategy in STRATEGIES:
                generator = CombinationGenerator(analyzer, seed=strategy_seed)
                tickets = generator.generate(
                    combinations_per_strategy,
                    strategy,
                    euro_pool_size=pool_size,
                )
                set_metrics[strategy].append(spread_metrics(tickets))
                prizes = 0
                for ticket in tickets:
                    matches = ticket_matches(ticket, target_main, target_euro)
                    category = prize_category(matches)
                    if category is not None:
                        prizes += 1
                        category_counts[strategy][category] += 1
                totals[strategy].append(float(prizes))

        for strategy in STRATEGIES:
            per_draw[strategy].append(sum(totals[strategy]) / seeds)

    results: dict[str, Any] = {}
    random_values = per_draw["random"]
    tested_draws = len(random_values)
    ticket_sets = tested_draws * seeds
    tickets_per_strategy = ticket_sets * combinations_per_strategy

    for strategy in STRATEGIES:
        mean, variance, ci95, hac_lags = _mean_hac_ci(per_draw[strategy])
        strategy_result: dict[str, Any] = {
            "average_prizes_per_set": mean,
            "variance_across_draws": variance,
            "ci95": ci95,
            "category_probabilities": {
                f"{category[0]}+{category[1]}": category_counts[strategy][category]
                / tickets_per_strategy
                for category in PRIZE_CATEGORIES
            },
            "mean_main_number_coverage": sum(
                metric["main_coverage"] for metric in set_metrics[strategy]
            )
            / len(set_metrics[strategy]),
            "mean_main_overlap": sum(
                metric["average_main_overlap"] for metric in set_metrics[strategy]
            )
            / len(set_metrics[strategy]),
        }
        if strategy != "random":
            differences = [
                value - random_value
                for value, random_value in zip(per_draw[strategy], random_values)
            ]
            difference_mean, _, difference_ci, _ = _mean_hac_ci(differences)
            standard_error = (
                (difference_ci[1] - difference_mean) / 1.96
                if difference_ci[1] != difference_mean
                else 0.0
            )
            z_score = difference_mean / standard_error if standard_error else 0.0
            p_value = erfc(abs(z_score) / sqrt(2.0)) if standard_error else 1.0
            strategy_result["mean_difference_vs_random"] = difference_mean
            strategy_result["difference_ci95"] = difference_ci
            strategy_result["p_value"] = p_value
            strategy_result["bonferroni_p_value"] = min(1.0, p_value * (len(STRATEGIES) - 1))
        results[strategy] = strategy_result

    return {
        "tested_draws": tested_draws,
        "minimum_training_draws": minimum_training_draws,
        "combinations_per_strategy": combinations_per_strategy,
        "smart_spread_candidates_per_choice": smart_spread_candidate_count(
            combinations_per_strategy
        ),
        "seeds": seeds,
        "seed": seed,
        "first_test_draw": ordered.iloc[minimum_training_draws]["draw_date"],
        "last_test_draw": ordered.iloc[-1]["draw_date"],
        "strategies": results,
        "method": {
            "look_ahead": False,
            "training_rule": "Only rows before the held-out draw are passed to the analyzer.",
            "significance": (
                "Paired normal approximation using Newey-West HAC variance over draws; "
                "Bonferroni adjusts 3 comparisons."
            ),
            "hac_lags": hac_lags,
            "financial_returns": "Not calculated; historical prize values and ticket costs are not available.",
        },
    }
