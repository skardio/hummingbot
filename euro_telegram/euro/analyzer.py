from __future__ import annotations

from datetime import date
from math import erfc, sqrt

import pandas as pd

from .database import DrawDatabase
from .rules import euro_pool_size


class EuroAnalyzer:
    def __init__(
        self,
        database: DrawDatabase | None = None,
        draws: pd.DataFrame | None = None,
    ) -> None:
        if database is None and draws is None:
            raise ValueError("database or draws must be provided")
        self.database = database
        self._draws = draws.copy() if draws is not None else None
        self._statistics_cache: tuple[pd.DataFrame, pd.DataFrame] | None = None

    def dataframe(self) -> pd.DataFrame:
        if self._draws is not None:
            return self._draws.copy()
        assert self.database is not None
        return self.database.load_dataframe()

    def number_frequencies(self) -> tuple[pd.Series, pd.Series]:
        main_stats, euro_stats = self.number_statistics()
        return main_stats["observed"], euro_stats["observed"]

    def number_statistics(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        if self._statistics_cache is not None:
            return self._statistics_cache[0].copy(), self._statistics_cache[1].copy()

        df = self.dataframe()
        main_rows = self._statistics_rows(df, range(1, 51), "main", 0.10)
        euro_rows = self._euro_statistics_rows(df)
        self._statistics_cache = (
            self._statistics_frame(main_rows),
            self._statistics_frame(euro_rows),
        )
        return self._statistics_cache[0].copy(), self._statistics_cache[1].copy()

    def _statistics_rows(
        self,
        df: pd.DataFrame,
        numbers: range,
        kind: str,
        probability: float,
    ) -> list[dict[str, int | float | bool]]:
        columns = [f"{kind}_{index}" for index in range(1, 6 if kind == "main" else 3)]
        rows: list[dict[str, int | float | bool]] = []
        available_draws = len(df)
        expected = available_draws * probability
        variance = available_draws * probability * (1.0 - probability)
        for number in numbers:
            observed = int(sum((df[column] == number).sum() for column in columns))
            rows.append(self._statistics_row(number, observed, available_draws, expected, variance))
        return rows

    def _euro_statistics_rows(self, df: pd.DataFrame) -> list[dict[str, int | float | bool]]:
        rows: list[dict[str, int | float | bool]] = []
        if df.empty:
            return [self._statistics_row(number, 0, 0, 0.0, 0.0) for number in range(1, 13)]

        pool_sizes = df["draw_date"].map(
            lambda value: euro_pool_size(date.fromisoformat(value))
        )
        probabilities = 2.0 / pool_sizes
        for number in range(1, 13):
            available_mask = pool_sizes >= number
            observed = int(
                (df.loc[available_mask, "euro_1"] == number).sum()
                + (df.loc[available_mask, "euro_2"] == number).sum()
            )
            available_probabilities = probabilities[available_mask]
            rows.append(
                self._statistics_row(
                    number,
                    observed,
                    int(available_mask.sum()),
                    float(available_probabilities.sum()),
                    float((available_probabilities * (1.0 - available_probabilities)).sum()),
                )
            )
        return rows

    @staticmethod
    def _statistics_row(
        number: int,
        observed: int,
        available_draws: int,
        expected: float,
        variance: float,
    ) -> dict[str, int | float | bool]:
        relative_deviation = (observed - expected) / expected if expected else 0.0
        z_score = (observed - expected) / sqrt(variance) if variance else 0.0
        p_value = erfc(abs(z_score) / sqrt(2.0))
        return {
            "number": number,
            "observed": observed,
            "expected": expected,
            "available_draws": available_draws,
            "relative_deviation": relative_deviation,
            "z_score": z_score,
            "p_value": p_value,
            "significant": False,
        }

    @staticmethod
    def _statistics_frame(rows: list[dict[str, int | float | bool]]) -> pd.DataFrame:
        frame = pd.DataFrame(rows)
        if frame.empty:
            return frame
        frame["significant"] = frame["p_value"] * len(frame) < 0.05
        return frame

    def euro_eligible_draws(self) -> pd.Series:
        return self.number_statistics()[1].set_index("number")["available_draws"]

    def euro_number_rates(self) -> pd.Series:
        stats = self.number_statistics()[1].set_index("number")
        return (stats["observed"] / stats["available_draws"].replace(0, pd.NA)).fillna(0.0)

    def hot_cold_table(self, top_n: int = 10) -> tuple[pd.DataFrame, pd.DataFrame]:
        main_stats, euro_stats = self.number_statistics()
        return self._hot_cold_partition(main_stats, top_n), self._hot_cold_partition(
            euro_stats, top_n
        )

    @staticmethod
    def _hot_cold_partition(stats: pd.DataFrame, top_n: int) -> pd.DataFrame:
        limit = min(max(top_n, 0), len(stats) // 2)
        descending = stats.sort_values(
            ["z_score", "number"],
            ascending=[False, True],
        )
        hot = descending.head(limit).assign(group="hot")
        cold_pool = descending.iloc[limit:]
        cold = cold_pool.sort_values(
            ["z_score", "number"],
            ascending=[True, True],
        ).head(limit)
        cold = cold.assign(group="cold")
        return pd.concat([hot, cold], ignore_index=True)
