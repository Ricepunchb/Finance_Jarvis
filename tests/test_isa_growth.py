import pytest

from core.isa_growth import GROWTH, LEGACY, monthly_targets
from scripts.backtest_isa_growth import passes, simulate


def test_whole_shares_reserve_and_costs():
    prices = {"360750": 24560, "379810": 24585, "161510": 21800}
    allocation = monthly_targets(GROWTH, prices, {"088980": 21}, 526900)
    assert set(allocation) == set(GROWTH)
    assert all(isinstance(q, int) and q >= 0 for q in allocation.values())
    spent = sum(prices[s] * q for s, q in allocation.items()) * 1.00065
    assert 0.8 * 526900 < spent <= .85 * 526900
    assert monthly_targets({"x": .85}, {"x": 85}, {}, 100) == {"x": 0}
    assert monthly_targets({"x": .85}, {"x": 100}, {"x": 10}, 0) == {"x": 8}


@pytest.mark.parametrize("price", [0, -1, float("nan"), float("inf")])
def test_bad_quote(price):
    with pytest.raises(ValueError):
        monthly_targets({"x": .5}, {"x": price}, {}, 100)


def test_monthly_flow_and_entitlement():
    data = [
        ("2021-12-30", {"x": (10, 10, 0)}),
        ("2022-01-03", {"x": (10, 10, 8)}),  # New shares get no distribution.
        ("2022-01-04", {"x": (9, 9, 1)}),
        ("2022-02-03", {"x": (9, 9, 0)}),
    ]
    result, days, trades = simulate(data, {"x": .8}, end="2022-02", initial=100,
                                   monthly=100, cost=0, distribution_lag=1)
    assert [d["nav"] for d in days] == [100, 100, 200]
    assert result["paid_in"] == result["final"] == 200
    assert result["twr"] == result["mdd"] == 0
    assert [t["date"] for t in trades] == ["2022-01-03", "2022-02-03"]
    assert days[1]["cash"] == 20
    assert days[2]["cash"] == 47


def test_prior_close_size_open_fill_and_gap_cap():
    data = [("2021-12-30", {"x": (10, 10, 0)}),
            ("2022-01-03", {"x": (8, 20, 0)})]
    stats, _, trades = simulate(data, {"x": .8}, end="2022-01", initial=100, cost=0)
    assert trades[0]["qty"] == 8
    assert stats["final"] == 196
    data[-1] = ("2022-01-03", {"x": (20, 10, 0)})
    stats, _, trades = simulate(data, {"x": .8}, end="2022-01", initial=100, cost=0)
    assert trades[0]["qty"] == 4
    assert stats["mdd"] == -40


def test_gradual_transition_leaves_old_shares_alone():
    prices = dict.fromkeys([*GROWTH, *LEGACY], (10, 10, 0))
    data = [(d, prices) for d in ["2021-12-30", "2022-01-03", "2022-02-03"]]
    stats, _, trades = simulate(data, GROWTH, end="2022-02", initial=1000,
                                monthly=1000, cost=0, retain_legacy=True)
    assert stats["retained_pct"] == pytest.approx(42.5)
    assert trades and all(t["symbol"] in GROWTH for t in trades)


def test_gate_needs_all_three_conditions():
    results = {("base", "growth"): dict(cagr=11, mdd=-15),
               ("base", "dividend"): dict(cagr=10, mdd=-15),
               ("recent", "growth"): dict(twr=1)}
    assert passes(results)
    for period, metric, value in [("base", "cagr", 10), ("base", "mdd", -16),
                                  ("recent", "twr", 0)]:
        case = results[period, "growth"]
        assert not passes({**results, (period, "growth"): {**case, metric: value}})
