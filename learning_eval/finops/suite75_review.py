"""A separately frozen, full-suite rerun with the same M3 client and new response ordering."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from json import dumps
from pathlib import Path
from threading import Event

from langchain_core.messages import HumanMessage, SystemMessage

from companion_harness.finops.evidence import json_text
from .fieldwork_eval import REPORTS
from .paired_run import provider
from .suite75_audit import audit_case, load, require
from .suite75_policy import EvidenceFirst,prepare
from .suite75_run import metadata, schedule, run_one, HALT


def folder(batch=1):
    return REPORTS/f"finops-75-review-m3-{batch}"


def review_plan():
    plan=schedule(False,("reconciled",))
    meta=metadata(plan,False)
    meta.update(strategy="evidence-first",purpose="same-task regression")
    for name in ("suite75_review.py","suite75_policy.py"):
        meta["versions"]["learning_eval/finops/"+name]=sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
    return [c for c,_ in plan],meta


def check_wire(row):
    require(len(row["wire"])==len(row["requests"]),"wire count")
    for req,payload in zip(row["requests"],row["wire"],strict=True):
        inputs=[SystemMessage(content=req["system"]),HumanMessage(content=json_text(req["context"]))]
        prepared=prepare(inputs,bool(req["tools"]))
        require(payload["system"]==prepared[0].content and json_text(payload["context"])==prepared[1].content,
                "model inputs diverged")
        require(payload["bytes"]==len(prepared[1].content.encode())<=6400,"dynamic budget")
        require(payload["tools"]==req["tools"],"tool list changed")


def audit_review(batch=1,partial=False):
    root=folder(batch)
    cases,meta=review_plan()
    require(load(root/"manifest.json")==meta,"review protocol changed")
    checksums={}
    for case in cases:
        path=root/f"{case.name}-review.json"
        if partial and not path.exists():
            continue
        row=load(path)
        check_wire(row)
        audit_case(case,"reconciled",row)
        checksums[path.name]=sha256(path.read_bytes()).hexdigest()
    if not partial:
        require((root/"transport.json").exists() and len(checksums)==75 and not list(root.glob("*.part")),
                "not all cases were run")
        proof=dict(records=len(checksums),sha256=checksums,manifest_sha256=sha256((root/"manifest.json").read_bytes()).hexdigest())
        (root/"audit.json").write_text(dumps(proof,indent=2),encoding="utf8")
    print(root.name,len(checksums),"transcripts replayed")


def main():
    cli=ArgumentParser()
    cli.add_argument("--live",action="store_true")
    cli.add_argument("--audit",action="store_true")
    cli.add_argument("--partial",action="store_true")
    cli.add_argument("--batch",type=int,default=1)
    args=cli.parse_args()
    root=folder(args.batch)
    cases,meta=review_plan()
    print(root.name,len(cases),"tasks",flush=True)
    if args.live:
        model=provider("m3")
        require((model.model_name,model.temperature)==(meta["model"],meta["temperature"]),"model changed")
        root.mkdir(exist_ok=True,parents=True)
        path=root/"manifest.json"
        if path.exists():
            require(load(path)==meta,"use new batch id")
        else:
            with path.open("x",encoding="utf8") as out:
                out.write(dumps(meta,ensure_ascii=False,indent=2))
        halt=Event()
        def run(c):
            target=root/f"{c.name}-review.json"
            if target.exists() or halt.is_set():
                return
            adapter=EvidenceFirst(model)
            row=run_one(adapter,c,"reconciled")
            row.update(wire=adapter.wire,strategy="evidence-first")
            check_wire(row)
            tmp=target.with_suffix(".part")
            tmp.write_text(dumps(row,ensure_ascii=False,indent=1),encoding="utf8")
            tmp.replace(target)
            print(c.name,row["score"]["ok"],row["tokens"],row["error"],flush=True)
            if row["error"] in HALT:
                halt.set()
                raise RuntimeError(row["error"])
        run(cases[0])
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(run,cases[1:]))
        mark=root/"transport.json"
        if not mark.exists():
            mark.write_text(dumps(dict(rate_retries=model.clock["retries"])),encoding="utf8")
    if args.audit:
        audit_review(args.batch,args.partial)


if __name__=="__main__":
    main()
