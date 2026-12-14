"""FinOps V1 monitoring tests. No cluster or network access required."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from json import dumps, loads
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from companion_harness.finops.api import create_app
from companion_harness.finops.domain import utc_key
from companion_harness.finops.monitor.cluster import Settings, Relist
from companion_harness.finops.monitor.service import Monitor
from companion_harness.finops.research_runtime import execute_job, check_monitor_evidence
from companion_harness.finops.research_sources import Record
from companion_harness.finops.store import CaseStore


T = int(datetime(2026,11,19,14,0,tzinfo=UTC).timestamp())
NAME = "warehouse-jobs"


def iso(t):
    return utc_key(datetime.fromtimestamp(t,UTC))


def deployment(rv,replicas,uid="lab-uid",name=NAME):
    return {"metadata":{"namespace":"finops-lab","uid":uid,"resourceVersion":str(rv),"name":name,
                        "labels":{"finops.owner":"platform-logistics"}},
            "spec":{"replicas":replicas,"template":{"spec":{"containers":[
                {"name":"worker","resources":{"requests":{"cpu":"100m","memory":"64Mi"}}}]}}}}


class SyntheticCluster:
    def __init__(self):
        self.values = {T:0.00272}
        self.missing = set()
        self.partial = set()
        self.versions = []
        self.relist = False
        self.listed = 0

    def list(self):
        self.listed += 1
        return "10",[deployment(10,1)]

    def watch(self,rv):
        self.versions.append(rv)
        sleep(.05)
        if self.relist:
            self.relist = False
            raise Relist()
        if rv=="10":
            return [("MODIFIED",deployment(11,6))]
        return []

    def fetch(self,endpoint,params):
        if endpoint!="allocation":
            return {"status":"success","data":{"result":[]}}
        start,end = params["window"].split(",")
        n = int(datetime.fromisoformat(end).timestamp())
        amount = self.values.get(n,0.00708)
        raw = {"window":{"start":start,"end":end},"start":start,"end":end,
               "minutes":1 if n in self.partial else 5,"totalCost":amount,"cpuCost":amount,
               "cpuCoreUsageAverage":0.03,"cpuCoreRequestAverage":0.1 if n==T else 0.6}
        label = "default-cluster/finops-lab/deployment/deployment:"+NAME
        return {"code":200,"data":[{} if n in self.missing else {label:raw}]}


class Script:
    def bind_tools(self, tools):
        return self

    def invoke(self,messages):
        ctx = loads(messages[1].content)
        step = ctx["step"]
        if step<=2:
            keys = (["deployment-before","deployment-after"]
                    if step==1 else ["cpu-window","watch-change"])
            return AIMessage(content="",tool_calls=[{"name":"read_evidence","id":"read-"+key,
                                                     "args":{"evidence_id":key}} for key in keys])
        return AIMessage(content=dumps({"status":"supported","cause":"scale_change",
            "summary":"【合成演练】服务从 1 个副本扩大到 6 个，CPU 申请量和分摊费用一同上升，实际用量均值未变。",
            "next_action":"请仓储团队检查积压任务和授权期限，再决定是否恢复副本。",
            "citations":ctx["observed_ids"]}))


class Scenario:
    def __init__(self,folder,**options):
        self.path = Path(folder)/"monitor.sqlite3"
        self.now = T-600
        self.cfg = Settings(context="synthetic-watch",lag=0,**options)
        self.client = SyntheticCluster()
        self.open()
        self.observe(10,1,"INITIAL")
        self.now = T+15
        self.observe(11,6)
        self.now = T+300

    def open(self,auto=True):
        self.store = CaseStore(self.path,clock=lambda:self.now)
        self.monitor = Monitor(self.store,self.cfg,client=self.client,auto=auto)
        self.engine = self.monitor.detector

    def observe(self,rv,replicas,kind="MODIFIED",uid="lab-uid"):
        self.engine.journal.save(str(rv),[(kind,deployment(rv,replicas,uid))])

    def work(self):
        queue = self.engine.queue
        task = queue.take(1)
        execute_job(queue,task,Script(),sources=self.monitor.sources)
        return self.store.detail(task["case_id"])

    def approve(self):
        case = self.work()
        self.store.approve(case["id"],case["revision"],case["proposal_digest"],"simulation")
        return case["id"]


class V1(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.s = Scenario(self.folder)

    def test_auto_recovery_and_cooldown(self):
        s = self.s
        self.assertEqual(s.engine.scan()["created"],1)
        ident = s.approve()
        s.now = T+320
        s.observe(12,1)
        s.now = T+600
        s.client.values[s.now] = 0.00272
        s.engine.scan()
        self.assertEqual(s.store.detail(ident)["state"],"handed_off")
        s.now = T+900
        s.client.values[s.now] = 0.00272
        s.client.partial.add(s.now)
        self.assertEqual(s.engine.scan()["waiting"],1)
        self.assertEqual(s.store.detail(ident)["state"],"handed_off")
        s.client.partial.clear()
        s.open()
        self.assertEqual(s.engine.scan()["closed"],1)
        self.assertEqual(s.store.detail(ident)["resolution"]["verification"]["reduction_micros"],4360)
        s.now = T+925
        s.observe(13,6)
        s.now = T+1200
        self.assertEqual(s.engine.scan()["cooldown"],1)
        s.now = T+3000
        self.assertEqual(s.engine.scan()["created"],1)
        self.assertEqual(len(s.store.queue()),2)

    def test_parallel_repeated_scan_and_reopen(self):
        s = self.s
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _:s.engine.scan(),range(2)))
        self.assertEqual(sum(r["created"] for r in results),1)
        s.open()
        self.assertEqual(s.engine.scan()["repeat"],1)
        s.now = T+600
        self.assertEqual(s.engine.scan()["merged"],1)
        self.assertEqual(s.monitor.status()["merged"],1)
        case = s.work()
        self.assertEqual(case["state"],"review")
        frame = next(e["payload"]["context"] for e in case["events"] if e["kind"]=="research_context")
        self.assertEqual(set(frame["observed_ids"]),{"cost-before","cost-after"})
        self.assertIn("watch-change",frame["required_for_supported"])
        self.assertEqual(case["change"]["before"]["replicas"],1)
        self.assertEqual(case["change"]["after"]["replicas"],6)
        self.assertIn("watch-change",case["proposal"]["citations"])
        self.assertIsNone(s.engine.queue.take(1))
        self.assertEqual([e["kind"] for e in case["events"]].count("research_queued"),1)

    def test_transaction_rollback(self):
        with patch.object(self.s.engine.queue,"enqueue",side_effect=RuntimeError("offline")):
            with self.assertRaises(RuntimeError):
                self.s.engine.scan()
        self.assertEqual(self.s.store.queue(),[])
        self.assertEqual(self.s.engine.scan()["created"],1)

    def test_incomplete_or_new_workload(self):
        s = self.s
        for target in (T,T+300):
            for basket in (s.client.partial,s.client.missing):
                basket.add(target)
                self.assertEqual(s.engine.scan()["incomplete"],1)
                basket.clear()
        self.assertEqual(s.engine.scan(healthy=False)["incomplete"],1)
        self.assertEqual(s.store.queue(),[])

    def test_permit_expiry_renewal(self):
        s = self.s
        path = self.folder/"permits.json"
        from dataclasses import replace
        s.cfg = replace(s.cfg,permits=path)
        s.open()
        def renew(until):
            path.write_text(dumps([{"cluster":"default-cluster","namespace":"finops-lab","workload":NAME,
                         "uid":"lab-uid","replicas":6,"start":iso(T),"expires":iso(until)}]),encoding="utf8")
        renew(T+300)
        self.assertEqual(s.engine.scan()["authorized"],1)
        renew(T+600)
        s.now = T+600
        self.assertEqual(s.engine.scan()["authorized"],1)
        s.now = T+900
        self.assertEqual(s.engine.scan()["created"],1)
        row = s.store.detail(s.store.queue()[0]["id"])
        self.assertEqual(row["monitor"]["trigger"],"expiry")
        self.assertEqual(row["windows"][0]["end"],iso(T))
        self.assertIn("scale-permit",str(row["monitor"]))

    def test_watch_duplicate_status_and_recreate(self):
        s = self.s
        s.observe(11,6)
        s.observe(12,6)
        self.assertEqual(len(s.monitor.status()["changes"]),2)
        self.assertEqual(s.engine.journal.version(),"12")
        s.observe(13,6,uid="new-deployment")
        s.now = T+600
        self.assertEqual(s.engine.scan()["incomplete"],1)
        self.assertEqual(s.store.queue(),[])

    def test_no_close_on_price_only_or_unstable_restore(self):
        s = self.s
        s.engine.scan()
        ident = s.approve()
        s.now = T+600
        s.client.values[s.now] = 0.00272
        self.assertEqual(s.engine.scan()["waiting"],1)
        self.assertEqual(s.store.detail(ident)["events"][-1]["payload"]["status"],"not_restored")
        s.now += 10
        s.observe(12,1)
        s.now = T+1200
        s.client.values[s.now] = 0.006
        self.assertEqual(s.engine.scan()["waiting"],1)
        checks = [e for e in s.store.detail(ident)["events"] if e["kind"]=="monitor_recheck"]
        self.assertEqual(checks[-1]["payload"]["status"],"still_high")

    def test_reserved_evidence(self):
        s = self.s
        s.open(auto=False)
        s.engine.scan()
        ident = s.store.queue()[0]["id"]
        self.assertIsNone(s.engine.queue.take(1))
        with self.assertRaises(ValueError):
            s.engine.queue.add_sources(ident,1,[Record(id="watch-change",kind="change",origin="test",title="bad")])

    def test_old_database(self):
        s = self.s
        s.engine.scan()
        case = s.work()
        with closing(s.store.connect()) as db,db:
            for name in ("finops_scan","finops_watch","finops_cursor","finops_incident"):
                db.execute("DROP TABLE "+name)
        s.open()
        s.open()
        self.assertEqual(s.store.detail(case["id"]),case)

    def test_read_only_pre_monitor_copy(self):
        import sqlite3
        from companion_harness.finops.domain import Intake
        from companion_harness.finops.evidence import scan
        sample = Path(__file__).parents[2]/"companion_harness/finops/sample.json"
        source = self.folder/"before-monitor.sqlite3"
        original_store = CaseStore(source)
        original_store.import_cases(scan(Intake.model_validate_json(sample.read_text(encoding="utf8")),"live"))
        copy = self.folder/"upgrade.sqlite3"
        with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True)) as old, closing(sqlite3.connect(copy)) as db:
            old.backup(db)
        store = CaseStore(copy)
        self.assertTrue(store.queue())
        original = {r["id"]:store.detail(r["id"]) for r in store.queue()}
        for _ in range(2):
            reopened = CaseStore(copy)
            Monitor(reopened,Settings(),client=SyntheticCluster())
            self.assertEqual({k:reopened.detail(k) for k in original},original)

    def test_expired_cannot_be_called_authorized(self):
        refs = ["cost-before","cost-after","scale-permit"]
        proposal = {"research":{"cause":"planned_change","status":"supported"},"citations":refs}
        records = {k:Record(id=k,kind="approval" if k=="scale-permit" else "allocation",
                            title="演练",origin="example") for k in refs}
        with self.assertRaisesRegex(ValueError,"续期"):
            check_monitor_evidence({"monitor_trigger":"expiry"},proposal,records)
        proposal["research"]["status"] = "needs_evidence"
        check_monitor_evidence({"monitor_trigger":"expiry"},proposal,records)

    def test_incomplete_does_not_close_before_credentials_or_coverage(self):
        s = self.s
        s.engine.scan()
        ident = s.approve()
        s.now=T+315
        s.observe(12,1)
        s.now=T+900
        s.client.values[s.now]=0.00272
        s.engine.scan(healthy=False)
        self.assertEqual(s.store.detail(ident)["state"],"handed_off")
        self.assertEqual(s.engine.scan()["closed"],1)
        self.assertEqual(s.engine.scan()["closed"],0)
        self.assertEqual(s.monitor.status()["scans"][0]["closed"],1)

    def test_scoped_history_and_missing_minutes(self):
        from companion_harness.finops.monitor.engine import period
        from companion_harness.finops.fieldwork import extra_tools
        s = self.s
        window = period(T,300)
        key = ("default-cluster","finops-lab","deployment",NAME)
        self.assertEqual(s.monitor.sources.cost(key,window)["total"],2720)
        s.client.partial.add(T)
        with self.assertRaises(ValueError):
            s.monitor.sources.cost(key,window)
        other = {"mode":"live","scope":["default-cluster","other","deployment",NAME]}
        self.assertEqual(extra_tools(other,s.monitor.sources,{}),[])

    def test_renewal_starts_at_end_of_original(self):
        from dataclasses import replace
        s = self.s
        path = self.folder/"extension.json"
        item = {"cluster":"default-cluster","namespace":"finops-lab","workload":NAME,
                "uid":"lab-uid","replicas":6,"start":iso(T),"expires":iso(T+300)}
        path.write_text(dumps([item,dict(item,start=iso(T+300),expires=iso(T+900))]))
        s.cfg = replace(s.cfg,permits=path)
        s.open()
        s.now = T+600
        self.assertEqual(s.engine.scan()["authorized"],1)
        self.assertEqual(s.store.queue(),[])

    def test_lifespan_resume_relist_and_api(self):
        s = self.s
        s.client.relist=True
        app = create_app(s.store,8620,monitor=s.monitor,model=Script(),workers=1)
        with TestClient(app,base_url="http://127.0.0.1:8620",client=("127.0.0.1",5000)) as c:
            self.assertEqual(c.get("/api/monitor").status_code,403)
            c.get("/")
            for _ in range(100):
                if s.client.listed and s.monitor.ready.is_set():
                    break
                sleep(.05)
            self.assertIn("11",s.client.versions)
            self.assertEqual(s.client.listed,1)
            self.assertEqual(c.get("/api/monitor").json()["watch"],"online")
            self.assertEqual(c.post("/api/monitor/scan",json={},headers={"Origin":"http://127.0.0.1:8620","X-FinOps-Request":"1"}).status_code,202)
        self.assertFalse(any(t.is_alive() for t in s.monitor.threads))
