"""承运商赔付准备金试算与账本替换。

金额一律使用「分」的整数，避免浮点尾差破坏逐票守恒。

口径：

* 单票期望 = 概率 × 申报金额（四舍五入到分）。
* 单票尾部缓冲覆盖「评分波动」，即概率估计本身的误差：
  ``σ_p² = p(1-p)/n + gap``。``n`` 为留出校准期样本数（抽样误差），
  ``gap`` 为留出校准期观察到的超额误差（Brier 减去平均 ``p(1-p)``，负值
  截零，刻画模型本身的漂移）；概率不可用时按最大二项方差 ``0.25/n``
  计提。同一归属桶（承运商专项或共担池）先汇总标准误，再取单侧 90% 上界
  ``z·sqrt(Σ(σ_p·金额)²)``，并以桶内尚未覆盖的申报余额
  ``Σ(金额-期望)`` 封顶。预算按单票标准误占比分摊，单票缓冲不超过自身
  申报余额。因此逐票应计不超过申报金额，且专项与共担池逐票相加恒等于本
  期应计总额。
* 只有主暴露段唯一、剂量可核对且概率可用的运单形成承运商专项；其余留在
  共担池。共担池仍按可用概率（不可用时退化为原估计）计提，并标注依据。
* 账本以 (期间, 运单) 为键。同一期同一证据重算得到同一指纹，重复提交只
  替换不追加；换用新证据时按运单替换旧计提（差额进入调整），本期不再出现
  的旧计提整笔冲回。
"""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from math import floor, fsum, isclose, isfinite, sqrt

from ..thermal_exposure.service import probable_custody

POOL = "共担池"
DOMINANCE = 0.55
MIN_COVERAGE = 0.72
TAIL_Z = 1.2816
DOSE_TOLERANCE = 1e-9


def _cents(value):
    """四舍五入到分，拒绝负数或非有限值。"""
    if not isfinite(value) or value < 0:
        raise ValueError("准备金金额无效")
    return int(floor(value + 0.5))


def _fingerprint(period, revision, gap, samples, lines):
    body = "|".join(
        [period, revision, f"{gap:.8f}", str(samples)]
        + [
            f"{line.waybill}:{line.bucket}:{line.expected_cents}:"
            f"{line.accrued_cents}:{line.trace_id}"
            for line in sorted(lines, key=lambda row: row.waybill)
        ]
    )
    return sha256(body.encode()).hexdigest()[:14]


@dataclass(frozen=True)
class ReserveLine:
    waybill: str
    bucket: str
    carrier: str | None
    amount_cents: int
    probability: float
    probability_basis: str
    expected_cents: int
    tail_cents: int
    accrued_cents: int
    trace_id: str
    unique_main: bool
    dose_verified: bool
    probability_usable: bool
    reason: str

    def __post_init__(self):
        if (
            not self.waybill
            or not self.bucket
            or not self.trace_id
            or not isfinite(self.probability)
            or not 0 <= self.probability <= 1
            or self.amount_cents < 0
            or not 0 <= self.expected_cents <= self.amount_cents
            or not 0 <= self.tail_cents <= self.amount_cents - self.expected_cents
            or self.accrued_cents != self.expected_cents + self.tail_cents
        ):
            raise ValueError(f"运单 {self.waybill} 准备金行未守恒")
        if (self.carrier is None) != (self.bucket == POOL):
            raise ValueError(f"运单 {self.waybill} 归属与承运商不一致")

    @property
    def special(self):
        return self.carrier is not None


@dataclass(frozen=True)
class ReserveLedger:
    period: str
    revision: str
    lines: tuple[ReserveLine, ...]
    probability_gap: float = 0.0
    probability_samples: int = 1

    def __post_init__(self):
        if not self.period or not self.revision:
            raise ValueError("准备金账本缺少期间或证据版本")
        if not isfinite(self.probability_gap) or self.probability_gap < 0:
            raise ValueError("准备金账本评分波动缺口无效")
        if type(self.probability_samples) is not int or self.probability_samples < 1:
            raise ValueError("准备金账本评分样本数无效")
        if len({line.waybill for line in self.lines}) != len(self.lines):
            raise ValueError("同一运单不能重复占用准备金")
        if any(not line.trace_id for line in self.lines):
            raise ValueError("准备金行缺少凭证指纹")

    @property
    def total_cents(self):
        return sum(line.accrued_cents for line in self.lines)

    @property
    def special_cents(self):
        return sum(line.accrued_cents for line in self.lines if line.special)

    @property
    def pool_cents(self):
        return sum(line.accrued_cents for line in self.lines if not line.special)

    def by_carrier(self):
        buckets = defaultdict(list)
        for line in self.lines:
            if line.special:
                buckets[line.carrier].append(line)
        return tuple(
            (
                carrier,
                len(rows),
                sum(row.expected_cents for row in rows),
                sum(row.tail_cents for row in rows),
                sum(row.accrued_cents for row in rows),
            )
            for carrier, rows in sorted(buckets.items())
        )

    def fingerprint(self):
        return _fingerprint(
            self.period,
            self.revision,
            self.probability_gap,
            self.probability_samples,
            self.lines,
        )


@dataclass(frozen=True)
class Adjustment:
    waybill: str
    kind: str
    previous_cents: int | None
    current_cents: int | None
    delta_cents: int
    previous_trace: str | None
    current_trace: str | None

    def __post_init__(self):
        if self.kind not in {"新提", "替换", "冲回"}:
            raise ValueError(f"未知准备金调整类型 {self.kind}")
        if self.delta_cents != (self.current_cents or 0) - (self.previous_cents or 0):
            raise ValueError(f"运单 {self.waybill} 调整差额不一致")


@dataclass(frozen=True)
class Settlement:
    period: str
    previous_fingerprint: str
    current_fingerprint: str
    adjustments: tuple[Adjustment, ...]
    previous_total_cents: int
    current_total_cents: int
    delta_cents: int

    def __post_init__(self):
        if not self.period:
            raise ValueError("准备金调整缺少期间")
        if self.delta_cents != sum(row.delta_cents for row in self.adjustments):
            raise ValueError("准备金调整差额不守恒")
        if self.current_total_cents - self.previous_total_cents != self.delta_cents:
            raise ValueError("准备金账本替换后余额不守恒")

    def counts(self):
        tally = {"新提": 0, "替换": 0, "冲回": 0}
        for row in self.adjustments:
            tally[row.kind] += 1
        return tally


def _main_segment(trip):
    """返回唯一且占主导的主暴露段，否则返回 None。"""
    if trip.disputed or not trip.doses or trip.degrees <= 0:
        return None
    top = max(trip.doses, key=lambda row: (row.degree_hours, -row.leg))
    if top.degree_hours <= 0:
        return None
    tied = [
        row
        for row in trip.doses
        if isclose(row.degree_hours, top.degree_hours, rel_tol=1e-12, abs_tol=1e-12)
    ]
    if len(tied) != 1 or top.degree_hours <= trip.degrees * DOMINANCE:
        return None
    return top


def _dose_verified(trip):
    if trip.disputed or not trip.doses or trip.degrees <= 0:
        return False
    if not MIN_COVERAGE <= trip.observed <= 1:
        return False
    portions = fsum(row.degree_hours for row in trip.doses)
    return isclose(portions, trip.degrees, rel_tol=DOSE_TOLERANCE, abs_tol=DOSE_TOLERANCE)


def _probability_usable(forecast):
    return (
        forecast is not None
        and forecast.probability is not None
        and isfinite(forecast.probability)
        and 0 <= forecast.probability <= 1
    )


def _raw_probability(forecast):
    raw = getattr(forecast, "raw_probability", None) if forecast else None
    if raw is None or not isfinite(raw):
        return 0.0
    return min(max(float(raw), 0.0), 1.0)


def _describe(trip, forecast, main, dose_ok, probability_ok):
    if probability_ok and dose_ok and main is not None:
        return "主暴露段唯一、剂量可核对、概率可用"
    missing = []
    if trip.disputed:
        missing.append("覆盖不足")
    elif trip.degrees <= 0 or not trip.doses:
        missing.append("无可确认剂量")
    elif main is None:
        missing.append("主暴露段不唯一")
    if not dose_ok and (trip.degrees > 0 and trip.doses) and not trip.disputed:
        missing.append("剂量不可核对")
    if not probability_ok:
        status = getattr(forecast, "status", None)
        missing.append(f"概率不可用（{status}）" if status else "概率不可用")
    return "；".join(dict.fromkeys(missing))


def _apportion(budget, weights, caps):
    """把整数预算按权重分摊到各票，逐票不超过 caps，合计恰为预算。"""
    budget = max(0, min(int(budget), sum(caps)))
    allocation = [0] * len(caps)
    remaining = budget
    active = {index for index, cap in enumerate(caps) if cap > 0}
    while remaining > 0 and active:
        total = fsum(max(weights[index], 0.0) for index in active)
        positive = total > 0
        if not positive:
            total = float(len(active))
        shares = {
            index: remaining
            * (max(weights[index], 0.0) if positive else 1.0)
            / total
            for index in active
        }
        for index in list(active):
            grant = min(int(floor(shares[index])), caps[index] - allocation[index])
            if grant > 0:
                allocation[index] += grant
                remaining -= grant
            if allocation[index] >= caps[index]:
                active.discard(index)
        if remaining > 0 and active and all(
            int(floor(shares[index])) == 0 for index in active
        ):
            for index in sorted(
                active, key=lambda item: (-(shares[item] - floor(shares[item])), item)
            ):
                if remaining == 0:
                    break
                if allocation[index] < caps[index]:
                    allocation[index] += 1
                    remaining -= 1
    return allocation


def build_ledger(
    period,
    revision,
    trips,
    forecasts,
    petitions,
    traces,
    probability_gap=0.0,
    probability_samples=1,
):
    """按本期运单、概率与申报金额生成确定性准备金账本。

    ``probability_gap`` 为留出校准期观察到的「评分波动缺口」（分箱可靠性，
    刻画评分漂移），``probability_samples`` 为同一留出期的有效样本数；两者
    合成概率标准误 ``sqrt(p(1-p)/n + gap)``，使尾部缓冲覆盖评分本身的
    波动。输入按运单号排序处理，同一期同一证据得到同一账本。
    """
    if not period or not revision:
        raise ValueError("准备金缺少期间或证据版本")
    if not isfinite(probability_gap) or probability_gap < 0:
        raise ValueError("评分波动缺口无效")
    if type(probability_samples) is not int or probability_samples < 1:
        raise ValueError("评分样本数无效")
    amounts = {row.waybill: row.cost_cents for row in petitions}
    if len(amounts) != len(petitions):
        raise ValueError("索赔运单重复")
    ordered = sorted(trips, key=lambda row: row.waybill)
    if len({trip.waybill for trip in ordered}) != len(ordered):
        raise ValueError("运单重复，不能重复计提准备金")

    drafts = []
    for trip in ordered:
        if trip.waybill not in amounts:
            raise ValueError(f"运单 {trip.waybill} 缺少申报金额")
        trace = traces.get(trip.waybill)
        if not trace:
            raise ValueError(f"运单 {trip.waybill} 缺少证据指纹")
        forecast = forecasts.get(trip.waybill)
        probability_ok = _probability_usable(forecast)
        if probability_ok:
            probability, basis = forecast.probability, "校准"
        else:
            probability, basis = _raw_probability(forecast), "原估计（未校准）"
        main = _main_segment(trip)
        dose_ok = _dose_verified(trip)
        eligible = main is not None and dose_ok and probability_ok
        carrier = probable_custody(trip) if eligible else None
        if eligible and not carrier:
            raise ValueError(f"运单 {trip.waybill} 主暴露段与归属不一致")
        amount = amounts[trip.waybill]
        expected = min(amount, _cents(probability * amount))
        sampling = (
            probability * (1 - probability)
            if probability_ok
            # 校准概率不可用时无法核对，抽样项按最大二项方差计提。
            else 0.25
        ) / probability_samples
        variance = sampling + probability_gap
        drafts.append(
            {
                "waybill": trip.waybill,
                "bucket": carrier if eligible else POOL,
                "carrier": carrier,
                "amount_cents": amount,
                "probability": probability,
                "probability_basis": basis,
                "expected_cents": expected,
                "cap_cents": amount - expected,
                "weight": sqrt(variance) * amount,
                "trace_id": trace,
                "unique_main": main is not None,
                "dose_verified": dose_ok,
                "probability_usable": probability_ok,
                "reason": _describe(trip, forecast, main, dose_ok, probability_ok),
            }
        )

    grouped = defaultdict(list)
    for index, draft in enumerate(drafts):
        grouped[draft["bucket"]].append(index)

    for indexes in grouped.values():
        variance = fsum(drafts[index]["weight"] ** 2 for index in indexes)
        caps = [drafts[index]["cap_cents"] for index in indexes]
        budget = min(_cents(TAIL_Z * sqrt(variance)), sum(caps))
        allocations = _apportion(
            budget, [drafts[index]["weight"] for index in indexes], caps
        )
        for index, tail in zip(indexes, allocations, strict=True):
            drafts[index]["tail_cents"] = tail

    return ReserveLedger(
        period,
        revision,
        tuple(
            ReserveLine(
                draft["waybill"],
                draft["bucket"],
                draft["carrier"],
                draft["amount_cents"],
                draft["probability"],
                draft["probability_basis"],
                draft["expected_cents"],
                draft["tail_cents"],
                draft["expected_cents"] + draft["tail_cents"],
                draft["trace_id"],
                draft["unique_main"],
                draft["dose_verified"],
                draft["probability_usable"],
                draft["reason"],
            )
            for draft in drafts
        ),
        probability_gap,
        probability_samples,
    )


def open_ledger(ledger):
    """本期首次登记：账面从零建立，全部计提记为「新提」。"""
    return Settlement(
        ledger.period,
        "",
        ledger.fingerprint(),
        tuple(
            Adjustment(
                line.waybill,
                "新提",
                None,
                line.accrued_cents,
                line.accrued_cents,
                None,
                line.trace_id,
            )
            for line in ledger.lines
        ),
        0,
        ledger.total_cents,
        ledger.total_cents,
    )


def settle(previous, current):
    """把新结论记入旧账本：同票替换旧计提，消失的运单整笔冲回。"""
    if previous.period != current.period:
        raise ValueError("不同理赔期不能互相替换计提")
    old = {line.waybill: line for line in previous.lines}
    new = {line.waybill: line for line in current.lines}
    adjustments = []
    for waybill in sorted(old.keys() | new.keys()):
        before, after = old.get(waybill), new.get(waybill)
        if before is None:
            adjustments.append(
                Adjustment(
                    waybill, "新提", None, after.accrued_cents, after.accrued_cents,
                    None, after.trace_id,
                )
            )
        elif after is None:
            adjustments.append(
                Adjustment(
                    waybill, "冲回", before.accrued_cents, None, -before.accrued_cents,
                    before.trace_id, None,
                )
            )
        elif (
            before.trace_id != after.trace_id
            or before.accrued_cents != after.accrued_cents
        ):
            adjustments.append(
                Adjustment(
                    waybill,
                    "替换",
                    before.accrued_cents,
                    after.accrued_cents,
                    after.accrued_cents - before.accrued_cents,
                    before.trace_id,
                    after.trace_id,
                )
            )
    return Settlement(
        current.period,
        previous.fingerprint(),
        current.fingerprint(),
        tuple(adjustments),
        previous.total_cents,
        current.total_cents,
        current.total_cents - previous.total_cents,
    )


class ReserveBook:
    """按期保存最新账本。重复登记同一账本不追加占用。"""

    def __init__(self, period):
        if not period:
            raise ValueError("准备金簿缺少期间")
        self.period = period
        self._ledger = None
        self._history = []

    @property
    def ledger(self):
        return self._ledger

    @property
    def history(self):
        return tuple(self._history)

    def publish(self, ledger):
        if ledger.period != self.period:
            raise ValueError("账本期间与准备金簿不一致")
        settlement = (
            open_ledger(ledger)
            if self._ledger is None
            else settle(self._ledger, ledger)
        )
        self._ledger = ledger
        self._history.append(settlement)
        return settlement


def settlement_evidence(settlement):
    if settlement is None:
        return None
    return {
        "期间": settlement.period,
        "上版指纹": settlement.previous_fingerprint or "—",
        "本期指纹": settlement.current_fingerprint,
        "上版应计（分）": settlement.previous_total_cents,
        "本期应计（分）": settlement.current_total_cents,
        "重算差额（分）": settlement.delta_cents,
        "调整笔数": len(settlement.adjustments),
        "调整分布": settlement.counts(),
        "调整明细": [
            {
                "运单": row.waybill,
                "类型": row.kind,
                "上版（分）": row.previous_cents,
                "本期（分）": row.current_cents,
                "差额（分）": row.delta_cents,
                "上版指纹": row.previous_trace,
                "本期指纹": row.current_trace,
            }
            for row in settlement.adjustments
        ],
    }


def evidence(ledger, settlement=None):
    special = ledger.by_carrier()
    total = ledger.total_cents
    reconciled = ledger.special_cents + ledger.pool_cents
    lines = [
        {
            "运单": line.waybill,
            "归属": line.bucket,
            "申报（分）": line.amount_cents,
            "概率": round(line.probability, 4),
            "概率依据": line.probability_basis,
            "期望（分）": line.expected_cents,
            "尾部（分）": line.tail_cents,
            "应计（分）": line.accrued_cents,
            "主暴露段唯一": line.unique_main,
            "剂量可核对": line.dose_verified,
            "概率可用": line.probability_usable,
            "依据": line.reason,
            "凭证指纹": line.trace_id,
        }
        for line in ledger.lines
    ]
    return {
        "title": "承运商赔付准备金试算",
        "summary": (
            f"{ledger.period} 本期应计 {total} 分，"
            f"承运商专项 {ledger.special_cents} 分，共担池 {ledger.pool_cents} 分"
        ),
        "期间": ledger.period,
        "口径": {
            "尾部系数": TAIL_Z,
            "尾部口径": "单侧 90% 上界：按归属桶汇总概率标准误（抽样加评分漂移）后分摊",
            "评分波动缺口": round(ledger.probability_gap, 6),
            "评分样本数": ledger.probability_samples,
            "主导阈值": DOMINANCE,
            "最低覆盖": MIN_COVERAGE,
            "专项条件": "主暴露段唯一、剂量可核对、概率可用",
            "共担池": "不满足专项条件的运单按可用概率计提；概率不可用时退回原估计并标注",
            "账本键": "（期间，运单）；同票重算替换旧计提，消失运单冲回",
        },
        "承运商专项": [
            {
                "承运商": carrier,
                "票数": count,
                "期望（分）": expected,
                "尾部（分）": tail,
                "应计（分）": accrued,
            }
            for carrier, count, expected, tail, accrued in special
        ],
        "共担池": {
            "票数": sum(not line.special for line in ledger.lines),
            "期望（分）": sum(
                line.expected_cents for line in ledger.lines if not line.special
            ),
            "尾部（分）": sum(
                line.tail_cents for line in ledger.lines if not line.special
            ),
            "应计（分）": ledger.pool_cents,
        },
        "逐票": lines,
        "合计": {
            "专项应计（分）": ledger.special_cents,
            "共担池应计（分）": ledger.pool_cents,
            "本期应计总额（分）": total,
            "申报总额（分）": sum(line.amount_cents for line in ledger.lines),
        },
        "核对": {
            "逐票应计合计（分）": sum(line.accrued_cents for line in ledger.lines),
            "专项加共担（分）": reconciled,
            "等于本期应计总额": reconciled == total,
            "全部应计不超过申报": all(
                line.accrued_cents <= line.amount_cents for line in ledger.lines
            ),
        },
        "账本": {
            "期间指纹": ledger.fingerprint(),
            "证据版本": ledger.revision,
            "上版指纹": None if settlement is None else settlement.previous_fingerprint,
        },
        "重算调整": settlement_evidence(settlement),
    }
