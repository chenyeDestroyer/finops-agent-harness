"""Isolated, generated-only data for an opt-in model smoke test. No Kubernetes access."""

from argparse import ArgumentParser
from datetime import UTC, datetime
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep

from companion_harness.finops.monitor.cluster import Settings
from companion_harness.finops.monitor.service import Monitor
from companion_harness.finops.research_runtime import ResearchWorkers
from companion_harness.finops.store import CaseStore
from finops_main import PROJECT, load_finops_model
from .fieldwork_eval import REPORTS


START = int(datetime(2026,11,4,10,0,tzinfo=UTC).timestamp())
CONFIG = Settings(cluster="fictional-pool",context="no-network",namespace="example",workload="demo-processor",lag=0)


def sample(rv,count):
    return {"metadata":{"name":"demo-processor","namespace":"example","resourceVersion":rv,"uid":"synthetic"},
            "spec":{"replicas":count}}


class InMemory:
    def list(self):
        return "2",[sample("2",8)]

    def watch(self,rv):
        sleep(.2)
        return []

    def fetch(self,endpoint,params):
        if endpoint != "allocation":
            return {"status":"success","data":{"result":[]}}
        a,b = params["window"].split(",")
        first = int(datetime.fromisoformat(b).timestamp())==START
        cost = .012 if first else .048
        return {"code":200,"data":[{"fictional-pool/example/deployment/deployment:demo-processor":{
            "window":{"start":a,"end":b},"start":a,"end":b,"minutes":5,"totalCost":cost,"cpuCost":cost,
            "cpuCoreRequestAverage":.5 if first else 2.0,"cpuCoreUsageAverage":.08}}]}


def main():
    parser = ArgumentParser()
    parser.add_argument("--live",action="store_true")
    target = REPORTS/"finops-v1-model-anchored.json"
    if not parser.parse_args().live or target.exists():
        print("Synthetic materials only. No new requests.",target)
        return
    model = load_finops_model(PROJECT/".env")
    now = START-600
    with TemporaryDirectory() as temp:
        store = CaseStore(Path(temp)/"isolated.sqlite3",clock=lambda:now)
        monitor = Monitor(store,CONFIG,auto=True,client=InMemory())
        monitor.journal.save("1",[("INITIAL",sample("1",2))])
        now = START+7
        monitor.journal.save("2",[("MODIFIED",sample("2",8))])
        now = START+300
        pool = ResearchWorkers(monitor.detector.queue,model,1,monitor.sources,4)
        pool.threads[0].start()
        monitor.start()
        try:
            for _ in range(600):
                rows = store.queue()
                if rows and rows[0]["state"] in ("review","failed"):
                    break
                sleep(.2)
            if not rows:
                raise RuntimeError(monitor.status())
            case = store.detail(rows[0]["id"])
            trace = case["events"]
            calls = [e["payload"]["name"] for e in trace if e["kind"]=="research_tool"]
            runs = [e for e in trace if e["kind"]=="research_queued"]
            decisions = [e["payload"] for e in trace if e["kind"]=="research_decision"]
            usage = [d["usage"].get("total_tokens") for d in decisions]
            result = dict(model=model.model_name,materials="generated synthetic input",state=case["state"],
                          requests=len(usage),tokens=sum(usage) if usage and None not in usage else None,
                          tools=calls,enqueued=len(runs),evidence=case["proposal"]["citations"] if case["proposal"] else [])
            target.write_text(dumps(dict(summary=result,case=case),ensure_ascii=False,indent=2),encoding="utf-8")
            print(dumps(result))
            assert len(runs)==1 and len(calls)>2 and case["state"]=="review" and case["handoff"] is None
        finally:
            monitor.close()
            pool.stop.set()
            pool.threads[0].join(30)
            pool.read_pool.shutdown(cancel_futures=True)


if __name__=="__main__":
    main()
