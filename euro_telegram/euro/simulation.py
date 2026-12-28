from __future__ import annotations

from math import sqrt
from typing import Any

import numpy as np

from .analyzer import EuroAnalyzer
from .generator import CombinationGenerator, Strategy, spread_metrics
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


def _confidence_interval(
    mean: float,
    variance: float,
    sample_count: int,
    nonnegative: bool = True,
) -> list[float]:
    if sample_count < 2:
        return [mean, mean]
    margin = 1.96 * sqrt(max(0.0, variance) / sample_count)
    lower = mean - margin
    return [max(0.0, lower) if nonnegative else lower, mean + margin]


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
            seed + strategy_index * 1_000_003,
        )
        for strategy_index, strategy in enumerate(STRATEGIES)
    }
    masks = {
        strategy: _ticket_masks(strategy_sets)
        for strategy, strategy_sets in generated_sets.items()
    }
    stats = {
        strategy: {
            "any_prize": 0,
            "prizes": 0.0,
            "prizes_sq": 0.0,
            "categories": {category: 0 for category in PRIZE_CATEGORIES},
        }
        for strategy in STRATEGIES
    }
    comparisons = {
        strategy: {"difference": 0.0, "difference_sq": 0.0}
        for strategy in STRATEGIES
        if strategy != "random"
    }

    rng = np.random.default_rng(seed)
    for start in range(0, simulations, chunk_size):
        size = min(chunk_size, simulations - start)
        draw_main, draw_euro = _draw_masks(rng, size)
        selected_set_indexes = rng.integers(0, sets_per_strategy, size=size)
        prize_counts_by_strategy: dict[Strategy, np.ndarray] = {}

        for strategy in STRATEGIES:
            main_masks, euro_masks = masks[strategy]
            selected_main = main_masks[selected_set_indexes]
            selected_euro = euro_masks[selected_set_indexes]
            main_matches = np.sum(
                selected_main * draw_main[:, None, :],
                axis=2,
            )
            euro_matches = np.sum(
                selected_euro * draw_euro[:, None, :],
                axis=2,
            )
            prize_mask = np.zeros_like(main_matches, dtype=bool)
            for category in PRIZE_CATEGORIES:
                category_hits = (main_matches == category[0]) & (euro_matches == category[1])
                stats[strategy]["categories"][category] += int(category_hits.sum())
                prize_mask |= category_hits

            prize_counts = prize_mask.sum(axis=1).astype(float)
            prize_counts_by_strategy[strategy] = prize_counts
            stats[strategy]["any_prize"] += int(np.count_nonzero(prize_counts))
            stats[strategy]["prizes"] += float(prize_counts.sum())
            stats[strategy]["prizes_sq"] += float(np.square(prize_counts).sum())

        random_counts = prize_counts_by_strategy["random"]
        for strategy in comparisons:
            difference = prize_counts_by_strategy[strategy] - random_counts
            comparisons[strategy]["difference"] += float(difference.sum())
            comparisons[strategy]["difference_sq"] += float(np.square(difference).sum())

    results: dict[str, Any] = {}
    for strategy in STRATEGIES:
        aggregate = stats[strategy]
        prize_mean = aggregate["prizes"] / simulations
        prize_variance = aggregate["prizes_sq"] / simulations - prize_mean**2
        any_probability = aggregate["any_prize"] / simulations
        any_variance = any_probability * (1.0 - any_probability)
        set_metrics = [spread_metrics(tickets) for tickets in generated_sets[strategy]]
        result: dict[str, Any] = {
            "probability_at_least_one_prize": any_probability,
            "probability_ci95": _confidence_interval(any_probability, any_variance, simulations),
            "average_prizes_per_set": prize_mean,
            "average_prizes_variance": max(0.0, prize_variance),
            "average_prizes_ci95": _confidence_interval(prize_mean, prize_variance, simulations),
            "category_probabilities": {
                f"{category[0]}+{category[1]}": aggregate["categories"][category]
                / (simulations * combinations_per_set)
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
            difference_mean = comparisons[strategy]["difference"] / simulations
            difference_variance = (
                comparisons[strategy]["difference_sq"] / simulations - difference_mean**2
            )
            result["mean_prize_difference_vs_random"] = difference_mean
            result["difference_ci95"] = _confidence_interval(
                difference_mean,
                difference_variance,
                simulations,
                nonnegative=False,
            )
        results[strategy] = result

    analytical = analytical_prize_probabilities()
    single_prize_probability = sum(analytical.values())
    return {
        "simulations": simulations,
        "combinations_per_set": combinations_per_set,
        "sets_per_strategy": sets_per_strategy,
        "seed": seed,
        "chunk_size": chunk_size,
        "strategies": results,
        "analytical_control": {
            "single_ticket_any_prize": single_prize_probability,
            "expected_prizes_for_set": single_prize_probability * combinations_per_set,
            "jackpot_per_ticket": analytical[(5, 2)],
            "category_probabilities": {
                f"{category[0]}+{category[1]}": analytical[category]
                for category in PRIZE_CATEGORIES
            },
            "note": "At 1,000,000 simulations, zero or very few jackpots is expected; do not infer jackpot superiority.",
        },
    }
