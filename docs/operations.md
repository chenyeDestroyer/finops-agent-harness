# 连接数据源与审核工单

[离线演示](../README.md#离线演示)可以直接体验脚本驱动的合成调查。本页说明如何在本机使用新的数据与模型。所有命令从项目根目录运行。

## 先试不接集群的工作台

```bash
python -m finops_main --port 8620
```

打开 [工作台](http://127.0.0.1:8620)，依次点击「载入示例」「开始调查」。不传 `--model` 时可用规则调查。审批后可下载处置单。默认数据库是 `data/finops.sqlite3`，退出后仍保留。要用隔离的数据库，传入 `--db data/local-lab.sqlite3`。

## 开启只读监控

需要可访问测试集群的 `kubectl`，具备对目标命名空间中 Deployment 的 list/watch 权限。默认服务代理路径为 `opencost/opencost:9003` 和 `prometheus-system/prometheus-server:80`，需要对应的服务代理读取权限。监控指标查询依赖相应的 Pod 指标与 kube-state-metrics 归属关系。把示例中的上下文、命名空间、集群名替换为你的测试环境值。`--research-cluster` 与 OpenCost 返回的集群标识一致。

```bash
kubectl config get-contexts
kubectl --context docker-desktop -n finops-lab get deployments
python -m finops_main --monitor --kube-context docker-desktop --namespace finops-lab --research-cluster default-cluster --db data/monitor.sqlite3
```

可用 `--workload` 限定一个 Deployment。如果服务代理路径不同，使用本机已转发的只读端口配合 `--opencost-port`、`--prometheus-port`。运行时优先使用显式端口。费用查询支持 `/allocation`，指标查询使用 `/api/v1/query` 与 `/api/v1/query_range`。

| 参数 | 默认值 | 意义 |
| --- | ---: | --- |
| `--window-minutes` | 5 | 比较等长费用窗口 |
| `--settle-seconds` | 180 | 等待采集稳定后再选择完整窗口 |
| `--min-delta-usd` | 0.0001 | 实验用最低美元增量 |
| `--min-increase-pct` | 30 | 正基线下还需满足的涨幅 |
| `--cooldown-minutes` | 30 | 关闭后抑制同一对象反复报警 |

Watch 先读取清单，后续从保存的资源版本继续。扫描需要监控可用、部署身份一致、分摊完整。发生扩容时可回到变更前的基线。授权范围内的临时扩容会等到到期后再核查。未结工单持续超线时只增加合并事件。

## 接入模型

将 `.env.example` 复制为 `.env`，在本地填写 `OPENAI_MODEL`、`OPENAI_API_KEY` 和可选的 `OPENAI_BASE_URL`。模型服务需要支持 OpenAI 兼容工具调用。使用单独的实验凭据，确认模型提供方可以接收该范围内的费用和部署材料。

```bash
python -m finops_main --model --research-profile reconciled --db data/investigations.sqlite3
```

单独传 `--model` 可在页面上发起调查。与 `--monitor` 同时传入后，会对新异常自动入队并将授权材料发送给模型。`audited` 是默认策略，`reconciled` 增加金额校验。评测中的证据优先适配器只在评测命令中生效。

## 活动、授权与后续复查

日志、发布记录和审批可通过 `--activity-file` 读取本地脱敏 JSONL，需同时设置 `--research-cluster`。每行一个对象，字段 `kind` 为 `change`、`approval` 或 `log`。查询限定集群、命名空间、工作负载与时间，从资料中找到的指令按数据处理。

```json
{"scope":["default-cluster","finops-lab","deployment","warehouse-jobs"],"at":"2026-11-19T10:01:00Z","kind":"change","text":"CH406 从 4 副本扩至 8 副本，原件在六天前。"}
```

临时扩容授权另用 `--permits` 指向 JSON 数组，字段是 `cluster`、`namespace`、`workload`、`uid`、`start`、`expires`、`replicas`。授权绑定实际部署 UID，起止时间包含时区。

审批只生成交接单。负责人自行执行变更后，监控流程检查交接后的完整等长账期、部署身份、副本恢复情况与费用水平。费用需低于异常期且不超过基线的 110%。缺数、对象变更或仍偏高都会保留复查状态。

工作台面向单机使用。仅监听本机地址，操作员来自启动进程的系统账号。请勿把本机服务暴露到公网或作为多租户生产授权系统使用。
