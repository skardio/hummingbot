from __future__ import annotations

from datetime import date

import pandas as pd
import pytest
from euro.analyzer import EuroAnalyzer
from euro.generator import CombinationGenerator, generate_hybrid_combinations, spread_metrics
from euro.models import Combination
from euro.prizes import analytical_prize_probabilities
from euro.rules import euro_pool_size, validate_draw_numbers


def _draws() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "draw_date": "2014-10-03",
                "main_1": 1,
                "main_2": 2,
                "main_3": 3,
                "main_4": 4,
                "main_5": 5,
                "euro_1": 1,
                "euro_2": 2,
                "source_year": 2014,
                "source_url": "test",
                "scraped_at": "test",
            },
            {
                "draw_date": "2014-10-10",
                "main_1": 10,
                "main_2": 20,
                "main_3": 30,
                "main_4": 40,
                "main_5": 50,
                "euro_1": 9,
                "euro_2": 10,
                "source_year": 2014,
                "source_url": "test",
                "scraped_at": "test",
            },
        ]
    )


def test_rule_period_boundaries_are_exact() -> None:
    assert euro_pool_size(date(2014, 10, 9)) == 8
    assert euro_pool_size(date(2014, 10, 10)) == 10
    assert euro_pool_size(date(2022, 3, 24)) == 10
    assert euro_pool_size(date(2022, 3, 25)) == 12
    with pytest.raises(ValueError):
        validate_draw_numbers(date(2014, 10, 3), (1, 2, 3, 4, 5), (9, 10))
    validate_draw_numbers(date(2014, 10, 10), (1, 2, 3, 4, 5), (9, 10))


def test_statistics_use_each_numbers_actual_availability() -> None:
    analyzer = EuroAnalyzer(draws=_draws())
    main, euro = analyzer.number_statistics()

    assert float(main.loc[main["number"] == 1, "expected"].iloc[0]) == pytest.approx(0.2)
    number_nine = euro.loc[euro["number"] == 9].iloc[0]
    assert number_nine["available_draws"] == 1
    assert number_nine["expected"] == pytest.approx(0.2)
    assert number_nine["observed"] == 1
    assert euro.loc[euro["number"] == 11, "available_draws"].iloc[0] == 0


def test_hot_and_cold_tables_do_not_overlap() -> None:
    analyzer = EuroAnalyzer(draws=_draws())
    main, euro = analyzer.hot_cold_table(top_n=10)
    for frame in (main, euro):
        hot = set(frame.loc[frame["group"] == "hot", "number"])
        cold = set(frame.loc[frame["group"] == "cold", "number"])
        assert hot.isdisjoint(cold)
        assert len(frame) == min(20, len(hot) + len(cold))


def test_hot_and_cold_do_not_overlap_when_all_z_scores_are_equal() -> None:
    tied = pd.DataFrame({"number": range(1, 51), "z_score": [0.0] * 50})
    ranked = EuroAnalyzer._hot_cold_partition(tied, top_n=25)
    hot = set(ranked.loc[ranked["group"] == "hot", "number"])
    cold = set(ranked.loc[ranked["group"] == "cold", "number"])
    assert len(hot) == 25
    assert len(cold) == 25
    assert hot.isdisjoint(cold)


def test_analytical_prize_odds_follow_historical_euro_pools() -> None:
    jackpot_8 = analytical_prize_probabilities(8)[5, 2]
    jackpot_10 = analytical_prize_probabilities(10)[5, 2]
    jackpot_12 = analytical_prize_probabilities(12)[5, 2]
    assert jackpot_8 > jackpot_10 > jackpot_12
    assert jackpot_8 / jackpot_12 == pytest.approx(66 / 28)


def test_random_accepts_patterned_and_historically_seen_combinations() -> None:
    analyzer = EuroAnalyzer(draws=_draws())
    generator = CombinationGenerator(analyzer, seed=1)
    repeated = Combination((1, 2, 3, 4, 5), (1, 2))
    generator._sample_one = lambda *_args: repeated  # type: ignore[method-assign]
    result = generator.generate(1, "random")
    assert result == [repeated]


def test_random_seed_is_reproducible_and_unique() -> None:
    analyzer = EuroAnalyzer(draws=_draws())
    first = CombinationGenerator(analyzer, seed=77).generate(20, "random")
    second = CombinationGenerator(analyzer, seed=77).generate(20, "random")
    assert first == second
    assert len({combo.combo_key for combo in first}) == 20


def test_hybrid_generation_has_four_unique_reproducible_groups() -> None:
    analyzer = EuroAnalyzer(draws=_draws())
    first = generate_hybrid_combinations(CombinationGenerator(analyzer, seed=31), count=4)
    second = generate_hybrid_combinations(CombinationGenerator(analyzer, seed=31), count=4)

    assert len(first) == 4
    assert [len(items) for _, items in first] == [4, 4, 4, 4]
    assert [title for title, _ in first] == [
        "Hot Numbers",
        "Cold Numbers",
        "Pure Random",
        "Smart Spread",
    ]
    combinations = [combo for _, items in first for combo in items]
    assert len({combo.combo_key for combo in combinations}) == 16
    assert first == second


def test_hybrid_generation_calls_smart_spread(monkeypatch: pytest.MonkeyPatch) -> None:
    analyzer = EuroAnalyzer(draws=_draws())
    generator = CombinationGenerator(analyzer, seed=8)
    original_generate = generator.generate
    strategies: list[str] = []

    def recording_generate(*args, **kwargs):
        strategies.append(kwargs.get("strategy", args[1] if len(args) > 1 else None))
        return original_generate(*args, **kwargs)

    monkeypatch.setattr(generator, "generate", recording_generate)
    generate_hybrid_combinations(generator, count=2)
    assert strategies == ["hot", "cold", "random", "smart-spread"]


def test_smart_spread_improves_coverage_and_limits_overlap() -> None:
    analyzer = EuroAnalyzer(draws=_draws())
    random = CombinationGenerator(analyzer, seed=9).generate(10, "random")
    spread = CombinationGenerator(analyzer, seed=9).generate(10, "smart-spread")
    random_metrics = spread_metrics(random)
    spread_result = spread_metrics(spread)
    assert spread_result["unique_combinations"] == 10
    assert spread_result["main_coverage"] >= random_metrics["main_coverage"]
    assert spread_result["max_main_overlap"] <= random_metrics["max_main_overlap"]
