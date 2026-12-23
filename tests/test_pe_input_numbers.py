"""The PolicyEngine comparison script checks that inputs are numbers.

Nothing here builds a real simulation: stand-ins record what one would receive.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

PE_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compute_pe_one.py"
CTC = "gov.irs.credits.ctc.amount.base[0].amount"
JOINT = "gov.irs.credits.ctc.phase_out.threshold.JOINT"


@pytest.fixture
def pe(monkeypatch: pytest.MonkeyPatch) -> Any:
    spec = importlib.util.spec_from_file_location("compute_pe_one", PE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.built = []
    module.resolved = []

    def resolve() -> tuple[Path, str, os.stat_result]:
        module.resolved.append(True)
        return Path("population.h5"), "0" * 64, os.stat(PE_SCRIPT)

    class Reform:
        @staticmethod
        def from_dict(values: dict, country_id: str) -> dict:
            return values

    def microsimulation(dataset: str, reform: dict | None = None) -> SimpleNamespace:
        module.built.append(reform)
        return SimpleNamespace(reform=reform)

    monkeypatch.setattr(module, "_resolve_verified_dataset", resolve)
    policyengine_us = ModuleType("policyengine_us")
    policyengine_us.Microsimulation = microsimulation  # type: ignore[attr-defined]
    reforms = ModuleType("policyengine_core.reforms")
    reforms.Reform = Reform  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "policyengine_us", policyengine_us)
    monkeypatch.setitem(sys.modules, "policyengine_core", ModuleType("policyengine_core"))
    monkeypatch.setitem(sys.modules, "policyengine_core.reforms", reforms)
    return module


@pytest.mark.parametrize("value", [0, 3000, 3000.0, 2200.5, -1, 1_000_000])
def test_a_number_reaches_the_simulation_unchanged(pe: Any, value: float) -> None:
    pe._build_sim(2026, [{"path": CTC, "value": value}])
    assert pe.built == [{CTC: {"2026-01-01.2026-12-31": value}}]
    [change] = pe.built[0][CTC].values()
    assert type(change) is type(value)


@pytest.mark.parametrize("overrides", [None, []])
def test_no_changes_builds_the_baseline(pe: Any, overrides: list | None) -> None:
    pe._build_sim(2026, overrides)
    assert pe.built == [None]


@pytest.mark.parametrize(
    "value",
    ["abc", "12 apples", "1,200", "nan", "", "1200", None, True, [3000], {"a": 1}]
    + [float("nan"), float("inf"), float("-inf")],
)
@pytest.mark.parametrize("position", [0, 1])
def test_anything_else_is_refused_before_any_work(pe: Any, value: Any, position: int) -> None:
    overrides = [{"path": JOINT, "value": 400000}]
    overrides.insert(position, {"path": CTC, "value": value})
    with pytest.raises(ValueError, match="must be a number") as error:
        pe._build_sim(2026, overrides)
    assert CTC in str(error.value)
    assert pe.built == [] and pe.resolved == []


def test_the_script_reports_a_refusal(
    pe: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pe, "_baseline_run_cached", lambda *_: {})
    overrides = json.dumps([{"path": CTC, "value": "abc"}])
    arguments = ["--program", "federal-ctc", "--state", "US", "--year", "2026"]
    monkeypatch.setattr(sys, "argv", ["compute_pe_one.py", *arguments, "--overrides", overrides])
    assert pe.main() == 1
    assert json.loads(capsys.readouterr().out) == {
        "error": f"the value for {CTC!r} must be a number"
    }
    assert pe.built == []
