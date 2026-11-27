# 政策文件

| 文件 | 版本 | 状态 | 用途 |
|---|---|---|---|
| `equity-policy-v1.2.json` | `equity-policy-v1.2` | `approved` | **当前个股正式政策**：股东 2026-11-27 批准，验收通过即生效；两层价值（盈利能力价值 ＋ 按竞争优势期回落的增长价值）、买点线＝盈利能力价值＋50% 增长价值 |
| `bank-valuation-v2.2.json` | `bank-valuation-v2.2` | `approved` | **当前银行专用估值政策**：股东 2026-11-27 批准（修订 4）；银行池 11 家给候选买点/等待/回避并写银行正式账本 |
| `quality-pool-v1.2.json` | `quality-pool-v1.2` | `approved` | **当前好公司池正式规则**：股东决策③于 2026-11-13 批准；参数与 v1.2 草案逐项相同；下次复核 2027-11-13 |
| `income-pool-v1.json` | `income-pool-v1` | `approved` | **当前稳定收息池正式规则**：股东决策③于 2026-11-13 批准；参数与草案逐项相同；下次复核 2027-11-13 |
| `bank-pool-v1.json` | `bank-pool-v1` | `approved` | **当前银行池正式规则**：股东决策③于 2026-11-13 批准；参数与草案逐项相同；下次复核 2027-11-13 |
| `pool-monitoring-v1.json` | `pool-monitoring-v1` | `approved` | 红线监测与出池规则：决策⑤于 2026-11-17 批准 |
| `cyclical-industries-v1.json` | `cyclical-industries-v1` | 版本化清单 | 明显周期行业清单（申万口径）；命中行业只是线索，需收入波动共同确认 |

## v1.2 相对 v1.1 的修订（条目二～四）

| 条目 | 修订 |
|---|---|
| 条目二 | 价值拆两层：盈利能力价值＝正常化 NOPAT ÷ WACC；增长价值只在起始回报高于资金成本时才有，按竞争优势期 N 回落（好公司池 10 年、只在稳定收息池 5 年、池外 0 年）；正常化营收只往下调，不再把一年下滑外推 5 年；删除股息折现交叉检查与终值连续性护栏，现金流勾稽只展示；新增远期占比护栏（五年以后的价值占企业价值 ≥ 90% 即 partial） |
| 条目三 | 安全边际只打一层：买点线＝盈利能力价值 ＋ 50% × 增长价值；结论只按现价与买点线、乐观价值比较（候选买点 / 等待 / 回避 / 无法判断） |
| 条目四 | 敏感度改为资金成本 ±1pp 与竞争优势期 ±5 年 |
| 二～四 | 三档改为：悲观＝盈利能力价值、基准＝合理价、乐观＝起始增速 +2pp（封顶 10%）且 N＋5 年 |

被替换的 v1.1 规则（FCFF 5 年显式期＋终值、股息折现路线、A/B 级安全边际 25%/40%）代码已删除；v1.1 旧账本记录保留但不再复算（只读）。

## 规则

- 每个参数都带 `basis`（理由）或 `source`（来源），由 `engine/valuation/policy.py` 校验；
- 代码只按路径取参数，不另设业务数字；
- 个股政策只接受 `status=approved`、`approved=true`；草案文件不得自我批准；
- 本政策只用于个股正式结论；银行走银行专用估值，指数与 ETF 不做。

结论账本：`data/ledger/equity-conclusions.jsonl`。批准日期 2026-11-27，复核 2027-05-31；
任何规则修改须重新批准。


## 好公司池政策（`quality-pool-v1-draft`）

- 只用于好公司池的试运行报告与入池账本（`./update --annual` 重跑），不进入个股 CLI；
- 每个参数带 `basis` / `source`；`approved` 必须为 `false`，测试拒绝自我批准；
- 缺数据规则：全市场不可得 → 未检验；个别公司缺字段 → 待定；缺年报 → 不通过；
- 修改任何阈值须经股东批准（决策③），本版不因入池数量调整阈值。


## 好公司池 v1.1（`quality-pool-v1.1-draft`）

- 阈值与 v1 逐项相同；只把三项治理条件从「未检验」改为可检验，并新增
  `audit_nonstandard_years_max=0`、`penalty_count_max=0`（都是原规则的等价表述，没有放宽或收紧）；
- 治理数据只对 252 家候选逐家查；取不到的公司记待定，不用推断或替代口径；
- 第四批快照仍用 v1 政策复核；第五批新快照用 v1.1。


## 三套池规则批准（2026-11-13，决策③）

- 批准文件：`quality-pool-v1.2.json`、`income-pool-v1.json`、`bank-pool-v1.json`；`status=approved`、`approved=true`。
- 参数与各自草案逐项相同（测试 `test_approved_policy_matches_draft_and_has_approval_record` 比对 `parameters`/`groups`/`sensitivity`/`scope`）。
- 批准记录在文件 `approval` 块：决策③、2026-11-13、依据、已知缺口（未经独立审查）、补救（每年复盘）、下次复核 2027-11-13。
- 草案文件保留，不删除；用 approved 规则重跑三池并各追加一条账本，名单与草案运行逐家相同。
- 年度重跑：`./update --annual`（先 `./update --annual --dry-run` 查看步骤）。
- 银行估值：决策③-4 不启用；`bank-check-v1-draft` 保持 draft，文件中注明“不启用”。
