"""Regression: «для занятий дома» (home use) must not be classified as real estate."""

from __future__ import annotations

import ast
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
MONITOR_SRC = (HERE / "monitor.py").read_text(encoding="utf-8")


def _load_regexes() -> dict[str, re.Pattern[str]]:
    wanted = {"_HOME_PURPOSE_RE", "_HOUSING_OBJECT_RE"}
    namespace: dict[str, object] = {"re": re}
    for node in ast.parse(MONITOR_SRC).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in wanted for t in node.targets
        ):
            exec(compile(ast.Module(body=[node], type_ignores=[]), "monitor", "exec"), namespace)
    return {name: namespace[name] for name in wanted}


REGEXES = _load_regexes()


def is_home_use_without_housing(text: str) -> bool:
    low = text.lower()
    return bool(REGEXES["_HOME_PURPOSE_RE"].search(low)) and not REGEXES[
        "_HOUSING_OBJECT_RE"
    ].search(low)


HOME_USE_SAMPLES = (
    "Куплю гантели. Самые обычные, для занятий дома 1-2-3 кг. Убуд.",
    "Куплю стол для работы дома в Убуде",
    "Продаю гантели для дома, недорого",
)

REAL_ESTATE_SAMPLES = (
    "Продаю дом для работы дома, 3 спальни",
    "Продаю дом у моря, для семьи дома",
    "Ищу квартиру для семьи дома на 2 месяца",
    "Куплю дом в Убуде",
    "Продаю участок для дома в Чангу",
    "Сдаю студию для себя дома на длительный срок",
)


def test_home_use_phrases_are_not_realty() -> None:
    for sample in HOME_USE_SAMPLES:
        assert is_home_use_without_housing(sample), sample


def test_real_estate_offers_keep_realty() -> None:
    for sample in REAL_ESTATE_SAMPLES:
        assert not is_home_use_without_housing(sample), sample


if __name__ == "__main__":
    test_home_use_phrases_are_not_realty()
    test_real_estate_offers_keep_realty()
    print("ok")
