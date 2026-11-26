from coldroute.pipeline import run


def test_real_route_has_evidence_gaps_and_conserves_dose():
    result = run(7)
    assert len(result["rows"]) == 18
    assert result["metrics"]["待核证据"] >= 3
    assert result["metrics"]["累计度时"] > 0
    assert any(row["carrier"] for row in result["rows"])


def test_max_capacity_keeps_attribution_evidence_stable():
    small = run(1)
    large = run(100)
    assert small["stages"][-1] == large["stages"][-1]
    assert small["metrics"]["已用复核时段"] < large["metrics"]["已用复核时段"]


def reserve(result):
    return result["stages"][-1]["赔付准备金"]


def test_reserve_reconciles_special_and_pool_to_period_total():
    result = run()
    evidence = reserve(result)
    totals = evidence["合计"]
    assert totals["专项应计（分）"] + totals["共担池应计（分）"] == totals["本期应计总额（分）"]
    assert evidence["核对"]["逐票应计合计（分）"] == totals["本期应计总额（分）"]
    assert evidence["核对"]["专项加共担（分）"] == totals["本期应计总额（分）"]
    assert evidence["核对"]["等于本期应计总额"] is True
    assert evidence["核对"]["全部应计不超过申报"] is True
    assert all(row["应计（分）"] == row["期望（分）"] + row["尾部（分）"] for row in evidence["逐票"])
    assert result["metrics"]["本期应计（元）"] == round(totals["本期应计总额（分）"] / 100, 2)


def test_reserve_special_lines_keep_only_eligible_tickets():
    evidence = reserve(run())
    special = [row for row in evidence["逐票"] if row["归属"] != "共担池"]
    assert special and any(row["归属"] == "共担池" for row in evidence["逐票"])
    assert all(
        row["主暴露段唯一"] and row["剂量可核对"] and row["概率可用"] and row["概率依据"] == "校准"
        for row in special
    )
    assert {row["归属"] for row in special} <= {entry["承运商"] for entry in evidence["承运商专项"]}


def test_same_period_recompute_is_stable_and_never_double_books():
    first = reserve(run())
    second = reserve(run(3))
    assert first == second
    assert first["重复登记"] == {"再登记调整笔数": 0, "再登记差额（分）": 0, "账本未变": True}
    adjustment = first["重算调整"]
    assert adjustment["调整明细"]
    assert adjustment["重算差额（分）"] == sum(row["差额（分）"] for row in adjustment["调整明细"])
    assert adjustment["重算差额（分）"] == adjustment["本期应计（分）"] - adjustment["上版应计（分）"]
    kinds = {row["类型"] for row in adjustment["调整明细"]}
    assert kinds <= {"新提", "替换", "冲回"} and "替换" in kinds


def test_new_evidence_replaces_prior_accrual_by_waybill():
    evidence = reserve(run())
    details = {row["运单"]: row for row in evidence["重算调整"]["调整明细"]}
    current = {row["运单"]: row for row in evidence["逐票"]}
    for waybill, row in details.items():
        if row["类型"] == "新提":
            assert row["本期（分）"] == current[waybill]["应计（分）"]
        elif row["类型"] == "替换":
            assert row["本期（分）"] == current[waybill]["应计（分）"]
            assert row["上版（分）"] is not None
        else:
            assert waybill not in current and row["本期（分）"] is None

