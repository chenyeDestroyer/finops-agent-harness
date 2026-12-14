# 评测方法与结果

[返回项目](../../README.md) · [75 张合成工单](../../docs/cases.md) · [首测设计](suite75_protocol.md) · [同题回归方案](suite75_followup.md)

## 工单怎样算通过

以 `archive-03` 为例，变更号相同，执行日却晚于批件一天。该题应要求补证。只猜中“补证”也会失分，系统还要查到要求的原件，给出有效引用和正确的两期金额，并通过模拟审批。评分程序重开 SQLite，检查交接单是否与本次调查一致。

- [材料生成](suite75.py)使用 36 张既有工单和 39 张新增工单。另有 12 张开发工单。程序单独核对任务标识和新增标注。
- [评分器](suite75_score.py)联合核查状态、类别、证据、隔离、交接和指定账单行。未交接、超时、预算耗尽均保留在分母内。金额校验只覆盖指定分量。
- 历史实验使用真实模型、合成材料和本地 SQLite。审批由程序执行。实验到交接为止，集群中实际变更和后续费用回落另行验证。

## 75 单实验

固定 MiniMax-M3、温度 1、关闭思考，单次生成上限 850 Token。两种首测策略使用相同题面、工具预算和评分器，每题轮换先后顺序，每组每题只计首次结果。复测使用同一批题，三组共 225 次调查，独立工单数仍为 75。

| 策略 | 严格通过 | 去掉金额要求 | 错误确认 | 平均 Token | 延迟 P95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 现有策略 audited | 40/75 | 59/75 | 3 | 15,008.51 | 41.17 s |
| 加入对账 reconciled | 54/75 | 54/75 | 11 | 13,769.85 | 41.81 s |
| 证据优先 · 同题回归 | 68/75 | 68/75 | 3 | 15,068.96 | 41.56 s |

首测中，19 张旧策略工单只因金额行失分。加入对账后这类失分归零，但错误确认增加，包括应补证却给出肯定结论、确认了错误类别两种情况。默认策略仍保留 audited。

看过部分失败后，在[评测适配器](suite75_policy.py)中调整输出顺序和阈值比较。回归组通过 35/36 张旧题、33/39 张新增题。存储迁移仅通过 2/6。一次超时计失败，平均 Token 按用量完整的 74 张计算。90.67% 是同题复测结果。要判断泛化能力，需要新增未参与调优的独立样本。

## 架构选型

[实验代码](architecture_eval.py) · [策略实现](architecture_policy.py) · [任务定义](architecture_cases.py)

该组单独使用 deepseek-flash、温度 0，共 12 张合成工单。主实验每组各跑两轮，补测把判定条件写清，每组各跑一轮。两次实验与上面的 75 单评分口径不同。

| 方案 | 主实验通过 | 明确条件的补测 |
| --- | ---: | ---: |
| 固定工作流 | 16/24 | 10/12 |
| 单 Agent | 19/24 | 9/12 |
| 多 Agent | 16/24 | 7/12 |

跨期取证需要顺着索引找到新日期，单 Agent 适合根据回执决定查询范围。条件已知的任务可由固定流程完成。小样本下排名会随题目条件改变。

## 本地验证

先按[安装说明](../../README.md#离线演示)创建环境。在仓库根目录执行下面的命令，无需密钥。最后两条只打印运行计划。

```bash
python -m unittest discover -s learning_eval/finops -t . -p "test*.py" -q
python -m learning_eval.finops.suite75_reference
python -m learning_eval.finops.catalog --check
python -m learning_eval.finops.suite75_run --batch 2
python -m learning_eval.finops.suite75_review --batch 2
```

本仓库公开题库、参考计算、实验汇总和生成报告的代码。离线命令可核验题面与评分逻辑。历史模型会话、运行数据库和实验原始记录未随仓库分发。

## 可选的真实模型复测

以下命令会向 MiniMax 发送合成工单并产生 API 费用。确认可使用该服务并在进程环境变量中设置 `MINIMAX_API_KEY` 后再运行。批次号须与本地已有实验区分，保持所有步骤的批次号一致。生成的报告位于 `learning_eval/reports/`，默认不纳入版本控制。

```bash
python -m learning_eval.finops.suite75_run --batch 2 --live
python -m learning_eval.finops.suite75_audit --batch 2
python -m learning_eval.finops.suite75_review --batch 2 --live
python -m learning_eval.finops.suite75_review --batch 2 --audit
python -m learning_eval.finops.suite75_report --batch 2 --review
python -m learning_eval.finops.suite75_book --batch 2
python -m learning_eval.finops.suite75_verify --batch 2
```

每次调用可能得到不同答案。先检查本次的错误确认、缺失证据与超时，再比较通过率。
