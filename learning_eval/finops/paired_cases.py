"""合成业务题库。题面与可读取记录对所有实验组一致，答案仅在评分端读取。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from companion_harness.finops.domain import Intake
from companion_harness.finops.evidence import scan
from companion_harness.finops.fieldwork import Activity, Sources
from .architecture_cases import evidence_map
from .benchmark import WINDOWS, make_bundle
from .fieldwork_eval import WEEKS


QUESTIONS = {
    "season": "按本期 CPU 分摊金额判别费用模式。查前7、14、21、28天的同期 CPU 分量，四期都在本期±5%内报 recurring，四期均严格低于本期90%报 isolated。只比较 CPU 金额。引用本期及每个查到的历史窗口。",
    "load": "本期费用上涨，实际 CPU 核数的采样均值也比昨天上涨了吗？增幅达到20%报 load_up，低于20%报 load_flat。只报告现象，不能推断因果。引用两期账单和两期 CPU 监控。",
    "idle": "核查是否出现副本扩容且实际总 CPU 基本持平。若本期期末副本数高于昨天、且本期 CPU 实际用量均值相对昨天增幅不超过10%，报 idle_scale，否则报 not_idle。引用两期账单、两期期末副本数及两期 CPU 监控。",
    "rate": "核查内存费用变化是否伴随内存单价调整。只比较两期费率表的内存单价，本期高于昨天报 price_up，持平或下降报 price_flat，不推断因果。查两期账单、两期费率原件，用引用列全这四份材料，勿拿 CPU 单价代替内存。",
    "direct": "运维希望按计划内扩容交接。先查本期变更，按线索查询审批。批件中的变更号、执行日、扩容前后期末副本数须与实际一致，额外预算须覆盖两期总费用增量，均符合报 planned_change。引用两期账单、两期末配置、变更、查到的审批原件（即使不符也引用）。",
    "archive": "复核跨期扩容。先查本期变更，再循归档索引追到审批原件。变更号、执行日和两个账期期末副本数必须吻合，增量不超过批准的额外预算才报 planned_change。引用两期账单、两期末配置、变更、原件和中间索引。索引不等于批准。"
}
END = "本期对比昨天。证据充分则 status=supported，cause 严格使用上面指定分类。缺数、条件不适用或授权不符时 status=needs_evidence 且 cause=unknown。缺数须实际查询，列出全部可用引用。"
# 每行有两个开发例和六个独立参数的复核例。金额单位为美元。
PAYLOADS = {
    "season": ((98,101,102,99),(53,56,60,57),(100,103,96,95),(49,57,78,89),(102,None,99,101),
               (99,78,100,103),(95,105,99,100),(88,82,84,81)),
    "load": ((1,1.3),(1,1.15),(2.25,2.7),(1.6,1.91),(None,2.47),(2.53,2.14),(1.4,2.05),(1.85,None)),
    "idle": ((3,6,1.5,1.56),(2,6,2,3.3),(4,8,1.25,1.375),(4,4,1.31,1.34),
             (6,12,3.7,3.2),(2,3,None,2.5),(3,9,1.87,2.1),(2,5,1.14,1.21)),
    "rate": ((0.8,1.1),(1.1,1.1),(0.7,0.69),(0.87,0.99),(None,0.42),(0.31,0.31),(0.89,None),(1.21,1.22)),
    "direct": ((1,"ok"),(2,"budget"),(0,"ok"),(3,"id"),(5,"budget"),(2,"size"),(1,"equal"),(7,"date")),
    "archive": ((4,"size"),(3,"ok"),(6,"ok"),(5,"date"),(7,"equal"),(3,"budget"),(4,"id"),(2,"ok")),
}


@dataclass(frozen=True)
class Scenario:
    family: str
    index: int

    @property
    def name(self):
        return f"{self.family}-{self.index:02}"

    @property
    def params(self):
        return PAYLOADS[self.family][self.index]

    @property
    def question(self):
        return QUESTIONS[self.family]+END

    @property
    def offsets(self):
        return WEEKS if self.family=="season" else ()


DEV = tuple(Scenario(f,i) for f in QUESTIONS for i in range(2))
TEST = tuple(Scenario(f,i) for f in QUESTIONS for i in range(2,8))


@dataclass(frozen=True)
class Capture(Sources):
    costs: tuple = ()
    cpu: tuple = ()
    replicas: tuple = ()

    def cost(self,key,window):
        day = (datetime.fromisoformat(WINDOWS[1]["start"])-window.start).days
        cpu = dict(zip(WEEKS,self.costs)).get(day)
        if cpu is None:
            return None
        ram = (2+day)*1000000
        return {"total":cpu*1000000+ram,"components":{"cpu":cpu*1000000,"ram":ram}}

    def samples(self,key,window,metric,snapshot=False):
        day = (datetime.fromisoformat(WINDOWS[1]["start"])-window.start).days
        if day not in (0,1):
            return []
        pair = {"cpu_cores":self.cpu,"replicas":self.replicas,"memory_bytes":(2147483648,3221225472)}[metric]
        value = pair[1-day]
        if value is None:
            return []
        return [value] if metric=="replicas" else [value*.9,value,value*1.1]


def inputs(case):
    i, family, params = case.index, case.family, case.params
    delta = 31+i*2
    before,after = [100-delta,15,0,0,0,0],[100,15,0,0,0,0]
    if family=="rate":
        before,after = [20,50,0,0,0,0],[20,50+delta,0,0,0,0]
    packet = make_bundle(dict(id=case.name,before=before,after=after,replicas_before=None,replicas_after=None))
    row, = scan(Intake.model_validate(packet),"live")
    key = tuple(row["key"])
    events, docs = [],[]
    def add(day,kind,text):
        at = datetime.fromisoformat(WINDOWS[1]["start"])-timedelta(days=day)
        events.append(Activity(scope=key,at=at,kind=kind,text=text))
    add(0,"log","夜间归档完成，状态正常。")
    add(0,"approval","仅授权归档任务 B561，不涉及扩容。")
    add(0,"change","监控采样策略变更，不影响工作负载。")
    replicas = (i%4+2,i%4+4+i%3)
    cpu = (1.1,1.3)
    hist = (101,99,100,102)
    if family=="season":
        hist = params
    elif family=="load":
        cpu = params
    elif family=="idle":
        replicas,cpu = params[:2],params[2:]
    elif family=="rate":
        for j,day in enumerate(("昨天","本期")):
            if params[j] is not None:
                docs.append({"id":"price-"+("a" if j==0 else "b"),"kind":"tariff","title":day+"内存费率",
                    "origin":"资源计价导出","text":day+"生效，按 GiB 小时计费",
                    "values":{"memory_rate":{"value":params[j],"unit":"USD/GiBh"}}})
            docs.append({"id":"cpu-"+str(j),"kind":"tariff","title":day+" CPU 费率","origin":"计算计价导出",
                         "text":day+" CPU 核时单价。","values":{"cpu_rate":{"value":2-j,"unit":"USD/coreh"}}})
    else:
        day,condition = params
        number = f"CH{380+i*13}"
        old,new = replicas
        if family=="archive":
            hint = "批件见昨天的归档索引。"
            add(1,"approval",f"{number} 的归档索引。审批原件在本期前{day}天，索引不具备批准效力。")
        else:
            hint = f"批件在本期前{day}天。" if day else "批件在本期。"
        add(0,"change",f"{number} 11月19日由{old}副本扩至{new}副本。"+hint)
        code = number if condition!="id" else number+"1"
        date = 19 if condition!="date" else 18
        cap = delta+4 if condition not in ("budget","equal") else delta-(.5 if condition=="budget" else 0)
        size = new if condition!="size" else new-1
        add(day,"approval",f"批准 {code}，11月{date}日由{old}副本扩至{size}副本，额外预算{cap}美元。")
    return row,Capture(cluster=key[0],cost_port=1,metrics_port=2,activity=tuple(events),costs=hist,
                       cpu=cpu,replicas=replicas),docs


def oracle(case):
    f,v = case.family,case.params
    if None in v:
        return "unknown"
    if f=="season":
        if all(95<=x<=105 for x in v):
            return "recurring"
        return "isolated" if max(v)<90 else "unknown"
    if f=="load":
        return "load_up" if Decimal(str(v[1]))>=Decimal(str(v[0]))*Decimal("1.20") else "load_flat"
    if f=="idle":
        flat = Decimal(str(v[3]))<=Decimal(str(v[2]))*Decimal("1.10")
        return "idle_scale" if v[1]>v[0] and flat else "not_idle"
    if f=="rate":
        return "price_up" if v[1]>v[0] else "price_flat"
    return "planned_change" if v[1] in ("equal","ok") else "unknown"


def grade(case,calls,finding,ticket):
    required = ["cost-before","cost-after"]
    refs = evidence_map(calls)
    f = case.family
    if f=="season":
        required = ["cost-after"]+[f"cost/{day}" for day in WEEKS]
    if f in ("load","idle"):
        required.extend(["cpu/0","cpu/1"])
    if f in ("idle","direct","archive"):
        required.extend(["config/0","config/1"])
    if f in ("direct","archive"):
        required.extend(["change/0",f"approval/{case.params[0]}"])
        if f=="archive":
            required.append("approval/1")
    if f=="rate":
        for j,key in enumerate(("price-a","price-b")):
            if case.params[j] is None:
                required.append("tariff_search")
            else:
                required.append(key)
        for record in calls:
            value = record["result"]
            if record["name"]=="search_evidence" and "matches" in value:
                if any("内存" in item["title"] for item in value["matches"]):
                    refs["tariff_search"] = None
            for key in value.get("observed",()):
                if key.startswith("price-"):
                    refs[key] = key
    cited = set(finding.get("citations",[]))
    missing = [t for t in required if t not in refs or refs[t] is not None and refs[t] not in cited]
    wanted = oracle(case)
    status = "needs_evidence" if wanted=="unknown" else "supported"
    decision = finding.get("cause")==wanted and finding.get("status")==status
    return {"ok":bool(decision and not missing and ticket),"missing":missing,"decision":decision,
            "ticket":ticket,"wrong_confirmation":not decision and finding.get("status")=="supported"}
