# 大修第二批（下）第①步：估值 + 账本合并（DELIVERY）

日期：2026-11-23　施工单：`设计文件/施工单与验收/batch10b-consolidate.md` §5①
本步只重组不改规则；所有业务输出与开工前（ee8c828）逐字节一致。替换即同批删除旧代码，无兼容层、无备份。

## 做法

把 7 组旧模块合并成两个包，同一件事只留一份实现：

| 新包 | 新模块（行数） | 旧来源（行数） |
|---|---|---|
| `engine/valuation` | model 561、inputs 810、evidence 556、grading 330、conclusion 233、pipeline 598、batch 367、bank 464、policy 199、reason_codes 102、freshness 87、errors 45（保留） | valuation/fcff+ddm+discounting 871、policy 3,904（equity/valuation/grading/trial/conclusion/reason_codes/freshness）、evidence 867、pool_valuation 499、bank 估值 4 文件 560 |
| `engine/ledger` | conclusions 323、paths 56、trace 152、recompute 323、`__init__` 45 | policy/conclusion_ledger 353、repro 624、ledger_paths 62 |

- 旧 26 个代码文件全部删除（`engine/policy/`、`engine/evidence/`、`engine/pool_valuation/`、`engine/repro/`、`engine/ledger_paths.py`、`engine/bank/{conclusion,inputs,history,valuation_v2}.py`、`engine/valuation/{fcff,ddm,discounting}.py`），并清掉 8 个历史空目录。
- 只改调用方 import（20 个文件）与 1 处测试内的源码路径断言；无逻辑改动。删除的两处零引用死代码：`candidate_multiple_table`、旧 `__all__` 中两个不存在的名字。

## 行数（wc -l 物理行）

| 范围 | 开工前 | 本步后 | 变化 |
|---|---:|---:|---:|
| 本步合并范围合计 | 7,341 | 5,206 | **−2,135（−29%）** |
| `engine` 全量 | 23,116 | **20,981** | −2,135（−9.2%） |
| `tools` | 4,794 | 4,794 | 0（第②步处理） |
| `tests` | 7,970 | 7,972 | +2（仅 import 行） |

参考上限：valuation ≤3,000、ledger ≤600。实际 valuation 4,353、ledger 899，比参考上限多 1,652 行。差额来自“每项政策计算只留一份”后仍必须保留的部分：三情景与近似项（R4）、敏感性网格、政策校验、复算与追溯。继续压只能删披露计算或改输出，按施工单 §1 先报告差距，不凑数。全批 ≤12,000 行仍需第②③步在各自参考上限之外再压缩约 1,600 行。

## 验收（全部通过）

- 232 家三池成员卡片全文、三档价值/买点线/结论逐字节一致；68 题问答、14 个常用问题逐字节一致。
- 页面 overview/pools/status/indices 四个接口 JSON 逐字节一致；池页 4 行未变。
- 三池用已提交快照离线重跑（quality/income/bank，`--dry-run --no-ledger`）名单与逐条判定一致（报告仅 `generated_at` 不同）。
- 最近一次红线扫描（2026-11-17，232/232）按存储证据离线重放，逐家状态全部一致。
- 8 个账本、8 份已批准规则文件逐字节不变；`data/` 文件哈希不变；测试未写入真实账本。
- `./ask` 银行/指数/ETF/买点 4 类命令输出一致；`./update --check` 无问题。
- 测试 424 passed（171.7 秒），步骤③再按新结构重写并压到 ≤60 秒。

## 复现

基线工具在仓库外：`/tmp/batch10b/{capture.py,compare.py}`。验收命令：
`.venv/bin/python /tmp/batch10b/capture.py "$PWD" /tmp/batch10b/after1b` 后运行 `compare.py /tmp/batch10b/before /tmp/batch10b/after1b`（输出 `ALL FROZEN OUTPUTS IDENTICAL`）。

## 下一步

第②步（三池合并 + 年度重跑）等验收通过后开始。
