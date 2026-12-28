from __future__ import annotations

import logging
import random
from collections.abc import Sequence
from itertools import combinations
from math import exp
from typing import Literal

import pandas as pd

from .analyzer import EuroAnalyzer
from .models import Combination, ComboKey

LOGGER = logging.getLogger(__name__)
Strategy = Literal["hot", "cold", "random", "smart-spread"]
SMART_SPREAD_CANDIDATE_MULTIPLIER = 5
SMART_SPREAD_MIN_CANDIDATES = 50
SMART_SPREAD_MAX_CANDIDATES = 100


def smart_spread_candidate_count(count: int) -> int:
    return min(
        max(count * SMART_SPREAD_CANDIDATE_MULTIPLIER, SMART_SPREAD_MIN_CANDIDATES),
        SMART_SPREAD_MAX_CANDIDATES,
    )


DISCLAIMER = (
    "Euro blijft volledig willekeurig. Historische frequenties en Smart Spread "
    "voorspellen geen toekomstige uitslagen en verhogen de jackpotkans niet aantoonbaar."
)


class CombinationGenerator:
    def __init__(self, analyzer: EuroAnalyzer, seed: int | None = None) -> None:
        self.analyzer = analyzer
        self.random = random.Random(seed)

    def generate(
        self,
        count: int = 10,
        strategy: Strategy = "cold",
        exclude_keys: set[ComboKey] | None = None,
        max_attempts: int = 25_000,
        euro_pool_size: int = 12,
    ) -> list[Combination]:
        if euro_pool_size not in {8, 10, 12}:
            raise ValueError("euro_pool_size must be one of 8, 10 or 12")
        if count < 0:
            raise ValueError("count must be zero or greater")
        if count == 0:
            return []

        excluded = set(exclude_keys or set())
        euro_numbers = range(1, euro_pool_size + 1)
        if strategy == "smart-spread":
            generated = self._generate_spread(
                count,
                excluded,
                max_attempts,
                euro_pool_size,
            )
        elif strategy == "random":
            generated = self._sample_weighted(
                count,
                range(1, 51),
                [1.0] * 50,
                euro_numbers,
                [1.0] * euro_pool_size,
                excluded,
                max_attempts,
            )
        else:
            main_stats, euro_stats = self.analyzer.number_statistics()
            main_weights = self._weights(main_stats, range(1, 51), strategy)
            euro_weights = self._weights(euro_stats, euro_numbers, strategy)
            generated = self._sample_weighted(
                count,
                range(1, 51),
                main_weights,
                euro_numbers,
                euro_weights,
                excluded,
                max_attempts,
            )

        LOGGER.debug(
            "Generated %s combinations (strategy=%s)",
            len(generated),
            strategy,
        )
        return generated

    def _sample_weighted(
        self,
        count: int,
        main_numbers: Sequence[int],
        main_weights: Sequence[float],
        euro_numbers: Sequence[int],
        euro_weights: Sequence[float],
        excluded: set[ComboKey],
        max_attempts: int,
    ) -> list[Combination]:
        generated: list[Combination] = []
        generated_keys = set(excluded)
        attempts = 0
        while len(generated) < count and attempts < max_attempts:
            attempts += 1
            combo = self._sample_one(main_numbers, main_weights, euro_numbers, euro_weights)
            if combo.combo_key in generated_keys:
                continue
            generated.append(combo)
            generated_keys.add(combo.combo_key)
        if len(generated) != count:
            raise RuntimeError(f"Only generated {len(generated)} of {count} combinations")
        return generated

    def _sample_one(
        self,
        main_numbers: Sequence[int],
        main_weights: Sequence[float],
        euro_numbers: Sequence[int],
        euro_weights: Sequence[float],
    ) -> Combination:
        main = tuple(sorted(self._weighted_sample(main_numbers, main_weights, 5)))
        euro = tuple(sorted(self._weighted_sample(euro_numbers, euro_weights, 2)))
        return Combination(
            main_numbers=main,  # type: ignore[arg-type]
            euro_numbers=euro,  # type: ignore[arg-type]
        )

    def _generate_spread(
        self,
        count: int,
        excluded: set[ComboKey],
        max_attempts: int,
        euro_pool_size: int,
    ) -> list[Combination]:
        selected: list[Combination] = []
        selected_keys = set(excluded)
        uniform_main = [1.0] * 50
        uniform_euro = [1.0] * euro_pool_size
        attempts = 0
        candidates_per_choice = smart_spread_candidate_count(count)

        while len(selected) < count and attempts < max_attempts:
            best: Combination | None = None
            best_score: float | None = None
            for _ in range(candidates_per_choice):
                attempts += 1
                candidate = self._sample_one(
                    range(1, 51),
                    uniform_main,
                    range(1, euro_pool_size + 1),
                    uniform_euro,
                )
                if candidate.combo_key in selected_keys:
                    continue
                score = self._spread_score(candidate, selected, euro_pool_size)
                if best_score is None or score > best_score:
                    best = candidate
                    best_score = score
            if best is None:
                break
            selected.append(best)
            selected_keys.add(best.combo_key)

        if len(selected) != count:
            raise RuntimeError(f"Only generated {len(selected)} of {count} spread combinations")
        return selected

    @staticmethod
    def _weights(
        statistics: pd.DataFrame,
        values: Sequence[int],
        strategy: Strategy,
    ) -> list[float]:
        if strategy == "random" or statistics.empty:
            return [1.0 for _ in values]

        indexed = statistics.set_index("number")
        weights: list[float] = []
        for value in values:
            z_score = float(indexed.loc[value, "z_score"])
            direction = 1.0 if strategy == "hot" else -1.0
            weights.append(exp(direction * min(2.5, max(-2.5, z_score)) / 3.0))
        return weights

    def _weighted_sample(self, values: Sequence[int], weights: Sequence[float], k: int) -> list[int]:
        remaining_values = list(values)
        remaining_weights = list(weights)
        selected: list[int] = []
        for _ in range(k):
            choice = self.random.choices(remaining_values, weights=remaining_weights, k=1)[0]
            idx = remaining_values.index(choice)
            selected.append(choice)
            del remaining_values[idx]
            del remaining_weights[idx]
        return selected

    @staticmethod
    def _spread_score(
        candidate: Combination,
        selected: Sequence[Combination],
        euro_pool_size: int,
    ) -> float:
        if not selected:
            return 0.0

        main_set = set(candidate.main_numbers)
        overlaps = [len(main_set.intersection(combo.main_numbers)) for combo in selected]
        seen_main = {number for combo in selected for number in combo.main_numbers}
        new_main = len(main_set.difference(seen_main))

        seen_pairs = {
            pair for combo in selected for pair in combinations(combo.main_numbers, 2)
        }
        repeated_pairs = sum(
            pair in seen_pairs for pair in combinations(candidate.main_numbers, 2)
        )

        euro_counts = [0] * (euro_pool_size + 1)
        for combo in selected:
            for number in combo.euro_numbers:
                euro_counts[number] += 1
        euro_imbalance = 0.0
        for number in candidate.euro_numbers:
            euro_counts[number] += 1
        euro_imbalance = sum(
            (value - (sum(euro_counts) / euro_pool_size)) ** 2
            for value in euro_counts[1:]
        )

        return (
            4.0 * new_main
            - 2.0 * sum(overlaps)
            - 1.5 * max(overlaps) ** 2
            - 1.5 * repeated_pairs
            - 0.3 * euro_imbalance
        )


def spread_metrics(items: Sequence[Combination]) -> dict[str, float | int | list[int]]:
    if not items:
        return {
            "unique_combinations": 0,
            "main_coverage": 0,
            "average_main_overlap": 0.0,
            "max_main_overlap": 0,
            "repeated_main_pairs": 0,
            "euro_counts": [0] * 12,
        }

    overlaps: list[int] = []
    pair_counts: dict[tuple[int, int], int] = {}
    euro_counts = [0] * 12
    for combo in items:
        for pair in combinations(combo.main_numbers, 2):
            pair_counts[pair] = pair_counts.get(pair, 0) + 1
        for number in combo.euro_numbers:
            euro_counts[number - 1] += 1
    for first, second in combinations(items, 2):
        overlaps.append(len(set(first.main_numbers).intersection(second.main_numbers)))

    return {
        "unique_combinations": len({combo.combo_key for combo in items}),
        "main_coverage": len({number for combo in items for number in combo.main_numbers}),
        "average_main_overlap": sum(overlaps) / len(overlaps) if overlaps else 0.0,
        "max_main_overlap": max(overlaps, default=0),
        "repeated_main_pairs": sum(count - 1 for count in pair_counts.values() if count > 1),
        "euro_counts": euro_counts,
    }


def generate_hybrid_combinations(generator: CombinationGenerator, count: int = 10) -> list[tuple[str, list[Combination]]]:
    exclude_keys: set[ComboKey] = set()

    hot = generator.generate(count=count, strategy="hot", exclude_keys=exclude_keys)
    exclude_keys |= {combo.combo_key for combo in hot}

    cold = generator.generate(count=count, strategy="cold", exclude_keys=exclude_keys)
    exclude_keys |= {combo.combo_key for combo in cold}

    pure_random = generator.generate(count=count, strategy="random", exclude_keys=exclude_keys)
    exclude_keys |= {combo.combo_key for combo in pure_random}

    smart_spread = generator.generate(
        count=count,
        strategy="smart-spread",
        exclude_keys=exclude_keys,
    )

    return [
        ("Hot Numbers", hot),
        ("Cold Numbers", cold),
        ("Pure Random", pure_random),
        ("Smart Spread", smart_spread),
    ]


def format_grouped_combinations_message(groups: Sequence[tuple[str, Sequence[Combination]]]) -> str:
    lines = ["Euro combinaties voor deze week:", ""]
    for title, group_items in groups:
        lines.append(f"{title}:")
        for combo in group_items:
            lines.append(combo.format_line())
        lines.append("")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def format_combinations_message(combinations: Sequence[Combination]) -> str:
    return format_grouped_combinations_message([("Combinaties", combinations)])
