from types import SimpleNamespace

import pytest

from coldroute.carrier_dossier import reserve
from coldroute.carrier_dossier.reserve import (
    POOL,
    ReserveBook,
    build_ledger,
    open_ledger,
    settle,
)
from coldroute.claim_triage.contracts import Petition
from coldroute.thermal_exposure.contracts import CustodyDose, TripDose

CENTS = [10_000, 25_000, 40_000, 90_000]


def custody(carrier, leg, degree_hours, hours=1):
    return CustodyDose(carrier, leg, hours, hours, degree_hours, 1, 9 + degree_hours)


def trip(number, parts, coverage=0.9, disputed=False):
    rows = tuple(custody(carrier, index + 1, degrees) for index, (carrier, degrees) in enumerate(parts))
    total = sum(row.degree_hours for row in rows)
    concentration = max((row.degree_hours / total for row in rows), default=0) if total else 0
    return TripDose(number, rows, disputed, coverage, total, concentration)


def prediction(probability, raw=0.5, status="可供复核"):
    return SimpleNamespace(probability=probability, raw_probability=raw, status=status)


def petitions(*amounts):
    return tuple(
        Petition(f"CL-{index}", amount, 15, 1)
        for index, amount in enumerate(amounts)
    )


def traces(*keys):
    return {f"CL-{index}": f"trace-{index}" for index in range(len(keys))}


def reinforce(trips, probabilities):
    return {trip.waybill: prediction(probabilities.get(trip.waybill, 0.5)) for trip in trips}


def test_special_needs_unique_main_verified_dose_and_usable_probability():
    trips = [
        trip("CL-0", [("北江", 3), ("天门", 1)]),  # 唯一主暴露段
        trip("CL-1", [("北江", 2), ("天门", 2)]),  # 并列，不唯一
        trip("CL-2", [("北江", 3), ("天门", 1)], coverage=0.5),  # 覆盖不足
        trip("CL-3", [("北江", 3), ("天门", 1)]),  # 概率不可用
    ]
    forecasts = reinforce(trips, {"CL-0": 0.6, "CL-1": 0.6, "CL-2": 0.6})
    forecasts["CL-3"] = prediction(None, raw=0.4, status="历史分布外")
    ledger = build_ledger("2026-11", "R1", trips, forecasts, petitions(*CENTS), traces(*CENTS))
    buckets = {line.waybill: line.bucket for line in ledger.lines}
    assert buckets == {"CL-0": "北江", "CL-1": POOL, "CL-2": POOL, "CL-3": POOL}
    assert [line.special for line in ledger.lines] == [True, False, False, False]


def test_disputed_or_dose_mismatch_falls_back_to_shared_pool():
    disputed = trip("CL-0", [("北江", 3), ("天门", 1)], disputed=True)
    broken = TripDose("CL-1", (custody("北江", 1, 3), custody("天门", 2, 1)), False, 0.9, 9.0, 0.75)
    ledger = build_ledger(
        "2026-11",
        "R1",
        [disputed, broken],
        reinforce([disputed, broken], {}),
        petitions(10_000, 25_000),
        {"CL-0": "a", "CL-1": "b"},
    )
    assert {line.bucket for line in ledger.lines} == {POOL}
    assert all(not line.dose_verified for line in ledger.lines)


def test_special_and_pool_reconcile_to_period_total():
    trips = [
        trip("CL-0", [("北江", 3), ("天门", 1)]),
        trip("CL-1", [("北江", 1), ("天门", 3)]),
        trip("CL-2", [("北江", 2), ("天门", 2)]),
        trip("CL-3", [("北江", 5)], coverage=0.4),
    ]
    forecasts = reinforce(trips, {"CL-0": 0.7, "CL-1": 0.2, "CL-2": 0.5})
    ledger = build_ledger("2026-11", "R1", trips, forecasts, petitions(*CENTS), traces(*CENTS))
    total = sum(line.accrued_cents for line in ledger.lines)
    assert ledger.special_cents + ledger.pool_cents == total == ledger.total_cents
    assert all(line.accrued_cents == line.expected_cents + line.tail_cents for line in ledger.lines)
    assert all(0 <= line.accrued_cents <= line.amount_cents for line in ledger.lines)
    assert ledger.special_cents > 0 and ledger.pool_cents > 0


def test_tail_is_capped_by_uncovered_claim_amount():
    trips = [trip("CL-0", [("北江", 9)], coverage=0.4)]
    ledger = build_ledger(
        "2026-11", "R1", trips, reinforce(trips, {"CL-0": 0.5}), petitions(10_000), {"CL-0": "a"}
    )
    line = ledger.lines[0]
    assert line.bucket == POOL
    assert line.tail_cents <= line.amount_cents - line.expected_cents


def test_score_volatility_gap_enlarges_tail_but_never_exceeds_claim():
    trips = [trip("CL-0", [("北江", 3), ("天门", 1)]), trip("CL-1", [("北江", 1), ("天门", 3)])]
    forecasts = reinforce(trips, {"CL-0": 0.5, "CL-1": 0.5})
    amounts = petitions(30_000, 30_000)
    calm = build_ledger(
        "2026-11", "R1", trips, forecasts, amounts, traces(1, 2), probability_samples=400
    )
    choppy = build_ledger(
        "2026-11", "R1", trips, forecasts, amounts, traces(1, 2),
        probability_gap=0.08, probability_samples=400,
    )
    assert sum(line.tail_cents for line in choppy.lines) > sum(line.tail_cents for line in calm.lines)
    assert all(line.accrued_cents <= line.amount_cents for line in choppy.lines)


def test_more_holdout_samples_tighten_sampling_tail():
    trips = [trip("CL-0", [("北江", 3), ("天门", 1)])]
    forecasts = reinforce(trips, {"CL-0": 0.5})
    narrow = build_ledger(
        "2026-11", "R1", trips, forecasts, petitions(100_000), traces(1), probability_samples=100
    )
    wide = build_ledger(
        "2026-11", "R1", trips, forecasts, petitions(100_000), traces(1), probability_samples=4
    )
    assert narrow.lines[0].tail_cents < wide.lines[0].tail_cents


def test_same_period_same_evidence_is_deterministic_and_order_free():
    trips = [trip("CL-0", [("北江", 3), ("天门", 1)]), trip("CL-1", [("北江", 2), ("天门", 2)])]
    forecasts = reinforce(trips, {"CL-0": 0.7})
    amounts = petitions(10_000, 25_000)
    first = build_ledger("2026-11", "R1", trips, forecasts, amounts, traces(1, 2))
    second = build_ledger(
        "2026-11",
        "R1",
        trips[::-1],
        dict(reversed(list(forecasts.items()))),
        amounts[::-1],
        dict(reversed(list(traces(1, 2).items()))),
    )
    assert first == second
    assert first.fingerprint() == second.fingerprint()


def test_replaying_same_ledger_never_double_books():
    trips = [trip("CL-0", [("北江", 3), ("天门", 1)])]
    ledger = build_ledger("2026-11", "R1", trips, reinforce(trips, {}), petitions(10_000), {"CL-0": "a"})
    book = ReserveBook("2026-11")
    first = book.publish(ledger)
    assert first.delta_cents == ledger.total_cents
    second = book.publish(ledger)
    assert second.adjustments == () and second.delta_cents == 0
    assert book.ledger == ledger


def test_new_evidence_replaces_old_accrual_and_reverses_missing_waybills():
    old_trips = [trip("CL-0", [("北江", 3), ("天门", 1)]), trip("CL-1", [("北江", 2), ("天门", 2)])]
    old = build_ledger(
        "2026-11", "R1", old_trips, reinforce(old_trips, {"CL-0": 0.9}), petitions(10_000, 25_000), traces(1, 2)
    )
    new_trips = [trip("CL-0", [("北江", 1), ("天门", 3)])]  # 结论变化，CL-1 退出本期
    new = build_ledger(
        "2026-11", "R2", new_trips, reinforce(new_trips, {"CL-0": 0.2}), petitions(10_000), {"CL-0": "trace-0-c"}
    )
    settlement = settle(old, new)
    kinds = {(row.waybill, row.kind) for row in settlement.adjustments}
    assert kinds == {("CL-0", "替换"), ("CL-1", "冲回")}
    assert settlement.delta_cents == new.total_cents - old.total_cents
    assert settlement.delta_cents == sum(row.delta_cents for row in settlement.adjustments)
    reverted = next(row for row in settlement.adjustments if row.waybill == "CL-1")
    assert reverted.previous_cents == old.total_cents - sum(
        line.accrued_cents for line in old.lines if line.waybill == "CL-0"
    ) and reverted.current_cents is None


def test_settlement_requires_same_period_and_catches_new_waybills():
    trips = [trip("CL-0", [("北江", 3), ("天门", 1)])]
    base = build_ledger("2026-11", "R1", trips, reinforce(trips, {}), petitions(10_000), {"CL-0": "a"})
    assert open_ledger(base).counts() == {"新提": 1, "替换": 0, "冲回": 0}
    other = build_ledger("2026-12", "R1", trips, reinforce(trips, {}), petitions(10_000), {"CL-0": "a"})
    with pytest.raises(ValueError, match="不同理赔期"):
        settle(base, other)
    expanded = [*trips, trip("CL-1", [("北江", 2), ("天门", 1)])]
    wider = build_ledger("2026-11", "R2", expanded, reinforce(expanded, {}), petitions(10_000, 25_000), traces(1, 2))
    assert settle(base, wider).counts()["新提"] == 1


def test_ledger_rejects_duplicate_waybills_and_missing_traces():
    item = trip("CL-0", [("北江", 3), ("天门", 1)])
    with pytest.raises(ValueError, match="重复"):
        build_ledger("2026-11", "R1", [item, item], reinforce([item], {}), petitions(10_000, 10_000), traces(1, 2))
    with pytest.raises(ValueError, match="证据指纹"):
        build_ledger("2026-11", "R1", [item], reinforce([item], {}), petitions(10_000), {})


def test_evidence_exposes_reconciled_totals_and_adjustments():
    trips = [trip("CL-0", [("北江", 3), ("天门", 1)]), trip("CL-1", [("北江", 2), ("天门", 2)])]
    ledger = build_ledger("2026-11", "R1", trips, reinforce(trips, {"CL-0": 0.7}), petitions(10_000, 25_000), traces(1, 2))
    artifact = reserve.evidence(ledger, open_ledger(ledger))
    assert artifact["核对"]["等于本期应计总额"] is True
    assert artifact["核对"]["专项加共担（分）"] == artifact["合计"]["本期应计总额（分）"]
    assert artifact["重算调整"]["调整笔数"] == len(trips)
    assert artifact["账本"]["期间指纹"] == ledger.fingerprint()


def test_reserve_rejects_invalid_gap():
    trips = [trip("CL-0", [("北江", 3), ("天门", 1)])]
    with pytest.raises(ValueError, match="评分波动缺口"):
        build_ledger("2026-11", "R1", trips, reinforce(trips, {}), petitions(10_000), {"CL-0": "a"}, probability_gap=-0.1)
