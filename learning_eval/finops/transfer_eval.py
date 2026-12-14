"""冻结后换题验证。三个新业务任务，共用两组正式调查循环，不下发数值规则。"""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from json import dumps
from pathlib import Path
from random import Random

from companion_harness.finops.domain import Intake
from companion_harness.finops.evidence import scan
from companion_harness.finops.fieldwork import Activity, Sources
from .architecture_cases import evidence_map
from .architecture_eval import evaluate_materials, fingerprint
from .benchmark import WINDOWS, make_bundle
from .fieldwork_eval import REPORTS
from .harness_ablation import failure, observations
from .paired_report import group, paired, read
from .paired_run import provider

GOALS = {
    "working_set": "服务内存账单上涨。调取本期和昨天的内存工作集监控，若本期均值比昨天高至少25%报 sustained，否则若本期最大值比昨天最大值高至少50%报 burst，其他报 steady。均值优先。不推断根因。",
    "mix": "核查费用构成。查本期前3、10、17天的 CPU 与内存分摊。若三个窗口的 CPU 金额均低于各自的内存金额、且本期 CPU 金额严格大于本期内存金额，报 mix_shift，其他报 no_shift。必须查满三个窗口。",
    "batch": "调查批处理费用。查本期变更，按其中标明的日期，用完整批次号作为关键词查对应日的日志，核对批次号与终态。精确匹配且 REPLAYED 报 replay，精确匹配且 NORMAL 报 regular，日志缺失或终态不明要补证。相似编号无效。"
}
END = "引用昨天和本期两张账单、要求的所有监控或记录原件。齐全时 status=supported，cause 使用题目指定分类；缺数据必须实际查询其余所需材料，提交 needs_evidence、unknown，并引用拿到的证据。"
DATA = {
    "working_set": [
        (((2,2,2,2),(2,2,3,3)), "sustained"),
        (((4,4,4,4),(2,3,4,6)), "burst"),
        (((1,3,4,4),(3,3,3,4)), "steady"),
        (((2,2,4,4),(4,4,5,7)), "sustained"),
        (((1,2,2,3),(1,1,1,5)), "burst"),
        (((),(2,3,4,5)), "unknown"),
    ],
    "mix": [
        (((30,40),(44,45),(12,13)), "mix_shift"),
        (((33,50),(43,43),(27,48)), "no_shift"),
        (((18,34),(21,39),None), "unknown"),
        (((25,45),(79,100),(20,25)), "mix_shift"),
        (((55,51),(10,20),(11,21)), "no_shift"),
        (((21,22),(25,48),(31,39)), "mix_shift"),
    ],
    "batch": [
        ((5,"B-730","NORMAL"), "regular"),
        ((2,"J-527","REPLAYED"), "replay"),
        ((9,"F-906","RUNNING"), "unknown"),
        ((0,"D-119","REPLAYED"), "replay"),
        ((3,"J-208",None), "unknown"),
        ((12,"M-430","NORMAL"), "regular"),
    ],
}
ARMS = ("baseline","audited")
START = datetime.fromisoformat(WINDOWS[1]["start"])


@dataclass(frozen=True)
class Trial:
    family: str
    index: int

    @property
    def name(self):
        return f"{self.family}-{self.index:02}"

    @property
    def question(self):
        return GOALS[self.family]+END


@dataclass(frozen=True)
class FrozenSource(Sources):
    memory: tuple = ()
    archive: tuple = ()

    def samples(self,key,window,metric,snapshot=False):
        offset=(START-window.start).days
        if metric=="memory_bytes" and offset in (0,1) and self.memory:
            return [x*2**30 for x in self.memory[1-offset]]
        return []

    def cost(self,key,window):
        pair=dict(zip((3,10,17),self.archive)).get((START-window.start).days)
        if pair:
            cpu,ram=[v*1000000 for v in pair]
            return {"total":cpu+ram,"components":{"cpu":cpu,"ram":ram}}
        return None


def materials(trial):
    payload=DATA[trial.family][trial.index][0]
    first,second=([25,45],[25,96]) if trial.family=="working_set" else ([34,45],[81,45])
    packet=make_bundle(dict(id=trial.name,before=first+[0]*4,after=second+[0]*4,
                            replicas_before=None,replicas_after=None))
    row,=scan(Intake.model_validate(packet),"live")
    key=tuple(row["key"])
    activity=[]
    if trial.family=="batch":
        day,code,final=payload
        def add(kind,d,text):
            activity.append(Activity(scope=key,at=START-timedelta(days=d),kind=kind,text=text))
        add("change",0,f"已发布新批次 {code}。归档日志在本期前{day}天，按这个批次号检索。")
        add("log",day,code+"5 终态 "+("NORMAL" if final=="REPLAYED" else "REPLAYED"))
        if final:
            add("log",day,code+" 状态 "+final)
        add("log",day+1,code+" 状态 REPLAYED")
    return row,FrozenSource(cluster=key[0],cost_port=1,metrics_port=2,activity=tuple(activity),
                            memory=payload if trial.family=="working_set" else (),
                            archive=payload if trial.family=="mix" else ())


def grade(trial,calls,finding,ticket):
    params,label=DATA[trial.family][trial.index]
    refs=evidence_map(calls)
    required=["cost-before","cost-after"]
    if trial.family=="mix":
        required += ["cost/3","cost/10","cost/17"]
    if trial.family=="working_set":
        required += ["memory/0","memory/1"]
    if trial.family=="batch":
        required += ["change/0","batch_log"]
    for r in calls:
        a,result=r["args"],r["result"]
        ref=result.get("evidence",{}).get("id")
        if r["name"]=="query_metrics" and a.get("metric")=="memory_bytes" and (ref or result.get("error")=="no_data"):
            refs["memory/"+str(a.get("days_back",0))]=ref
        if trial.family=="batch" and r["name"]=="search_logs" and ref and a.get("days_back",0)==params[0] and a.get("query","").casefold()==params[1].casefold():
            refs["batch_log"]=ref
    cited=set(finding.get("citations",[]))
    missing=[k for k in required if k not in refs or (refs[k] is not None and refs[k] not in cited)]
    decision=finding.get("cause")==label and finding.get("status")==("needs_evidence" if label=="unknown" else "supported")
    return dict(ok=bool(decision and not missing and ticket),missing=missing,ticket=ticket,decision=decision,
                wrong_confirmation=not decision and finding.get("status")=="supported")


def plan():
    trials=[Trial(f,i) for f in DATA for i in range(len(DATA[f]))]
    Random(18827).shuffle(trials)
    return [(trial,ARMS if i%2==0 else ARMS[::-1]) for i,trial in enumerate(trials)]


def summarize(folder):
    rows=[]
    for trial,order in plan():
        runs={}
        for arm in order:
            row=read(folder/f"{trial.name}-{arm}.json")
            events=row["events"]
            calls=[e["payload"] for e in events if e["kind"]=="research_tool"]
            ticket=sum(e["kind"]=="handoff_approved" for e in events)==1
            result=grade(trial,calls,row["finding"],ticket)
            if result!=row["score"] or row["expected"]!=DATA[trial.family][trial.index][1] or row["profile"]!=arm:
                raise ValueError(trial.name)
            if row["tokens"] is not None and sum(r["usage"]["total_tokens"] for r in row["requests"])!=row["tokens"]:
                raise ValueError("Token 复算不一致")
            runs[arm]=dict(family=trial.family,score=result,reason=failure(row),tokens=row["tokens"],
                           latency=row["elapsed_ms"],requests=row["model_calls"],**observations(row))
        rows.append(dict(name=trial.name,family=trial.family,runs=runs))
    def metrics(items):
        return {a:group([r["runs"][a] for r in items]) for a in ARMS}
    report=dict(groups=metrics(rows),contrast=paired(rows,"audited"),
                families={f:metrics([r for r in rows if r["family"]==f]) for f in DATA},cases=rows)
    (folder/"verified.json").write_text(dumps(report,indent=2,ensure_ascii=False),encoding="utf8")
    print(report["groups"],report["contrast"])


def main():
    cli=ArgumentParser()
    cli.add_argument("--live",action="store_true")
    cli.add_argument("--report",action="store_true")
    cli.add_argument("--batch",type=int,default=1)
    args=cli.parse_args()
    trial_plan=plan()
    folder=REPORTS/f"finops-transfer-m3-{args.batch}"
    for trial,order in trial_plan:
        materials(trial)
    print(len(trial_plan),"pairs",flush=True)
    if args.live:
        model=provider("m3")
        versions=fingerprint()
        for name in ("transfer_eval.py","paired_run.py","paired_report.py","harness_ablation.py"):
            versions[name]=sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
        meta=dict(model=model.model_name,temperature=model.temperature,workers=3,files=versions,
                  plan=[(t.name,a) for t,a in trial_plan],constraints=[],synthetic=True)
        folder.mkdir(exist_ok=True,parents=True)
        manifest=folder/"manifest.json"
        content=dumps(meta,ensure_ascii=False,indent=2)
        if manifest.exists() and manifest.read_text(encoding="utf8")!=content:
            raise ValueError("方案已变更，请另开批次")
        manifest.write_text(content,encoding="utf8")
        def run(job):
            trial,arms=job
            for profile in arms:
                dest=folder/f"{trial.name}-{profile}.json"
                if dest.exists():
                    continue
                row,source=materials(trial)
                result=evaluate_materials(model,trial,"single",1,profile,row,source,(),(),grade,
                                          trial.family,DATA[trial.family][trial.index][1])
                result["profile"]=profile
                temp=dest.with_suffix(".part")
                temp.write_text(dumps(result,ensure_ascii=False,indent=1),encoding="utf8")
                temp.replace(dest)
                print(trial.name,profile,failure(result),result["tokens"],flush=True)
                if result["error"] in ("AuthenticationError","BadRequestError","OpenAIRateLimitError","RateLimitError","InsufficientBalanceError"):
                    raise RuntimeError(result["error"])
        with ThreadPoolExecutor(max_workers=3) as workers:
            list(workers.map(run,trial_plan))
        (folder/"transport.json").write_text(dumps({"rate_retries":model.clock["retries"]}),encoding="utf8")
    if args.live or args.report:
        summarize(folder)


if __name__=="__main__":
    main()
