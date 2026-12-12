"""Weighted reform comparisons for synthetic households."""

import numpy as np
import pytest

from axiom_microsim.aggregate.reform import compare
from axiom_microsim.run.microsim import MicrosimResult


def _result(benefits, weights):
    return MicrosimResult(
        program="co-snap",
        state="CO",
        period_year=2026,
        n_households=len(benefits),
        n_persons=len(benefits),
        household_weight=np.array(weights, dtype=float),
        outputs={"snap_allotment": np.array(benefits, dtype=float)},
    )


def test_weighted_reform_costs_and_monthly_changes():
    weights = [1, 2, 3, 4, 5, 6, 7, 8, 9]
    benefits = np.array([10.0] * 9)
    changes = np.array([-3, -2, -1, -0.5, 0, 0.5, 1, 2, 3])
    baseline = _result(benefits, weights)
    reform = _result(benefits + changes, weights)

    impact = compare(baseline, reform)

    assert impact.baseline_annual_cost == 5400
    assert impact.reform_annual_cost == 5892
    assert impact.delta_annual_cost == 492
    assert impact.households_winners == 17
    assert impact.households_losers == 3
    assert impact.households_unchanged == 25
    assert impact.households_total_weighted == 45
    assert impact.average_winner_gain_monthly == pytest.approx(43 / 17)
    assert impact.average_loser_loss_monthly == pytest.approx(-7 / 3)

    monthly = compare(baseline, reform, months_per_year=1)
    assert monthly.baseline_annual_cost == 450
    assert monthly.reform_annual_cost == 491
    assert monthly.delta_annual_cost == 41


@pytest.mark.parametrize("change", [-1, 1])
def test_one_dollar_change_counts_as_unchanged(change):
    impact = compare(_result([10], [2]), _result([10 + change], [2]))

    assert impact.households_unchanged == 2
    assert impact.households_winners == 0
    assert impact.households_losers == 0


@pytest.mark.parametrize("change, gain, loss", [(2, 2, 0), (-2, 0, -2)])
def test_empty_group_has_zero_monthly_mean(change, gain, loss):
    impact = compare(_result([10], [2]), _result([10 + change], [2]))

    assert impact.average_winner_gain_monthly == gain
    assert impact.average_loser_loss_monthly == loss


def test_compare_rejects_different_household_counts():
    baseline = _result([10], [1])
    reform = _result([10, 10], [1, 2])

    with pytest.raises(ValueError, match="different household counts"):
        compare(baseline, reform)
