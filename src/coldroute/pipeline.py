from datetime import date, datetime, timezone
from pathlib import Path
from .handoff_scans import service as custody
from .logger_gaps import service as logs
from .thermal_exposure import service as exposure
from .liability_model import service as liability
from .liability_model.engine import calibration_gap
from .claim_triage import service as claims
from .carrier_dossier import service as dossier
from .carrier_dossier import reserve
from .carrier_dossier.review_cost import as_records, project_desk

DATA = Path(__file__).resolve().parents[2] / "sample_data"
CUTOFF = datetime(2026, 11, 6, 8, tzinfo=timezone.utc)
PRIOR_CUTOFF = datetime(2026, 11, 5, 6, tzinfo=timezone.utc)
FOLD = date(2026, 10, 1)
PERIOD = "2026-11"
REVISION = "2026-11/custody-8C"
PRIOR_REVISION = "2026-11/custody-8B"


def reserve_stage(tapes, training, fit, filing):
    """同一期先按上一版证据计提，再用本期证据替换或冲回。"""
    holdout = [
        pair
        for pair in liability.holdout(fit, training, FOLD, CUTOFF.date())
        if pair[0] is not None
    ]
    gap = calibration_gap(holdout)
    samples = max(len(holdout), 1)
    prior_scans = custody.read(DATA / "handoff_export.csv", PRIOR_CUTOFF)
    prior_trips = exposure.evaluate(prior_scans, tapes)
    prior_packages = dossier.compile_dossier(prior_trips, "中转理赔组", PRIOR_REVISION)
    prior = reserve.build_ledger(
        PERIOD,
        PRIOR_REVISION,
        prior_trips,
        liability.score(fit, prior_trips),
        filing,
        {line.waybill: line.trace_id for line in prior_packages.lines},
        probability_gap=gap,
        probability_samples=samples,
    )
    return prior, gap, samples


def reserve_evidence(trips, assessments, packages, prior, gap, samples):
    current = reserve.build_ledger(
        PERIOD,
        REVISION,
        trips,
        assessments,
        claims.read(DATA / "claim_desk_register.csv"),
        {line.waybill: line.trace_id for line in packages.lines},
        probability_gap=gap,
        probability_samples=samples,
    )
    book = reserve.ReserveBook(PERIOD)
    book.publish(prior)
    settlement = book.publish(current)
    replay = book.publish(current)
    if replay.adjustments or replay.delta_cents:
        raise RuntimeError("同一期重复登记不得重复占用准备金")
    evidence = reserve.evidence(current, settlement)
    evidence["重复登记"] = {
        "再登记调整笔数": len(replay.adjustments),
        "再登记差额（分）": replay.delta_cents,
        "账本未变": book.ledger == current,
    }
    return current, evidence


def run(capacity=None):
    allowed = 14 if capacity is None else capacity
    scans = custody.read(DATA / "handoff_export.csv", CUTOFF)
    tapes = logs.from_file(DATA / "transport_logger_readings.csv")
    trips = exposure.evaluate(scans, tapes)
    training = liability.read(DATA / "settled_claim_vectors.csv")
    fit = liability.fit(training, FOLD, CUTOFF.date())
    assessments = liability.score(fit, trips)
    filing = claims.read(DATA / "claim_desk_register.csv")
    board = claims.fill_slots(filing, assessments, trips, allowed)
    packages = dossier.compile_dossier(trips, "中转理赔组", REVISION)
    prior, gap, samples = reserve_stage(tapes, training, fit, filing)
    ledger, reserve_stage_evidence = reserve_evidence(
        trips, assessments, packages, prior, gap, samples
    )
    joined = {line.waybill: line for line in packages.lines}
    records = []
    for item in board.orders:
        evidence = joined[item.item.waybill]
        records.append(
            {
                "waybill": item.item.waybill,
                "carrier": evidence.carrier,
                "dose": round(evidence.degrees, 3),
                "prob": None if item.score is None else round(item.score, 4),
                "status": item.status,
                "reason": item.reason,
                "seat": item.position,
                "amount": item.item.cost_cents / 100,
            }
        )
    return {
        "metrics": {
            "在途卷宗": len(packages.lines),
            "待核证据": len(packages.lines) - packages.usable_trips,
            "已用复核时段": board.used_slots,
            "累计度时": round(packages.total_degree_hours, 2),
            "本期应计（元）": round(ledger.total_cents / 100, 2),
            "承运商专项（元）": round(ledger.special_cents / 100, 2),
        },
        "columns": {
            "waybill": "运单",
            "carrier": "主暴露段承运方",
            "dose": "剂量（度时）",
            "prob": "支持复核概率",
            "status": "处置状态",
            "reason": "复核依据",
            "seat": "排位",
            "amount": "申报（元）",
        },
        "rows": records,
        "series": [
            {"label": part.waybill, "value": round(part.degrees, 4)} for part in trips
        ],
        "stages": [
            custody.evidence(scans),
            logs.evidence(tapes),
            exposure.evidence(trips),
            liability.evidence(fit, assessments, training, FOLD, CUTOFF.date()),
            claims.evidence(board),
            {
                **dossier.evidence(packages, trips),
                "复核额度回放": as_records(
                    project_desk(filing, assessments, trips, [1, allowed, 100])
                ),
                "赔付准备金": reserve_stage_evidence,
            },
        ],
    }

