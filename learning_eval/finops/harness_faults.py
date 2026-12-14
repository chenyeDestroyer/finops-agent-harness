"""独立 SQLite、真实进程退出和可控时钟。模型决策与审核由脚本替代。"""

import multiprocessing
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from companion_harness.finops.domain import Intake
from companion_harness.finops.evidence import scan
from companion_harness.finops.research_jobs import ResearchQueue
from companion_harness.finops.research_runtime import execute_job
from companion_harness.finops.store import CaseStore, Conflict
from .benchmark import make_bundle
from .test_research import BASE, REPORTS, ScriptedModel, crash_after_receipt


SCENARIOS = ("hard_exit", "before_dispatch", "after_receipts", "after_proposal", "lease_race")


def require(condition, label):
    if not condition:
        raise AssertionError(label)


def trial(path, scenario, index):
    clock = [1000]
    def reopen():
        return ResearchQueue(CaseStore(path,clock=lambda:clock[0]),lease_seconds=1)
    queue = reopen()
    packet = make_bundle({**BASE,"id":f"{scenario}-{index}","after":[70+index,10,0,0,0,0]})
    key, = queue.store.import_cases(scan(Intake.model_validate(packet),"export"))
    question = "两期账单是否足以确定费用增长原因？"
    run = queue.enqueue(key,1,question)
    require(queue.enqueue(key,1,question)==run,"duplicate_job")
    old = None
    if scenario=="hard_exit":
        proc = multiprocessing.get_context("spawn").Process(target=crash_after_receipt,args=(str(path),))
        proc.start()
        proc.join(35)
        if proc.is_alive():
            proc.terminate()
            proc.join()
        require(proc.exitcode==73,"crash_point")
    else:
        old = queue.take(1)
        state = old["checkpoint"]
        def cut():
            if scenario=="before_dispatch":
                return len(state["pending"])==2
            if scenario=="after_receipts":
                return len(state["receipts"])==2
            if scenario=="after_proposal":
                return "proposal" in state
            return len(state["receipts"])==1
        execute_job(queue,old,ScriptedModel(),cut)
        require(cut(),"checkpoint_not_reached")
    require(reopen().take(2) is None,"premature_takeover")
    clock[0] += 2
    barrier = Barrier(2)
    def contend(_):
        candidate = reopen()
        barrier.wait(timeout=10)
        return candidate.take(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [t for t in pool.map(contend,range(2)) if t]
    require(len(winners)==1,"claim_race")
    current = winners[0]
    require(current["id"]==run and current["attempts"]==2,"wrong_run")
    completed = len(current["checkpoint"]["receipts"])
    require(completed=={"before_dispatch":0,"after_receipts":2,"after_proposal":2,
                        "lease_race":1,"hard_exit":1}[scenario],"lost_receipts")
    queue = reopen()
    if old:
        try:
            queue.finish(old,None,"late")
        except Conflict:
            pass
        else:
            raise AssertionError("late_commit")
    execute_job(queue,current,ScriptedModel())
    record = reopen().store.detail(key)
    require(record["state"]=="review" and record["proposal"]["diagnosis"]=="needs_evidence","bad_result")
    calls = [e["payload"]["call_id"] for e in record["events"] if e["kind"]=="research_tool"]
    require(calls==["cost-before","cost-after"],"replayed_committed_receipt")
    require(queue.status(run)["step"]==2,"unexpected_model_replay")
    revision, digest = record["revision"], record["proposal_digest"]
    try:
        queue.store.approve(key, revision-1, digest, "reviewer")
    except Conflict:
        pass
    else:
        raise AssertionError("stale_approval")
    approval_gate = Barrier(2)
    def approve(_):
        approval_gate.wait(timeout=10)
        return queue.store.approve(key,revision,digest,"reviewer")
    with ThreadPoolExecutor(max_workers=2) as pool:
        approvals = list(pool.map(approve,range(2)))
    final = reopen().store.detail(key)
    count = sum(e["kind"]=="handoff_approved" for e in final["events"])
    ok = count==1 and final["state"]=="handed_off" and approvals[0]==approvals[1]==final["handoff"]
    return dict(ok=ok,workload=record["key"][-1],saved_before_resume=completed,tool_receipts=calls,
                stale_write_blocked=bool(old) if old else None,approval_events=count,
                ticket=final["handoff"]["ticket"],state=final["state"])


def run(repeat=6):
    rows = []
    for scenario in SCENARIOS:
        for n in range(repeat):
            with TemporaryDirectory() as temp:
                row = {"scenario":scenario, "index":n}
                try:
                    row.update(trial(Path(temp)/"run.sqlite3",scenario,n))
                except Exception as err:
                    row.update(ok=False,error=type(err).__name__,reason=str(err) if isinstance(err,AssertionError) else "")
                rows.append(row)
        print(scenario,sum(r["ok"] for r in rows if r["scenario"]==scenario),"/",repeat,flush=True)
    return {"scripted_model":True,"simulated_clock":True,"simulated_approval":True,
            "total":len(rows),"passed":sum(r["ok"] for r in rows),
            "verified_handoffs":sum("approval_events" in r for r in rows),
            "duplicate_approvals":sum(max(0,r.get("approval_events",0)-1) for r in rows),
            "passed_by_case":dict(Counter(r["scenario"] for r in rows if r["ok"])),"rows":rows}


if __name__=="__main__":
    result = run()
    REPORTS.mkdir(exist_ok=True,parents=True)
    (REPORTS/"finops-v11-faults.json").write_text(dumps(result,ensure_ascii=False,indent=2),encoding="utf8")
    if result["passed"] != result["total"]:
        raise SystemExit(1)
