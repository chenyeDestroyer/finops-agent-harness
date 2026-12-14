"""从批次的完整轨迹重新计分，导出仅含合成证据的浏览器报告。"""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from itertools import chain
from json import dumps, loads
from math import ceil
from pathlib import Path
from random import Random
from statistics import mean

from .fieldwork_eval import REPORTS
from .harness_ablation import failure, observations
from .paired_cases import TEST, grade, oracle


def read(path):
    return loads(path.read_text(encoding="utf8"))


def ratio(a,b):
    return round(a/b*100,2) if b else None


def replay(case,row):
    if row["case"]!=case.name or row["expected"]!=oracle(case):
        raise ValueError("题面或答案版本发生变化")
    events = row["events"]
    tools = [ev["payload"] for ev in events if ev["kind"]=="research_tool"]
    decisions = [ev["payload"] for ev in events if ev["kind"]=="research_decision"]
    contexts = [ev["payload"] for ev in events if ev["kind"]=="research_context"]
    if len(contexts)>9 or len(tools)>18 or any(c["bytes"]>6400 for c in contexts):
        raise ValueError("执行预算不合规")
    receipt = [ev for ev in events if ev["kind"]=="handoff_approved"]
    if bool(receipt)!=row["score"]["ticket"] or len(receipt)>1:
        raise ValueError("交接不一致")
    score = grade(case,tools,row["finding"],bool(receipt))
    if score!=row["score"]:
        raise ValueError("评分不一致")
    usage = [d["usage"].get("total_tokens") for d in decisions]
    if row["tokens"] is not None and (len(usage)!=len(contexts) or None in usage or sum(usage)!=row["tokens"]):
        raise ValueError("模型账单不一致")
    # 按证据编号复算一次，防止把模型发出的调用请求当成执行结果。
    returned = [call["result"]["evidence"]["id"] for call in tools if "evidence" in call["result"]]
    metrics = observations(row)
    if metrics["evidence_repeats"]!=len(returned)-len(set(returned)):
        raise ValueError("复用与实际重复读取混淆")
    timeline = []
    for c in contexts:
        step = c["step"]
        timeline.append(dict(step=step,bytes=c["bytes"],facts=len(c["context"].get("facts",[])),
            visible=c["available_tools"],idle=c.get("idle_rounds",0),
            action=c.get("final_reason"),tokens=next((d["usage"].get("total_tokens") for d in decisions if d["step"]==step),None),
            reads=[{"name":r["name"],"args":r["args"],"result":r["result"],"parallel":r.get("parallel_batch")} for r in tools if r["step"]==step],
            reused=list(chain.from_iterable(d.get("reused",[]) for d in decisions if d["step"]==step)),
            rejected=[e["payload"]["reason"] for e in events if e["kind"]=="research_rejected" and e["payload"]["step"]==step]))
    finding = row["finding"]
    return dict(name=case.name,family=case.family,profile=row["profile"],score=score,
                reason=failure(row),cause=finding.get("cause"),summary=finding.get("summary"),
                citations=finding.get("citations",[]),tokens=row["tokens"],latency=row["elapsed_ms"],
                requests=len(contexts),tools=len(tools),**metrics,timeline=timeline,
                intake=[r["result"].get("evidence",{}).get("id") for r in tools if r["step"]==0],
                escalation=next((ev["payload"]["escalation"] for ev in events if ev["payload"].get("escalation")),None))


def group(rows):
    reads = sum(r["evidence_reads"] for r in rows)
    repeated = sum(r["evidence_repeats"] for r in rows)
    tokens = [r["tokens"] for r in rows if r["tokens"] is not None]
    passed = sum(r["score"]["ok"] for r in rows)
    return dict(n=len(rows),passed=passed,rate=ratio(passed,len(rows)), token_samples=len(tokens),
                mean_tokens=round(mean(tokens),2) if tokens else None,reads=reads,repeated=repeated,
                duplicate_rate=ratio(repeated,reads),queries=sum(r["external"] for r in rows),
                repeated_external=sum(r["duplicate"] for r in rows),reused=sum(r["reuse"] for r in rows),
                wrong_confirmation=sum(r["score"]["wrong_confirmation"] for r in rows),
                median_steps=sorted(r["requests"] for r in rows)[len(rows)//2],
                p95_ms=sorted(r["latency"] for r in rows)[ceil(len(rows)*.95)-1],
                reasons=dict(Counter(r["reason"] for r in rows)))


def paired(cases,end='focused'):
    both = [(c["runs"]["baseline"],c["runs"][end]) for c in cases]
    pairs = [(a,b) for a,b in both if a["tokens"] is not None and b["tokens"] is not None]
    def reduction(batch):
        if not batch:
            return None
        ta = sum(a["tokens"] for a,b in batch)
        tb = sum(b["tokens"] for a,b in batch)
        return ratio(ta-tb,ta)
    gains = [c["name"] for c in cases if not c["runs"]["baseline"]["score"]["ok"] and c["runs"][end]["score"]["ok"]]
    losses = [c["name"] for c in cases if c["runs"]["baseline"]["score"]["ok"] and not c["runs"][end]["score"]["ok"]]
    strata = defaultdict(list)
    for a,b in both:
        strata[a["family"]].append((a,b))
    rng = Random(92114)
    rates,usage = [],[]
    for _ in range(3000):
        sample = [pair for group in strata.values() for pair in rng.choices(group,k=len(group))]
        rates.append(round(100*mean(int(b["score"]["ok"])-int(a["score"]["ok"]) for a,b in sample),2))
        if len(pairs)==len(both):
            usage.append(reduction(sample))
    def interval(series):
        if series:
            series.sort()
            return [series[74],series[2924]]
    return dict(gains=gains,losses=losses,paired_tokens=len(pairs),token_reduction=reduction(pairs),
                token_ci=interval(usage),pass_delta_ci=interval(rates))


def export(folder,preview=False,regression=None):
    manifest = read(folder/"manifest.json")
    arms = manifest["profiles"]
    if manifest["split"]!="test" or not manifest["synthetic"] or arms!=["baseline","brief","focused"]:
        raise ValueError("只能导出三组配对的合成复核批次")
    dest = folder
    batches = [folder.name]
    if regression:
        reg = read(regression/"manifest.json")
        if reg["profiles"] != ["audited"] or any(reg[k] != manifest[k] for k in ("model","temperature","split","synthetic")):
            raise ValueError("回归批次必须使用同一模型、题库和采样配置")
        path = "learning_eval/finops/paired_cases.py"
        if reg["files"][path] != manifest["files"][path] or [x[0] for x in reg["plan"]] != [x[0] for x in manifest["plan"]]:
            raise ValueError("回归批次变更了案例或评分条件")
        dest = regression
        arms = [*arms,"audited"]
        batches.append(regression.name)
    cases = []
    for c in TEST:
        sources = {a:(regression if a=="audited" else folder)/f"{c.name}-{a}.json" for a in arms}
        if preview and not all(p.exists() for p in sources.values()):
            continue
        runs = {a:replay(c,read(p)) for a,p in sources.items()}
        if any(run["profile"]!=name for name,run in runs.items()):
            raise ValueError("策略不一致")
        cases.append(dict(name=c.name,family=c.family,expected=oracle(c),question=c.question,runs=runs))
    if not cases:
        raise ValueError("暂无成组的轨迹")
    stats = {a:group([c["runs"][a] for c in cases]) for a in arms}
    result = dict(model=manifest["model"],batch=" + ".join(batches),arms=arms,groups=stats,paired=paired(cases,arms[-1]),
                  contrasts={a:paired(cases,a) for a in arms[1:]},
                  families={f:{a:group([c["runs"][a] for c in cases if c["family"]==f]) for a in arms}
                            for f in sorted({c["family"] for c in cases})},preview=preview)
    if not preview:
        (dest/"verified.json").write_text(dumps(result,ensure_ascii=False,indent=2),encoding="utf8")
    faults = read(REPORTS/"finops-v11-faults.json")
    return {**result,"cases":cases,"faults":{k:v for k,v in faults.items() if k!="rows"}}


def main():
    parser = ArgumentParser()
    parser.add_argument("--preview",action="store_true")
    parser.add_argument("--provider",choices=("m3","deepseek"),default="m3")
    parser.add_argument("--batch",type=int,default=1)
    parser.add_argument("--regression-batch",type=int)
    args = parser.parse_args()
    folder = REPORTS/f"finops-paired-test-{args.provider}-{args.batch}"
    regression = (REPORTS/f"finops-paired-test-{args.provider}-{args.regression_batch}" if args.regression_batch else None)
    report = export(folder,args.preview,regression)
    target = REPORTS/("finops-contrast-preview.json" if args.preview else "finops-contrast.json")
    target.write_text(dumps(report,ensure_ascii=False,separators=(",",":")),encoding="utf8")
    print(len(report["cases"]),report["groups"],report["paired"])


if __name__=="__main__":
    main()
