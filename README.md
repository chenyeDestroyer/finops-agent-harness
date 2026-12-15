# FinOps Agent Harness

**Kubernetes 云成本异常调查工作台** · [运行演示](#离线演示) · [调查流程](#从告警到费用复查) · [75 张合成工单](docs/cases.md) · [评测方法与结果](learning_eval/finops/README.md) · [接入集群](docs/operations.md)

我在这组实验里最想追问的是，**为什么多通过了 14 张工单，我却没把新策略设成默认？** 加入对账后，75 张合成工单中，严格通过从 40 张增到 54 张，错误确认也从 3 次增加到 11 次。对审核人来说，把需要补证的单子放过去，代价可能更高。

[看评分器如何判错](learning_eval/finops/suite75_score.py) · [对照首测和同题回归](learning_eval/finops/README.md) · [看调查中断后怎样接手](learning_eval/finops/suite75_takeover.py)

一个服务的费用从 **80 美元涨到 115 美元**，副本从 4 个增到 8 个。这笔支出属于计划内扩容吗？

调查员先查当天的变更，发现审批被归档。昨天的记录只有索引，指向六天前的原件。Agent 据此调整查询日期，核对变更号、执行日、副本数和预算。审批允许多花 39 美元，实际增加 35 美元。工作台把原件、查询参数和判定一起交给审核人。

![跨期扩容工单，含两期成本、费用增量、批准依据和原始证据](docs/investigation.png)

## 离线演示

需要 Python 3.11、Git。仓库自带静态工作台。安装依赖后，演示无需模型密钥、Docker 或集群。

```bash
git clone https://github.com/chenyeDestroyer/finops-agent-harness.git
cd finops-agent-harness
python -m venv .venv
```

在 Windows PowerShell 中激活环境。

```powershell
.\.venv\Scripts\Activate.ps1
```

在 macOS 或 Linux 中使用 `source .venv/bin/activate`。接着运行下面两行。

```bash
python -m pip install -r requirements.txt
python -m learning_eval.finops.demo
```

打开 [127.0.0.1:8620](http://127.0.0.1:8620)，先展开审批原件，再查看执行轨迹中第 2、3 轮的 `days_back`。点击**批准生成处置单**可下载交接记录。退出服务后临时数据库自动清理。

**离线演示用脚本扮演模型。** 脚本读取合成审批索引，选择原件所在的日期。工具查询、引用检查、SQLite 写入和人工审批都由应用执行。要看模型自行规划，请按[接入说明](docs/operations.md)启用 `--model`。用 `Ctrl+C` 停止后可以换一个案例。

| 案例 | 要查的问题 | 运行命令 |
| --- | --- | --- |
| 跨期审批 · `archive-02` | 六天前的批件能否覆盖本次扩容？ | `python -m learning_eval.finops.demo` |
| 日期冲突 · `archive-03` | 编号匹配，执行日期差一天，能否确认？ | `python -m learning_eval.finops.demo --case archive-03` |
| 内存费率 · `rate-05` | 内存费用增加 41 美元，单价也变了吗？ | `python -m learning_eval.finops.demo --case rate-05` |

## 从告警到费用复查

```mermaid
flowchart TD
    W["Kubernetes Watch"] --> D["部署变更记录"]
    P["Prometheus"] --> O["OpenCost 分摊"]
    D --> R["规则检测 · 完整账期 / 增幅 / 冷却"]
    O --> R
    R --> Q["工单与持久化任务队列"]
    Q --> A["单 Agent · 选择下一步"]
    A -->|请求证据| H["Harness · 授权 / 去重 / 并发 / 预算"]
    H --> T["只读查询 · 费用 / 指标 / 变更 / 审批 / 日志"]
    T -->|带编号的回执| A
    A -->|提交判断或补证请求| V["引用与业务校验"]
    V --> U["人工复核与交接"]
    U --> F["监控工单 · 后续完整账期复查"]
```

| 工程问题 | 实现 | 源码 |
| --- | --- | --- |
| 同一异常反复告警 | Watch 保存部署变化，定时扫描等长账期。合并持续异常，工单与任务同事务写入 | [监控器](companion_harness/finops/monitor/engine.py) |
| 调查顺序事先未知 | ReAct 式单 Agent 依据工具结果选择下一步。相对当前工单最多回看 28 天，同轮最多 4 个只读请求 | [执行循环](companion_harness/finops/research_runtime.py) · [工具](companion_harness/finops/fieldwork.py) |
| 长轨迹占用上下文 | 分层保存事实与近期回执，按需回读。限制 9 轮模型请求和 18 次工具回执 | [上下文与预算](companion_harness/finops/research_memory.py) |
| 工作者中断、重复审批 | SQLite 检查点、租约接管、执行令牌、工单版本和幂等交接 | [任务队列](companion_harness/finops/research_jobs.py) · [交接事务](companion_harness/finops/store.py) |
| 模型报错金额或引用 | 检查原件是否真实读过，可选对账模式检查指定费用分量和两期金额 | [金额核验](companion_harness/finops/research_reconcile.py) |

## 评测结果

固定 **MiniMax-M3**，使用 13 类、75 张合成工单。分类、关键证据、引用、两期金额、模拟审批后的数据库交接记录都满足要求才算通过。通过率按工单计算。

| 实验 | 严格通过 | 错误确认 | 平均 Token / 单 |
| --- | ---: | ---: | ---: |
| 首测 · 现有策略 | 40/75（53.33%） | 3 | 15,009 |
| 首测 · 加入对账 | 54/75（72.00%） | 11 | 13,770 |
| 观察失败后的同题回归 · 证据优先 | 68/75（90.67%） | 3 | 15,069 |

**对账组的通过率上升，错误确认也从 3 次增到 11 次。** 例如 `unit-01` 算出每单费用涨幅为 14.991667%，模型却判为达到 15%。回归实验把大小比较交给程序，并让模型先写引用和依据，最后提交分类。

同题回归包含 36 张旧场景和 39 张新增挑战，分别通过 35 张和 33 张。复测使用了已知的失败反馈，仍需独立评测。1 次模型超时按失败计，平均 Token 只统计用量完整的 74 单。复测中存储迁移只过了 2/6，见相似卷号误判 · `volume-02`。证据优先策略仅用于实验。

## 为什么选单 Agent

在另一组 [12 张工单的架构对照](learning_eval/finops/README.md#架构选型)里，固定流程、单 Agent、多 Agent 分别通过 16/24、19/24、16/24。把判定条件写清后，固定流程在补测中领先。因此，系统用规则判断是否超线、校验引用和执行交接，把需要根据线索改变查询顺序的调查交给模型。

## 运行与验证

- [接入 OpenCost、Prometheus 和 Kubernetes Watch](docs/operations.md) · [审批与复查 API](companion_harness/finops/api.py)
- [合成案例与参考计算](docs/cases.md) · [评分器](learning_eval/finops/suite75_score.py) · [评测复现](learning_eval/finops/README.md)

```bash
python -m unittest discover -s learning_eval/finops -t . -p "test*.py" -q
python -m learning_eval.finops.suite75_reference
python -m learning_eval.finops.catalog --check
```

后端使用 Python、FastAPI、LangChain 工具接口和 SQLite。工作台使用原生 JavaScript 和 CSS。服务绑定本机，模型只能读证据。审批由操作员完成，资源变更由负责人在工作台外执行。审批记录与日志支持脱敏导入。公开版包含合成材料、评分程序与汇总数据，原始会话和运行数据库保留在本地。
