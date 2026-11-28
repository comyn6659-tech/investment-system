"""结构化业务证据与模型适用性：证据结构、企业族判定、主模型选择、周期行业清单。"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from engine.data.snapshot import stable_digest
from engine.valuation import reason_codes as rc

EVIDENCE_SCHEMA_VERSION = "business-evidence/1"
POLICY_VERSION = "model-applicability/1"
ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_LIST_PATH = ROOT / "data" / "policies" / "cyclical-industries-v2.json"


class EvidenceError(RuntimeError):
    """证据文件缺失或结构不合法。"""


class CyclicalListError(RuntimeError):
    """清单文件缺失或结构不合法。"""


@dataclass(frozen=True)
class Segment:
    segment: str
    revenue_share: float | None
    revenue: float | None = None
    gross_margin: float | None = None

    def to_dict(self) -> dict[str, object]:
        return {"segment": self.segment, "revenue_share": self.revenue_share,
                "revenue": self.revenue, "gross_margin": self.gross_margin}


@dataclass(frozen=True)
class AnnualPoint:
    fiscal_year: int
    revenue: float | None
    net_profit_parent: float | None

    def to_dict(self) -> dict[str, object]:
        return {"fiscal_year": self.fiscal_year, "revenue": self.revenue,
                "net_profit_parent": self.net_profit_parent}


@dataclass(frozen=True)
class BusinessEvidence:
    instrument_id: str
    display_name: str
    as_of: str
    version: str
    prepared_at: str
    industry_clue: str | None
    segments: tuple[Segment, ...]
    regional_segments: tuple[Segment, ...]
    annual: tuple[AnnualPoint, ...]
    sources: tuple[dict[str, Any], ...] = ()
    notes: tuple[str, ...] = ()
    schema_version: str = EVIDENCE_SCHEMA_VERSION

    def _content_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version, "instrument_id": self.instrument_id,
            "display_name": self.display_name, "as_of": self.as_of, "version": self.version,
            "prepared_at": self.prepared_at, "industry_clue": self.industry_clue,
            "segments": [s.to_dict() for s in self.segments], "regional_segments": [s.to_dict() for s in self.regional_segments],
            "annual": [a.to_dict() for a in self.annual], "sources": list(self.sources), "notes": list(self.notes),
        }

    @property
    def evidence_id(self) -> str:
        return "biz-" + stable_digest(self._content_payload())

    def to_dict(self) -> dict[str, Any]:
        payload = self._content_payload()
        payload["evidence_id"] = self.evidence_id
        return payload
    def revenue_growth_series(self) -> list[float]:
        """按年排序的营业收入同比增速（只用相邻两年都有的数据）。"""
        points = sorted([a for a in self.annual if a.revenue is not None], key=lambda a: a.fiscal_year)
        growth: list[float] = []
        for prior, current in zip(points, points[1:]):
            if not prior.revenue:
                continue
            growth.append((current.revenue or 0.0) / prior.revenue - 1.0)
        return growth
    def revenue_volatility(self) -> float | None:
        """同比增速的样本标准差：周期性/不稳定的粗略量化，不是预测。"""
        growth = self.revenue_growth_series()
        return statistics.pstdev(growth) if len(growth) >= 2 else None
    def revenue_drawdown(self) -> float | None:
        """窗口内最大峰谷回撤（正数表示跌幅）。"""
        revenues = [a.revenue for a in sorted(self.annual, key=lambda a: a.fiscal_year) if a.revenue]
        if len(revenues) < 2:
            return None
        peak, worst = revenues[0], 0.0
        for value in revenues:
            peak = max(peak, value)
            if peak > 0:
                worst = max(worst, (peak - value) / peak)
        return worst
    def loss_years(self, *, recent: int = 4) -> tuple[int, ...]:
        ordered = sorted(self.annual, key=lambda a: a.fiscal_year, reverse=True)[:recent]
        return tuple(a.fiscal_year for a in ordered
                     if a.net_profit_parent is not None and a.net_profit_parent < 0)
    def latest_annual(self) -> AnnualPoint | None:
        ordered = sorted(self.annual, key=lambda a: a.fiscal_year, reverse=True)
        return ordered[0] if ordered else None
    def top_segments(self, limit: int = 3) -> tuple[Segment, ...]:
        ranked = sorted([s for s in self.segments if s.revenue_share is not None],
                        key=lambda s: s.revenue_share or 0.0, reverse=True)
        return tuple(ranked[:limit])
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BusinessEvidence":
        if data.get("schema_version") != EVIDENCE_SCHEMA_VERSION:
            raise EvidenceError(f"未知的业务证据 schema: {data.get('schema_version')!r}")
        mix = data.get("business_mix") or {}
        evidence = cls(
            instrument_id=str(data["instrument_id"]), display_name=str(data.get("display_name", "")),
            as_of=str(data.get("as_of", "")), version=str(data.get("version", "")),
            prepared_at=str(data.get("prepared_at", "")),
            industry_clue=data.get("industry_clue"),
            segments=tuple(_segment(item) for item in mix.get("by_product") or ()),
            regional_segments=tuple(_segment(item) for item in mix.get("by_region") or ()),
            annual=tuple(
                AnnualPoint(fiscal_year=int(item["fiscal_year"]), revenue=item.get("revenue"),
                            net_profit_parent=item.get("net_profit_parent"))
                for item in data.get("annual_history") or ()
            ),
            sources=tuple(data.get("sources") or ()), notes=tuple(data.get("notes") or ()),
            schema_version=data.get("schema_version", EVIDENCE_SCHEMA_VERSION),
        )
        declared = data.get("evidence_id")
        if declared is not None and declared != evidence.evidence_id:
            raise EvidenceError(
                f"证据文件声明 {declared}，内容哈希为 {evidence.evidence_id}：内容已被改动"
            )
        return evidence


def _segment(item: dict[str, Any]) -> Segment:
    return Segment(segment=str(item.get("segment", "")), revenue_share=item.get("revenue_share"),
                   revenue=item.get("revenue"), gross_margin=item.get("gross_margin"))


def _normalize_name(value: str) -> str:
    text = str(value or "").strip()
    for suffix in ("Ⅲ", "Ⅱ"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
    return text


@lru_cache(maxsize=4)
def _load(path: str) -> dict[str, Any]:
    node = Path(path)
    if not node.exists():
        raise CyclicalListError(f"周期行业清单不存在：{node}")
    payload = json.loads(node.read_text(encoding="utf-8"))
    if payload.get("schema_version") != "cyclical-industry-list/2":
        raise CyclicalListError(f"周期行业清单 schema 不合法：{payload.get('schema_version')!r}")
    if not payload.get("groups"):
        raise CyclicalListError("周期行业清单缺少 groups")
    return payload


def load_list(path: Path | None = None) -> dict[str, Any]:
    """读取并校验清单；返回原始对象（只读使用）。"""
    return _load(str(Path(path or DEFAULT_LIST_PATH)))


def match_industry(industry_clue: str | None, *, path: Path | None = None) -> dict[str, Any] | None:
    """判断行业线索是否命中清单；命中返回清单条目，未命中返回 None。"""
    text = str(industry_clue or "").strip()
    if not text:
        return None
    payload = load_list(path)
    exact_index: dict[str, tuple[str, str]] = {}
    for group in payload["groups"]:
        for name in group.get("listed_names") or []:
            exact_index[_normalize_name(name)] = (group["group"], name)
    for segment in text.replace("、", "/").split("/"):
        normalized = _normalize_name(segment)
        if normalized in exact_index:
            group, matched = exact_index[normalized]
            return {"list_id": payload["list_id"], "version": payload["version"],
                    "group": group, "matched_name": matched,
                    "matched_by": "exact_name", "industry_clue": text}
    for group in payload["groups"]:
        for clue in group.get("legacy_clues") or []:
            if clue and clue in text:
                return {"list_id": payload["list_id"], "version": payload["version"],
                        "group": group["group"], "matched_name": clue,
                        "matched_by": "legacy_keyword", "industry_clue": text}
    return None


SELECTION_POLICY: dict[str, Any] = {
    "policy_version": POLICY_VERSION,
    "status": "research_candidate_pending_approval",
    "revenue_volatility_cyclical": 0.08,
    "revenue_drawdown_cyclical": 0.15,
    "cyclical_list_id": "cyclical-industries-v2",
    "cyclical_industries": [
        "煤炭", "钢铁", "有色", "化工", "航运", "港口", "房地产", "水泥",
        "建材", "工程机械", "养殖", "石油", "航空",
    ],
    "fcff_capex_intensity_max": 0.10,
    "fcff_cash_conversion_min": 0.70,
    "dividend_payout_min": 0.55,
    "notes": [
        "阈值是研究起点，不是已批准政策；提高或降低门槛会改变主模型但不改变已算出的价值。",
        "判定只读业务证据与经营指标，不读当前股价。",
        "行业线索自 2026-11-28 起来自版本化清单 data/policies/cyclical-industries-v2.json"
        "（依据申万行业分类 2021 版）；清单只补全线索，不改变阈值。",
    ],
}

UNIMPLEMENTED_FAMILIES: dict[str, dict[str, str]] = {
    "insurance": {
        "label": "保险（寿险/财险）",
        "applicable_model_category": "内含价值（EV）+ 新业务价值（NBV）折现",
        "reason_code": rc.MODEL_FAMILY_NOT_IMPLEMENTED,
        "reason": "保险公司利润与现金流受准备金假设、投资收益率与会计准则共同影响，"
        "普通企业 FCFF 与股息折现会把投资收益与准备金释放错当成经营现金流。"
        "本版未实现内含价值口径，因此不进任何估值模型。",
        "required_evidence_to_implement": ["内含价值报告（EV）与其假设", "新业务价值（NBV）与代理人/银保渠道拆分", "投资资产久期与收益率假设"],
    },
    "broker": {
        "label": "证券（券商）",
        "applicable_model_category": "正常化盈利 + 分部（经纪/自营/资管/资本中介）估值",
        "reason_code": rc.MODEL_FAMILY_NOT_IMPLEMENTED,
        "reason": "券商利润高度依赖市场成交与自营波动，资本中介业务还占用大量资产负债表；"
        "单点 FCFF 或股息折现会把周期性收入当成可持续现金流。"
        "本版未实现正常化盈利与分部口径，因此不进任何估值模型。",
        "required_evidence_to_implement": ["分业务收入与利润（经纪/自营/资管/信用）", "净资本与风险覆盖率", "市场成交额与自营收益的正常化基准"],
    },
    "holding": {
        "label": "控股平台",
        "applicable_model_category": "分部/持股净资产（NAV）折价估值",
        "reason_code": rc.MODEL_FAMILY_NOT_IMPLEMENTED,
        "reason": "控股平台的合并现金流来自不同行业子公司，直接折现会混用不同风险与增长；"
        "本版未实现分部估值与控股折价口径，因此不进任何估值模型。",
        "required_evidence_to_implement": ["主要子公司持股比例与单独财务数据", "各分部行业分类", "控股折价的历史依据"],
    },
    "cyclical": {
        "label": "明显周期企业",
        "applicable_model_category": "周期位置判断 + 正常化现金流折现",
        "reason_code": rc.MODEL_FAMILY_NOT_IMPLEMENTED,
        "reason": "明显周期企业的单年现金流由价格周期主导，直接用当期现金流外推会产生顺周期偏差；"
        "本版未实现周期位置判断与正常化口径，因此不进任何估值模型。",
        "required_evidence_to_implement": ["产品价格与价差的多年序列", "产能利用率与库存周期位置", "跨越完整周期的正常化利润率"],
    },
    "distressed": {
        "label": "亏损/困境企业",
        "applicable_model_category": "持续经营判断 + 恢复路径/清算回收估值",
        "reason_code": rc.MODEL_FAMILY_NOT_IMPLEMENTED,
        "reason": "亏损或困境企业在恢复路径未确认前，"
        "股息与自由现金流都不具备可外推的基准；本版未实现持续经营判断，因此不进任何估值模型。",
        "required_evidence_to_implement": ["债务到期结构与现金余额", "亏损原因拆分（一次性/结构性）", "恢复或重组的可执行方案"],
    },
}

FAMILY_LABELS = {
    "non_financial": "非金融企业",
    "bank": "银行",
    **{key: value["label"] for key, value in UNIMPLEMENTED_FAMILIES.items()},
}


@dataclass(frozen=True)
class RejectedModel:
    model_id: str
    reason_code: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {"model_id": self.model_id, "reason_code": self.reason_code, "reason": self.reason}


@dataclass(frozen=True)
class ApplicabilityDecision:
    status: str
    family: str
    primary_model: str | None
    cross_check_model: str | None
    reasons: tuple[dict[str, Any], ...]
    rejected: tuple[RejectedModel, ...]
    indicators: dict[str, Any]
    evidence_id: str | None = None
    evidence_version: str | None = None
    applicable_model_category: str | None = None
    required_evidence_to_implement: tuple[str, ...] = ()
    policy: dict[str, Any] = field(default_factory=lambda: dict(SELECTION_POLICY))

    @property
    def family_label(self) -> str:
        return FAMILY_LABELS.get(self.family, self.family)
    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status, "family": self.family, "family_label": self.family_label,
            "primary_model": self.primary_model, "cross_check_model": self.cross_check_model,
            "applicable_model_category": self.applicable_model_category,
            "required_evidence_to_implement": list(self.required_evidence_to_implement),
            "reasons": [dict(r) for r in self.reasons],
            "rejected_models": [r.to_dict() for r in self.rejected],
            "indicators": self.indicators, "evidence_id": self.evidence_id,
            "evidence_version": self.evidence_version, "policy": self.policy,
        }


def _contains(text: str | None, needles: tuple[str, ...]) -> bool:
    return bool(text) and any(needle in str(text) for needle in needles)


def classify_family(evidence: BusinessEvidence) -> tuple[str, list[dict[str, Any]]]:
    """只用业务证据判定企业族；返回 (family, 判定依据)。"""
    reasons: list[dict[str, Any]] = []
    industry = evidence.industry_clue or ""
    top = evidence.top_segments(limit=2)
    top_names = [s.segment for s in top]

    if _contains(industry, ("保险", "保险Ⅱ", "保险Ⅲ")) or any(
        _contains(name, ("寿险", "财产保险", "再保险", "健康险")) for name in top_names
    ):
        reasons.append({
            "signal": "industry_and_segments",
            "observed": {"industry": industry, "top_segments": top_names},
            "conclusion": "financial_insurance",
            "note": "行业与主营构成同时指向保险业务",
        })
        return "insurance", reasons
    if _contains(industry, ("证券", "证券Ⅱ", "证券Ⅲ")):
        reasons.append({
            "signal": "industry",
            "observed": {"industry": industry, "top_segments": top_names},
            "conclusion": "financial_broker",
            "note": "行业分类指向证券业务，主营构成包含经纪/证券投资",
        })
        return "broker", reasons
    if _contains(industry, ("银行", "银行Ⅱ", "银行Ⅲ")):
        reasons.append({
            "signal": "industry",
            "observed": {"industry": industry, "top_segments": top_names},
            "conclusion": "financial_bank",
            "note": "银行以存贷利差与资本占用为核心，适用银行专用口径",
        })
        return "bank", reasons
    if _contains(industry, ("综合", "控股")):
        reasons.append({
            "signal": "industry", "observed": {"industry": industry},
            "conclusion": "holding_platform", "note": "行业分类为综合/控股，需分部口径",
        })
        return "holding", reasons

    loss_years = evidence.loss_years(recent=4)
    if loss_years:
        reasons.append({
            "signal": "annual_history", "observed": {"loss_years": list(loss_years)},
            "conclusion": "distressed_or_loss_making", "note": "最近四个财年内出现归母净利润为负",
        })
        return "distressed", reasons

    volatility = evidence.revenue_volatility()
    drawdown = evidence.revenue_drawdown()
    cyclical_match = match_industry(industry)
    cyclical_industry = cyclical_match is not None
    if cyclical_industry and (
        (volatility is not None and volatility >= SELECTION_POLICY["revenue_volatility_cyclical"])
        or (drawdown is not None and drawdown >= SELECTION_POLICY["revenue_drawdown_cyclical"])
    ):
        reasons.append({
            "signal": "industry_plus_revenue_volatility",
            "observed": {"industry": industry, "revenue_growth_stdev": volatility,
                         "max_revenue_drawdown": drawdown, "cyclical_list": cyclical_match},
            "conclusion": "cyclical",
            "note": "行业线索命中版本化周期行业清单，且收入波动/回撤超过研究阈值；"
            "行业本身只是线索，需收入波动共同确认",
        })
        return "cyclical", reasons

    reasons.append({
        "signal": "default_non_financial",
        "observed": {"industry": industry, "top_segments": top_names,
                     "revenue_growth_stdev": volatility, "max_revenue_drawdown": drawdown,
                     "cyclical_industry_clue": cyclical_industry, "cyclical_list": cyclical_match},
        "conclusion": "non_financial", "note": "未命中金融、控股、困境或明显周期规则",
    })
    return "non_financial", reasons


def _indicators(evidence: BusinessEvidence) -> dict[str, Any]:
    return {
        "industry": evidence.industry_clue,
        "top_segments": [{"segment": s.segment, "revenue_share": s.revenue_share} for s in evidence.top_segments()],
        "revenue_growth_stdev": evidence.revenue_volatility(),
        "max_revenue_drawdown": evidence.revenue_drawdown(),
        "loss_years": list(evidence.loss_years(recent=4)),
        "annual_years_observed": len(evidence.annual),
    }


def _reject_unimplemented(family: str, evidence: BusinessEvidence, reasons: list[dict[str, Any]]) -> ApplicabilityDecision:
    spec = UNIMPLEMENTED_FAMILIES[family]
    return ApplicabilityDecision(
        status="family_not_implemented", family=family,
        primary_model=None, cross_check_model=None, reasons=tuple(reasons),
        rejected=(RejectedModel("equity_dcf_fcff", spec["reason_code"], spec["reason"]),
                  RejectedModel("equity_dividend_discount", spec["reason_code"], spec["reason"])),
        indicators=_indicators(evidence), evidence_id=evidence.evidence_id,
        evidence_version=evidence.version,
        applicable_model_category=spec["applicable_model_category"],
        required_evidence_to_implement=tuple(spec["required_evidence_to_implement"]),
    )


def _reject_other(primary: str) -> tuple[RejectedModel, ...]:
    rejected: list[RejectedModel] = []
    other = "equity_dividend_discount" if primary == "equity_dcf_fcff" else "equity_dcf_fcff"
    if other == "equity_dcf_fcff":
        rejected.append(RejectedModel(
            "equity_dcf_fcff", rc.MODEL_CROSS_CHECK_ONLY,
            "作为交叉检查模型：本标的资本开支较重或现金转化偏低，"
            "单年自由现金流受再投资节奏影响，不宜作为主模型"))
    else:
        rejected.append(RejectedModel(
            "equity_dividend_discount", rc.MODEL_CROSS_CHECK_ONLY,
            "作为交叉检查模型：本标的资本开支轻、现金转化高，"
            "分配路径主要由自由现金流决定，股息折现提供一致性检验"))
    return tuple(rejected)


@dataclass(frozen=True)
class SelectionMetrics:
    """选择主模型所需的经营指标（全部来自已核实数据，不含股价）。"""

    capex_intensity: float | None
    cash_conversion: float | None
    payout_latest: float | None
    payout_mean_3y: float | None
    dividend_years_observed: int
    dividend_stability_cv: float | None

    def to_dict(self) -> dict[str, object]:
        return {"capex_intensity": self.capex_intensity, "cash_conversion": self.cash_conversion,
                "payout_latest": self.payout_latest, "payout_mean_3y": self.payout_mean_3y,
                "dividend_years_observed": self.dividend_years_observed,
                "dividend_stability_cv": self.dividend_stability_cv}


def _missing_evidence() -> ApplicabilityDecision:
    return ApplicabilityDecision(
        status="insufficient_evidence", family="unknown",
        primary_model=None, cross_check_model=None,
        reasons=(
            {"signal": "business_evidence_missing", "observed": {},
             "conclusion": "cannot_decide",
             "note": "缺少结构化业务证据：无法判断现金流性质与分配基础，"
             "不按行业名称直接套用模型"},
        ),
        rejected=(), indicators={},
    )


def _bank_decision(evidence: BusinessEvidence, reasons: list[dict[str, Any]]) -> ApplicabilityDecision:
    return ApplicabilityDecision(
        status="selected", family="bank", primary_model="bank_dividend_discount",
        cross_check_model=None, reasons=tuple(reasons),
        rejected=(
            RejectedModel("equity_dcf_fcff", rc.MODEL_NOT_APPLICABLE_TO_BANK,
                          "银行不适用普通企业 FCFF：存款与同业负债是经营负债而非融资，"
                          "资本开支与营运资本口径也不成立"),
            RejectedModel("equity_dividend_discount", rc.MODEL_NOT_APPLICABLE_TO_BANK,
                          "普通企业股息折现缺少资本充足与资产质量约束，"
                          "银行必须走 bank_dividend_discount"),
        ),
        indicators=_indicators(evidence), evidence_id=evidence.evidence_id,
        evidence_version=evidence.version,
        applicable_model_category="银行专用股息折现（资本与资产质量约束）",
    )


def _metrics_missing(
    family: str, evidence: BusinessEvidence, reasons: list[dict[str, Any]],
) -> ApplicabilityDecision:
    reasons.append({
        "signal": "operating_metrics_missing", "observed": {},
        "conclusion": "cannot_choose_between_fcff_and_ddm",
        "note": "缺少资本开支强度/现金转化/派息等经营指标，无法在两条路线中选择主模型",
    })
    return ApplicabilityDecision(
        status="insufficient_evidence", family=family,
        primary_model=None, cross_check_model=None, reasons=tuple(reasons),
        rejected=(), indicators=_indicators(evidence),
        evidence_id=evidence.evidence_id, evidence_version=evidence.version,
    )


def decide(evidence: BusinessEvidence | None, metrics: SelectionMetrics | None) -> ApplicabilityDecision:
    """完整判定：企业族 → 是否可实现 → 主模型与交叉检查模型。"""
    if evidence is None:
        return _missing_evidence()

    family, reasons = classify_family(evidence)
    if family in UNIMPLEMENTED_FAMILIES:
        return _reject_unimplemented(family, evidence, reasons)

    if family == "bank":
        return _bank_decision(evidence, reasons)

    if metrics is None:
        return _metrics_missing(family, evidence, reasons)

    return _select_by_metrics(family, evidence, metrics, reasons)


def _select_by_metrics(
    family: str, evidence: BusinessEvidence, metrics: SelectionMetrics, reasons: list[dict[str, Any]],
) -> ApplicabilityDecision:
    capex_intensity = metrics.capex_intensity
    conversion = metrics.cash_conversion
    payout = metrics.payout_mean_3y if metrics.payout_mean_3y is not None else metrics.payout_latest

    policy = SELECTION_POLICY
    reasons.append({
        "signal": "capital_intensity_and_cash_conversion",
        "observed": {
            "capex_intensity": capex_intensity,
            "cash_conversion_fcff_over_profit": conversion,
            "payout_mean_3y": metrics.payout_mean_3y,
            "thresholds": {"fcff_capex_intensity_max": policy["fcff_capex_intensity_max"], "fcff_cash_conversion_min": policy["fcff_cash_conversion_min"],
                           "dividend_payout_min": policy["dividend_payout_min"]},
        },
        "conclusion": None,
        "note": "经营指标只用于在两条已实现路线之间排序，不改变价值计算本身",
    })

    if (capex_intensity is not None and conversion is not None
            and capex_intensity < policy["fcff_capex_intensity_max"]
            and conversion >= policy["fcff_cash_conversion_min"]):
        primary, cross = "equity_dcf_fcff", "equity_dividend_discount"
        reasons[-1] = {**reasons[-1], "conclusion": "fcff_primary",
                       "note": f"资本开支强度 {capex_intensity:.1%} < {policy['fcff_capex_intensity_max']:.0%}"
                       f" 且 FCFF/归母净利润 {conversion:.2f} ≥ {policy['fcff_cash_conversion_min']:.2f}："
                       "自由现金流本身就是可分配来源，用 FCFF 作主模型，股息折现作交叉检查"}
    elif payout is not None and payout >= policy["dividend_payout_min"]:
        primary, cross = "equity_dividend_discount", "equity_dcf_fcff"
        reasons[-1] = {**reasons[-1], "conclusion": "dividend_primary",
                       "note": f"三年平均派息率 {payout:.1%} ≥ {policy['dividend_payout_min']:.0%}，"
                       f"且资本开支强度 {capex_intensity if capex_intensity is None else round(capex_intensity, 4)}："
                       "股东回报主要由分配路径决定，用股息折现作主模型，FCFF 作交叉检查"}
    else:
        primary, cross = "equity_dcf_fcff", "equity_dividend_discount"
        reasons[-1] = {**reasons[-1], "conclusion": "fcff_primary_by_default",
                       "note": "资本开支轻或现金转化未知、派息率也不足：按经营现金流路线作主模型"}

    return ApplicabilityDecision(
        status="selected", family=family, primary_model=primary, cross_check_model=cross,
        reasons=tuple(reasons), rejected=_reject_other(primary),
        indicators={**_indicators(evidence), **metrics.to_dict()},
        evidence_id=evidence.evidence_id, evidence_version=evidence.version)


__all__ = [
    "ApplicabilityDecision", "AnnualPoint", "BusinessEvidence", "CyclicalListError",
    "DEFAULT_LIST_PATH", "EVIDENCE_SCHEMA_VERSION", "EvidenceError", "FAMILY_LABELS",
    "POLICY_VERSION", "RejectedModel", "SELECTION_POLICY", "Segment", "SelectionMetrics",
    "UNIMPLEMENTED_FAMILIES", "classify_family", "decide", "load_list", "match_industry",
]
