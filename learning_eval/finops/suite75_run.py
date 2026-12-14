"""MiniMax-M3 paired investigations. Dry-run by default. One immutable archive per batch."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from json import dumps, loads
from pathlib import Path
from random import Random
from threading import Event

from finops_main import PROJECT
from .architecture_eval import evaluate_materials, fingerprint
from .fieldwork_eval import REPORTS
from .paired_policies import constraints_for
from .paired_run import provider
from .suite75 import DEVELOPMENT, SUITE, inputs
from .suite75_score import grade, expected, error_type


ARMS = ("audited","reconciled")
HALT = {"AuthenticationError","PermissionDeniedError","BadRequestError","RateLimitError",
        "OpenAIRateLimitError","InsufficientBalanceError","NotFoundError"}


def source_hashes():
    file=Path(__file__)
    all_files=fingerprint()
    for name in ("suite75.py","suite75_score.py","suite75_run.py","suite75_gold.json",
                 "paired_cases.py","paired_run.py","paired_policies.py","harness_ablation.py"):
        p=file.with_name(name)
        all_files[p.relative_to(PROJECT).as_posix()]=sha256(p.read_bytes()).hexdigest()
    return all_files


def schedule(dev=False,arms=ARMS):
    orders=list(DEVELOPMENT if dev else SUITE)
    Random(38752).shuffle(orders)
    return [(c,arms if n%2==0 else arms[::-1]) for n,c in enumerate(orders)]


def archive(batch=1,dev=False):
    return REPORTS/f"finops-75-{'dev' if dev else 'formal'}-m3-{batch}"


def run_one(model,case,profile):
    row,source,docs=inputs(case)
    result=evaluate_materials(model,case,"single",1,profile,row,source,docs,case.offsets,
                              grade,case.family,expected(case),constraints=constraints_for(case.family))
    result.update(profile=profile,split=case.split,invoice=case.field)
    return result


def metadata(plan,dev):
    return dict(model="MiniMax-M3",temperature=1,thinking="disabled",max_tokens=850,
                split="dev" if dev else "formal",workers=3,synthetic=True,approval="simulated",
                versions=source_hashes(),
                plan=[dict(case=c.name,split=c.split,arms=list(arms),question=c.question,
                           source_id=inputs(c)[0]["id"],constraints=constraints_for(c.family)) for c,arms in plan])


def main():
    cli=ArgumentParser()
    cli.add_argument("--dev",action="store_true")
    cli.add_argument("--live",action="store_true")
    cli.add_argument("--batch",type=int,choices=range(1,100),default=1)
    cli.add_argument("--candidate-only",action="store_true")
    args=cli.parse_args()
    arms=("reconciled",) if args.candidate_only else ARMS
    plan=schedule(args.dev,arms)
    folder=archive(args.batch,args.dev)
    meta=metadata(plan,args.dev)
    if len(set(x["source_id"] for x in meta["plan"]))!=len(plan):
        raise ValueError("重复工单")
    print(folder.name,len(plan),arms,flush=True)
    if not args.live:
        return
    model=provider("m3")
    if model.model_name!=meta["model"] or model.temperature!=meta["temperature"]:
        raise RuntimeError("模型配置漂移")
    folder.mkdir(exist_ok=True,parents=True)
    path=folder/"manifest.json"
    if path.exists():
        if loads(path.read_text(encoding="utf8"))!=meta:
            raise ValueError("历史批次不能混入变更，请另开批次")
    else:
        with path.open("x",encoding="utf8") as f:
            f.write(dumps(meta,ensure_ascii=False,indent=2))
    halt=Event()
    def run(job):
        case,order=job
        for arm in order:
            if halt.is_set():
                return
            target=folder/f"{case.name}-{arm}.json"
            if target.exists():
                continue
            row=run_one(model,case,arm)
            temp=target.with_suffix(".part")
            temp.write_text(dumps(row,ensure_ascii=False,indent=1),encoding="utf8")
            temp.replace(target)
            print(case.name,arm,error_type(row),row["tokens"],row["model_calls"],flush=True)
            if row["error"] in HALT:
                halt.set()
                raise RuntimeError(row["error"])
    run(plan[0])
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(run,plan[1:]))
    mark=folder/"transport.json"
    if not mark.exists():
        mark.write_text(dumps(dict(rate_retries=model.clock["retries"])),encoding="utf8")
    for arm in arms:
        data=[loads((folder/f"{c.name}-{arm}.json").read_text(encoding="utf8")) for c,_ in plan]
        print(arm,len(data),sum(d["score"]["core"] for d in data),sum(d["score"]["ok"] for d in data))


if __name__=="__main__":
    main()
