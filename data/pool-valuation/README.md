# 池成员估值批量快照

本目录保存“好公司池 + 收息池”非银行成员估值的固定批量输入快照。
当前快照 `qps-0acd8855ab05ca9e`：50 张表、约 15.19 MB（2026-11-28 用
`./update --refresh-balance 2025-12-31` 重抓该年报资产负债表后生成；旧快照
`qps-f140a9790e4015ea` 保留只读）。不修改好公司池快照、三池名单/账本、政策或估值代码。

## 目录

```
data/pool-valuation/
├── manifest.json                 # 当前快照指针
├── regression-30.json            # 30 只测试股：批量路径 vs 原快照路径
├── pool-member-valuation.json    # 第十批 221 家池成员估值结果（历史）
├── cyclical-rerun.json           # 第十一批：周期清单补全后的 221 + 30 重跑
├── live/                         # 第十一批：全市场行情前向快照（只追加）
│   ├── manifest.json             # 价格日期、行数、内容哈希
│   └── quotes-YYYY-MM-DD.json    # 每个价格日期一个不可变文件
├── snapshot-qps-f140a9790e4015ea/  # 旧快照（只读保留）
└── snapshot-qps-0acd8855ab05ca9e/  # 当前快照（2025-12-31 资产负债表已重抓）
    ├── manifest.json             # as_of、表级哈希、来源
    ├── balance-2015…2025.csv.gz  # 按报告期批量的合并资产负债表（2025 年报来自 refresh）
    ├── income-2016…2025.csv.gz   # 合并利润表
    ├── cashflow-2016…2025.csv.gz # 合并现金流量表
    ├── interim_income-2025-09-30.csv.gz / 2026-09-30.csv.gz
    ├── dividends-2021…2025.csv.gz + dividends-2023/24/25-09-30.csv.gz
    ├── shares.csv.gz             # 最近一期总股本（池内缺失逐只补齐）
    ├── price.csv.gz              # 全市场行情快照（逐行价格日期）
    ├── universe.csv.gz / industry.csv.gz
    └── *.meta.json               # 来源、口径、行数、内容哈希
```

## 口径

- 财务：东方财富 `RPT_F10_FINANCE_GBALANCE/GINCOME/GCASHFLOW`，按报告期批量；
  只保留政策实际使用的字段（见 `docs/archive/phase4j-field-mapping.md`）。
- 分红：好公司池快照的 2021–2025 中期/年度分红表，另补 2023–2025 三季报分红
  （政策派息率与 3 年分红覆盖窗口需要）。
- 行情：腾讯财经全市场行情快照；收盘前取上一交易日收盘，逐行记录价格日期。
- 总股本：东方财富 `RPT_F10_EH_EQUITY` 最近一期股本变动；池内 82 个缺失代码逐只补齐。
- 经营性科目已映射：合同负债、预收款项、预付款项、合同资产、应收款项融资，以及
  应付票据及应付账款/应付账款（`engine/valuation/batch.py` 的 `BALANCE_MAP`）；
  v2.0 修订 1 起不再用它们扣现金（可用现金＝期末现金及现金等价物 − 2% × 最近 12 个月营收），
  7 个科目仍保留在快照里可读。

## 回归与结果

- 30 只测试股：状态、等级、结论 **30/30 相同**；基准价值最大相对差 **0.0000%**。
- 池成员：221 家（好公司池 138 + 收息池 142，去重后 221）；银行不估值。
- 正式结论写入 `data/ledger/equity-conclusions.jsonl`（只追加）；已有记录不变。
- 第十一批周期清单补全：池成员结论改变 2 家（君正集团、扬农化工，候选/回避 → 无法判断）；
  30 只测试股 0 家改变；其余受影响但结论未变的公司见重跑报告。
  报告：`docs/archive/phase4k-cyclical-rerun.md`。

## 复现

```bash
./update                       # 财报季到期时刷新批量快照，切换本目录 manifest 的 current
./update --check               # 账本、行情、定时任务与监测自检
./ask --recompute <record_id>  # 用仓库内已提交快照逐条复算一条正式结论
```

30 只回归、221 家池成员估值与周期补全是一次性批次的固定结果（`regression-30.json`、
`pool-member-valuation.json`、`cyclical-rerun.json`；旧快照与旧账本不改），现在由
`tests/test_valuation.py` 守护，不再单独提供重跑命令。
