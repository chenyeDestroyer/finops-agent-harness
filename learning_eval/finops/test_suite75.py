"""Known-good controls use explicit answer keys only inside tests, never in a live model request."""

from copy import deepcopy
from json import dumps, loads
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from langchain_core.messages import AIMessage

from companion_harness.finops.evidence import json_text
from companion_harness.finops.research_jobs import ResearchQueue
from companion_harness.finops.research_reconcile import add_ledger, verify_statement
from companion_harness.finops.research_runtime import execute_job
from companion_harness.finops.research_sources import seed_records
from companion_harness.finops.store import CaseStore
from .suite75 import SUITE, ROWS, inputs
from .suite75_audit import audit_case, events
from .suite75_reference import verify_cases
from .suite75_book import explain
from .suite75_report import brief, material, contrast, metrics, boundary_checks
from .suite75_takeover import recover
from .suite75_shadow import check_log_citation
from .suite75_run import run_one
from .suite75_policy import EvidenceFirst,percent_marks
from .suite75_review import check_wire
from .suite75_score import bill_values, charge, grade, expected


def work(key):
    return next(c for c in SUITE if c.name==key)


def invoice(case):
    left,right=bill_values(case)
    return f"{case.field}={left}->{right} USD。"


def actions(case):
    plan=[]
    def tool(name,**args):
        plan.append(dict(name=name,id=f"item-{len(plan)}",args=args))
    family=case.family
    for day in case.offsets:
        tool("query_cost",days_back=day)
    if family in ("idle","load","memory"):
        for day in (1,0):
            tool("query_metrics",metric="memory_bytes" if family=="memory" else "cpu_cores",days_back=day)
    if family in ("idle","direct","archive","recovery"):
        for day in (1,0):
            tool("get_resource",days_back=day)
    if family in ("archive","direct","recovery","volume","owner"):
        tool("list_changes",days_back=0)
    if family in ("archive","direct"):
        if family=="archive":
            tool("search_approvals",days_back=1)
        tool("search_approvals",days_back=case.original.params[0])
    if family=="owner":
        tool("search_approvals",days_back=ROWS[family][case.index][0])
    if family=="volume":
        code,day,_=ROWS[family][case.index]
        tool("search_logs",query=code,days_back=day)
    if family=="recovery":
        tool("query_cost",days_back=2)
    if family in ("unit","egress","rate"):
        key={"unit":"successful_orders","egress":"egress_usage","rate":"memory_rate"}[family]
        query={"unit":"结算","egress":"出网","rate":"内存"}[family]
        tool("search_evidence",query=query)
        for doc in inputs(case)[2]:
            if key in doc["values"]:
                tool("read_evidence",evidence_id=doc["id"])
    return plan


class Witness:
    def __init__(self,case,plan=None,invalid=()):
        self.case=case
        self.plan=actions(case) if plan is None else plan
        self.invalid=invalid
        self.history=[]

    def bind_tools(self,tools):
        return self

    def invoke(self,messages):
        context=loads(messages[-1].content)
        self.history.append(context)
        if self.plan:
            batch,self.plan=self.plan[:4],self.plan[4:]
            return AIMessage(content="",tool_calls=batch)
        code=expected(self.case)
        if context["step"] in self.invalid:
            return AIMessage(content="invalid")
        answer=dict(status="needs_evidence" if code=="unknown" else "supported",cause=code,
                    summary=invoice(self.case)+"离线可达性对照，供测试使用。",
                    next_action="请负责人核对相关材料。",
                    citations=context["observed_ids"])
        return AIMessage(content=dumps(answer,ensure_ascii=False))


class Suite75Tests(TestCase):
    def test_every_task_can_be_solved_in_the_real_loop(self):
        verify_cases()
        for case in SUITE:
            with self.subTest(case=case.name):
                row=run_one(Witness(case),case,"reconciled")
                self.assertTrue(row["score"]["ok"],(row["score"],row["error"]))
                audit_case(case,"reconciled",row,rerun=False)
                self.assertIsNone(row["tokens"])

    def test_unrelated_log_and_tenant_do_not_supply_state(self):
        case=work("volume-02")
        row=run_one(Witness(case),case,"reconciled")
        self.assertTrue(row["score"]["ok"])
        calls=events(row,"research_tool")
        scoped=next(c for c in calls if c["name"]=="search_logs")
        self.assertNotIn("跨租户",str(scoped["result"]))
        self.assertIn("pv-3a0",str(scoped["result"]))
        self.assertIn('"exact_in_visible_rows":[]',json_text(row["requests"][-1]["context"]))
        scoped["args"]["query"]="pv"
        self.assertFalse(grade(case,calls,row["finding"],True)["ok"])

    def test_omitted_monitoring_is_not_an_empty_return(self):
        case=work("memory-05")
        row=run_one(Witness(case),case,"reconciled")
        calls=events(row,"research_tool")
        self.assertTrue(row["score"]["ok"])
        altered=[c for c in calls if c["result"].get("error")!="no_data"]
        self.assertNotEqual(len(altered),len(calls))
        self.assertIn("memory/1",grade(case,altered,row["finding"],True)["missing"])

    def test_tampered_evidence_and_fake_approval_rejected(self):
        c=work("unit-00")
        row=run_one(Witness(c),c,"reconciled")
        calls=events(row,"research_tool")
        self.assertFalse(grade(c,calls,row["finding"],False)["ok"])
        fake=deepcopy(row["finding"])
        fake["evidence"]["cost-before"]["values"]["total"]["value"]="0"
        self.assertFalse(grade(c,calls,fake,True)["linked"])
        row["events"]=[e for e in row["events"] if e["kind"]!="handoff_approved"]
        with self.assertRaises(ValueError):
            audit_case(c,"reconciled",row)

    def test_replay_is_computed_from_tape_not_archived_finding(self):
        c=work("recovery-00")
        row=run_one(Witness(c),c,"reconciled")
        self.assertEqual(audit_case(c,"reconciled",row),"regenerated")
        row["requests"][-1]["content"]="{}"
        with self.assertRaises(ValueError):
            audit_case(c,"reconciled",row)

    def test_old_rate_mixup_and_wrong_unit(self):
        c=work("rate-05")
        docs={r.id:r for r in seed_records(inputs(c)[0])}
        finding={"summary":"内存费用由70000000 microUSD增至91000000 microUSD",
                 "citations":["cost-before","cost-after"]}
        with self.assertRaisesRegex(ValueError,"ram"):
            verify_statement("核对分量",finding,docs)
        for text,status in [("ram=70->91 USD","wrong_amount"),("total=50->91 USD","wrong_component"),
                            ("ram=50->91 microUSD","unreported"),("ram=50->91 USD/GiB","unreported"),
                            ("ram=50.00->91 USD","ok")]:
            finding["summary"]=text
            self.assertEqual(charge(c,finding),status)
            if status=="ok":
                verify_statement(c.question,finding,docs)
            else:
                with self.assertRaises(ValueError):
                    verify_statement(c.question,finding,docs)

    def test_no_access_to_obscured_bill(self):
        c=work("rate-05")
        docs=[r.model_dump(mode="json") for r in seed_records(inputs(c)[0])]
        state=dict(receipts=[dict(name="read_evidence",args={},result={"evidence":d}) for d in docs],
                   observed=["cost-before","cost-after"])
        frame=dict(facts=[{"id":"cost-after"}],question=c.question,recent_results=[])
        self.assertNotIn("ledger",add_ledger(frame,state,6400))
        frame["facts"].append({"id":"cost-before"})
        self.assertNotIn("ledger",add_ledger(frame,state,len(json_text(frame).encode())+1))
        self.assertEqual(add_ledger(frame,state,6400)["ledger"][0]["对账行"],"ram=50->91 USD")

    def test_boundary_twins_and_unit_conflict(self):
        for left,right in [("egress-02","egress-03"),("recovery-00","recovery-01"),
                           ("gpu-00","gpu-01"),("memory-00","memory-01"),("unit-00","unit-01")]:
            self.assertNotEqual(expected(work(left)),expected(work(right)))
        c=work("egress-05")
        data=run_one(Witness(c),c,"reconciled")
        self.assertIn("费率需要的计量单位",str(data["requests"][-1]["context"]))

    def test_only_one_repair_and_no_tools(self):
        c=work("load-02")
        for rejected,success in [((2,3,4),True),((2,3,4,5),False)]:
            row=run_one(Witness(c,invalid=rejected),c,"reconciled")
            self.assertEqual(row["model_calls"],5)
            self.assertEqual(row["score"]["ok"],success)
            self.assertEqual([r["tools"] for r in row["requests"][-2:]],[[],[]])
            self.assertEqual([e["final_reason"] for e in events(row,"research_context")][-2:],["no_progress","repair"])

    def test_review_uses_only_visible_measurements_and_keeps_tool_scope(self):
        self.assertEqual(percent_marks("历史达八成，增长达25%。"),[80,25])
        self.assertEqual(percent_marks("本期±5%以内，低于本期90%"),[95,105,90])
        for name,statement in [("unit-01","14.991667% < 15%"),("recovery-01","110.01% > 110%"),
                               ("egress-03","36 < 账单 36.01"),("gpu-04","84% > 80%")]:
            case=work(name)
            agent=EvidenceFirst(Witness(case))
            row=run_one(agent,case,"reconciled")
            row["wire"]=agent.wire
            check_wire(row)
            final=agent.wire[-1]["context"]
            self.assertIn(statement,str(final["comparisons"]))
            self.assertIn(expected(case),final["cause_options"])
            self.assertNotIn("昨日金额",final["question"])
            self.assertNotIn(statement,str(agent.wire[0]))
            agent.wire[-1]["context"]["injected"]=True
            with self.assertRaisesRegex(ValueError,"diverged"):
                check_wire(row)

    def test_casebook_and_material_export_never_attach_labels_to_inputs(self):
        for case in SUITE:
            public=material(case)
            self.assertTrue(explain(case))
            self.assertEqual(case.question,public["question"])
            self.assertTrue({"cause","expected","answer"}.isdisjoint(public))
            self.assertEqual("Replay" if case.split=="new" else "Capture",public["adapter"])

    def test_followup_publication_reads_wire_and_counts_regression(self):
        c=work("egress-03")
        model=EvidenceFirst(Witness(c))
        row=run_one(model,c,"reconciled")
        row["wire"]=model.wire
        check_wire(row)
        run=brief(c,"review",row,"local")
        self.assertEqual(run["steps"][-1]["context"],row["wire"][-1]["context"])
        self.assertNotEqual(run["steps"][-1]["context"],row["requests"][-1]["context"])
        def times(n,status):
            return dict(tokens=n,score={"ok":status})
        pair=contrast([dict(name=key,family="old",runs=dict(A=times(800,a),B=times(600,b)))
                       for key,a,b in [("gain",False,True),("loss",True,False),("same",True,True)]],"A","B")
        self.assertEqual((pair["gains"],pair["losses"],pair["change"],pair["savings"]),(["gain"],["loss"],0,25))

    def test_report_requires_status_and_full_evidence_even_with_exact_money(self):
        c=work("owner-03")
        row=run_one(Witness(c),c,"reconciled")
        calls=events(row,"research_tool")
        finding=row["finding"]
        self.assertTrue(row["score"]["ok"])
        finding.update(cause="transfer_valid",status="supported")
        score=grade(c,calls,finding,True)
        self.assertTrue(score["wrong_confirmation"])
        self.assertFalse(score["ok"])
        self.assertEqual(score["amount"],"ok")
        calls[-1]["result"]["unexpected"]="跨租户材料不得出现"
        self.assertFalse(grade(c,calls,row["finding"],True)["isolated"])

    def test_coverage_diagnoses_substitute_log_citation_without_changing_score(self):
        c=work("volume-00")
        row=run_one(Witness(c),c,"reconciled")
        ref=next(t for t in events(row,"research_tool") if t["name"]=="search_logs")["result"]["evidence"]["id"]
        row["finding"]["citations"].remove(ref)
        row["finding"]["evidence"].pop(ref)
        row["score"]=grade(c,events(row,"research_tool"),row["finding"],True)
        public=brief(c,"reconciled",row,"file")
        self.assertEqual(public["evidence_gaps"],dict(uncited=["matching_log"],no_receipt=[]))
        self.assertFalse(public["score"]["ok"])

    def test_timeout_is_a_failure_even_after_isolated_checkpoint_recovery(self):
        class Fault(Witness):
            def invoke(self,messages):
                if not self.plan:
                    raise TimeoutError("synthetic timeout")
                return super().invoke(messages)
        case=work("load-02")
        failed=EvidenceFirst(Fault(case))
        row=run_one(failed,case,"reconciled")
        row["wire"]=failed.wire
        before=deepcopy(row)
        output=brief(case,"review",row,"local")
        stat=metrics([dict(name=case.name,expected=expected(case),runs=dict(review=output))],"review")
        self.assertEqual((stat["no_response"],stat["passed"],stat["mean_tokens"]),(1,0,None))
        self.assertEqual(stat["missing_usage"],[case.name])
        resumed=recover(case,row,Witness(case,plan=[]))
        self.assertTrue(resumed["stale_write_rejected"])
        self.assertEqual((resumed["next_steps"],resumed["repeated_reads"],resumed["handoff_count"]),([3],0,1))
        self.assertTrue(recover(case,row,trace=resumed)["handed_off"])
        self.assertEqual(row,before)

    def test_boundary_pairs_require_both_answers(self):
        stub=[dict(name=c.name,expected=expected(c),runs={"one":{"score":{"ok":c.index!=1}}}) for c in SUITE]
        pairs=boundary_checks(stub,["one"])
        self.assertEqual(len(pairs),6)
        self.assertEqual(sum(p["both"]["one"] for p in pairs),2)

    def test_log_shadow_distinguishes_wrong_id_and_conflict_without_grading(self):
        for key,status,flags in [("volume-00","supported",[]),("volume-02","supported",["no_exact_id_in_cited_log"]),
                                  ("volume-03","supported",["conflicting_terminal_states"]),
                                  ("volume-03","needs_evidence",[])]:
            c=work(key)
            row=run_one(Witness(c),c,"reconciled")
            calls=events(row,"research_tool")
            self.assertEqual(check_log_citation(c.question,calls,status,row["finding"]["citations"]),flags)
            self.assertEqual(check_log_citation(c.question,calls,status,[]),["identifier_query_not_cited"])

    def test_resume_after_rejected_final_round(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/"resume.sqlite"
            case=work("load-02")
            row,source,_=inputs(case)
            clock=[500]
            store=CaseStore(path,clock=lambda:clock[0])
            key,=store.import_cases([row])
            queue=ResearchQueue(store,profile="reconciled",lease_seconds=1)
            queue.enqueue(key,1,case.question)
            task=queue.take(1)
            execute_job(queue,task,Witness(case,invalid=(2,3,4)),
                        lambda:task["checkpoint"].get("repair_due",False),sources=source)
            self.assertTrue(task["checkpoint"]["repair_due"])
            clock[0]+=2
            reopened=ResearchQueue(CaseStore(path,clock=lambda:clock[0]),profile="audited")
            resumed=reopened.take(1)
            self.assertEqual("reconciled",resumed["checkpoint"]["profile"])
            model=Witness(case,plan=[])
            execute_job(reopened,resumed,model,sources=source)
            self.assertEqual([5],[h["step"] for h in model.history])
            self.assertEqual(store.detail(key)["state"],"review")
            self.assertIsNone(reopened.take(1))
