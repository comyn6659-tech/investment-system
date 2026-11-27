"""引擎版本与政策版本。

版本号必须随契约或政策变化而递增；结果里记录这些版本以便审计与重放。
"""

from __future__ import annotations

# 代码版本：契约结构或判定逻辑任何语义变化都要升版本
CODE_VERSION = "phase4-1.0.0"

# 政策版本：投资政策（范围、模型适用性、门槛）变化才升版本。
# 2026-11-12 股东决策②批准 equity-policy-v1.1；2026-11-27 股东批准 v1.2（两层价值）后使用该标识。
POLICY_VERSION = "equity-policy-v1.2"

# 模型版本：默认给未批准/研究路径；个股政策正式结果在 pipeline 中改用 VALIDATED_MODEL_VERSION

# 结果契约版本

# 快照契约版本
SNAPSHOT_SCHEMA_VERSION = "snapshot/1"

# 身份注册表契约版本
