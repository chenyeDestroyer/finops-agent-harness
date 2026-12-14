"""A separate, unscored checkpoint experiment based on an archived transport timeout."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory

from companion_harness.finops.research_jobs import ResearchQueue
from companion_harness.finops.research_runtime import execute_job
from companion_harness.finops.research_sources import Record
from companion_harness.finops.store import CaseStore, Conflict

from .architecture_policy import Policy
from .fieldwork_eval import REPORTS
from .paired_policies import constraints_for
from .paired_run import provider
from .suite75 import SUITE, inputs
from .suite75_audit import load, require, events, event_view, RecordedReplies
from .suite75_policy import EvidenceFirst
from .suite75_review import folder, check_wire, review_plan
from .suite75_score import grade


def recover(case,row,client=None,trace=None):
    require(row["case"]==case.name and row["error"] in {"OpenAITimeoutError","TimeoutError"},"expected timeout")
    require(not row["score"]["ok"] and not row["score"]["ticket"],"already delivered")
    check_wire(row)
    snapshot,source,docs=inputs(case)
    with TemporaryDirectory() as root,ThreadPoolExecutor(max_workers=4) as workers:
        path=Path(root)/"rebuild.sqlite"
        now=[200]
        store=CaseStore(path,clock=lambda:now[0])
        queue=ResearchQueue(store,profile="reconciled",lease_seconds=300)
        key,=store.import_cases([snapshot])
        revision=queue.add_sources(key,1,[Record.model_validate(d) for d in docs]) if docs else 1
        ident=queue.enqueue(key,revision,case.question,case.offsets,constraints=constraints_for(case.family))
        first=queue.take(1)
        tape=RecordedReplies(row)
        try:
            execute_job(queue,first,Policy("single",case.family,tape),sources=source,pool=workers)
        except TimeoutError:
            require(tape.failure=="no provider reply","expected one missing response")
        else:
            raise ValueError("failed to recreate timeout")
        require(event_view(store.detail(key))==event_view(row),"prefix differs from original")
        require(queue.take(1) is None,"unexpired lease reclaimed")
        now[0]+=301
        store=CaseStore(path,clock=lambda:now[0])
        queue=ResearchQueue(store,lease_seconds=300)
        second=queue.take(1)
        require(second["id"]==ident and first["token"]!=second["token"],"ownership did not change")
        require(second["step"]==len(row["requests"]) and first["checkpoint"]==second["checkpoint"],"resume drift")
        try:
            queue.save(first,"obsolete",{})
        except Conflict:
            pass
        else:
            raise ValueError("obsolete worker could write")
        prior=events(row,"research_tool")
        result=dict(case=case.name,scored_in_suite=False,replayed_prefix=True,simulated_expiry=True,
                    original_error=row["error"],step_at_expiry=second["step"],preserved_receipts=len(prior),
                    stale_write_rejected=True,attempts=second["attempts"])
        if client is None and trace is None:
            return result
        if trace is not None:
            check_wire(trace)
            engine=RecordedReplies(trace)
        else:
            engine=EvidenceFirst(client)
        policy=Policy("single",case.family,engine)
        error=None
        try:
            execute_job(queue,second,policy,sources=source,pool=workers)
        except Exception as exc:
            error=type(exc).__name__
        detail=store.detail(key)
        handed=False
        if detail["state"]=="review":
            handoff=store.approve(key,detail["revision"],detail["proposal_digest"],"simulated-review")
            again=store.approve(key,detail["revision"],detail["proposal_digest"],"simulated-review")
            saved=CaseStore(path).detail(key)
            handed=(saved["state"]=="handed_off" and again==handoff==saved["handoff"]
                    and len(events(saved,"handoff_approved"))==1)
        else:
            saved=detail
        all_tools=events(saved,"research_tool")
        extra=all_tools[len(prior):]
        repeats=sum(any(t["name"]==p["name"] and t["args"]==p["args"] for p in prior) for t in extra)
        resume_events=[e for e in saved["events"] if e["payload"].get("step",0)>result["step_at_expiry"]]
        finding=(saved["proposal"] or {}).get("research",{})
        steps=[r["context"]["step"] for r in policy.trace]
        require(steps==list(range(result["step_at_expiry"]+1,second["step"]+1)) and second["step"]<=9,"resume budget drift")
        result.update(next_steps=steps,new_reads=len(extra),repeated_reads=repeats,
                      handoff_count=len(events(saved,"handoff_approved")),handed_off=handed,
                      model="MiniMax-M3",outcome=grade(case,all_tools,finding,handed),finding=finding,
                      error=error or saved.get("error"),wire=trace["wire"] if trace else engine.wire,
                      requests=policy.trace,events=resume_events)
        check_wire(result)
        if trace is not None:
            require(engine.failure is None and engine.pos==len(trace["requests"]),"replay failed")
            require(event_view(trace)==event_view(result),"recovery events drifted")
            require(all(trace[k]==v for k,v in result.items() if k not in ("requests","events")),"recovery result drifted")
        return result


def main():
    parser=ArgumentParser()
    group=parser.add_mutually_exclusive_group()
    group.add_argument("--live",action="store_true")
    group.add_argument("--audit",action="store_true")
    parser.add_argument("--batch",type=int,default=1)
    parser.add_argument("--case",default="direct-04",choices=[c.name for c in SUITE])
    opt=parser.parse_args()
    case=next(c for c in SUITE if c.name==opt.case)
    directory=folder(opt.batch)
    require(load(directory/"manifest.json")==review_plan()[1],"review versions changed")
    src=directory/f"{case.name}-review.json"
    entry=load(src)
    dest=REPORTS/f"finops-75-takeover-{opt.batch}"/(case.name+".json")
    digest=sha256(src.read_bytes()).hexdigest()
    if opt.live and dest.exists():
        raise ValueError("recovery already saved")
    saved=load(dest) if opt.audit else None
    if saved:
        require(saved["sha256"]==digest,"original changed")
    client=provider("m3") if opt.live else None
    result=recover(case,entry,client,trace=saved)
    if opt.live:
        require(sha256(src.read_bytes()).hexdigest()==digest,"original changed")
        dest.parent.mkdir(exist_ok=True)
        with dest.open("x",encoding="utf8") as out:
            out.write(dumps(dict(**result,sha256=digest),indent=2,ensure_ascii=False))
    print({k:v for k,v in result.items() if k not in ("events","requests","wire","finding")})


if __name__=="__main__":
    main()
