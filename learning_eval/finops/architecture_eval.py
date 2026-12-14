"""按工单配对、轮换顺序，对照三种架构，失败保留在分母中。"""

from argparse import ArgumentParser  # 显式选择真实模型、轮数及运行编号。
from concurrent.futures import ThreadPoolExecutor  # 限制同一时刻在测的工单组数。
from hashlib import sha256  # 固定影响结果的输入、代码及配置。
from itertools import permutations  # 用全部六种先后顺序平衡组间偏差。
from json import dumps, loads  # 原始结果按单次运行保存。
from pathlib import Path  # 限定各次测量的产物目录。
from random import Random  # 保证排程可复现。
from tempfile import TemporaryDirectory  # 每张工单使用独立数据库。
from time import perf_counter  # 墙钟时间包含实际模型、工具及模拟审批。

from companion_harness.finops.research_jobs import ResearchQueue  # 入口与工作台一致。
from companion_harness.finops.research_runtime import MAX_STEPS, MAX_CALLS, execute_job  # 复用原始执行循环。
from companion_harness.finops.store import CaseStore  # 真实事务和独立重开。
from finops_main import PROJECT, load_finops_model  # 只使用本项目已经配置的模型。
from .architecture_cases import CASES, materials, score  # 测试端只将问题、合成数据和授权工具交给执行端。
from .architecture_policy import ARMS, Policy  # 共用同一个决策接口。
from .fieldwork_eval import REPORTS, WEEKS  # 预设输出目录和公开任务要求。


def evaluate(model,case,arm,cycle,*,profile='baseline'):  # 启动独立试验并保存模型级、回执级和数据库级核对信息。
    row,source = materials(case)  # 复制一份相同的输入，避免多组分享已读取的回执。
    return evaluate_materials(model, case, arm, cycle, profile, row, source, (),
                              WEEKS if case.topic=="week" else (), score, case.topic, case.expected)


def evaluate_materials(model, case, arm, cycle, profile, row, source, documents, offsets,
                       scorer, topic, expected, *, constraints=()):
    from companion_harness.finops.research_sources import Record
    policy = Policy(arm,topic,model)  # 不传隐藏答案。
    error,ticket,elapsed = None,False,0  # 失败时仍报告真实阶段和已发生的调用。
    with TemporaryDirectory() as temp, ThreadPoolExecutor(max_workers=4) as pool:  # 每条任务最多四个只读工具并发。
        path = Path(temp)/"run.sqlite3"  # 不触碰生产工单与历史评测数据。
        store = CaseStore(path)  # 初始化全新工单。
        queue = ResearchQueue(store,lease_seconds=300,profile=profile)  # 时间覆盖九次模型请求，避免网络慢时丢租约。
        key, = store.import_cases([row])  # 应精确筛出一条。
        revision = queue.add_sources(key,1,[Record.model_validate(d) for d in documents]) if documents else 1
        queue.enqueue(key,revision,case.question,offsets,constraints=constraints)  # 明确四周目标的工单额外核对覆盖，所有组一致。
        started = perf_counter()  # 不计算首次建库和导入时间。
        try:  # 单次试验出错也必须保留。
            execute_job(queue,queue.take(1),policy,sources=source,pool=pool)  # 调用正式程序而非复制一份调度逻辑。
            detail = store.detail(key)  # 判断能否进入审批。
            if detail["state"]=="review":  # 只对通过程序校验的提议执行模拟交接。
                ack = store.approve(key,detail["revision"],detail["proposal_digest"],"simulated-review")  # 使用版本和指纹校验。
                saved = CaseStore(path).detail(key)  # 从新连接读取实际结果。
                ticket = bool(saved["state"]=="handed_off" and ack==saved["handoff"] and ack["research"]==detail["proposal"]["research"])  # 不能只靠模型声称完成。
            else:  # 模型预算耗尽也算一次尝试。
                error = detail["error"] or "no_proposal"  # 保留失败类型。
        except Exception as exc:  # 保存异常类型，避免意外持久化供应商响应或请求头。
            error = type(exc).__name__  # 请求失败不重抽好结果。
        elapsed = round((perf_counter()-started)*1000,2)  # 真实工单墙钟，不把并发模型时间相加。
        final = store.detail(key)  # 数据库关闭前提取完整业务轨迹。
    calls = [e["payload"] for e in final["events"] if e["kind"]=="research_tool"]  # 只统计实际执行的调用。
    finding = (final["proposal"] or {}).get("research",{})  # 保留未交付时的空结果。
    grade = scorer(case,calls,finding,ticket)  # 将输出与独立的预先标注比较。
    trace = policy.trace  # 只认实际向模型客户端发送的请求。
    usage = [e.get("usage",{}).get("total_tokens") for e in trace]  # 缺失值不能当作零。
    tokens = sum(usage) if usage and None not in usage else None  # 合计包括所有专员和审核请求。
    return {"case":case.name,"family":case.family,"arm":arm,"cycle":cycle,"expected":expected,  # 配对键和真值只在评测端写入。
            "elapsed_ms":elapsed,"error":error,"tokens":tokens,"model_calls":len(trace),"tools":len(calls),  # 计量完整运行。
            "score":grade,"finding":finding,"requests":trace,"events":final["events"]}  # 保存实际角色输入、工具调用、拒绝和最终状态。


def schedule(repeat):  # 每一轮每张工单的三个策略相邻执行，三组所处位置数量完全相等。
    orders = tuple(permutations(ARMS))  # 依次取六种排列。
    for cycle in range(1,repeat+1):  # 每轮变化次序，但保持预先确定。
        groups = [(case,orders[(i+cycle-1)%len(orders)]) for i,case in enumerate(CASES)]  # 每轮每种顺序使用两次。
        Random(20261213+cycle).shuffle(groups)  # 打散业务类型与请求时段。
        for case,order in groups:  # 单个配对内部依次执行，避免模型复用上一次的消息。
            yield cycle,case,order  # 返回独立工单和架构顺序。


def fingerprint():  # 防止以不同策略或场景继续同一个批次。
    files = [*Path(__file__).parent.glob("architecture_*.py"),Path(__file__).with_name("fieldwork_eval.py"),  # 包括评测代码与合成源。
             Path(__file__).with_name("benchmark.py"),PROJECT/"finops_main.py",*(PROJECT/"companion_harness"/"finops").glob("*.py")]  # 包括真实执行逻辑。
    return {p.relative_to(PROJECT).as_posix():sha256(p.read_bytes()).hexdigest() for p in sorted(files)}  # 只保存代码摘要。


def main():  # 允许明确启动真实模型实验并断点续测，默认只展示计划。
    parser = ArgumentParser()  # 参数只控制排程与输出，不修改验收标准。
    parser.add_argument("--live",action="store_true")  # 仅显式开启后调用模型。
    parser.add_argument("--repeat",type=int,choices=(1,2,3),default=2)  # 固定少量重复次数。
    parser.add_argument("--workers",type=int,choices=(1,2,3),default=2)  # 限制并行工单数。
    parser.add_argument("--batch",choices=("main","check"),default="main")  # 只允许在指定的报告目录保存结果。
    args = parser.parse_args()  # 解析本次配置。
    plan = list(schedule(args.repeat))  # 在看到真实模型结果前固定顺序。
    print(f"{len(CASES)} cases, {len(plan)*3} attempts, up to {MAX_STEPS} model calls and {MAX_CALLS} tools per attempt",flush=True)  # 默认不产生费用。
    if not args.live:  # 本机仅打印运行规模。
        return  # 不读取模型密钥。
    model = load_finops_model(PROJECT/".env")  # 只向模型服务发送合成材料。
    output = REPORTS/f"finops-architecture-{args.batch}"  # 将批次分开保存。
    output.mkdir(parents=True,exist_ok=True)  # 允许第一次创建。
    meta = {"model":model.model_name,"repeat":args.repeat,"workers":args.workers,"temperature":model.temperature,"limit":MAX_STEPS,  # 记录共同配置。
            "materials":"synthetic","review":"simulated","code":fingerprint(),"plan":[[c,t.name,list(a)] for c,t,a in plan]}  # 可检查重复和漏项。
    manifest = output/"manifest.json"  # 继续执行时只允许完全相同的计划。
    if manifest.exists():  # 已有批次需检查配置。
        if loads(manifest.read_text(encoding="utf-8"))!=meta:  # 不允许改完提示后悄悄补同一批。
            raise ValueError("批次配置已变化，请使用另一目录")  # 防止结果混淆。
    else:  # 新批次先落盘约定。
        manifest.write_text(dumps(meta,ensure_ascii=False,indent=2),encoding="utf-8")  # 不保存模型凭据或上游地址。

    def group(job):  # 同一工单的三组按排程依次运行，每组均使用独立数据库。
        cycle,case,order = job  # 拆出行号、业务问题和策略顺序。
        for arm in order:  # 不按上一个输出改变下一个实验。
            target = output/f"{case.name}-{cycle}-{arm}.json"  # 唯一可重放记录。
            if target.exists():  # 已结束的失败也保留，不重复请求。
                continue  # 仅续跑缺少的尝试。
            result = evaluate(model,case,arm,cycle)  # 实际调用模型生成取证与提案。
            temp = target.with_suffix(".part")  # 中途退出不生成看似完成的 JSON。
            temp.write_text(dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")  # 每次尝试独立存档。
            temp.replace(target)  # 完整结果才可纳入统计。
            print(cycle,case.name,arm,result["score"]["ok"],result["error"],result["tokens"],result["elapsed_ms"],flush=True)  # 简要报告进度。
            if result["error"] and not any(r.get("usage") for r in result["requests"]):  # 没有任何模型回复时先排查连接。
                raise RuntimeError(result["error"])  # 防止批量触发重复网络失败。

    with ThreadPoolExecutor(max_workers=args.workers) as jobs:  # 控制并发工单总量。
        for cycle in range(1,args.repeat+1):  # 重复轮次依次进行。
            list(jobs.map(group,[job for job in plan if job[0]==cycle]))  # 等待一轮完整结束。


if __name__=="__main__":  # 单独执行命令时才启动。
    main()  # 默认干跑，不调用模型。
