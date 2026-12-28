from __future__ import annotations

from math import erfc, sqrt
from statistics import NormalDist
from typing import Any

import numpy as np

from .analyzer import EuroAnalyzer
from .generator import CombinationGenerator, Strategy, smart_spread_candidate_count, spread_metrics
from .models import Combination
from .prizes import PRIZE_CATEGORIES, analytical_prize_probabilities

STRATEGIES: tuple[Strategy, ...] = ("random", "hot", "cold", "smart-spread")


def _generate_sets(
    analyzer: EuroAnalyzer,
    strategy: Strategy,
    combinations_per_set: int,
    set_count: int,
    seed: int,
) -> list[list[Combination]]:
    return [
        CombinationGenerator(analyzer, seed=seed + set_index * 10_007).generate(
            combinations_per_set,
            strategy,
        )
        for set_index in range(set_count)
    ]


def _ticket_masks(
    sets: list[list[Combination]],
) -> tuple[np.ndarray, np.ndarray]:
    set_count = len(sets)
    combinations_per_set = len(sets[0])
    main = np.zeros((set_count, combinations_per_set, 50), dtype=np.uint8)
    euro = np.zeros((set_count, combinations_per_set, 12), dtype=np.uint8)
    for set_index, tickets in enumerate(sets):
        for ticket_index, ticket in enumerate(tickets):
            for number in ticket.main_numbers:
                main[set_index, ticket_index, number - 1] = 1
            for number in ticket.euro_numbers:
                euro[set_index, ticket_index, number - 1] = 1
    return main, euro


def _draw_masks(
    rng: np.random.Generator,
    size: int,
) -> tuple[np.ndarray, np.ndarray]:
    main_draws = np.argpartition(rng.random((size, 50)), 5, axis=1)[:, :5]
    euro_draws = np.argpartition(rng.random((size, 12)), 2, axis=1)[:, :2]
    main = np.zeros((size, 50), dtype=np.uint8)
    euro = np.zeros((size, 12), dtype=np.uint8)
    main[np.arange(size)[:, None], main_draws] = 1
    euro[np.arange(size)[:, None], euro_draws] = 1
    return main, euro


def _normal_interval(
    mean: float,
    variance: float,
    sample_count: int,
    critical_value: float = 1.96,
) -> list[float]:
    if sample_count < 2:
        return [mean, mean]
    margin = critical_value * float(np.sqrt(max(0.0, variance) / sample_count))
    return [mean - margin, mean + margin]


def _bootstrap_interval(values: np.ndarray, seed: int, resamples: int = 2_000) -> list[float]:
    if len(values) == 0:
        return [0.0, 0.0]
    if len(values) == 1:
        value = float(values[0])
        return [value, value]
    rng = np.random.default_rng(seed)
    indexes = rng.integers(0, len(values), size=(resamples, len(values)))
    means = values[indexes].mean(axis=1)
    return [float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))]


def run_monte_carlo(
    analyzer: EuroAnalyzer,
    simulations: int = 10_000,
    combinations_per_set: int = 10,
    sets_per_strategy: int = 20,
    seed: int = 2026,
    chunk_size: int = 10_000,
) -> dict[str, Any]:
    if simulations <= 0 or combinations_per_set <= 0 or sets_per_strategy <= 0:
        raise ValueError("simulations, combinations_per_set and sets_per_strategy must be positive")
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")

    generated_sets = {
        strategy: _generate_sets(
            analyzer,
            strategy,
            combinations_per_set,
            sets_per_strategy,
            seed,
        )
        for strategy in STRATEGIES
    }
    masks = {
        strategy: _ticket_masks(strategy_sets)
        for strategy, strategy_sets in generated_sets.items()
    }
    stats = {
        strategy: {
            "any_prize_by_set": np.zeros(sets_per_strategy, dtype=np.int64),
            "prizes_by_set": np.zeros(sets_per_strategy, dtype=np.int64),
            "draw_any_sum": 0.0,
            "draw_any_sq_sum": 0.0,
            "draw_prize_sum": 0.0,
            "draw_prize_sq_sum": 0.0,
            "categories": {category: 0 for category in PRIZE_CATEGORIES},
        }
        for strategy in STRATEGIES
    }

    rng = np.random.default_rng(seed)
    paired_differences_sum = {strategy: 0.0 for strategy in STRATEGIES if strategy != "random"}
    paired_differences_sq_sum = {
        strategy: 0.0 for strategy in STRATEGIES if strategy != "random"
    }
    for start in range(0, simulations, chunk_size):
        size = min(chunk_size, simulations - start)
        draw_main, draw_euro = _draw_masks(rng, size)
        draw_prize_means: dict[Strategy, np.ndarray] = {}
        for strategy in STRATEGIES:
            main_masks, euro_masks = masks[strategy]
            prize_counts_by_draw = np.zeros(size, dtype=np.float64)
            any_prize_by_draw = np.zeros(size, dtype=np.float64)
            for set_index in range(sets_per_strategy):
                main_matches = np.sum(
                    main_masks[set_index][None, :, :] * draw_main[:, None, :],
                    axis=2,
                )
                euro_matches = np.sum(
                    euro_masks[set_index][None, :, :] * draw_euro[:, None, :],
                    axis=2,
                )
                prize_mask = np.zeros_like(main_matches, dtype=bool)
                for category in PRIZE_CATEGORIES:
                    category_hits = (
                        (main_matches == category[0]) & (euro_matches == category[1])
                    )
                    stats[strategy]["categories"][category] += int(category_hits.sum())
                    prize_mask |= category_hits

                prize_counts = prize_mask.sum(axis=1)
                any_prize = (prize_counts > 0).astype(np.float64)
                stats[strategy]["any_prize_by_set"][set_index] += int(any_prize.sum())
                stats[strategy]["prizes_by_set"][set_index] += int(prize_counts.sum())
                prize_counts_by_draw += prize_counts
                any_prize_by_draw += any_prize

            prize_counts_by_draw /= sets_per_strategy
            any_prize_by_draw /= sets_per_strategy
            draw_prize_means[strategy] = prize_counts_by_draw
            stats[strategy]["draw_any_sum"] += float(any_prize_by_draw.sum())
            stats[strategy]["draw_any_sq_sum"] += float(np.square(any_prize_by_draw).sum())
            stats[strategy]["draw_prize_sum"] += float(prize_counts_by_draw.sum())
            stats[strategy]["draw_prize_sq_sum"] += float(np.square(prize_counts_by_draw).sum())

        for strategy in STRATEGIES:
            if strategy == "random":
                continue
            differences = draw_prize_means[strategy] - draw_prize_means["random"]
            paired_differences_sum[strategy] += float(differences.sum())
            paired_differences_sq_sum[strategy] += float(np.square(differences).sum())

    results: dict[str, Any] = {}
    for strategy_index, strategy in enumerate(STRATEGIES):
        aggregate = stats[strategy]
        prize_means_by_set = aggregate["prizes_by_set"] / simulations
        any_probabilities_by_set = aggregate["any_prize_by_set"] / simulations
        prize_mean = aggregate["draw_prize_sum"] / simulations
        prize_variance = (
            aggregate["draw_prize_sq_sum"] / simulations - prize_mean**2
        )
        any_probability = aggregate["draw_any_sum"] / simulations
        any_variance = (
            aggregate["draw_any_sq_sum"] / simulations - any_probability**2
        )
        interval_seed = seed + strategy_index * 1_000_003 + 97_001
        set_metrics = [spread_metrics(tickets) for tickets in generated_sets[strategy]]
        result: dict[str, Any] = {
            "probability_at_least_one_prize": any_probability,
            "probability_ci95": _normal_interval(
                any_probability,
                any_variance,
                simulations,
            ),
            "average_prizes_per_set": prize_mean,
            "average_prizes_variance": max(0.0, prize_variance),
            "average_prizes_ci95": _normal_interval(
                prize_mean,
                prize_variance,
                simulations,
            ),
            "between_set_prize_variance": float(np.var(prize_means_by_set, ddof=1))
            if sets_per_strategy > 1
            else 0.0,
            "between_set_prize_ci95": _bootstrap_interval(
                prize_means_by_set,
                interval_seed + 1,
            ),
            "between_set_any_prize_ci95": _bootstrap_interval(
                any_probabilities_by_set,
                interval_seed,
            ),
            "category_probabilities": {
                f"{category[0]}+{category[1]}": aggregate["categories"][category]
                / (simulations * sets_per_strategy * combinations_per_set)
                for category in PRIZE_CATEGORIES
            },
            "mean_main_number_coverage": float(
                np.mean([metric["main_coverage"] for metric in set_metrics])
            ),
            "mean_main_overlap": float(
                np.mean([metric["average_main_overlap"] for metric in set_metrics])
            ),
            "mean_repeated_main_pairs": float(
                np.mean([metric["repeated_main_pairs"] for metric in set_metrics])
            ),
            "mean_unique_combinations": float(
                np.mean([metric["unique_combinations"] for metric in set_metrics])
            ),
        }
        if strategy != "random":
            difference_mean = paired_differences_sum[strategy] / simulations
            difference_variance = (
                paired_differences_sq_sum[strategy] / simulations - difference_mean**2
            )
            comparison_count = len(STRATEGIES) - 1
            critical_value = NormalDist().inv_cdf(
                1 - 0.05 / (2 * comparison_count)
            )
            standard_error = sqrt(max(0.0, difference_variance) / simulations)
            z_score = difference_mean / standard_error if standard_error else 0.0
            p_value = erfc(abs(z_score) / sqrt(2.0)) if standard_error else 1.0
            result["mean_prize_difference_vs_random"] = difference_mean
            result["difference_ci95"] = _normal_interval(
                difference_mean,
                difference_variance,
                simulations,
                critical_value,
            )
            result["difference_p_value"] = p_value
            result["difference_bonferroni_p_value"] = min(
                1.0,
                p_value * comparison_count,
            )
            random_means = stats["random"]["prizes_by_set"] / simulations
            paired_differences = prize_means_by_set - random_means
            result["between_set_difference_ci95"] = _bootstrap_interval(
                paired_differences,
                interval_seed + 2,
            )
        results[strategy] = result

    analytical_by_pool = {
        pool_size: analytical_prize_probabilities(pool_size)
        for pool_size in (8, 10, 12)
    }
    analytical = analytical_by_pool[12]
    single_prize_probability = sum(analytical.values())
    return {
        "simulations": simulations,
        "combinations_per_set": combinations_per_set,
        "sets_per_strategy": sets_per_strategy,
        "seed": seed,
        "chunk_size": chunk_size,
        "smart_spread_candidates_per_choice": smart_spread_candidate_count(
            combinations_per_set
        ),
        "uncertainty_design": (
            "Primary CIs use independent simulated draws after averaging all generated sets. "
            "The three strategy-difference CIs and p-values are Bonferroni-corrected. "
            "Between-set bootstrap intervals are descriptive and all strategies use the "
            "same simulated draws."
        ),
        "strategies": results,
        "analytical_control": {
            "single_ticket_any_prize": single_prize_probability,
            "expected_prizes_for_set": single_prize_probability * combinations_per_set,
            "jackpot_per_ticket": analytical[(5, 2)],
            "category_probabilities": {
                f"{category[0]}+{category[1]}": analytical[category]
                for category in PRIZE_CATEGORIES
            },
            "historical_category_probabilities": {
                str(pool_size): {
                    f"{category[0]}+{category[1]}": probabilities[category]
                    for category in PRIZE_CATEGORIES
                }
                for pool_size, probabilities in analytical_by_pool.items()
            },
            "note": "At 1,000,000 simulations, zero or very few jackpots is expected; do not infer jackpot superiority.",
        },
    }
