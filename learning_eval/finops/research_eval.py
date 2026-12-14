"""运行四条真实模型调查，输出可逐步阅读的轨迹。"""

from argparse import ArgumentParser  # 选择报告位置和模型设置。
from contextlib import nullcontext  # 保留演示库时沿用同一评测流程。
import json  # 读合成业务场景并保存稳定结果。
from pathlib import Path  # 定位合成来源、模型配置与报告。
from tempfile import TemporaryDirectory  # 用隔离数据库记录真实轨迹。
from time import monotonic, sleep  # 等后台调查完成并设置限时。

from fastapi.testclient import TestClient  # 通过正式路由提交工作，不绕开中间件。

from companion_harness.finops.api import create_app  # 启用真实后台工作者。
from companion_harness.finops.store import CaseStore  # 验证终态来自 SQLite。
from finops_main import PROJECT, load_finops_model  # 复用工作台的模型客户端。
from .benchmark import make_bundle  # 用项目既有工厂构造 OpenCost 和 Kubernetes 形状。


EPISODES = Path(__file__).with_name("research_episodes.json")  # 标注的输入只用于评测。
OUTPUT = Path(__file__).parents[1] / "reports"  # 统一项目报告位置。
EVENT_NAMES = {"research_context":"装配上下文","research_decision":"模型选择下一步","research_tool":"工具回执","research_started":"启动调查",  # 为初学者提供事件名称。
               "research_resumed":"接管检查点","research_stopped":"结束调查","research_rejected":"提交被拒","research_proposal":"待提交提议"}  # 覆盖实际执行结果。


def experiment(model, episodes: list[dict], database: Path | None = None) -> list[dict]:  # 向正式后台队列提交合成案例，返回实测轨迹，按需保留演示库。
    reports = []  # 汇集每案结果与实际轨迹。
    if database is not None and database.exists():  # 防止多次重跑覆盖用户已有演示历史。
        raise FileExistsError(database)  # 让操作者选择一个全新数据库。
    with (TemporaryDirectory() if database is None else nullcontext()) as folder:  # 评测环境与用户工作台数据隔离。
        path = database if database is not None else Path(folder) / "research.sqlite3"  # 创建本次的可重开存储。
        app = create_app(CaseStore(path),8620,model=model,workers=3)  # 以三路并发运行真实客户端。
        with TestClient(app,base_url="http://127.0.0.1:8620",client=("127.0.0.1",5000)) as client:  # 启动正式应用生命周期。
            assert client.get("/").is_success  # 建立项目要求的本地会话。

            def post(endpoint,body):  # 用正式请求头执行受控评测中的写操作。
                response = client.post(endpoint,headers={"X-FinOps-Request":"1"},json=body)  # 由业务路由验证。
                assert response.is_success, response.text  # 显示具体的 API 契约错误。
                return response.json()  # 读取实际写入回执。

            by_case = {}  # 通过系统案卷 ID 将真实结果对应回期望信息。
            tasks = []  # 收集使用同一队列的后台任务。
            for episode in episodes:  # 每案通过实际导入流程准备。
                packet = make_bundle({"id":episode["id"],"before":[50,10,0,0,0,0],"after":[70,10,0,0,0,0],  # 统一费用表现以验证不同后续证据。
                                      "replicas_before":3,"replicas_after":3})  # 所有案卷都保持副本不变。
                case_id, = post("/api/import",packet)["cases"]  # 从生产入口写入案卷。
                revision = post(f"/api/cases/{case_id}/sources",{"revision":1,"records":episode["records"]})["revision"]  # 通过通用来源契约补证。
                tasks.append({"case_id":case_id,"revision":revision,"question":episode["question"]})  # 只给模型用户实际任务和当前案卷。
                by_case[case_id] = episode  # 黄金标签只在评测侧。
            runs = post("/api/research-batch",{"items":tasks})["items"]  # 提交小批实际模型作业。
            deadline = monotonic() + 200  # 给外部模型挂起设总限时。
            for run in runs:  # 每个案卷单独读取结果。
                case_id, run_id = run["case_id"],run["run_id"]  # 取回真实后台作业编号。
                status = client.get(f"/api/research/{run_id}").json()  # 观察作业队列状态。
                while status["status"] in {"queued","running"} and monotonic()<deadline:  # 仅在后台有工作时继续等。
                    sleep(.25)  # 避免用轮询增加负载。
                    status = client.get(f"/api/research/{run_id}").json()  # 读取已持久化状态。
                case = client.get(f"/api/cases/{case_id}").json()  # 从真实工作台入口读取案卷。
                episode = by_case[case_id]  # 取独立验收标准。
                finding = (case["proposal"] or {}).get("research",{})  # 模型最终交付的可审阅提议。
                receipts = [e["payload"] for e in case["events"] if e["kind"]=="research_tool"]  # 收集实际工具请求与响应。
                compared = [row["args"] for row in receipts if row["name"]=="compare_values" and "error" not in row["result"]]  # 核对是否使用按需比较。
                kind_found = any(v["kind"]==episode["kind"] for v in finding.get("evidence",{}).values()) if episode["kind"] else True  # 用实际引用验收来源。
                ticket = None  # 默认没有交付物。
                if finding:  # 仅对通过 Harness 闸门的结果模拟人工确认。
                    ticket = post(f"/api/cases/{case_id}/approve",{"revision":case["revision"],"proposal_digest":case["proposal_digest"]})  # 从正式事务出口创建处置单。
                    assert CaseStore(path).detail(case_id)["handoff"]==ticket  # 以重开的库作为最终验收。
                passed = bool(ticket and finding["cause"]==episode["expected"] and kind_found and  # 需要落库、正确业务方向和关键证据。
                              finding["status"]==("needs_evidence" if episode["expected"]=="unknown" else "supported"))  # 区分有依据和材料不足。
                reports.append({"title":episode["title"],"episode":episode["id"],"case_id":case_id,"run_id":run_id,"status":status,  # 保存独立场景身份。
                                "expected":episode["expected"],"pass":passed,"comparisons":compared,"finding":finding,  # 让使用者核对评测口径。
                                "ticket":ticket,"events":case["events"]})  # 保留模型实际工具与上下文证据。
    return reports  # 返回本轮完整记录。


def narrative(reports: list[dict]) -> str:  # 把精确的模型输入与工具参数写成可展开的用户轨迹。
    lines = ["# FinOps Agent 调查轨迹","","真实模型读取合成业务材料。审批由验收程序模拟，保存内容由 SQLite 回读确认。",""]  # 清楚标明证据来源。
    for item in reports:  # 每个场景一段可单独打开的旅程。
        finding = item["finding"]  # 取模型实际结果。
        lines.extend([f"## {item['title']}","",f"预期 {item['expected']}，实际 {finding.get('cause','无有效提议')}，联合验收 {'通过' if item['pass'] else '失分'}。",""])  # 显示可复核结论。
        if finding:  # 将业务结论与下一步放在完整细节之前。
            lines.extend([finding["summary"],"",f"接下来由人工执行的建议 · {finding['next_action']}",""])  # 展示真实交付方向。
        lines.extend(("| 轮次 | 工具 | 实际参数 | 结果摘要 |", "| --- | --- | --- | --- |"))  # 按执行顺序给出可扫读的导航。
        for event in item["events"]:  # 仅把实际运行过的调用列在摘要中。
            if event["kind"] == "research_tool":  # 计划、跳过与上下文仍在下方保留。
                tool = event["payload"]  # 取已落库的调用和回执。
                result = tool["result"]  # 每种通用操作都有适合扫读的结果字段。
                value = result.get("error") or result.get("observed") or result.get("kinds")  # 摘录错误、日期材料或目录。
                if value is None:  # 其余是返回摘要的搜索操作。
                    value = f"{len(result.get('matches', []))} 条命中"  # 细节可展开核对。
                args = json.dumps(tool["args"], ensure_ascii=False).replace("|", "&#124;").replace("`", "&#96;")  # 保持 Markdown 表格稳定。
                lines.append(f"| {tool['step']} | `{tool['name']}` | `{args}` | {value} |")  # 记录真实参数的精简视图。
        lines.extend(["", "以下为完整上下文、模型调度和工具回执。", ""])  # 把逐轮材料留给进一步核对。
        for event in item["events"]:  # 按实际数据库时间线输出。
            if not event["kind"].startswith("research_"):  # 正常账单导入事件留在 JSON 原报告。
                continue  # 主要展示 Agent 的应用流程。
            payload = event["payload"]  # 取当前轮次、工具和上下文。
            label = EVENT_NAMES.get(event["kind"],event["kind"])  # 为事件添加人能理解的名称。
            extra = payload.get("name","")  # 工具事件展示实际调用名。
            if event["kind"]=="research_context":  # 单独展示可见事实的预算。
                extra = f"{payload['bytes']}/{payload['limit']} 字节，{payload['context']['omitted_results']} 条旧回执留在数据库"  # 说明窗口取舍。
            lines.extend(["<details>",f"<summary>第 {payload.get('step',0)} 轮 · {label} {extra}</summary>","",  # 通过折叠隐藏长数据。
                          "```json",json.dumps(payload,ensure_ascii=False,indent=2),"```","","</details>",""])  # 保留精确参数和回执内容。
    return "\n".join(lines)  # 返回完整教学轨迹。


def main():  # 读取设置并启动真实模型的工作台验收。
    arguments = ArgumentParser(description="验证通用工具的按需取证")  # 提供独立运行入口。
    arguments.add_argument("--env",type=Path,default=PROJECT / ".env")  # 保留既有模型配置。
    arguments.add_argument("--out",type=Path,default=OUTPUT / "finops-research-live.json")  # 可给不同试验留独立报告。
    arguments.add_argument("--db",type=Path)  # 允许在工作台中检视本次的实际调查案卷副本。
    args = arguments.parse_args()  # 读取操作者选择。
    model = load_finops_model(args.env)  # 创建真正提供方客户端。
    reports = experiment(model,json.loads(EPISODES.read_text(encoding="utf-8")),args.db)  # 运行已冻结的四个场景。
    args.out.parent.mkdir(parents=True,exist_ok=True)  # 创建统一评测输出目录。
    args.out.write_text(json.dumps({"model":model.model_name,"source":"synthetic_replay","cases":reports},ensure_ascii=False,indent=2),encoding="utf-8")  # 保存独立验收和实际轨迹。
    args.out.with_suffix(".md").write_text(narrative(reports),encoding="utf-8")  # 按执行顺序生成易读说明。
    print(json.dumps([{"scene":r["episode"],"pass":r["pass"],"cause":r["finding"].get("cause"),"calls":[e["payload"]["name"] for e in r["events"] if e["kind"]=="research_tool"]}  # 打印实际路由。
                      for r in reports],ensure_ascii=False))  # 无需展开报告即可看到结论。


if __name__=="__main__":  # 从命令行运行时启动。
    main()  # 执行真实模型评测。
