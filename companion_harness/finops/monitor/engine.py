"""Closed-window detector. All amounts are integer microUSD after ingestion."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from json import loads

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from ..domain import AllocationResponse, CloseRequest, Window, utc_key
from ..evidence import allocation_rows, digest, fully_metered, json_text, passes_threshold
from ..research_jobs import ResearchQueue
from ..store import Conflict
from .cluster import Journal


QUESTION = ("核对异常前后的分摊、资源申请、实际用量、部署和授权。先查本工单证据目录，按需调用其他工具。"
            "部署变化与费用同时发生不能直接证明原因。若临时扩容已到期仍未恢复，核查是否续期。"
            "引用两期账单和关键依据。信息不全请提交补证，交由负责人核实，不执行变更。")


class Permit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cluster: str
    namespace: str
    workload: str
    uid: str = Field(min_length=1)
    start: AwareDatetime
    expires: AwareDatetime
    replicas: int = Field(gt=0, strict=True)

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.expires:
            raise ValueError("审批起点必须早于到期时间")
        return self


def permits(path):
    if not path:
        return []
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("审批清单超过 1 MiB")
    return TypeAdapter(list[Permit]).validate_json(path.read_bytes())


def period(end, seconds):
    stop = datetime.fromtimestamp(end, UTC)
    return Window(start=stop-timedelta(seconds=seconds), end=stop)


class Bill:
    def __init__(self, response, window):
        self.window = window
        self.packet = AllocationResponse.model_validate(response)
        self.details = {}
        self.costs = allocation_rows(self.packet,window,details=self.details)

    def complete(self,key):
        return key in self.details and fully_metered(self.details[key],self.window)


def records(old, new, permit, change):
    items = []
    measures = {}
    for prefix, field in (("usage","cpuCoreUsageAverage"),("request","cpuCoreRequestAverage")):
        for side,item in (("before",old),("after",new)):
            value = getattr(item,field)
            if value is not None and value <= 1e12:
                measures[f"{prefix}_{side}"] = {"unit":"cores","value":str(round(value,9))}
    if measures:
        items.append({"id":"cpu-window","kind":"metrics","title":"两期 CPU 申请与使用均值",
                      "origin":"OpenCost","text":"request 为申请，usage 为实际使用。缺字段表示无数据。","values":measures})
    if change:
        items.append({"id":"watch-change","kind":"change","title":"部署观察记录","origin":"Kubernetes Watch",
                      "text":change})
    if permit:
        items.append({"id":"scale-permit","kind":"approval","title":"临时扩容授权","origin":"操作员配置的授权清单",
                      "text":f"{utc_key(permit.start)} 至 {utc_key(permit.expires)} 允许 {permit.replicas} 副本。仅表示本次授权范围。"})
    return items


class Detector:
    def __init__(self, store, config, fetch, auto):
        self.store, self.cfg, self.fetch, self.auto = store, config, fetch, auto
        self.journal = Journal(store,config)
        self.scope = config.scope
        self.queue = ResearchQueue(store)
        with closing(store.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS finops_incident (
                    case_id TEXT PRIMARY KEY REFERENCES finops_case(id),
                    scope TEXT NOT NULL, name TEXT NOT NULL, uid TEXT NOT NULL,
                    window_end INTEGER NOT NULL, last_seen INTEGER NOT NULL,
                    merged INTEGER NOT NULL DEFAULT 0, checked INTEGER,
                    verification TEXT, last_amount INTEGER
                );
                CREATE INDEX IF NOT EXISTS finops_incident_open ON finops_incident(scope,name,window_end);
                CREATE TABLE IF NOT EXISTS finops_scan (
                    scope TEXT NOT NULL, window_end INTEGER NOT NULL,
                    updated REAL NOT NULL, summary TEXT NOT NULL,
                    PRIMARY KEY(scope,window_end)
                );
            """)

    def _history(self,name,end,now):
        with closing(self.store.connect()) as db:
            current = self.journal.current(db,name,end-0.001)
            latest = self.journal.current(db,name,now)
            change = db.execute("""SELECT * FROM finops_watch WHERE scope=? AND name=? AND at<?
                               AND kind NOT IN ('INITIAL','ADDED') ORDER BY seq DESC LIMIT 1""",
                                (self.scope,name,end)).fetchone()
        return current,latest,change

    def _previous(self,name,end):
        with closing(self.store.connect()) as db:
            return self.journal.current(db,name,end-0.001)

    def _baseline(self,key,end,current,change,permissions):
        span = self.cfg.interval
        base_end = end-span
        permit, note = None,None
        if current and change and change["uid"]==current["uid"] and change["kind"]=="MODIFIED":
            old, new = loads(change["prior"]), loads(change["value"])
            if old and new and (old["replicas"] < new["replicas"] or old["requests"] != new["requests"]):
                at = change["at"]
                note = f"{utc_key(datetime.fromtimestamp(at,UTC))} 观察到{self.journal.describe(change)}"
                # 连续续期可以延长同一阶段，批准期之间有空档则不能向前追认。
                until = at
                for p in sorted(permissions,key=lambda x:x.start):
                    applies = (p.cluster,p.namespace,p.workload,p.uid)==(key[0],key[1],key[3],current["uid"])
                    if applies and p.replicas>=new["replicas"] and p.start.timestamp()<=until<p.expires.timestamp():
                        permit,until = p,p.expires.timestamp()
                if permit or end-at <= 86400:
                    base_end = min(base_end,int(at)//span*span)
                else:
                    note = None
        return base_end,permit,note

    def _last(self, db, name):
        return db.execute("""SELECT i.*,c.state,c.updated,c.snapshot FROM finops_incident i
                             JOIN finops_case c ON c.id=i.case_id WHERE i.scope=? AND i.name=?
                             ORDER BY i.window_end DESC LIMIT 1""",(self.scope,name)).fetchone()

    def _detect(self,key,end,base,current,previous,observed,permit,note,latest):
        cfg = self.cfg
        before,after = base.costs[key],current.costs[key]
        uid = (observed or latest)["uid"]
        previous_value = loads(previous["value"]) if previous and previous["uid"]==uid else None
        current_value = loads(observed["value"]) if observed else None
        delta = after["total"] - before["total"]
        trigger = "expiry" if permit else ("change" if note else "increase")
        with self.store.write() as db:
            last = self._last(db,key[3])
            now = self.store.clock()
            if last and last["state"]!="closed":
                anchor = loads(last["snapshot"])["cost"]["before"]
                if not passes_threshold(anchor,after,cfg.min_usd,cfg.percent):
                    return "normal"
                if end <= last["last_seen"]:
                    return "repeat"
                db.execute("UPDATE finops_incident SET merged=merged+1,last_seen=?,last_amount=? WHERE case_id=?",
                           (end,after["total"],last["case_id"]))
                self.store.event(db,last["case_id"],"monitor_merged",{"window_end":end,"amount":after["total"]})
                return "merged"
            if not passes_threshold(before,after,cfg.min_usd,cfg.percent):
                return "normal"
            if last and (end <= last["last_seen"] or end <= last["updated"] or now < last["updated"]+cfg.cooldown):
                return "cooldown"
            windows = [w.model_dump(mode="json") for w in (base.window,current.window)]
            scope_name = "monitor-"+self.scope
            ident = digest(["live",scope_name,key,*[utc_key(t) for w in (base.window,current.window) for t in (w.start,w.end)]])[:24]
            amounts = {k:v-before["components"][k] for k,v in after["components"].items()}
            meta = {"trigger":trigger,"uid":uid,"records":records(base.details[key],current.details[key],permit,note)}
            row = {"id":ident,"key":list(key),"source":scope_name,"mode":"live","windows":windows,
                   "cost":{"before":before,"after":after,"delta":delta,"components":amounts},
                   "change":{"before":previous_value,"after":current_value},"monitor":meta}
            self.store.import_cases([row],transaction=db)
            db.execute("""INSERT INTO finops_incident(case_id,scope,name,uid,window_end,last_seen,last_amount)
                          VALUES(?,?,?,?,?,?,?)""",(ident,self.scope,key[3],uid,end,end,after["total"]))
            self.store.event(db,ident,"monitor_detected",{"trigger":trigger,"windows":windows,"delta":delta,
                                                       "auto":self.auto,"records":meta["records"]})
            if self.auto:
                self.queue.enqueue(ident,1,QUESTION,transaction=db)
            return "created"

    def _check(self,incident,now,end,bill,healthy):
        key = (self.cfg.cluster,self.cfg.namespace,"deployment",incident["name"])
        detail = self.store.detail(incident["case_id"])
        if detail["state"]!="handed_off":
            return "waiting"
        start = bill.window.start.timestamp()
        if start < max(incident["window_end"],detail["handoff"]["approved_at"]):
            return "waiting"
        original = Window.model_validate(detail["windows"][1])
        if original.end-original.start != bill.window.end-bill.window.start:
            return "waiting"
        status = "incomplete"
        total = None
        if bill.complete(key):
            total = bill.costs[key]["total"]
            baseline = detail["cost"]["before"]["total"]
            prior = detail["change"]["before"]
            after = detail["change"]["after"]
            first = self._previous(key[3],start+0.001)
            last = self._previous(key[3],now+0.001)
            same = healthy and incident["uid"] and all(d and d["uid"]==incident["uid"] and loads(d["value"]) for d in (first,last))
            if not same:
                status = "identity"
            elif after and prior and after["replicas"]>prior["replicas"] and (
                    loads(last["value"])["replicas"]>prior["replicas"] or
                    loads(first["value"])["replicas"]>prior["replicas"] or last["seq"]!=first["seq"]):
                status = "not_restored"
            elif total >= detail["cost"]["after"]["total"] or total*100>baseline*110:
                status = "still_high"
            else:
                status = "recovered"
        if incident["checked"]==end and status==incident["verification"]:
            return "waiting"
        with self.store.write() as db:
            if status=="recovered":
                request = CloseRequest(revision=detail["revision"],decision="verified_reduction",
                                   note="自动复查通过，完整账期费用已回到基线的 110% 以内。",
                                   window=bill.window,allocation=bill.packet)
                self.store.resolve(detail["id"],request,"finops-monitor",transaction=db)
            elif self.store.row(db,detail["id"])["state"]!="handed_off":
                return "waiting"
            db.execute("UPDATE finops_incident SET checked=?,verification=? WHERE case_id=?",
                       (end,status,detail["id"]))
            self.store.event(db,detail["id"],"monitor_recheck",{"status":status,"window_end":end,"amount":total})
        return "closed" if status=="recovered" else "waiting"

    def scan(self, healthy=True):
        cfg,now = self.cfg,self.store.clock()
        span = cfg.interval
        end = int(now-cfg.lag)//span*span
        cache = {}

        def get_bill(stop):
            if stop not in cache:
                w = period(stop,span)
                response = self.fetch("allocation",{"window":f"{utc_key(w.start)},{utc_key(w.end)}",
                    "aggregate":"cluster,namespace,controllerKind,controller","accumulate":"true",
                    "includeIdle":"false","shareIdle":"false"})
                cache[stop] = Bill(response,w)
            return cache[stop]

        current = get_bill(end)
        counts = dict.fromkeys(("created","merged","repeat","cooldown","normal","incomplete","authorized",
                               "waiting","closed","watched","metered","amount"),0)
        with closing(self.store.connect()) as db:
            due = db.execute("""SELECT i.* FROM finops_incident i JOIN finops_case c ON c.id=i.case_id
                                WHERE i.scope=? AND c.state='handed_off'""",(self.scope,)).fetchall()
            names = {r[0] for r in db.execute("SELECT DISTINCT name FROM finops_watch WHERE scope=?",(self.scope,))
                     if loads(self.journal.current(db,r[0],now)["value"]) is not None}
        counts["watched"] = len(names)
        for incident in due:
            try:
                counts[self._check(incident,now,end,current,healthy)] += 1
            except Conflict:
                continue
        permissions = permits(cfg.permits)
        present = {k for k in current.costs if cfg.accepts(k)}
        counts["incomplete"] += len(names-{k[3] for k in present})
        for key in sorted(present):
            if not current.complete(key):
                counts["incomplete"] += 1
                continue
            counts["metered"] += 1
            counts["amount"] += current.costs[key]["total"]
            observed,latest,change = self._history(key[3],end,now)
            if (not healthy or not latest or not loads(latest["value"]) or
                    (observed and (observed["uid"]!=latest["uid"] or not loads(observed["value"])))):
                counts["incomplete"] += 1
                continue
            base_end,permit,note = self._baseline(key,end,observed,change,permissions)
            if permit and end-span < permit.expires.timestamp():
                counts["authorized"] += 1
                continue
            base = get_bill(base_end)
            if not base.complete(key):
                counts["incomplete"] += 1
                continue
            previous = self._previous(key[3],base_end)
            if observed and previous and previous["uid"]!=observed["uid"]:
                counts["incomplete"] += 1
                continue
            result = self._detect(key,end,base,current,previous,observed,permit,note,latest)
            counts[result] += 1
        with self.store.write() as db:
            prior = db.execute("SELECT summary FROM finops_scan WHERE scope=? AND window_end=?",(self.scope,end)).fetchone()
            saved = counts.copy()
            if prior:
                last = loads(prior[0])
                for metric in ("created","merged","closed"):
                    saved[metric] += last[metric]
            db.execute("INSERT OR REPLACE INTO finops_scan VALUES(?,?,?,?)",(self.scope,end,now,json_text(saved)))
            db.execute("DELETE FROM finops_scan WHERE scope=? AND window_end<?",(self.scope,end-31*86400))
        return dict(counts,end=end)
