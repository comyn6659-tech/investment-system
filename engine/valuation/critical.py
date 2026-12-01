"""临界标注：敏感度使结论变一档，或现价离分界线不到 5% 时标「临界」。

个股按敏感度重算与买点线/乐观价值距离；银行只按分位距 20 / 80 的百分点（修订 1：
PB-ROE 理论价退出结论，不再按现价距理论价标临界）。临界只标注、不改结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CONCLUSION_LABELS = {
    "candidate_buy_point": "候选买点",
    "wait": "等待",
    "avoid": "回避",
    "undetermined": "无法判断",
}
SENSITIVITY_LABELS = {
    "discount_rate": "资金成本",
    "competitive_years": "竞争优势期",
}


def sensitivity_label(variable: str, delta: float) -> str:
    """敏感度档位的中文读法：资金成本 ±1pp、竞争优势期 ±5 年。"""
    name = SENSITIVITY_LABELS.get(str(variable), "参数")
    sign = "+" if delta > 0 else "−"
    if variable == "discount_rate":
        return f"{name} {sign}{abs(delta) * 100:.0f}pp"
    return f"{name} {sign}{abs(delta):.0f} 年"


def near_line(price: float | None, line: float | None, name: str, threshold: float) -> str | None:
    """现价离分界线不到阈值时返回「距买点线 −1.1%」；否则 None。"""
    if price is None or line in (None, 0):
        return None
    distance = float(price) / float(line) - 1.0
    if abs(distance) >= threshold:
        return None
    return f"距{name} {distance:+.1%}"


@dataclass(frozen=True)
class Critical:
    """一张卡片的临界标注：flips 是让结论变档的敏感度项，near 是离分界线过近的项。"""

    flips: tuple[str, ...] = ()
    near: tuple[str, ...] = ()
    threshold: float = 0.05

    @property
    def is_critical(self) -> bool:
        return bool(self.flips or self.near)

    def items(self) -> tuple[str, ...]:
        return (*self.flips, *self.near)

    def line(self) -> str | None:
        """卡片「临界：…」一行；不临界时为 None。"""
        if not self.is_critical:
            return None
        return "临界：" + "；".join(self.items())

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_critical": self.is_critical,
            "flips": list(self.flips),
            "near": list(self.near),
            "items": list(self.items()),
            "threshold": self.threshold,
        }


def evaluate(
    *, base_conclusion: str, price: float | None, buy_line: float | None,
    optimistic_value: float | None, outcomes: list[dict[str, Any]], threshold: float,
    extra_flips: tuple[str, ...] = (),
) -> Critical:
    """按敏感度重算后的结论与分界线距离判断是否临界。

    outcomes 每项：{"variable", "delta", "conclusion"}；顺序决定 flips 的书写顺序。
    `extra_flips` 是敏感度以外的临界项（例如要偿还经营占用时结论变档），排在最前。
    """
    if base_conclusion not in ("candidate_buy_point", "wait", "avoid"):
        return Critical(threshold=threshold)
    flips: list[str] = list(extra_flips)
    for outcome in outcomes:
        changed = outcome.get("conclusion")
        if changed and changed != base_conclusion and changed in CONCLUSION_LABELS:
            flips.append(
                f"{sensitivity_label(outcome['variable'], outcome['delta'])} → "
                f"{CONCLUSION_LABELS[changed]}"
            )
    near: list[str] = []
    for name, line in (("买点线", buy_line), ("乐观价值", optimistic_value)):
        text = near_line(price, line, name, threshold)
        if text:
            near.append(text)
    return Critical(flips=tuple(flips), near=tuple(near), threshold=threshold)


__all__ = [
    "CONCLUSION_LABELS",
    "Critical",
    "evaluate",
    "near_line",
    "sensitivity_label",
]
