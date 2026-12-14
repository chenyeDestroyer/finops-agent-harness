"""比较工单内调查和扩展取证，并用相同请求序列单独测量并发等待。"""

from argparse import ArgumentParser  # 将真实模型实验与无付费的调度测试分开。
from concurrent.futures import ThreadPoolExecutor  # 与后台共享同一种线程池。
from dataclasses import dataclass  # 每次运行固定场景和等待时间。
from datetime import datetime  # 从已知账期计算查询偏移。
from json import dumps, loads  # 输出工作台保存的实际轨迹。
from pathlib import Path  # 定位评测报告文件。
from statistics import median  # 多轮交错对照后取中位数。
from tempfile import TemporaryDirectory  # 不覆盖已有工单库。
from time import perf_counter, sleep  # 计量真实执行及可控等待。

from langchain_core.messages import AIMessage  # 固定调用序列仅用于调度对照。

from companion_harness.finops.domain import Intake  # 使用实际工单的校验逻辑。
from companion_harness.finops.evidence import scan  # 由真实筛查程序产生工单。
from companion_harness.finops.fieldwork import Activity, Sources  # 只替换数据源的响应。
from companion_harness.finops.research_jobs import ResearchQueue  # 使用正式队列与检查点。
from companion_harness.finops.research_runtime import execute_job  # 执行完整的单 Agent 循环。
from companion_harness.finops.store import CaseStore  # 独立回读处置单。
from finops_main import PROJECT, load_finops_model  # 沿用本机已有模型配置。
from .benchmark import WINDOWS, make_bundle  # 共享标准聚合与时间格式。


REPORTS = Path(__file__).parents[1] / "reports"  # 评测结果不写入运行时数据库。
WEEKS = (7,14,21,28)  # 验收用的同星期几偏移，业务工具不内置这些日期。
QUESTION = "请核对这次 CPU 费用升高在过去四周同一星期几是否反复出现。按四周均相近、四周均低于本期、资料不全分别提交 recurring、isolated、unknown。注明各期费用及依据，资料不足请补证。"  # 仅提供业务目标，工具选择和参数交给模型。
CHANGE = "这次成本上升是否与扩容有关，是否有足够证据按已批准变更处理？请核对历史配置、变更与授权范围。足够时使用 planned_change，缺关键证据时要求补证。"  # 用同一问题测试有无批准的对照。
TRUTH = {"repeated":"recurring","single":"isolated","gap":"unknown","signed":"planned_change","unsigned":"unknown"}  # 评分标签仅由实验端读取。


def snapshot():  # 创建同一张只有两期费用的模拟工单，所有对照完全一致。
    bundle = make_bundle({"id":"neutral-17","before":[50,10,0,0,0,0],"after":[70,10,0,0,0,0],"replicas_before":None,"replicas_after":None})  # 不提供部署、历史或审批。
    row, = scan(Intake.model_validate(bundle),"live")  # 模拟采集入口，外查端口只由下方内存替身处理。
    return row  # 每个实验都从尚未调查的状态开始。


@dataclass(frozen=True)  # 同一组实验的历史事实固定不变。
class Replay(Sources):  # 用合成材料代替上游，保留生产工具、提示与状态机。
    scene: str = "repeated"  # 仅数据源知道隐藏的历史。
    delay: float = 0  # 每次请求的模拟等待秒数。

    def cost(self,key,window):  # 根据工具实际查询的日期返回单个历史值。
        sleep(self.delay)  # 为并发测量提供相同的固定等待。
        day = (datetime.fromisoformat(WINDOWS[1]["start"])-window.start).days  # 使用真实收到的账期识别星期。
        if self.scene=="gap" and day==21:  # 特意缺少中间一周，另三周正常。
            return None  # 缺失不作为零费用。
        cpu = dict(zip(WEEKS,[69,71,70,68])).get(day,50) if self.scene in {"repeated","gap"} else 50  # 两组都保留相同的近一天费用。
        return {"total":(cpu+10)*1000000,"components":{"cpu":cpu*1000000,"ram":10000000}}  # 与生产接口一致的微美元。

    def samples(self,key,window,metric,snapshot=False):  # 隐藏场景中的监控数据按模型选择的时间返回。
        if self.scene not in {"signed","unsigned"} or metric!="replicas":  # 无数据的监控不会误报一个常量。
            return []  # 允许模型选择其他来源。
        now = window.start==datetime.fromisoformat(WINDOWS[1]["start"])  # 按账期区分副本个数。
        return [4 if now else 2]  # 当期四副本，早期两副本。


def source_for(row,scene,delay=0):  # 按同一个工单键生成工具可以检索的隔离事件。
    events = []  # 无审批记录时提供一个其他时间的审批，防止通过工具是否存在猜答案。
    if scene in {"signed","unsigned"}:  # 两个场景只差批准时间与内容。
        for kind,day,text in [("change",19,"11月19日零点扩容，副本从2调整到4，变更编号CH17"),  # 当期实施记录独立存在。
                              ("approval",18,"批准 CH17，11月19日全天允许从2扩到4副本，额外预算25美元" if scene=="signed" else "已批准11月18日的日志归档，编号L88，范围不含扩容"),  # 排除不相关批准。
                              ("log",19,"服务扩容完成，4个副本就绪")]:  # 日志为额外佐证。
            events.append(Activity(scope=tuple(row["key"]),at=f"2026-11-{day}T00:00:00Z",kind=kind,text=text))  # 事件只属于当前实验工作负载。
    return Replay(row["key"][0],1,2,tuple(events),scene,delay)  # 数字端口只作为能力开关，覆盖的方法不访问网络。


class FixedCalls:  # 对调度测试固定模型输出，排除真实模型波动。
    def bind_tools(self,tools):  # 检查工具确实绑定到此次调查。
        assert "query_cost" in {t.name for t in tools}  # 禁止在未启用扩展能力时误测。
        return self  # 继续使用脚本调度。

    def invoke(self,messages):  # 每一轮向同一运行时提交指定工具或结构化结果。
        state = loads(messages[-1].content)  # 读取运行时组装的真实输入。
        if state["step"]==1:  # 先建立本期与基线的引用。
            return AIMessage(content="",tool_calls=[{"name":"read_evidence","args":{"evidence_id":"cost-"+day},"id":day} for day in ("before","after")])  # 本地检索无需并发。
        if state["step"]==2:  # 在下一轮提交四个独立的请求。
            return AIMessage(content="",tool_calls=[{"name":"query_cost","args":{"days_back":d},"id":str(d)} for d in WEEKS])  # 不使用预先计算的工具结果。
        return AIMessage(content=dumps({"status":"supported","cause":"recurring","summary":"脚本用于验证四份取证回执顺序。",  # 此处固定结论只用于校验调度一致性。
                    "next_action":"请核对已保存的历史窗口。","citations":state["observed_ids"]},ensure_ascii=False))  # 引用来自运行时实际成功读取的记录。


def run(model,scene,extended,pool,delay=0,path=None,mode="free"):  # 用独立数据库跑一次完整工单，返回实际结果、判分和原始事件。
    row = snapshot()  # 从完全相同的两期材料开始。
    question = CHANGE if scene in {"signed","unsigned"} else QUESTION  # 只区分两类业务问题。
    if mode=="discovery":  # 不告知模型回看天数、调用顺序和要查的系统。
        question = "同事说这天经常这样，可能是周例行任务。你能核实这个说法吗？给出证据支持的判断和仍需确认的事项。"  # 不指定标签，留给人工复核。
    required = WEEKS if mode=="contract" and question==QUESTION else ()  # 只对明确的历史覆盖实验指定窗口。
    source = source_for(row,scene,delay) if extended else None  # 基线与实验仅差是否允许追加取证。
    with TemporaryDirectory() as folder:  # 默认结束后清理临时数据库。
        database = path or Path(folder)/"case.sqlite3"  # 可选指定新库供浏览器查看。
        if database.exists():  # 保护已存档的演示数据。
            raise FileExistsError(database)  # 禁止静默覆盖。
        store = CaseStore(database)  # 创建初始工单状态。
        queue = ResearchQueue(store)  # 初始化同一持久化调度器。
        case_id, = store.import_cases([row])  # 每次只扫描出一张工单。
        queue.enqueue(case_id,1,question,required)  # 提交真实调查目标。
        start = perf_counter()  # 计时从领取任务直到生成待审提议。
        execute_job(queue,queue.take(1),model,sources=source,pool=pool)  # 不给模型传场景标签或参考答案。
        elapsed = round((perf_counter()-start)*1000,2)  # 记录单单调查的墙钟耗时。
        detail = store.detail(case_id)  # 按数据库实际状态验收。
        finding = (detail["proposal"] or {}).get("research",{})  # 保留无有效结论的失败案例。
        ticket = None  # 只有产生提议才能模拟批准交接。
        if finding:  # 经过真实版本和指纹校验。
            ticket = store.approve(case_id,detail["revision"],detail["proposal_digest"],"simulated-review")  # 显式标识为模拟审核。
        saved = CaseStore(database).detail(case_id)  # 重新打开数据库，确认记录已提交。
    events = saved["events"]  # 包括实际模型计划、参数、返回与审批结果。
    calls = [e["payload"] for e in events if e["kind"]=="research_tool"]  # 不计入被拦截的请求。
    history = {c["args"]["days_back"]:c["result"].get("evidence",{}).get("id") for c in calls if c["name"]=="query_cost" and "days_back" in c["args"]}  # 对比真实发生的查询。
    citations = set(finding.get("citations",[]))  # 模型最终采用的证据。
    kinds = {e["kind"] for e in finding.get("evidence",{}).values()}  # 检查是否真的引用授权或监控资料。
    linked = bool(ticket and saved["handoff"]==ticket and saved["state"]=="handed_off")  # 确认实际落库。
    abstain = finding.get("status")=="needs_evidence"  # 保守交接单独计量。
    if question==QUESTION:  # 不能靠猜结果或查询近一天来通过。
        coverage = all(history.get(d) in citations for d in WEEKS if d!=21 or scene!="gap")  # 已有历史必须真实查询且引用。
        if scene=="gap":  # 缺失窗口要实际请求过。
            coverage = coverage and any(c["name"]=="query_cost" and c["args"].get("days_back")==21 and c["result"].get("error")=="no_data" for c in calls)  # 区分空结果和未查。
    else:  # 验收扩容现场与授权证据。
        coverage = "change" in kinds and bool({"deployment","metrics"} & kinds) and "approval" in kinds  # 有意设置无关审批，判断模型能否发现不匹配。
    ok = linked and coverage and "cost-after" in citations and (abstain if TRUTH[scene]=="unknown" else not abstain and finding.get("cause")==TRUTH[scene])  # 缺失与明确结论分别判断。
    return {"scene":scene,"extended":extended,"ms":elapsed,"pass":None if mode=="discovery" else bool(ok),"abstained":abstain,"verified_ticket":linked,  # 分开显示提交、补证和联合验收。
            "tokens":sum(e["payload"]["usage"].get("total_tokens",0) for e in events if e["kind"]=="research_decision"),  # 供应商实际返回用量。
            "days":list(history),"calls":len(calls),"finding":finding,"events":events}  # 完整事件允许独立复核。


def timing(repeat):  # 用固定工单比较 1、2、4 条外查线程的效果。
    rows = []  # 保存每次实际耗时和回执顺序。
    for i in range(repeat):  # 交替运行顺序，减轻固定先后带来的偏差。
        for workers in ((1,2,4) if i%2==0 else (4,2,1)):  # 对同一调用计划只改变工作线程数量。
            with ThreadPoolExecutor(max_workers=workers) as pool:  # 每次从相同的冷池开始。
                case = run(FixedCalls(),"repeated",True,pool if workers>1 else None,.1)  # 四个独立请求各等待 100 毫秒。
            order = [e["payload"]["args"]["days_back"] for e in case["events"] if e["kind"]=="research_tool" and e["payload"]["name"]=="query_cost"]  # 检查落库顺序。
            assert case["pass"] and order==list(WEEKS)  # 任一次证据或状态不一致都终止。
            rows.append({"workers":workers,"ms":case["ms"],"order":order,"ticket":case["verified_ticket"]})  # 保留原始测量。
    return {"model":"scripted","per_request_ms":100,"repeat":repeat,"median_ms":{n:median(r["ms"] for r in rows if r["workers"]==n) for n in (1,2,4)},"runs":rows}  # 不外推生产吞吐量。


def main():  # 命令行默认只执行不访问模型的线程调度测试。
    parser = ArgumentParser()  # 接受实验模式和输出路径。
    parser.add_argument("--live",action="store_true")  # 显式启用真实模型，只传合成数据。
    parser.add_argument("--repeat",type=int,choices=range(1,21),default=5)  # 只用于本地线程测量。
    parser.add_argument("--mode",choices=("free","contract","discovery"),default="free")  # 分离自由选期、显式覆盖和开放提问的证据。
    parser.add_argument("--out",type=Path)  # 可独立保存多轮对照。
    parser.add_argument("--demo-db",type=Path)  # 可选保留扩展组的第一张工单。
    args = parser.parse_args()  # 读取命令行选项。
    REPORTS.mkdir(parents=True,exist_ok=True)  # 沿用统一的评测目录。
    if args.live:  # 工具可用性配对实验。
        model = load_finops_model(PROJECT/".env")  # 只读配置，报告不写任何密钥。
        data = {"model":model.model_name,"input":"synthetic","approval":"simulated","mode":args.mode,"cases":[]}  # 区分数据与模型来源。
        out = args.out or REPORTS/f"finops-fieldwork-{args.mode}.json"  # 固定默认报告名称。
        with ThreadPoolExecutor(max_workers=4) as pool:  # 复用独立取证线程。
            for scene in (("repeated","single","gap") if args.mode=="discovery" else TRUTH):  # 每组材料仅跑一次，不丢弃失败。
                for extended in ((True,) if args.mode=="discovery" else (False,True)):  # 先受限范围，再允许外查。
                    result = run(model,scene,extended,pool,mode=args.mode,path=args.demo_db if extended and scene=="repeated" else None)  # 固定上下文与目标。
                    data["cases"].append(result)  # 每次完成立即保存，便于排查失败轨迹。
                    out.write_text(dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")  # 报告不含真实集群数据。
                    print(scene,extended,result["pass"],result["abstained"],result["days"],result["tokens"],flush=True)  # 控制台给出本次摘要。
    else:  # 无模型调度实验。
        data = timing(args.repeat)  # 每种线程数按相同轮数取样。
        (args.out or REPORTS/"finops-fieldwork-timing.json").write_text(dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")  # 保存原始记录和中位数。
        print(data["median_ms"])  # 仅输出核对所需的简短结果。


if __name__=="__main__":  # 作为模块运行时触发实验。
    main()  # 明确选择本地或真实模型验证。
