"""Build a reproducible, drill-down report and an independent question bank from the accepted archive."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
import csv
from hashlib import sha256
from json import dumps
from math import ceil, comb
from random import Random
from statistics import mean, median

from .fieldwork_eval import REPORTS
from .harness_ablation import observations
from .paired_policies import constraints_for
from .suite75 import NAMES, SUITE, inputs
from .suite75_audit import events, load, require
from .suite75_run import ARMS, archive
from .suite75_review import folder as review_folder
from .suite75_score import bill_values, expected, error_type, grade


LABELS={"audited":"现有策略","reconciled":"对账策略","review":"证据优先复测"}
ERRORS={"OpenAITimeoutError":"模型请求超时","TimeoutError":"请求超时","ok":"通过","evidence":"证据不完整","wrong_confirmation":"错误确认","wrong_decision":"过度补证",
        "scope":"越界材料","handoff":"未交接","model_budget":"轮次耗尽","token_budget":"用量超限",
        "context_budget":"上下文超限","no_progress":"停止后未交接","wrong_component":"分量错误",
        "wrong_amount":"金额错误","unreported":"未按约定填写金额"}
SPLITS={"new":"新增挑战","regression":"旧场景回归"}


def brief(case, arm, row, file):
    frames=events(row,"research_context")
    receipts=events(row,"research_tool")
    decisions=events(row,"research_decision")
    rejected=events(row,"research_rejected")
    proposal=events(row,"research_proposal")
    observed=observations(row)
    finding=row["finding"]
    # Diagnostic only: which unmet requirements could be satisfied by citing receipts already in hand?
    available=sorted({ref for r in receipts for ref in r["result"].get("observed",())})
    gaps=set(row["score"]["missing"])
    still_missing=set(grade(case,receipts,{"citations":available},False)["missing"])
    coverage={"no_receipt":sorted(gaps & still_missing),"uncited":sorted(gaps-still_missing)}
    timeline=[]
    for frame in frames:
        step=frame["step"]
        decision=next((d for d in decisions if d["step"]==step),{})
        payload=row["wire"][step-1] if arm=="review" else row["requests"][step-1]
        timeline.append(dict(step=step,bytes=payload["bytes"],visible=payload["tools"],responded="content" in row["requests"][step-1],
                             reason=frame["final_reason"],context=payload["context"],tokens=decision.get("usage",{}).get("total_tokens"),
                             planned=decision.get("calls",[]),
                             calls=[dict(name=c["name"],args=c["args"],result=c["result"],parallel=c["parallel_batch"])
                                    for c in receipts if c["step"]==step],
                             reused=decision.get("reused",[]),skipped=decision.get("skipped",[]),
                             rejected=[e["reason"] for e in rejected if e["step"]==step]))
    return dict(arm=arm,case=case.name,score=row["score"],result=error_type(row),tokens=row["tokens"],
                latency=row["elapsed_ms"],model_calls=row["model_calls"],file=file,
                observed=observed,evidence_gaps=coverage,refusals=len(rejected),repair=sum(f["final_reason"]=="repair" for f in frames),
                escalated=bool(proposal and proposal[-1].get("escalation")),
                cause=finding.get("cause"),summary=finding.get("summary",""),status=finding.get("status"),
                citations=finding.get("citations",[]),next=finding.get("next_action",""),
                preloaded=[c["result"]["evidence"]["id"] for c in receipts if c["step"]==0 and "evidence" in c["result"]],
                steps=timeline)


def ratio(a,b):
    return round(100*a/b,2) if b else None


def metrics(items,arm):
    rows=[c["runs"][arm] for c in items]
    scores=[r["score"] for r in rows]
    n=len(rows)
    count=lambda k:sum(int(s[k]) for s in scores)
    total=lambda k:sum(r["observed"][k] for r in rows)
    usage=[r["tokens"] for r in rows if r["tokens"] is not None]
    lat=sorted(r["latency"] for r in rows)
    disputed=[r for r in items if r["expected"]=="unknown"]
    confirmed=[r for r in items if r["expected"]!="unknown"]
    def correct(sub):
        return sum(r["runs"][arm]["score"]["ok"] for r in sub)
    amount=Counter(s["amount"] for s in scores)
    return dict(n=n,passed=count("ok"),rate=ratio(count("ok"),n),core=count("core"),core_rate=ratio(count("core"),n),
                decisions=count("decision"),tickets=count("ticket"),wrong_confirmation=count("wrong_confirmation"),
                correct_deferral=correct(disputed),deferral_n=len(disputed),correct_supported=correct(confirmed),supported_n=len(confirmed),
                amount=dict(amount),missing_evidence=sum(bool(s["missing"]) for s in scores),isolated=count("isolated"),
                handed_without_receipt=[r["case"] for r in rows if r["score"]["ticket"] and r["evidence_gaps"]["no_receipt"]],
                handed_without_citation=[r["case"] for r in rows if r["score"]["ticket"] and r["evidence_gaps"]["uncited"]],
                unsupported_confirmations=sum(c["runs"][arm]["status"]=="supported" for c in disputed),
                wrong_supported_class=sum(c["runs"][arm]["score"]["wrong_confirmation"] for c in confirmed),
                core_failures=[c["name"] for c in items if not c["runs"][arm]["score"]["core"]],
                amount_only=[c["name"] for c in items if c["runs"][arm]["score"]["core"] and not c["runs"][arm]["score"]["ok"]],
                wrong_confirmations=[c["name"] for c in items if c["runs"][arm]["score"]["wrong_confirmation"]],
                amount_failed_despite_core=sum(s["core"] and not s["ok"] for s in scores),
                mean_tokens=round(mean(usage),2) if usage else None,full_usage=len(usage),total_tokens=sum(usage),
                missing_usage=[r["case"] for r in rows if r["tokens"] is None],
                reported_tokens=sum(step["tokens"] or 0 for r in rows for step in r["steps"]),
                no_response=sum(not step["responded"] for r in rows for step in r["steps"]),
                p95_ms=lat[ceil(n*.95)-1],median_ms=round(median(lat),2),
                requests=sum(r["model_calls"] for r in rows),reads=total("evidence_reads"),repeats=total("evidence_repeats"),
                repeat_rate=ratio(total("evidence_repeats"),total("evidence_reads")),external=total("external"),
                external_repeat=total("duplicate"),reuse=total("reuse"),
                repaired=sum(r["repair"] for r in rows),repairs_passed=sum(r["repair"] and r["score"]["ok"] for r in rows),
                escalated=sum(r["escalated"] for r in rows),errors=dict(Counter(r["result"] for r in rows)))


def contrast(items,left,right):
    gains,losses,by_type=[],[],defaultdict(list)
    pairs=[]
    for c in items:
        a,b=c["runs"][left],c["runs"][right]
        delta=int(b["score"]["ok"])-int(a["score"]["ok"])
        if delta:
            (gains if delta>0 else losses).append(c["name"])
        if a["tokens"] is not None and b["tokens"] is not None:
            pairs.append((a["tokens"],b["tokens"]))
        by_type[c["family"]].append(delta)
    base=sum(x for x,y in pairs)
    n=len(gains)+len(losses)
    # Exact two-sided sign test on the discordant pairs only.
    prob=min(1,2*sum(comb(n,k) for k in range(min(len(gains),len(losses))+1))/2**n)
    random=Random(1775)
    draws=sorted(round(100*sum(sum(random.choices(g,k=len(g))) for g in by_type.values())/len(items),2)
                 for _ in range(3000))
    return dict(gains=gains,losses=losses,change=ratio(len(gains)-len(losses),len(items)),
                delta_ci=[draws[74],draws[2924]],paired_p=round(prob,5),token_pairs=len(pairs),
                savings=ratio(base-sum(y for x,y in pairs),base))


def aggregate(cases,arms):
    result=dict(stats={a:metrics(cases,a) for a in arms},
                pairs={a:contrast(cases,arms[0],a) for a in arms[1:]})
    if "review" in arms:
        result["followup"]=contrast(cases,"reconciled","review")
    return result


def material(case):
    row,src,docs=inputs(case)
    info=dict(case=case.name,split=case.split,family=case.family,scope=row["key"],question=case.question,
              offsets=case.offsets,windows=row["windows"],cost=row["cost"],documents=docs,
              activity=[a.model_dump(mode="json") for a in src.activity])
    info["adapter"]=type(src).__name__
    info["constraints"]=constraints_for(case.family)
    for field in ("series","costs","cpu","replicas"):
        if hasattr(src,field):
            info[field]=getattr(src,field)
    return info


def export_bank(folder):
    rows=[material(c) for c in SUITE]
    expected_rows=[dict(case=c.name,status="needs_evidence" if expected(c)=="unknown" else "supported",
                        cause=expected(c),field=c.field,amount_usd=[str(v) for v in bill_values(c)]) for c in SUITE]
    for filename,records in (("materials.jsonl",rows),("answer-key.jsonl",expected_rows)):
        with (folder/filename).open("w",encoding="utf8") as f:
            for entry in records:
                f.write(dumps(entry,ensure_ascii=False)+"\n")


def sheet(folder,cases,arms):
    with (folder/"cases.csv").open("w",encoding="utf-8-sig",newline="") as f:
        csvout=csv.writer(f)
        labels=["工单","分组","业务场景","题面","期望类别","费用项","基线美元","当期美元"]
        for a in arms:
            labels.extend(LABELS[a]+" · "+x for x in ("诊断","严格验收","证据缺口","账单行","请求","Token","耗时毫秒","原始文件"))
        csvout.writerow(labels)
        for item in cases:
            columns=[item["name"],SPLITS[item["split"]],NAMES[item["family"]],item["question"],item["expected"],item["field"],*item["usd"]]
            for arm in arms:
                r=item["runs"][arm]
                columns.extend([r["cause"],ERRORS.get(r["result"],r["result"]),",".join(r["score"]["missing"]),
                                r["score"]["amount"],r["model_calls"],r["tokens"],r["latency"],r["file"]])
            csvout.writerow(columns)


def boundary_checks(cases,arms):
    pairs=[("unit-00","unit-01","本期总费用 138 与 137.99 美元"),
           ("egress-02","egress-03","出网分摊 36 与 36.01 美元"),
           ("egress-04","egress-05","相同数值的出网记录，GiB 与 GB"),
           ("recovery-00","recovery-01","复核窗口 110 与 110.01 美元"),
           ("gpu-00","gpu-01","前七天 GPU 分量 80 与 79.99 美元"),
           ("memory-00","memory-01","采样均值达到 25% 与略低于 25%")]
    index={case["name"]:case for case in cases}
    rows=[]
    for a,b,note in pairs:
        if a not in index or b not in index:
            continue
        require(index[a]["expected"]!=index[b]["expected"],"contrast pair labels")
        rows.append(dict(keys=[a,b],note=note,
                         both={k:all(index[q]["runs"][k]["score"]["ok"] for q in [a,b]) for k in arms}))
    return rows


def generate(batch=1,preview=False,review=False):
    root=archive(batch)
    arms=ARMS+("review",) if review else ARMS
    roots={a:root for a in ARMS}
    if review:
        roots["review"]=review_folder(batch)
    proofs={}
    if not preview:
        for source,quantity in Counter(roots.values()).items():
            proof=load(source/"audit.json")
            require(proof["records"]==len(SUITE)*quantity,"missing audit results")
            require(sha256((source/"manifest.json").read_bytes()).hexdigest()==proof["manifest_sha256"],"changed protocol")
            proofs[source]=proof
    folder=REPORTS/("finops-75-preview" if preview else f"finops-75-results-{batch}")
    if not preview and not review and (folder/"metrics.json").exists():
        require("review" not in load(folder/"metrics.json")["arms"],"rerun with --review to retain the full report")
    folder.mkdir(parents=True,exist_ok=True)
    cases=[]
    for c in SUITE:
        paths={a:roots[a]/f"{c.name}-{a}.json" for a in arms}
        if preview and not all(p.exists() for p in paths.values()):
            continue
        runs={}
        for a,p in paths.items():
            if not preview:
                require(sha256(p.read_bytes()).hexdigest()==proofs[roots[a]]["sha256"][p.name],"archived trace changed")
            runs[a]=brief(c,a,load(p),f"../{roots[a].name}/{p.name}")
        cases.append(dict(name=c.name,family=c.family,split=c.split,field=c.field,usd=[str(v) for v in bill_values(c)],
                          question=c.question,expected=expected(c),runs=runs))
    require(cases and (preview or len(cases)==75),"expected complete 75 case pairs")
    result=dict(model=load(root/"manifest.json")["model"],arms=arms,preview=preview,labels=LABELS,names=NAMES,
                boundary_checks=boundary_checks(cases,arms),formal=list(ARMS),post_hoc=[arm for arm in arms if arm not in ARMS],
                synthetic=True,unit="unique_ticket",terminal="simulated_approval_handed_off",
                errors=ERRORS,splits=SPLITS,**aggregate(cases,arms),
                cohorts={s:aggregate([c for c in cases if c["split"]==s],arms) for s in sorted(set(c["split"] for c in cases))},
                families={f:aggregate([c for c in cases if c["family"]==f],arms) for f in sorted(set(c["family"] for c in cases))})
    if not preview:
        export_bank(folder)
        sheet(folder,cases,arms)
    (folder/"metrics.json").write_text(dumps(result,ensure_ascii=False,indent=2),encoding="utf8")
    (folder/"drilldown.json").write_text(dumps(dict(**result,cases=cases),ensure_ascii=False,separators=(",",":")),encoding="utf8")
    print(folder.name,len(cases),[(a,g["passed"],g["core"],g["mean_tokens"]) for a,g in result["stats"].items()])
    return result


if __name__=="__main__":
    parser=ArgumentParser()
    parser.add_argument("--preview",action="store_true")
    parser.add_argument("--review",action="store_true")
    parser.add_argument("--batch",type=int,default=1)
    args=parser.parse_args()
    generate(args.batch,args.preview,args.review)
