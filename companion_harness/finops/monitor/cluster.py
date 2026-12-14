"""Read-only Kubernetes transport and scoped deployment change journal."""

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from json import loads
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode

from ..domain import Deployments
from ..evidence import deployment_rows, digest, json_text
from ..fieldwork import Activity


@dataclass(frozen=True)
class Settings:
    cluster: str = "default-cluster"
    context: str = "docker-desktop"
    namespace: str = "finops-lab"
    workload: str = ""
    interval: int = 300
    lag: int = 180
    cooldown: int = 1800
    min_usd: Decimal = Decimal("0.0001")
    percent: int = 30
    permits: Path | None = None

    def __post_init__(self):
        for value in (self.namespace, self.workload or "all"):
            if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?", value):
                raise ValueError("无效的命名空间或部署名")
        if not self.cluster or not self.context or self.context.startswith("-"):
            raise ValueError("请指定集群和 kubectl 上下文")
        if not (300 <= self.interval <= 86400 and 0 <= self.lag <= 86400 and 0 <= self.cooldown <= 604800):
            raise ValueError("监控周期为 300–86400 秒，延迟最多一天，冷却最多七天")
        if not self.min_usd.is_finite() or self.min_usd < Decimal("0.000001") or not 1 <= self.percent <= 10000:
            raise ValueError("最低增量至少为一微美元，增幅为 1–10000 的整数")

    @property
    def scope(self):
        return digest([self.context, self.cluster, self.namespace, self.workload])[:20]

    def accepts(self, key):
        return (key[:3] == (self.cluster, self.namespace, "deployment")
                and (not self.workload or self.workload == key[3]))


class Relist(Exception):
    pass


class Kubectl:
    def __init__(self, config):
        self.config = config
        self.path = f"/apis/apps/v1/namespaces/{config.namespace}/deployments"
        self.selector = {"fieldSelector":f"metadata.name={config.workload}"} if config.workload else {}

    def get(self, path, params):
        cmd = ["kubectl", "--context", self.config.context, "--request-timeout=16s",
               "get", "--raw", path + "?" + urlencode(params)]
        proc = subprocess.run(cmd, capture_output=True, timeout=20,
                              creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        if proc.returncode:
            if any(x in proc.stderr.lower() for x in (b"410", b"gone", b"too old", b"expired")):
                raise Relist()
            raise RuntimeError("kubectl")
        if len(proc.stdout) > 16 * 1024 * 1024:
            raise ValueError("响应过大，请缩小监控范围")
        return proc.stdout

    def list(self):
        response = loads(self.get(self.path, self.selector))
        if response["metadata"].get("continue"):
            raise ValueError("部署清单不完整")
        return response["metadata"]["resourceVersion"], response["items"]

    def watch(self, version):
        params = dict(self.selector, watch="true", resourceVersion=version,
                      timeoutSeconds=5, allowWatchBookmarks="true")
        for line in self.get(self.path, params).splitlines():
            if not line.strip():
                continue
            event = loads(line)
            if event["type"] == "ERROR":
                if event["object"].get("code") == 410:
                    raise Relist()
                raise RuntimeError("watch_error")
            yield event["type"], event["object"]

    def fetch(self, endpoint, params):
        if endpoint == "allocation":
            service = "opencost/services/http:opencost:9003"
        elif endpoint in ("api/v1/query", "api/v1/query_range"):
            service = "prometheus-system/services/http:prometheus-server:80"
        else:
            raise ValueError("未授权的查询")
        try:
            return loads(self.get(f"/api/v1/namespaces/{service}/proxy/{endpoint}", params))
        except (Relist,RuntimeError,subprocess.TimeoutExpired) as exc:
            raise OSError("集群内只读数据源暂不可用") from exc


class Journal:
    def __init__(self, store, config):
        self.store, self.config, self.scope = store, config, config.scope
        with closing(store.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS finops_watch (
                    seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, name TEXT NOT NULL,
                    uid TEXT NOT NULL, rv TEXT NOT NULL, at REAL NOT NULL,
                    kind TEXT NOT NULL, value TEXT NOT NULL, prior TEXT NOT NULL,
                    UNIQUE(scope,uid,rv,kind)
                );
                CREATE INDEX IF NOT EXISTS finops_watch_key ON finops_watch(scope,name,at,seq);
                CREATE TABLE IF NOT EXISTS finops_cursor (
                    scope TEXT PRIMARY KEY, rv TEXT NOT NULL, at REAL NOT NULL
                );
            """)

    def current(self, db, name, at):
        return db.execute("""SELECT * FROM finops_watch WHERE scope=? AND name=? AND at<=?
                             ORDER BY at DESC,seq DESC LIMIT 1""",(self.scope,name,at)).fetchone()

    def version(self):
        with closing(self.store.connect()) as db:
            row = db.execute("SELECT rv FROM finops_cursor WHERE scope=?", (self.scope,)).fetchone()
            return row[0] if row else None

    def save(self, version, events, *, relist=False):
        now = self.store.clock()
        found = set()
        with self.store.write() as db:
            for kind, obj in events:
                if kind == "BOOKMARK":
                    continue
                meta = obj["metadata"]
                name = meta["name"]
                key = (self.config.cluster, meta["namespace"], "deployment", name)
                if not self.config.accepts(key):
                    continue
                found.add(name)
                value = None
                if kind != "DELETED":
                    listing = Deployments(apiVersion="apps/v1", kind="DeploymentList", items=[obj])
                    value = deployment_rows(listing)[key[1],name]
                self._record(db, name, meta["uid"], meta["resourceVersion"], kind, value, now)
            if relist:
                names = db.execute("SELECT DISTINCT name FROM finops_watch WHERE scope=?", (self.scope,)).fetchall()
                for (name,) in names:
                    if name not in found:
                        last = self.current(db,name,now)
                        if last and loads(last["value"]) is not None:
                            self._record(db,name,last["uid"],version,"DELETED",None,now)
            db.execute("INSERT OR REPLACE INTO finops_cursor VALUES(?,?,?)", (self.scope, version, now))

    def _record(self, db, name, uid, rv, kind, value, now):
        prev = self.current(db,name,now)
        prior = loads(prev["value"]) if prev and prev["uid"] == uid else None
        if (prior == value and kind != "RESYNC") or (prev and prev["uid"] != uid and kind=="DELETED"):
            return
        if prev and prev["uid"]!=uid and value:
            kind = "RECREATED"
        db.execute("INSERT OR IGNORE INTO finops_watch(scope,name,uid,rv,at,kind,value,prior) VALUES(?,?,?,?,?,?,?,?)",
                   (self.scope,name,uid,rv,now,kind,json_text(value),json_text(prior)))

    @staticmethod
    def describe(row):
        left,right = loads(row["prior"]),loads(row["value"])
        if right is None:
            return "部署已删除"
        if left is None:
            return f"首次观察到 {right['replicas']} 个期望副本"
        delta = f"期望副本 {left['replicas']} → {right['replicas']}"
        if left["requests"] != right["requests"]:
            delta += "，资源申请变化"
        if row["kind"]=="RESYNC":
            delta += "，重连后快照，期间变更时间未知"
        return delta

    def changes(self, key, window):
        if not self.config.accepts(key):
            return []
        with closing(self.store.connect()) as db:
            rows = db.execute("""SELECT * FROM finops_watch WHERE scope=? AND name=? AND at>=? AND at<?
                                 AND kind!='INITIAL' ORDER BY seq DESC LIMIT 3""",
                              (self.scope,key[3],window.start.timestamp(),window.end.timestamp())).fetchall()
        return [Activity(scope=key,at=datetime.fromtimestamp(r["at"],UTC),kind="change",
                         text="Kubernetes Watch 观察记录 · "+self.describe(r)) for r in rows]
