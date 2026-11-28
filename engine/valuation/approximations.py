"""近似项：把会计口径差异逐项列出。

已量化、方向为「使价值变低」的近似项直接从三档价值扣减（条目五第 2 条）；
只有无法量化的近似项才参与等级判定。
"""

from __future__ import annotations

from typing import Any

from engine.valuation.company import CompanyInputs
from engine.valuation.policy import EquityPolicy


def _non_cash_item(inputs: CompanyInputs) -> tuple[dict[str, Any], bool]:
    shares = inputs.shares
    if inputs.non_cash_equivalents is None:
        return {
            'name': 'non_cash_equivalents', 'label': '非现金等价物货币资金（多为定期存款）',
            'direction': 'disclose_only', 'quantified': False, 'impact_per_share': None,
            'note': '缺货币资金或期末现金及现金等价物，无法估算；只披露，不计入等级',
        }, True
    return {
        'name': 'non_cash_equivalents', 'label': '非现金等价物货币资金（多为定期存款）',
        'direction': 'disclose_only', 'quantified': True,
        'estimated_amount': inputs.non_cash_equivalents,
        'impact_per_share': inputs.non_cash_equivalents / shares,
        'note': '估算 = 货币资金 − 期末现金及现金等价物余额（END_CCE）；已从可抵扣现金中扣除（保守），但该项只会让价值变高，故只披露、不计入等级',
    }, False


def _minority_item(inputs: CompanyInputs, base_value: float | None) -> tuple[dict[str, Any], bool]:
    shares = inputs.shares
    minority_profit = inputs.minority_profit
    if base_value is None or inputs.net_profit_parent in (None, 0) or inputs.net_profit_parent <= 0:
        return {
            'name': 'minority_interest', 'label': '少数股东权益（同市盈率定价）', 'direction': 'counted',
            'quantified': False, 'impact_per_share': None,
            'note': '缺少正归母净利润或基准价值，无法计算同市盈率隐含值；计入等级前必须量化',
        }, True
    equity_before_minority = base_value * shares + inputs.minority_equity
    multiple = equity_before_minority / inputs.net_profit_parent
    implied = (minority_profit or 0.0) * multiple
    diff = implied - inputs.minority_equity
    counted = diff > 0
    return {
        'name': 'minority_interest', 'label': '少数股东权益（同市盈率定价）',
        'direction': 'counted' if counted else 'disclose_only', 'quantified': True,
        'minority_profit_share': minority_profit / inputs.net_profit if minority_profit is not None and inputs.net_profit not in (None, 0) else None,
        'book_value': inputs.minority_equity, 'implied_value': implied, 'difference': diff,
        'impact_per_share': abs(diff) / shares,
        'note': '隐含值高于账面：差额从三档价值扣减（使价值变低）' if counted else '隐含值不高于账面：只披露，不扣减',
    }, False


def _subsidiary_item(
    policy: EquityPolicy, inputs: CompanyInputs, base_value: float | None, bridge: Any | None,
) -> tuple[dict[str, Any] | None, bool]:
    subsidiary_node = policy.node('quality.financial_subsidiary')
    subsidiary_threshold = float(subsidiary_node['approximation_if_above'])
    loans = inputs.loan_advance
    deposits = inputs.accept_deposit_interbank
    assets = inputs.total_assets
    ratio = (loans + deposits) / assets if loans is not None and deposits is not None and (assets not in (None, 0)) and (assets > 0) else None
    if ratio is None or ratio <= subsidiary_threshold:
        return None, False
    gap = bridge.reconciliation_gap if bridge is not None else None
    fcff = bridge.fcff if bridge is not None else None
    if gap is None or fcff in (None, 0) or fcff <= 0 or (base_value is None):
        return {
            'name': 'financial_subsidiary', 'label': '金融子公司（现金流口径近似）', 'direction': 'counted',
            'quantified': False, 'impact_per_share': None,
            'note': f'发放贷款及垫款 + 吸收存款及同业存放占总资产 {ratio:.1%}，但缺少可用的勾稽差额或正 FCFF，无法量化',
        }, True
    relative = abs(gap) / abs(fcff)
    impact = relative * base_value
    return {
        'name': 'financial_subsidiary', 'label': '金融子公司（现金流口径近似）', 'direction': 'counted',
        'quantified': True, 'asset_share': ratio, 'bridge_gap': gap, 'fcff': fcff,
        'impact_per_share': impact,
        'note': '影响 = |FCFF 与经营现金流勾稽差额| / |FCFF| × 基准每股价值；差额是金融子公司现金流混入合并现金流的信号',
    }, False


def _negative_minority_item(inputs: CompanyInputs) -> dict[str, Any] | None:
    if inputs.minority_equity >= 0:
        return None
    return {
        'name': 'negative_minority_equity', 'label': '少数股东权益为负', 'direction': 'counted',
        'quantified': True, 'reported_value': inputs.minority_equity,
        'impact_per_share': abs(inputs.minority_equity) / inputs.shares,
        'note': '子公司累计亏损超过少数股东投入；桥接按 0 处理，差额计入近似影响',
    }


def approximations(
    policy: EquityPolicy, *, inputs: CompanyInputs, base_value: float | None,
    bridge: Any | None,
) -> dict[str, Any]:
    """近似项清单：可量化且使价值变低的项目汇总成扣减额，只把无法量化的项目留给等级。"""
    items: list[dict[str, Any]] = []
    unquantified_counted: list[str] = []
    unquantified_disclosed: list[str] = []
    non_cash, non_cash_unquantified = _non_cash_item(inputs)
    items.append(non_cash)
    if non_cash_unquantified:
        unquantified_disclosed.append('non_cash_equivalents')
    if inputs.minority_equity != 0 or (inputs.minority_profit or 0) != 0:
        minority, minority_unquantified = _minority_item(inputs, base_value)
        items.append(minority)
        if minority_unquantified:
            unquantified_counted.append('minority_interest')
    subsidiary, subsidiary_unquantified = _subsidiary_item(policy, inputs, base_value, bridge)
    if subsidiary is not None:
        items.append(subsidiary)
        if subsidiary_unquantified:
            unquantified_counted.append('financial_subsidiary')
    negative = _negative_minority_item(inputs)
    if negative is not None:
        items.append(negative)
    counted = [item for item in items if item['direction'] == 'counted' and item['quantified']]
    disclosed = [item for item in items if item['direction'] == 'disclose_only' and item['quantified']]
    counted_total = sum((item['impact_per_share'] for item in counted)) if counted else 0.0
    disclosed_total = sum((item['impact_per_share'] for item in disclosed)) if disclosed else 0.0
    return {
        'items': items, 'counted_count': len(counted), 'disclosed_count': len(disclosed),
        'counted_total_per_share': counted_total, 'disclosed_total_per_share': disclosed_total,
        'unquantified': unquantified_counted, 'unquantified_disclosed': unquantified_disclosed,
        'note': (
            '已量化、方向为使价值变低的近似项合计 '
            f'{counted_total:,.2f} 元/股：直接从三档价值扣减，不参与等级；'
            '存在无法量化的计入项时按政策不能给 A/B 级'
        ),
    }


def deduct_from_values(values: dict[str, float], result: dict[str, Any]) -> dict[str, float]:
    """把已量化的近似项扣减额从三档价值里扣掉；没有扣减额时原样返回。"""
    deduction = float(result.get('counted_total_per_share') or 0.0)
    if deduction <= 0:
        return dict(values)
    return {key: float(value) - deduction for key, value in values.items()}


__all__ = ["approximations", "deduct_from_values"]
