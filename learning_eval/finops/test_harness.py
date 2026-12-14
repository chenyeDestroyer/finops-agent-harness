"""V1.1 的运行时边界及旧检查点兼容性。"""

from json import dumps, loads
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from langchain_core.messages import AIMessage

from companion_harness.finops.evidence import json_text
from companion_harness.finops.research_contract import check_budget, check_label
from companion_harness.finops.research_jobs import ResearchQueue
from companion_harness.finops.research_memory import TOKEN_LIMIT, external_key, profile
from companion_harness.finops.research_runtime import CONTEXT_BYTES, context_for, execute_job
from companion_harness.finops.research_sources import Record, seed_records
from companion_harness.finops.store import CaseStore
from .architecture_cases import materials
from .harness_ablation import CHECK, SUITE, observations
from .test_research import ScriptedModel


def query(name, **args):
    return AIMessage(content="",tool_calls=[{"name":name,"id":"r","args":args}])


class Model:
    def __init__(self, reply):
        self.reply = reply
        self.frames = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        frame = loads(messages[1].content)
        self.frames.append(frame)
        return self.reply(frame)


class RuntimeTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/"cases.sqlite3"
        self.now = 10
        self.store = CaseStore(self.path,clock=lambda:self.now)
        self.queue = ResearchQueue(self.store,lease_seconds=1,profile="verified")
        self.row,self.source = materials(SUITE[3])
        self.key, = self.store.import_cases([self.row])
        self.run_id = self.queue.enqueue(self.key,1,"调查近期负载变化，证据不完整则补证。")

    def test_old_checkpoint_reopens_twice(self):
        with self.store.write() as db:
            db.execute("UPDATE finops_research_run SET checkpoint=json_remove(checkpoint,'$.profile')")
        original = self.queue.take(1)
        self.assertEqual(profile(original["checkpoint"]),"baseline")
        execute_job(self.queue,original,ScriptedModel(),lambda:len(original["checkpoint"]["receipts"])==1)
        self.now += 3
        other = ResearchQueue(CaseStore(self.path,clock=lambda:self.now))
        task = other.take(1)
        self.assertEqual(profile(task["checkpoint"]),"baseline")
        execute_job(other,task,ScriptedModel())
        record = self.store.detail(self.key)
        self.assertEqual(record["state"],"review")
        self.assertEqual(sum(e["kind"]=="research_tool" for e in record["events"]),2)
        self.assertIsNone(ResearchQueue(CaseStore(self.path)).take(1))

    def test_reuse_after_restart_and_stall(self):
        def echo(frame):
            n = frame["step"]
            if n==1:
                return query("read_evidence", evidence_id="cost-after")
            if n==5:
                return AIMessage(content=dumps({"status":"needs_evidence","cause":"unknown",
                    "summary":"当前缺少对照窗口","next_action":"请补充基准用量。","citations":["cost-after"]}))
            return query("query_metrics",metric="cpu_cores",**({} if n==2 else {"days_back":0}))
        model = Model(echo)
        task = self.queue.take(1)
        execute_job(self.queue,task,model,lambda:len(task["checkpoint"]["receipts"])==2,sources=self.source)
        self.now += 2
        other = ResearchQueue(CaseStore(self.path,clock=lambda:self.now),profile="baseline")
        execute_job(other,other.take(1),model,sources=self.source)
        row = self.store.detail(self.key)
        self.assertEqual(row["state"],"review")
        self.assertEqual(observations(row),dict(external=1,duplicate=0,reuse=2,stop=1,evidence_reads=2,evidence_repeats=0))
        self.assertIn("没有新证据",model.frames[-1]["feedback"])
        self.assertTrue(set(model.frames[-1]["reused"]) <= {v["id"] for v in model.frames[-1]["facts"]})
        last = [e["payload"] for e in row["events"] if e["kind"]=="research_context"][-1]
        self.assertEqual(last["available_tools"],[])

    def test_timeout_can_retry(self):
        model = Model(lambda _:query("query_metrics",metric="cpu_cores"))
        task = self.queue.take(1)
        state = task["checkpoint"]
        with patch.object(type(self.source),"samples",side_effect=[TimeoutError(),[1,2]]) as samples:
            execute_job(self.queue,task,model,lambda:len(state["receipts"])==2,sources=self.source)
        self.assertEqual(samples.call_count,2)
        self.assertEqual(state["receipts"][0]["result"]["error"],"source_unavailable")
        self.assertTrue(state["observed"])
        self.assertEqual(state["idle_rounds"],0)

    def test_token_threshold_blocks_next_request(self):
        msg = query("read_evidence",evidence_id="cost-after")
        msg.usage_metadata = {"input_tokens":TOKEN_LIMIT-10,"output_tokens":10,"total_tokens":TOKEN_LIMIT}
        model = Model(lambda _:msg)
        execute_job(self.queue,self.queue.take(1),model)
        self.assertEqual(len(model.frames),1)
        self.assertEqual(self.store.detail(self.key)["error"],"token_budget")

    def test_scope_and_defaults(self):
        metric = {"metric":"cpu_cores"}
        self.assertEqual(external_key("query_metrics",metric),external_key("query_metrics",{**metric,"days_back":0}))
        self.assertNotEqual(external_key("query_metrics",metric),external_key("query_metrics",{**metric,"days_back":1}))
        self.assertNotEqual(external_key("query_cost",{}),external_key("query_cost",{"days_back":0}))
        self.assertIsNone(external_key("read_evidence",{}))

    def test_facts_survive_eviction_and_raw_reread(self):
        task = self.queue.take(1)
        state = task["checkpoint"]
        def add(record, reread=False):
            data = record.model_dump(mode="json")
            state["receipts"].append({"name":"read_evidence","args":{"evidence_id":record.id},
                "reread":reread,"result":{"observed":[record.id],"evidence":data}})
            state["observed"]=sorted(set(state["observed"])|{record.id})
        for rec in seed_records(self.row):
            add(rec)
        for i in range(10):
            add(Record(id=f"noise-{i}",kind="log",title="日志",origin="回放",text="干扰"*395))
        frame = context_for(task)
        self.assertEqual({f["id"] for f in frame["facts"]},{"cost-before","cost-after"})
        self.assertGreater(frame["omitted_results"],2)
        self.assertLessEqual(len(json_text(frame).encode()),CONTEXT_BYTES)
        add(seed_records(self.row)[0],True)
        view = context_for(task)
        self.assertEqual(view["recent_results"][-1]["result"]["evidence"]["values"]["total"]["value"],"60000000")
        self.assertLessEqual(len(json_text(view).encode()),CONTEXT_BYTES)

    def test_budget_guard(self):
        records = {r.id:r for r in seed_records(self.row)}
        proposal = {"research":{"status":"supported","cause":"planned_change"},
                    "citations":["cost-before","cost-after","approval"]}
        for text in ["额外预算19.99美元","额外预算 USD","额外预算20美元，额外预算30美元"]:
            records["approval"]=Record(id="approval",kind="approval",origin="test",title="批件",text=text)
            with self.assertRaises(ValueError):
                check_budget(proposal,records)
        records["approval"]=Record(id="approval",kind="approval",origin="test",title="批件",text="额外预算20美元")
        check_budget(proposal,records)
        records["approval"]=Record(id="approval",kind="approval",origin="test",title="批件",
            values={"extra_budget":{"value":19999999,"unit":"microUSD"}})
        with self.assertRaises(ValueError):
            check_budget(proposal,records)
        proposal["research"]["status"]="needs_evidence"
        check_budget(proposal,records)

    def test_holdout_is_distinct(self):
        keys = {(case.topic,case.approval,case.history,case.usage) for case in SUITE+CHECK}
        self.assertEqual(len(keys),24)

    def test_conflicting_label_is_not_accepted(self):
        with self.assertRaisesRegex(ValueError,"冲突"):
            check_label({"status":"supported","cause":"load_up","summary":"未达阈值，故报 load_flat。"})
        check_label({"status":"supported","cause":"load_flat","summary":"未达阈值，故报 load_flat。"})

    def test_expensive_change_goes_to_review_with_original_refs(self):
        def reply(frame):
            if not frame["observed_ids"]:
                return AIMessage(content="",tool_calls=[
                    {"name":"read_evidence","id":key,"args":{"evidence_id":key}}
                    for key in ("cost-after","cost-before","permit")])
            return AIMessage(content=dumps({"status":"supported","cause":"planned_change",
                "summary":"费用在批准的金额范围内。","next_action":"交给负责人复核原件。","citations":frame["observed_ids"]}))
        other = CaseStore(self.path.with_name("approval.db"))
        queue = ResearchQueue(other)
        key, = other.import_cases([self.row])
        revision = queue.add_sources(key,1,[Record(id="permit",kind="approval",title="审批",origin="test",
                                                  text="变更额外预算19.99美元")])
        queue.enqueue(key,revision,"核验审批后能否按计划处理。")
        execute_job(queue,queue.take(1),Model(reply))
        record = other.detail(key)
        self.assertEqual(record["state"],"review")
        self.assertIsNone(record["handoff"])
        result = record["proposal"]["research"]
        self.assertEqual(result["status"],"needs_evidence")
        self.assertEqual(result["cause"],"unknown")
        self.assertEqual(set(result["citations"]),{"cost-before","cost-after","permit"})
        self.assertIn("19990000",result["summary"])
        self.assertTrue(any(e["payload"].get("escalation") for e in record["events"]))
