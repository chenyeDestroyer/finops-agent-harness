"""在固定云成本分摊案例上运行规则与真实模型对照评测。"""

from argparse import ArgumentParser  # 接受是否启用真实模型、重跑次数和报告位置信息。
from concurrent.futures import ThreadPoolExecutor  # 限制同一轮模型评测的并发量。
from hashlib import sha256  # 构造不泄露标签的工作负载名称。
from pathlib import Path  # 读取评测集并定位报告文件夹。
from tempfile import TemporaryDirectory  # 为每次评测创建独立的业务数据库。
from time import perf_counter  # 记录每种方法的实际耗时。
import json  # 解码案例与保存评测输出。

from companion_harness.finops.domain import COMPONENTS, Intake  # 与正式工作台共享业务输入校验。
from companion_harness.finops.evidence import scan  # 使用实际成本扫描路径。
from companion_harness.finops.investigation import RUNBOOK, investigate  # 运行相同的证据约束与工具循环。
from companion_harness.finops.store import CaseStore  # 用真实数据库核对审批交付结果。
from .diagnostics import CLARIFIED_RUNBOOK, ObservedModel  # 仅在评测侧切换手册并观察被拒提议。


CASES = Path(__file__).with_name("cases.json")  # 固定人工预期案例集位置。
REPORT = Path(__file__).parents[1] / "reports" / "finops-report.json"  # 遵循项目的评测输出目录。
WINDOWS = [{"start": "2026-11-18T00:00:00Z", "end": "2026-11-19T00:00:00Z"},  # 选定等长基线窗口。
           {"start": "2026-11-19T00:00:00Z", "end": "2026-11-20T00:00:00Z"}]  # 固定当前窗口。


def make_bundle(case: dict) -> dict:  # 将人工定义的美元费用与副本数据转换成真实 API 输入形状。
    name = "worker-" + sha256(case["id"].encode("utf-8")).hexdigest()[:8]  # 使用固定匿名名称，避免把预期结论泄露给模型。
    kind = case.get("kind", "deployment")  # 案例可包含尚不提供发布归因的控制器类型。
    key = f"eval-cluster/fulfillment/{kind}/{kind}:{name}"  # 复现实测 OpenCost 聚合键。
    bundle = {"source_name": "finops-benchmark", "baseline": WINDOWS[0], "current": WINDOWS[1]}  # 创建账单的共同时间和来源。
    for index, side in enumerate(("before", "after")):  # 分别创建基线和当前响应。
        costs = case[side]  # 读取由人工设置的费用分量和总额。
        row = {}  # 缺少分摊行和报告了零费用应产生不同判断。
        if costs is not None:  # 只有真实存在的记录才加入分摊表。
            row[key] = {  # 填充 API 的窗口、总额以及分量。
                "window": WINDOWS[index], "totalCost": sum(costs),  # 使用账单源提供的总费用。
                **{k + "Cost": value for k, value in zip(COMPONENTS, costs[:5], strict=True)},  # 复制五类标准分量。
            }  # 完成这期工作负载分摊。
        bundle[side] = {"code": 200, "data": [row]}  # 模拟上游响应对象。
        count = case["replicas_" + side]  # 读取当前快照中声明的副本数。
        items = [] if count is None else [{"metadata": {"name": name, "namespace": "fulfillment",  # 构建 Kubernetes 的真实资源形状。
                    "labels": {"finops.owner": "orders-platform"}, "annotations": {"deployment.kubernetes.io/revision": str(index + 7)}},  # 提供归属与修订版。
                    "spec": {"replicas": count}}]  # 将期望副本数写入发布快照。
        bundle["deployments_" + side] = {"apiVersion": "apps/v1", "kind": "DeploymentList", "items": items}  # 写入对应时间的部署导出。
    bundle["snapshot_cluster"] = case.get("snapshot_cluster", "eval-cluster")  # 假设部署快照可来自其他集群以覆盖误关联。
    return bundle  # 将输入交给正式的验证和扫描路径。


def evaluate_one(case: dict, arm: str, model, iteration: int) -> dict:  # 执行一个案例并检查最终业务状态、来源和诊断。
    start = perf_counter()  # 计量整个业务路径，包括数据库检查。
    rows = scan(Intake.model_validate(make_bundle(case)), "export")  # 以正式契约导入真实接口形状的账单。
    expected = case["diagnosis"]  # 读取和被测逻辑独立保存的人工标签。
    result = {"case": case["id"], "arm": arm, "iteration": iteration, "expected": expected, "alerted": bool(rows), "events": []}  # 保存单例业务和运行轨迹。
    result["alert_correct"] = bool(rows) == bool(expected)  # 先判断是否产生了正确的调查队列。
    path, _, variant = arm.partition("_")  # 分离证据提供方式与实验手册。
    if model is not None:  # 规则组不发模型请求。
        model = ObservedModel(model, result, CLARIFIED_RUNBOOK if variant == "clarified" else None, compact=variant == "compact")  # 保存提交诊断，并只向对应分组应用改动。
    if rows:  # 只有达到规则阈值的案例才需要运行诊断。
        snapshot = rows[0]  # 评测每个场景只生成一条目标案卷。
        with TemporaryDirectory() as folder:  # 避免评测访问真实分摊和审批库。
            store = CaseStore(Path(folder) / "app.sqlite3")  # 构造真实状态机及 SQLite 事务。
            case_id, = store.import_cases(rows)  # 保存本次唯一待调查案卷。
            evidence, token = store.claim(case_id, 1, arm)  # 领取并固定此次调查版本。

            def log(kind, data):  # 将真实工具回执同时保存给数据库和报告。
                result["events"].append({"kind": kind, "data": data})  # 让读者可定位失败发生在哪个步骤。
                store.trace(case_id, token, kind, data)  # 按实际执行权限写轨迹。

            try:  # 记录模型协议和供应商错误导致的真实失败率。
                proposal = investigate(evidence, log, model, direct=path == "direct")  # 只改变证据提供方式与选定手册。
                result["diagnosis"] = proposal["diagnosis"]  # 在写入前记录已通过闸门的实际诊断。
                store.finish(case_id, token, proposal)  # 保存待审批诊断。
                detail = store.detail(case_id)  # 读取审核前固定的案卷版本。
                receipt = store.approve(case_id, detail["revision"], detail["proposal_digest"], "eval-reviewer")  # 用固定评测身份模拟批准。
                observed = store.detail(case_id)  # 重新读取数据库核查最终状态。
                result["handoff_verified"] = observed["state"] == "handed_off" and observed["handoff"] == receipt  # 直接检验持久化业务产物。
                result["citations_verified"] = set(proposal["citations"]) == set(receipt["evidence"])  # 核对交接单保留了真实证据。
            except Exception as error:  # 一次模型失败不使整批案例静默中断。
                result["error"] = str(error) if type(error) is ValueError else type(error).__name__  # 带出校验反馈，隐藏服务凭据。
            components = snapshot["cost"]["components"]  # 检查机器核算与预期主要分量的关系。
            leaders = sorted(k for k, value in components.items() if value == max(components.values()))  # 独立比较账单，找出最高的各分量。
            actual_component = leaders[0] if len(leaders) == 1 else leaders or None  # 并列时保留排序后的多个分量。
            result["component_correct"] = actual_component == case["component"]  # 把可计算事实与人工标签比较。
            result["delta_micros"] = snapshot["cost"]["delta"]  # 便于查找金额异常。
    result["pass"] = result["alert_correct"] and (not rows or all((result.get("handoff_verified"), result.get("citations_verified"),  # 全部确定性校验通过才判通过。
                      result.get("diagnosis") == expected, result.get("component_correct"))))  # 最终诊断须符合预期工作路线。
    result["outcome"] = outcome(result)  # 将联合结果分解为具体的失败环节或保守交接。
    result["seconds"] = round(perf_counter() - start, 4)  # 记录耗时用于比较。
    result["tokens"] = sum(event["data"]["usage"].get("total_tokens", 0) for event in result["events"] if event["kind"] == "model_reply")  # 汇总供应商实际报告的 token。
    return result  # 交给汇总器生成可定位的报告。


def outcome(row: dict) -> str:  # 将一条报告按实际结果归入一种可解释类别。
    if not row["alert_correct"] or not row["alerted"]:  # 独立记录规则分流结果。
        return "correctly_screened" if row["alert_correct"] else "screening_error"  # 应拦下的案卷无需模型评分。
    if row["pass"]:  # 诊断与落库联合验收通过。
        return "exact_handoff"  # 该次调查完成了目标结论和业务交付。
    if row.get("handoff_verified"):  # 有处置单但结论可能比预期保守。
        if row.get("diagnosis") == "needs_evidence" and row["expected"] != "needs_evidence":  # 识别可交接的主动补证。
            return "conservative_handoff"  # 将谨慎提议与流程故障分开。
        return "handoff_scoring_mismatch"  # 其他交接成功但未满足评分的情况。
    error = row.get("error", "")  # 读取既有生产校验入口的失败原因。
    if "结论与费用或发布证据不符" in error:  # 识别结构合法但业务不支持的诊断。
        return "diagnosis_rejected"  # 当次提议未进入审核。
    if "引用本次调查实际读取" in error:  # 识别证据来源与真实读取记录不匹配。
        return "citation_rejected"  # 阻止未经来源验证的提交。
    if "格式无效" in error or "JSON 提议" in error:  # 识别不符合结构化契约的回复。
        return "format_error"  # 这类失败与归因判断分开统计。
    if "工具调用" in error:  # 识别调用身份、预算或参数校验失败。
        return "tool_error"  # 这类失败归到取证链路。
    return "execution_error"  # 保留提供方错误、存储错误等其他失败。


def summarize(items: list[dict]) -> dict:  # 汇总尝试次数、独立案例、交付和业务验收。
    labels = {row["outcome"] for row in items}  # 找到当前分组实际观察到的结果类别。
    by_case = {row["case"] for row in items}  # 以独立案卷 ID 为单位计算重复稳定性。
    return {  # 保留旧字段，补充支持诊断问题的分母。
        "passed": sum(row["pass"] for row in items), "total": len(items),  # 联合通过率的尝试级分母。
        "alerted": sum(row["alerted"] for row in items),  # 进入实际调查的次数。
        "unique_cases": len(by_case),  # 区分唯一场景与重复调用。
        "all_repeats_passed_cases": sum(all(row["pass"] for row in items if row["case"] == case) for case in by_case),  # 每轮均通过的独立案卷。
        "handoffs": sum(row.get("handoff_verified", False) for row in items),  # 已从库里核对的交接单数量。
        "outcomes": {label: sum(row["outcome"] == label for row in items) for label in sorted(labels)},  # 区分保守交接、业务拒绝及格式等问题。
        "tokens": sum(row["tokens"] for row in items),  # 真实提供方报告的总 token。
        "mean_seconds": round(sum(row["seconds"] for row in items) / len(items), 3),  # 含业务库校验的平均耗时。
    }  # 完成分组汇总。


def main():  # 从命令行运行规则评测与可选真实模型对照，输出 JSON 和摘要。
    parser = ArgumentParser(description="云成本调查配对评测")  # 让评测入口可通过帮助命令发现。
    parser.add_argument("--live", action="store_true")  # 明确允许向配置好的模型服务发送合成数据。
    parser.add_argument("--env", type=Path, default=Path(__file__).parents[2] / ".env")  # 从指定配置加载模型。
    parser.add_argument("--repeat", type=int, choices=range(1, 6), default=1)  # 支持小规模重复运行。
    parser.add_argument("--cases", type=Path, default=CASES)  # 按独立报告运行预设回归集或留出集。
    parser.add_argument("--runbook", choices=("current", "both"), default="current")  # 可配对比较现有和明确优先级的手册。
    parser.add_argument("--compare-evidence", action="store_true")  # 加入当前手册下仅压缩证据的额外单次模型对照。
    parser.add_argument("--out", type=Path, default=REPORT)  # 允许保存版本化结果。
    args = parser.parse_args()  # 读取本次评测设置。
    model = None  # 无模型配置时仅运行规则对照。
    if args.live:  # 用户选择真实模型配对评测。
        from finops_main import load_finops_model  # 使用正式业务入口的模型配置。
        model = load_finops_model(args.env)  # 所有真实模型组使用同一实例与参数。
    raw = args.cases.read_bytes()  # 将固定数据原样读入以便保留评测指纹。
    cases = json.loads(raw)  # 读取该份数据集的人工测试标签。
    results = [evaluate_one(case, "rules", None, 1) for case in cases]  # 跑全量离线业务回归。
    if model:  # 增加单次全证据和自主查工具对照。
        arms = ("direct", "tools", "direct_clarified", "tools_clarified") if args.runbook == "both" else ("direct", "tools")  # 在同一案例与轮次上运行相同的对照路径。
        if args.compare_evidence:  # 在同一轮次提供事实格式的对照。
            arms += ("direct_compact",)  # 紧凑证据只应用于单次输入路径。
        tasks = [(case, arm, model, i) for i in range(1, args.repeat + 1) for case in cases if case["diagnosis"] for arm in arms]  # 只有预期进入调查的案卷才调用模型。
        with ThreadPoolExecutor(max_workers=4) as executor:  # 限制外部模型的并行调用。
            results += list(executor.map(lambda task: evaluate_one(*task), tasks))  # 提交任务并按输入顺序汇总。
    metrics = {}  # 按方法记录业务验收结果。
    for arm in dict.fromkeys(row["arm"] for row in results):  # 模型未启用时报告只包含离线组。
        items = [row for row in results if row["arm"] == arm]  # 按组提取评分。
        metrics[arm] = summarize(items)  # 汇总精确诊断、交接、分流和实际用量。
    args.out.parent.mkdir(parents=True, exist_ok=True)  # 首次运行时建立报告文件夹。
    report = {"input": "synthetic OpenCost and Kubernetes exports", "dataset": args.cases.name, "sha256": sha256(raw).hexdigest(),  # 将本次运行绑定到案例集版本。
              "runbook_sha256": {"current": sha256(RUNBOOK.encode()).hexdigest(), "clarified": sha256(CLARIFIED_RUNBOOK.encode()).hexdigest()},  # 保留用于本次对照的手册指纹。
              "model": getattr(model, "model_name", None), "metrics": metrics, "cases": results}  # 说明报告数据性质和决策器。
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")  # 保留案例级证据和汇总。
    print(json.dumps(metrics, ensure_ascii=False))  # 给终端打印可核对摘要。
    return 0 if metrics["rules"]["passed"] == metrics["rules"]["total"] else 1  # 将业务规则回归失败传递给 CI。


if __name__ == "__main__":  # 支持 python -m 直接使用评测入口。
    raise SystemExit(main())  # 把评测过程的退出码返回终端。
