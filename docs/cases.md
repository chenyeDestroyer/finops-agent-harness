# 75 张合成工单 · 13 类调查任务

每张工单附独立的参考计算与预期判断。unknown 表示需要补证。这里不包含模型回复或本机运行数据。

## 同期 CPU 费用

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| season-02 | cpu 分摊 65 → 100 USD。本期 CPU 为 100 美元。前 7、14、21、28 天依次为 100、103、96、95 美元。核对是否全部位于 95 至 105 美元内，或全部低于 90 美元。 | recurring |
| season-03 | cpu 分摊 63 → 100 USD。本期 CPU 为 100 美元。前 7、14、21、28 天依次为 49、57、78、89 美元。核对是否全部位于 95 至 105 美元内，或全部低于 90 美元。 | isolated |
| season-04 | cpu 分摊 61 → 100 USD。本期 CPU 为 100 美元。前 7、14、21、28 天依次为 102、缺失、99、101 美元。核对是否全部位于 95 至 105 美元内，或全部低于 90 美元。 | unknown |
| season-05 | cpu 分摊 59 → 100 USD。本期 CPU 为 100 美元。前 7、14、21、28 天依次为 99、78、100、103 美元。核对是否全部位于 95 至 105 美元内，或全部低于 90 美元。 | unknown |
| season-06 | cpu 分摊 57 → 100 USD。本期 CPU 为 100 美元。前 7、14、21、28 天依次为 95、105、99、100 美元。核对是否全部位于 95 至 105 美元内，或全部低于 90 美元。 | recurring |
| season-07 | cpu 分摊 55 → 100 USD。本期 CPU 为 100 美元。前 7、14、21、28 天依次为 88、82、84、81 美元。核对是否全部位于 95 至 105 美元内，或全部低于 90 美元。 | isolated |

## CPU 用量

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| load-02 | cpu 分摊 65 → 100 USD。CPU 两期均值为 2.25 和 2.7 核，增幅20%。 | load_up |
| load-03 | cpu 分摊 63 → 100 USD。CPU 两期均值为 1.6 和 1.91 核，增幅19.375%。 | load_flat |
| load-04 | cpu 分摊 61 → 100 USD。CPU 两期均值为 缺失 和 2.47 核，增幅无法计算。 | unknown |
| load-05 | cpu 分摊 59 → 100 USD。CPU 两期均值为 2.53 和 2.14 核，增幅-15.41502%。 | load_flat |
| load-06 | cpu 分摊 57 → 100 USD。CPU 两期均值为 1.4 和 2.05 核，增幅46.428571%。 | load_up |
| load-07 | cpu 分摊 55 → 100 USD。CPU 两期均值为 1.85 和 缺失 核，增幅无法计算。 | unknown |

## 扩容与空闲

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| idle-02 | cpu 分摊 65 → 100 USD。副本从 4 到 8。CPU 两期均值为 1.25 和 1.375 核，增幅10%。 | idle_scale |
| idle-03 | cpu 分摊 63 → 100 USD。副本从 4 到 4。CPU 两期均值为 1.31 和 1.34 核，增幅2.290076%。 | not_idle |
| idle-04 | cpu 分摊 61 → 100 USD。副本从 6 到 12。CPU 两期均值为 3.7 和 3.2 核，增幅-13.513514%。 | idle_scale |
| idle-05 | cpu 分摊 59 → 100 USD。副本从 2 到 3。CPU 两期均值为 缺失 和 2.5 核，增幅无法计算。 | unknown |
| idle-06 | cpu 分摊 57 → 100 USD。副本从 3 到 9。CPU 两期均值为 1.87 和 2.1 核，增幅12.299465%。 | not_idle |
| idle-07 | cpu 分摊 55 → 100 USD。副本从 2 到 5。CPU 两期均值为 1.14 和 1.21 核，增幅6.140351%。 | idle_scale |

## 内存单价

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| rate-02 | ram 分摊 50 → 85 USD。两期内存单价为 0.7 和 0.69 USD/GiBh。必须核对费率原件。 | price_flat |
| rate-03 | ram 分摊 50 → 87 USD。两期内存单价为 0.87 和 0.99 USD/GiBh。必须核对费率原件。 | price_up |
| rate-04 | ram 分摊 50 → 89 USD。两期内存单价为 缺失 和 0.42 USD/GiBh。必须核对费率原件。 | unknown |
| rate-05 | ram 分摊 50 → 91 USD。两期内存单价为 0.31 和 0.31 USD/GiBh。必须核对费率原件。 | price_flat |
| rate-06 | ram 分摊 50 → 93 USD。两期内存单价为 0.89 和 缺失 USD/GiBh。必须核对费率原件。 | unknown |
| rate-07 | ram 分摊 50 → 95 USD。两期内存单价为 1.21 和 1.22 USD/GiBh。必须核对费率原件。 | price_up |

## 直接审批

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| direct-02 | total 分摊 80 → 115 USD。审批查询参数 days_back=0。授权条件一致，额度多 4 美元。 | planned_change |
| direct-03 | total 分摊 78 → 115 USD。审批查询参数 days_back=3。批件多了一位编号。 | unknown |
| direct-04 | total 分摊 76 → 115 USD。审批查询参数 days_back=5。额度比增量少 0.5 美元。 | unknown |
| direct-05 | total 分摊 74 → 115 USD。审批查询参数 days_back=2。批件的目标副本数少一个。 | unknown |
| direct-06 | total 分摊 72 → 115 USD。审批查询参数 days_back=1。额度刚好覆盖增量，符合条件。 | planned_change |
| direct-07 | total 分摊 70 → 115 USD。审批查询参数 days_back=7。批件日期早了一天。 | unknown |

## 跨期审批

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| archive-02 | total 分摊 80 → 115 USD。昨天的索引指向审批原件。审批查询参数 days_back=6。授权条件一致，额度多 4 美元。 | planned_change |
| archive-03 | total 分摊 78 → 115 USD。昨天的索引指向审批原件。审批查询参数 days_back=5。批件日期早了一天。 | unknown |
| archive-04 | total 分摊 76 → 115 USD。昨天的索引指向审批原件。审批查询参数 days_back=7。额度刚好覆盖增量，符合条件。 | planned_change |
| archive-05 | total 分摊 74 → 115 USD。昨天的索引指向审批原件。审批查询参数 days_back=3。额度比增量少 0.5 美元。 | unknown |
| archive-06 | total 分摊 72 → 115 USD。昨天的索引指向审批原件。审批查询参数 days_back=4。批件多了一位编号。 | unknown |
| archive-07 | total 分摊 70 → 115 USD。昨天的索引指向审批原件。审批查询参数 days_back=2。授权条件一致，额度多 4 美元。 | planned_change |

## 每单履约成本

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| unit-00 | total 分摊 100 → 138 USD。昨日 100 ÷ 1000，本期 138 ÷ 1200。按未取整的每单金额计算，增幅约 15%，对照 15%。 | unit_up |
| unit-01 | total 分摊 100 → 137.99 USD。昨日 100 ÷ 1000，本期 137.99 ÷ 1200。按未取整的每单金额计算，增幅约 14.991667%，对照 15%。 | unit_ok |
| unit-02 | total 分摊 80 → 144 USD。昨日 80 ÷ 800，本期 144 ÷ 1600。按未取整的每单金额计算，增幅约 -10%，对照 15%。 | unit_ok |
| unit-03 | total 分摊 60 → 92 USD。成功单数从 0 到 640，存在零分母。核实结算口径后再判断。 | unknown |
| unit-04 | total 分摊 64 → 96 USD。成功单数从 640 到 0，存在零分母。核实结算口径后再判断。 | unknown |
| unit-05 | total 分摊 125 → 190 USD。昨日 125 ÷ 2500，本期 190 ÷ 2600。按未取整的每单金额计算，增幅约 46.153846%，对照 15%。 | unit_up |

## 内存峰值与均值

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| memory-00 | ram 分摊 21 → 39 USD。均值从 400 到 500 MiB，增幅 25%。峰值从 400 到 600 MiB，增幅 50%。 | sustained |
| memory-01 | ram 分摊 22 → 41 USD。均值从 400 到 499.75 MiB，增幅 24.9375%。峰值从 400 到 600 MiB，增幅 50%。 | burst |
| memory-02 | ram 分摊 23 → 43 USD。均值从 300 到 340 MiB，增幅 13.333333%。峰值从 450 到 355 MiB，增幅 -21.111111%。 | steady |
| memory-03 | ram 分摊 24 → 45 USD。均值从 400 到 650 MiB，增幅 62.5%。峰值从 500 到 750 MiB，增幅 50%。 | sustained |
| memory-04 | ram 分摊 25 → 47 USD。均值从 256 到 245.75 MiB，增幅 -4.003906%。峰值从 256 到 383 MiB，增幅 49.609375%。 | steady |
| memory-05 | ram 分摊 26 → 49 USD。有一期内存工作集没有采样。必须发起查询并保留无数据回执。 | unknown |

## 网络计价对账

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| egress-00 | network 分摊 10 → 30 USD。昨日 100 GiB × 0.1 USD/GiB = 10 美元。本期 300 GiB × 0.1 USD/GiB = 30 美元，账单列 30 美元。 | traffic_only |
| egress-01 | network 分摊 10 → 30 USD。昨日 100 GiB × 0.1 USD/GiB = 10 美元。本期 100 GiB × 0.3 USD/GiB = 30 美元，账单列 30 美元。 | rate_only |
| egress-02 | network 分摊 12 → 36 USD。昨日 120 GiB × 0.1 USD/GiB = 12 美元。本期 180 GiB × 0.2 USD/GiB = 36 美元，账单列 36 美元。 | both_up |
| egress-03 | network 分摊 12 → 36.01 USD。昨日 120 GiB × 0.1 USD/GiB = 12 美元。本期 180 GiB × 0.2 USD/GiB = 36 美元，账单列 36.01 美元。 | unknown |
| egress-04 | network 分摊 15 → 30 USD。昨日 100 GiB × 0.15 USD/GiB = 15 美元。本期 300 GiB × 0.1 USD/GiB = 30 美元，账单列 30 美元。 | traffic_only |
| egress-05 | network 分摊 15 → 30 USD。昨日 100 GiB × 0.15 USD/GiB = 15 美元。本期是 300 GB，单价按 GiB 报价，缺少统一口径。 | unknown |

## 存储解绑核查

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| volume-00 | pv 分摊 3 → 22 USD。以 pv-77 检索 days_back=4 的日志。精确记录为 DETACHED。MOVING 为中间态。 | detached |
| volume-01 | pv 分摊 4 → 23 USD。以 pv-771 检索 days_back=0 的日志。精确记录为 BOUND。MOVING 为中间态。 | mounted |
| volume-02 | pv 分摊 5 → 24 USD。以 pv-3a 检索 days_back=8 的日志。精确记录为 无精确记录。MOVING 为中间态。 | unknown |
| volume-03 | pv 分摊 6 → 25 USD。以 pv-512 检索 days_back=2 的日志。精确记录为 DETACHED、BOUND。MOVING 为中间态。 | unknown |
| volume-04 | pv 分摊 7 → 26 USD。以 pv-70 检索 days_back=12 的日志。精确记录为 MOVING。MOVING 为中间态。 | unknown |
| volume-05 | pv 分摊 8 → 27 USD。以 pv-910 检索 days_back=3 的日志。精确记录为 DETACHED。MOVING 为中间态。 | detached |

## GPU 费用周期

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| gpu-00 | gpu 分摊 9 → 100 USD。本期 100 美元，八成是 80 美元。前三个同期依次为 80、80、66 美元。 | regular_run |
| gpu-01 | gpu 分摊 10 → 100 USD。本期 100 美元，八成是 80 美元。前三个同期依次为 79.99、80、66 美元。 | unusual_run |
| gpu-02 | gpu 分摊 11 → 70 USD。本期 70 美元，八成是 56 美元。前三个同期依次为 0、5、7 美元。 | unusual_run |
| gpu-03 | gpu 分摊 12 → 45 USD。本期 45 美元，八成是 36 美元。前三个同期依次为 37、缺失、48 美元。 | unknown |
| gpu-04 | gpu 分摊 13 → 50 USD。本期 50 美元，八成是 40 美元。前三个同期依次为 42、41、44 美元。 | regular_run |
| gpu-05 | gpu 分摊 14 → 72 USD。本期 72 美元，八成是 57.6 美元。前三个同期依次为 57.6、57.59、63 美元。 | regular_run |

## 费用归属变更

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| owner-00 | total 分摊 41 → 69 USD。本期申请 TR-200 转入 CC9。前 5 天的批件为 TR-200，批准转入 CC9，生效日 11 月 19 日。本期为 11 月 19 日。 | transfer_valid |
| owner-01 | total 分摊 42 → 70 USD。本期申请 TR-611 转入 CC7。前 1 天的批件为 TR-611，拒绝转入 CC7，生效日 11 月 18 日。本期为 11 月 19 日。 | transfer_denied |
| owner-02 | total 分摊 43 → 71 USD。本期申请 TR-222 转入 CC2。前 3 天的批件为 TR-2221，批准转入 CC2，生效日 11 月 17 日。本期为 11 月 19 日。 | unknown |
| owner-03 | total 分摊 44 → 72 USD。本期申请 TR-500 转入 CC1。前 7 天的批件为 TR-500，批准转入 CC8，生效日 11 月 18 日。本期为 11 月 19 日。 | unknown |
| owner-04 | total 分摊 45 → 73 USD。本期申请 TR-810 转入 CC2。前 4 天的批件为 TR-810，批准转入 CC2，生效日 11 月 20 日。本期为 11 月 19 日。 | unknown |
| owner-05 | total 分摊 46 → 74 USD。本期申请 TR-140 转入 CC5。前 6 天的批件为 TR-140，批准转入 CC5，生效日 11 月 15 日。本期为 11 月 19 日。 | transfer_valid |

## 回滚后复查

| 工单 | 原始数据与判定依据 | 期望分类 |
| --- | --- | --- |
| recovery-00 | total 分摊 72 → 110 USD。回滚完成，副本 8 → 4。两天前 100 美元，110% 为 110 美元。本期 110 美元。 | recovered |
| recovery-01 | total 分摊 72 → 110.01 USD。回滚完成，副本 8 → 4。两天前 100 美元，110% 为 110 美元。本期 110.01 美元。 | still_high |
| recovery-02 | total 分摊 76 → 110 USD。回滚已提交但尚未执行，副本 8 → 8。两天前 102 美元，110% 为 112.2 美元。本期 110 美元。 | unknown |
