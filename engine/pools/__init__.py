"""三池共用实现：好公司池、稳定收息池、银行池走同一个筛选器。

规则文件决定池别与指标集；快照读写、账本追加与复查也各只有一份实现。
"""

from engine.pools.policy import load_policy
from engine.pools.screener import evaluate_company, evaluate_pool
from engine.pools.snapshot import load_snapshot_dir
from engine.pools.tables import read_table

__all__ = [
    "evaluate_company",
    "evaluate_pool",
    "load_policy",
    "load_snapshot_dir",
    "read_table",
]
