"""Two interruptible loops owned by the FastAPI application lifespan."""

from contextlib import closing
from dataclasses import replace
from json import loads
from threading import Event, Lock, Thread

from ..fieldwork import Sources
from .cluster import Kubectl, Relist
from .engine import Detector


class Monitor:
    def __init__(self, store, config, *, auto=False, sources=None, client=None):
        self.store, self.cfg, self.auto = store, config, auto
        self.client = client or Kubectl(config)
        self.stop, self.wake, self.ready = Event(), Event(), Event()
        self.lock = Lock()
        self.flags = {"watch":"starting","scan":"starting","cursor":None,"heartbeat":None,
                      "next_scan":None,"watch_error":None,"scan_error":None}
        self.detector = Detector(store, config, self.fetch, auto)
        self.journal = self.detector.journal
        self.sources = replace(sources or Sources(config.cluster), transport=self.client.fetch,
                               change_reader=self.journal.changes,allows=config.accepts)
        if self.sources.cluster != config.cluster:
            raise ValueError("监控与调查的集群必须相同")
        self.threads = [Thread(target=self._watch,name="finops-watch",daemon=True),
                        Thread(target=self._scan,name="finops-scan",daemon=True)]

    def fetch(self, endpoint, params):
        return self.sources.fetch(self.sources.cost_port,endpoint,params)

    def _set(self, **data):
        with self.lock:
            self.flags.update(data)

    def start(self):
        for thread in self.threads:
            thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.ready.set()
        for thread in self.threads:
            thread.join(25)

    def _watch(self):
        cursor = self.journal.version()
        initial = cursor is None
        backoff = 1
        while not self.stop.is_set():
            try:
                if cursor is None:
                    cursor, items = self.client.list()
                    self.journal.save(cursor, [("INITIAL" if initial else "RESYNC",o) for o in items],relist=True)
                    initial = False
                else:
                    events = list(self.client.watch(cursor))
                    if events:
                        cursor = events[-1][1]["metadata"]["resourceVersion"]
                        self.journal.save(cursor,events)
                    elif self.stop.wait(.1):
                        return
                self._set(watch="online",watch_error=None,heartbeat=self.store.clock(),cursor=cursor)
                self.ready.set()
                backoff = 1
            except Relist:
                cursor = None
                self.ready.clear()
                self._set(watch="syncing",watch_error="游标过期，重新核对部署清单")
                self.stop.wait(1)
            except Exception as exc:
                cursor = self.journal.version()
                self.ready.clear()
                self._set(watch="retrying",watch_error=type(exc).__name__+" · 请检查 kubectl 上下文及只读权限")
                self.stop.wait(backoff)
                backoff = min(60,backoff*2)

    def _scan(self):
        self.ready.wait(8)
        while not self.stop.is_set():
            self.wake.clear()
            self._set(scan="running",next_scan=None)
            try:
                result = self.detector.scan(healthy=self.ready.is_set())
                wait = max(1,result["end"]+self.cfg.interval+self.cfg.lag-self.store.clock())
                if not self.ready.is_set() or result["incomplete"]:
                    wait = min(wait,60)
                self._set(scan="idle",scan_error=None)
            except Exception as exc:
                wait = 30
                self._set(scan="retrying",scan_error=type(exc).__name__+" · 请检查费用服务、账期或审批清单")
            self._set(next_scan=self.store.clock()+wait)
            self.wake.wait(wait)

    def request_scan(self):
        with self.lock:
            if self.flags["scan"]!="running":
                self.wake.set()

    def status(self):
        cfg = self.cfg
        with self.lock:
            state = self.flags.copy()
        with closing(self.store.connect()) as db:
            history = db.execute("""SELECT window_end,updated,summary FROM finops_scan
                                    WHERE scope=? ORDER BY window_end DESC LIMIT 24""",(cfg.scope,)).fetchall()
            observed = db.execute("SELECT * FROM finops_watch WHERE scope=? ORDER BY seq DESC LIMIT 12",
                                  (cfg.scope,)).fetchall()
            totals = db.execute("""SELECT c.state,count(*) AS n, sum(i.merged) AS merged FROM finops_incident i
                                   JOIN finops_case c ON c.id=i.case_id WHERE i.scope=? GROUP BY c.state""",
                                (cfg.scope,)).fetchall()
        scans = [dict(loads(r["summary"]),end=r["window_end"],at=r["updated"]) for r in history]
        return dict(state, enabled=True,auto=self.auto,cluster=cfg.cluster,context=cfg.context,
                    namespace=cfg.namespace,workload=cfg.workload,interval=cfg.interval,
                    lag=cfg.lag,cooldown=cfg.cooldown,min_usd=str(cfg.min_usd),percent=cfg.percent,
                    scans=scans,totals={r["state"]:r["n"] for r in totals},merged=sum(r["merged"] for r in totals),
                    changes=[dict(at=r["at"],name=r["name"],type=r["kind"],version=r["rv"],
                                  description=self.journal.describe(r)) for r in observed])
