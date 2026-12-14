"""真实模型实验另跑。这里独立验证约束、权限、计量、配对和评分失效条件。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pydantic import ValidationError

from companion_harness.finops.api import ResearchRequest
from companion_harness.finops.research_checks import Constraint, verify
from companion_harness.finops.research_contract import ApprovalConflict, check_approval_links
from companion_harness.finops.research_facts import enrich, log_hint, order_fields
from companion_harness.finops.research_jobs import ResearchQueue
from companion_harness.finops.research_memory import evidence_cache, receipt_key, tool_scope
from companion_harness.finops.research_sources import Record
from companion_harness.finops.store import CaseStore, Conflict
from .paired_cases import DEV, TEST, Scenario, grade, inputs
from .paired_policies import constraints_for
from .paired_report import paired, replay


def receipt(signal, day, value, uid, unit="cores"):
    name, args, field = "query_metrics", {"metric":signal, "days_back":day}, "mean"
    if signal=="replicas":
        name, args, field, unit = "get_resource", {"days_back":day}, signal, "replicas"
    elif signal=="cpu":
        name, args, field, unit = "query_cost", {"days_back":day}, signal, "microUSD"
    return dict(name=name,args=args,result={"evidence":{"id":uid,"values":{field:dict(value=value,unit=unit)}}})


def validate(family, cause, receipts, refs=None):
    ids = [r["result"]["evidence"]["id"] for r in receipts]
    policy = [Constraint.model_validate(rule).model_dump() for rule in constraints_for(family)]
    state = dict(receipts=receipts,observed=ids,constraints=policy,bill_days={"0":"cost-after"})
    verify(state,dict(cause=cause,citations=ids if refs is None else refs,status="supported"))


class PairedTests(TestCase):
    def test_split_unique_and_all_inputs_valid(self):
        self.assertEqual(len({c.name for c in DEV+TEST}),48)
        for c in DEV+TEST:
            row,source,documents = inputs(c)
            self.assertEqual(row["key"][0],source.cluster)
            for doc in documents:
                Record.model_validate(doc)
            ResearchRequest(revision=1,question=c.question,constraints=constraints_for(c.family))

    def test_threshold_and_missing_citation(self):
        rows = [receipt("cpu_cores",1,"2.25","base"),receipt("cpu_cores",0,"2.70","now")]
        validate("load","load_up",rows)
        with self.assertRaisesRegex(ValueError,"冲突"):
            validate("load","load_flat",rows)
        with self.assertRaisesRegex(ValueError,"引用"):
            validate("load","load_up",rows,["now"])
        with self.assertRaisesRegex(ValueError,"单位"):
            validate("load","load_up",rows[:1]+[receipt("cpu_cores",0,2700,"now","millicores")])
        with self.assertRaisesRegex(ValueError,"基数"):
            validate("load","load_up",[receipt("cpu_cores",1,0,"base")]+rows[1:])

    def test_compound_predicate_requires_both_signals(self):
        rows = [receipt("replicas",1,3,"old"),receipt("replicas",0,6,"new"),
                receipt("cpu_cores",1,1,"before"),receipt("cpu_cores",0,1.1,"after")]
        validate("idle","idle_scale",rows)
        rows[1] = receipt("replicas",0,3,"new")
        validate("idle","not_idle",rows)
        with self.assertRaisesRegex(ValueError,"冲突"):
            validate("idle","idle_scale",rows)
        with self.assertRaisesRegex(ValueError,"缺少"):
            validate("idle","not_idle",rows[:2])

    def test_four_weeks_open_and_closed_boundaries(self):
        now = receipt("cpu",0,100,"cost-after")
        now.update(name="read_evidence",args=dict(evidence_id="cost-after"))
        rows = [now]+[receipt("cpu",i*7,95 if i<4 else 105,f"week{i}") for i in range(1,5)]
        validate("season","recurring",rows)
        with self.assertRaisesRegex(ValueError,"缺少"):
            validate("season","recurring",rows[:-1])
        rows = [now]+[receipt("cpu",i*7,88 if i<4 else 90,f"week{i}") for i in range(1,5)]
        with self.assertRaisesRegex(ValueError,"冲突"):
            validate("season","isolated",rows)

    def test_changes_match_whole_code_and_terms(self):
        def check(text):
            def record(kind,text):
                return Record(id=kind,kind=kind,title=kind,origin="fixture",text=text)
            docs = dict(change=record("change","OPS-517 8月7日由2副本扩至3副本。"),
                        approval=record("approval",text))
            check_approval_links(dict(citations=list(docs),research=dict(cause="planned_change",status="supported")),docs)
        valid="批准 OPS-517，08月07日由2副本扩至3副本。"
        check(valid)
        for old,new in [("OPS-517","OPS-5170"),("07日","08日"),("3副本","4副本")]:
            with self.assertRaises(ApprovalConflict):
                check(valid.replace(old,new))

    def test_constraints_survive_restart_and_conflicting_replay(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"queue.sqlite"
            store=CaseStore(path)
            case=Scenario("load",3)
            key,=store.import_cases([inputs(case)[0]])
            request=ResearchRequest(revision=1,question=case.question,constraints=constraints_for(case.family))
            run=ResearchQueue(store).enqueue(key,1,case.question,constraints=request.constraints)
            queue=ResearchQueue(CaseStore(path))
            self.assertEqual(queue.enqueue(key,1,case.question,constraints=constraints_for("load")),run)
            with self.assertRaises(Conflict):
                queue.enqueue(key,1,case.question)
            checkpoint=queue.take(1)["checkpoint"]
            self.assertEqual(checkpoint["profile"],"audited")
            self.assertEqual(checkpoint["constraints"],request.model_dump()["constraints"])

    def test_no_unbounded_or_executable_rule(self):
        for mutation in [dict(day=29),dict(base=-1),dict(op="eval"),dict(percent=float("inf")),dict(day=True)]:
            group=constraints_for("load")[0]
            group["rules"][0].update(mutation)
            with self.assertRaises(ValidationError):
                Constraint.model_validate(group)

    def test_scope_expands_only_inside_permissions(self):
        tools=dict.fromkeys(["query_cost","list_sources","search_logs","read_evidence"],1)
        state={"profile":"audited","receipts":[]}
        task={"checkpoint":state,"question":"调查历史费用","extended":True}
        self.assertNotIn("search_logs",tool_scope(task,tools))
        state["receipts"].append(dict(name="list_sources",result={"error":"invalid"}))
        self.assertNotIn("search_logs",tool_scope(task,tools))
        state["receipts"].append(dict(name="list_sources",result={}))
        self.assertEqual(tool_scope(task,tools),tools)

    def test_cross_tool_reuse_only_identical_periods(self):
        row=receipt("cpu",0,100,"cost-before")
        row.update(name="read_evidence",args={"evidence_id":"cost-before"})
        state=dict(profile="audited",receipts=[row],observed=["cost-before"],bill_days={"7":"cost-before"})
        cache=evidence_cache(state)
        self.assertIn(receipt_key("query_cost",{"days_back":7},state),cache)
        self.assertNotIn(receipt_key("query_cost",{"days_back":1},state),cache)
        self.assertNotIn(receipt_key("query_cost",{"days_back":7,"extra":True},state),cache)

    def test_missing_read_or_missing_handoff_fails(self):
        case=Scenario("load",4)
        calls=[{"name":"read_evidence","args":{},"result":{"evidence":{"id":x}}} for x in ("cost-before","cost-after")]
        calls.append(receipt("cpu_cores",0,2.47,"now"))
        answer={"cause":"unknown","status":"needs_evidence","citations":["cost-before","cost-after","now"]}
        self.assertFalse(grade(case,calls,answer,True)["ok"])
        calls.append({"name":"query_metrics","args":{"metric":"cpu_cores","days_back":1},"result":{"error":"no_data"}})
        self.assertTrue(grade(case,calls,answer,True)["ok"])
        self.assertFalse(grade(case,calls,answer,False)["ok"])

    def test_missing_usage_retains_failure_in_pairs(self):
        row=dict(family="idle",score={"ok":True},tokens=100)
        failing=dict(family="idle",score={"ok":False},tokens=None)
        cases=[dict(name="a",runs=dict(baseline=row,focused={**row,"tokens":80})),
               dict(name="b",runs=dict(baseline=row,focused=failing))]
        result=paired(cases)
        self.assertEqual(result["losses"],["b"])
        self.assertEqual(result["paired_tokens"],1)
        self.assertEqual(result["token_reduction"],20)
        self.assertIsNone(result["token_ci"])
        with self.assertRaises(ValueError):
            replay(TEST[0],dict(case="invalid"))

    def test_unseen_baseline_cannot_supply_a_derived_value(self):
        rows = [receipt("cpu_cores",1,"2.25","base"),receipt("cpu_cores",0,"2.70","now")]
        state = dict(receipts=rows,observed=["base","now"])
        frame = dict(facts=[{"id":"now"}],recent_results=[])
        self.assertNotIn("derived",enrich(frame,state,6400))
        frame["facts"].append({"id":"base"})
        self.assertNotIn("derived",enrich(frame,state,76))
        valid=enrich(frame,state,6400)
        self.assertEqual(valid["derived"],[{"base":"base","current":"now","change_percent":{"mean":"20.000000"}}])

    def test_order_is_unit_aware_and_does_not_imply_a_decision(self):
        values={"a":{"unit":"USD","value":"3"},"b":{"unit":"USD","value":"4"},
                "c":{"unit":"USD","value":"3.0"},"d":{"unit":"ms","value":"10"}}
        self.assertEqual(order_fields(values),["b > a = c"])
        self.assertEqual(log_hint("A-18","x A-188 | y A-18 running | z XA-18")["exact_in_visible_rows"],[2])
        self.assertEqual(log_hint("app","APP3")["exact_in_visible_rows"],[])
        self.assertIsNone(log_hint(".*","injected"))

    def test_transfer_tasks_have_no_hidden_rules(self):
        from .transfer_eval import plan, materials, grade
        self.assertEqual(len(plan()),18)
        for item,arms in plan():
            row,source=materials(item)
            self.assertEqual(len(constraints_for(item.family)),0)
            self.assertEqual(len(arms),2)
            self.assertEqual(row["key"][0],source.cluster)
            self.assertFalse(grade(item,[],{"cause":"unknown","status":"needs_evidence"},True)["ok"])
