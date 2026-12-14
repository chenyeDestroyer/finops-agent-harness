"""从已保存的试验记录离线重算，不调用模型，也不重写原始评分。"""

from argparse import ArgumentParser  # 选择原始试验批次。
from collections import Counter  # 统计分角色请求量及失败类型。
from decimal import Decimal  # 金额统一换成微美元再比较。
from itertools import combinations  # 在相同任务和轮次内两两比较。
from json import dumps, loads  # 只读原始 JSON，汇总另存。
from math import ceil  # 使用最近秩定义 P95。
from re import findall  # 提取合成审批文本中的明确预算。
from statistics import mean, median  # 统计真实工单的时间与费用。

from companion_harness.finops.evidence import json_text  # 重算动态输入字节数。
from companion_harness.finops.research_runtime import CONTEXT_BYTES, MAX_CALLS, MAX_STEPS, Finding  # 与正式提交的结构校验一致。
from .architecture_cases import CASES, FAMILIES, score  # 使用实验前定义的答案与评分函数。
from .architecture_eval import REPORTS, fingerprint, schedule  # 核对当时的实验代码、计划与完整性。
from .architecture_policy import ARMS  # 保持表格列顺序稳定。


LABELS = {"fixed":"固定工作流","single":"单 Agent","multi":"多 Agent"}  # 同一标签用于各张表。


def receipts(row):  # 只统计真正进入执行器的工具请求。
    return [e["payload"] for e in row["events"] if e["kind"]=="research_tool"]  # 不算模型仅提出的调用。


def validate(row,case,cycle,arm):  # 从轨迹核对交接、用量和判分，拒绝漏项、混批及分数漂移。
    job = f"{case.name}-{cycle}-{arm}"  # 方便定位具体文件。
    if (row["case"],row["family"],row["cycle"],row["arm"],row["expected"])!=(case.name,case.family,cycle,arm,case.expected):  # 防止错配。
        raise ValueError(job+" 工单身份与计划不一致")  # 不能用另一轮的成绩替补。
    calls,trace = receipts(row),row["requests"]  # 分开计算模型请求和工具执行量。
    usage = [r.get("usage",{}).get("total_tokens") for r in trace]  # 供应商可能未返回用量。
    tokens = sum(usage) if usage and None not in usage else None  # 有一个请求未知则整单未知。
    if tokens!=row["tokens"] or len(trace)!=row["model_calls"] or len(calls)!=row["tools"]:  # 同时检查存量计数。
        raise ValueError(job+" 用量不一致")  # 避免漏算专员、复核与失败请求。
    if len(trace)>MAX_STEPS or len(calls)>MAX_CALLS:  # 全角色共享上限。
        raise ValueError(job+" 超出调用预算")  # 保证比较条件一致。
    for r in trace:  # 检查模型实际收到的公开题目和动态上下文。
        if r["context"]["question"]!=case.question or len(json_text(r["context"]).encode())!=r["bytes"] or r["bytes"]>CONTEXT_BYTES:  # 不计系统说明和工具定义。
            raise ValueError(job+" 输入不一致")  # 保存按角色组装后的真实输入。
    approved = any(e["kind"]=="handoff_approved" for e in row["events"])  # 使用轨迹与运行时重开数据库的结果互证。
    if score(case,calls,row["finding"],approved)!=row["score"]:  # 三项都从原始记录重算。
        raise ValueError(job+" 交接或评分不一致")  # 不允许用事后分析改主成绩。


def read_batch(folder,variants=None,hashes=None):  # 只允许完整、同版的实验进入分析。
    meta = loads((folder/"manifest.json").read_text(encoding="utf-8"))  # 读取实验开始时的清单。
    plan = list(schedule(meta["repeat"]))  # 独立生成一遍计划。
    if meta["code"]!=(hashes or fingerprint()) or meta["plan"]!=[[n,c.name,list(a)] for n,c,a in plan]:  # 防止不同版本的评分混在一起。
        raise ValueError("实验代码或排程有变化，请用原版评测环境复核")  # 不自动重跑付费请求。
    by_name = {case.name:case for case in variants or CASES}  # 复测仅按编号换题面，仍执行原计划。
    files = {f"{c.name}-{n}-{a}.json":(by_name[c.name],n,a) for n,c,order in plan for a in order}  # 每次计划一份原始记录。
    if set(files)!={p.name for p in folder.glob("*.json") if p.name!="manifest.json"}:  # 拒绝只保留成功的结果。
        raise ValueError("批次中有缺失或多余的试验文件")  # 留待核对原始运行。
    rows = []  # 后续仅在内存中处理。
    for name,identity in files.items():  # 按计划顺序核对每一份。
        row = loads((folder/name).read_text(encoding="utf-8"))  # 原始记录不回写。
        validate(row,*identity)  # 独立检查预算与证据。
        rows.append(row)  # 保留全部失败。
    return meta,rows  # 报表按同一数据集汇总。


def stats(rows):  # 所有尝试参与成功率和延迟，已知整单用量单独列分母。
    tokens = [r["tokens"] for r in rows if r["tokens"] is not None]  # 未知不按零处理。
    elapsed = sorted(r["elapsed_ms"] for r in rows)  # 包括错误返回的耗时。
    grades = [r["score"] for r in rows]  # 严格交付和证据完整性分开计算。
    invalid = [r for r in rows if r["family"] in ("direct","chain") and r["expected"]=="unknown"]  # 应暂停的审批任务。
    return {"n":len(rows),"passed":sum(s["ok"] for s in grades),"decision":sum(s["decision"] for s in grades),  # 严格结果和标签质量。
            "ticket":sum(s["ticket"] for s in grades),"complete":sum(not s["missing"] for s in grades),  # 交接和完整引用。
            "covered":sum(s["covered"] for s in grades),"needed":sum(s["needed"] for s in grades),  # 按证据项统计。
            "wrong_confirmation":sum(s["wrong_confirmation"] for s in grades),  # 包括标签不一致，与错误放行分开。
            "invalid_approvals":len(invalid),"false_approvals":sum(r["finding"].get("status")=="supported" for r in invalid),  # 未产出提议不计为放行。
            "tokens_known":len(tokens),"tokens_sum_known":sum(tokens),"tokens_mean":round(mean(tokens),1) if tokens else None,  # 只计算完整账本。
            "median_ms":round(median(elapsed),2),"p95_ms":elapsed[ceil(.95*len(rows))-1],  # 工单端到端时长。
            "model_calls":sum(r["model_calls"] for r in rows),"tools_mean":round(mean(r["tools"] for r in rows),2),  # 模型调用总量和平均工具量。
            "roles":dict(Counter(q["role"] for r in rows for q in r["requests"])),"errors":dict(Counter(r["error"] for r in rows if r["error"]))}  # 全角色和技术失败均可核查。


def budget_replay(row):  # 事后诊断，仅对提出计划内交接的结果独立检查金额上限。
    finding = row["finding"]  # 不传入参考答案、工单编号或隐藏金额。
    if finding.get("status")!="supported" or finding.get("cause")!="planned_change":  # 补证提议不在本检查的适用范围。
        return "skip"  # 不替代模型作决定。
    docs = {e["id"]:e for c in receipts(row) if (e:=c["result"].get("evidence")) and e["id"] in finding["citations"]}  # 只看实际引用的原文。
    limits = [v for e in docs.values() if e["kind"]=="approval" for v in findall(r"额外预算([0-9]+(?:\.[0-9]+)?)美元",e["text"])]  # 只适配这批合成格式。
    amounts = [docs.get(k,{}).get("values",{}).get("total",{}) for k in ("cost-before","cost-after")]  # 审核两期总额。
    if len(limits)!=1 or any(a.get("unit")!="microUSD" or "value" not in a for a in amounts):  # 含糊或单位不支持时人工核对。
        return "manual"  # 不允许按默认金额推测。
    delta = Decimal(amounts[1]["value"])-Decimal(amounts[0]["value"])  # 保持微美元精度。
    return "over" if delta>Decimal(limits[0])*1000000 else "within"  # 等于预算上限也在批准范围内。


def review_delta(row,case):  # 对同一轨迹的草案和交接结果做事后配对，避免冒充独立消融实验。
    first = next((q for q in row["requests"] if q["role"]=="review"),None)  # 只看首版草案。
    if not first:  # 可能在主调查员请求时失败。
        return "no_draft"  # 未进入复核。
    try:  # 草案可能尚未满足最终结构契约。
        draft = Finding.model_validate_json(first["context"]["draft"].strip().removeprefix("```json").removesuffix("```").strip()).model_dump()  # 校验字段和上限。
    except (ValueError,AttributeError):  # 不把无法解析的初稿当成正确结果。
        return "invalid_draft"  # 单独列示。
    before = score(case,receipts(row),draft,True)["ok"]  # 草案只比较类别与引用，未执行审批。
    after = row["score"]["ok"]  # 实际交付须满足完整验收。
    return ("pass" if before else "fail")+"_"+("pass" if after else "fail")  # 不把时间先后当作因果证明。


def analyze(rows):  # 汇总主成绩、分任务结果、成对输赢与诊断。
    by_arm = {a:[r for r in rows if r["arm"]==a] for a in ARMS}  # 按架构分组。
    answers = {c.name:c for c in CASES}  # 供草案离线核对。
    pairs = {(r["case"],r["cycle"]):{} for r in rows}  # 同一张工单同一轮互相比较。
    for r in rows:  # 严格得分不改动。
        pairs[r["case"],r["cycle"]][r["arm"]] = r["score"]["ok"]  # 真值和证据一起计入。
    wins = {f"{a}/{b}":dict(Counter("tie" if v[a]==v[b] else a if v[a] else b for v in pairs.values())) for a,b in combinations(ARMS,2)}  # 同过同败均打平。
    stable = {a:sum(all(r["score"]["ok"] for r in group if r["case"]==c.name) for c in CASES) for a,group in by_arm.items()}  # 所有轮次均成功的工单数。
    outcomes = {a:{f:stats([r for r in group if r["family"]==f]) for f in FAMILIES} for a,group in by_arm.items()}  # 跨期和直接审批分层。
    draft = {f"{r['case']}-{r['cycle']}":review_delta(r,answers[r["case"]]) for r in by_arm["multi"]}  # 审阅前后是否变化。
    checks = {a:dict(Counter(map(budget_replay,group))) for a,group in by_arm.items()}  # 仅用于发现可拦截的超预算提议。
    routed = [r for r in rows if r["arm"]==("single" if answers[r["case"]].topic=="change" else "fixed")]  # 仅用派单时已知的公开任务类型择取旧轨迹。
    return {"arms":{a:stats(group) for a,group in by_arm.items()},"families":outcomes,"wins":wins,"stable":stable,  # 预先约定的严格对照。
            "posthoc":{"drafts":draft,"budget":checks,"topic_route":stats(routed)}}  # 后验分析与原成绩分开。


def markdown(folder,meta,rows,summary):  # 生成人可读表格并给每次尝试保留原始链接。
    title = "明确判定条件的补充实验" if meta.get("variant") else "主实验"  # 补充实验不可冒充留出集。
    lines = [f"# FinOps 三种架构的逐单结果 · {title}","",  # 可独立阅读，不依赖可视化服务。
             f"模型 {meta['model']}，温度 {meta['temperature']}。{len(CASES)} 张合成工单，每组各跑 {meta['repeat']} 轮，共 {len(rows)} 次。真实调用模型，工具回放合成资料，SQLite 交接由程序模拟审批。","",  # 说明来源。
             "## 整体验收","",  # 分开展示决策正确率和交付成功率。
             "| 方式 | 严格通过 | 状态与类别正确 | 引用完整 | 落库 | 每轮都通过的工单 | 不合规审批被误判为计划内 |",  # 主表表头。
             "|---|---:|---:|---:|---:|---:|---:|"]  # 对齐数值。
    for a,v in summary["arms"].items():  # 各渠道分母一致。
        n = v["n"]  # 含无最终结论的尝试。
        lines.append(f"| {LABELS[a]} | {v['passed']}/{n} | {v['decision']}/{n} | {v['complete']}/{n} | {v['ticket']}/{n} | {summary['stable'][a]}/{len(CASES)} | {v['false_approvals']}/{v['invalid_approvals']} |")  # 真实审批未执行。
    lines.extend(["","严格通过要求状态和类别正确、必要证据齐全、模拟交接后能重新读出一致的处置单。数据确实缺失时，必须查到空结果。审批列的分母含无提议的技术失败。","",  # 解释假阳性。
                  "## 单次资源与时间","",  # 独立列出用量缺失占比。
                  "| 方式 | 模型请求总数 | 平均工具数 | 平均 Token | 用量完整次数 | 完整记录 Token 合计 | 中位秒数 | P95 秒数 |",  # 最近秩定义。
                  "|---|---:|---:|---:|---:|---:|---:|---:|"])  # 统一单位。
    for a,v in summary["arms"].items():  # 失败时长保留。
        lines.append(f"| {LABELS[a]} | {v['model_calls']} | {v['tools_mean']:.2f} | {v['tokens_mean']} | {v['tokens_known']}/{v['n']} | {v['tokens_sum_known']} | {v['median_ms']/1000:.2f} | {v['p95_ms']/1000:.2f} |")  # 每工单等权。
    lines.extend(["","延迟从领取任务到模拟审批回读或失败返回，包含模型网络等待。Token 覆盖所有角色，仅在当单所有请求都有用量时计入平均。","",  # 明确计算口径。
                  "## 分场景结果","", "| 任务 | 固定工作流 | 单 Agent | 多 Agent |","|---|---:|---:|---:|"])  # 便于选型。
    for family,label in FAMILIES.items():  # 不按结果重分组。
        scores = [summary["families"][a][family] for a in ARMS]  # 按约定顺序取值。
        lines.append(f"| {label} | "+" | ".join(f"{v['passed']}/{v['n']}" for v in scores)+" |")  # 逐项列出分母。
    lines.extend(["","## 每张工单的原始轨迹","","各格按轮次排列。点击结果可看实际的角色输入、选用的工具、参数、回执和最终提议。","",  # 链接只指向同批次。
                  "| 编号 | 业务 | 参考类别 | 固定工作流 | 单 Agent | 多 Agent |","|---|---|---|---|---|---|"])  # 便于定位。
    for case in CASES:  # 按工单号组织各轮结果。
        cells = []  # 每格一组实验。
        for a in ARMS:  # 每个单元格显示各轮结果。
            links = []  # 同组的重复试验相邻展示。
            for r in sorted((r for r in rows if r["case"]==case.name and r["arm"]==a),key=lambda r:r["cycle"]):  # 顺序不随排程改变。
                outcome = "通过" if r["score"]["ok"] else r["error"] or ("缺引用" if r["score"]["missing"] else r["finding"].get("cause","未交付"))  # 显示错误类别。
                links.append(f"[{outcome}]({folder.name}/{case.name}-{r['cycle']}-{a}.json)")  # 保留失败样本。
            cells.append(" · ".join(links))  # 按轮次区分。
        lines.append(f"| {case.name} | {FAMILIES[case.family]} | {case.expected} | "+" | ".join(cells)+" |")  # 每行一张工单。
    route = summary["posthoc"]["topic_route"]  # 不使用隐藏的跨期标签。
    lines.extend(["","## 追加的离线分析","",  # 与真实试验分开。
                  f"按公开题型选择已有结果，周期与负载用固定流程，全部审批问题用单 Agent。拼接后通过 {route['passed']}/{route['n']}，用量完整 {route['tokens_known']} 次，合计 {route['tokens_sum_known']} Token。这个规则来自观察结果后的复盘，需要新工单验证。","",  # 禁止宣称独立验证。
                  f"[完整统计与复核前后对比]({folder.name}-summary.json) · [批次清单]({folder.name}/manifest.json)"])  # 原始输入与诊断可复核。
    return "\n".join(lines)+"\n"  # 标准 Markdown 文件。


def main():  # 默认离线读主实验。
    parser = ArgumentParser()  # 输出和原始记录分开。
    parser.add_argument("--batch",choices=("main","check"),default="main")  # 复测时指定独立批次。
    parser.add_argument("--verify-archive",action="store_true",help="只核验历史评分与存档摘要，不续跑模型，不覆盖报告")
    args = parser.parse_args()
    if args.verify_archive:
        from .recheck_contract import TASKS, hashes
        for name, variants, current in [("main",None,fingerprint()),("contract",TASKS.values(),hashes())]:
            archived = REPORTS/f"finops-architecture-{name}"
            frozen = loads((archived/"manifest.json").read_text(encoding="utf-8"))["code"]
            def evaluators(index):
                return {k:v for k,v in index.items() if k.startswith("learning_eval/")}
            if evaluators(frozen)!=evaluators(current):
                raise ValueError("历史评测代码已变化，不能复核")
            _,records = read_batch(archived,variants,frozen)
            saved = loads((REPORTS/f"{archived.name}-summary.json").read_text(encoding="utf-8"))
            if analyze(records)!=saved:
                raise ValueError("重算结果和存档不一致")
            print(name,len(records),"scores verified. Runtime differs:",frozen!=current)
        return
    folder = REPORTS/f"finops-architecture-{args.batch}"  # 不接受任意写入路径。
    meta,rows = read_batch(folder)  # 任一校验失败则停止发布。
    summary = analyze(rows)  # 重算统计。
    report = markdown(folder,meta,rows,summary)  # 汇总前不再发模型请求。
    target = REPORTS/f"{folder.name}-summary.md"  # 和原始结果目录并列。
    target.with_suffix(".json").write_text(dumps(summary,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")  # 保留完整数值。
    target.write_text(report,encoding="utf-8")  # 原始文件保持不变。
    print(target)  # 显示实际落盘位置。


if __name__=="__main__":  # 允许测试导入各个函数。
    main()  # 仅在命令行运行时输出汇总。
