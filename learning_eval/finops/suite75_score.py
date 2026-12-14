"""独立评分器。业务决策和账单金额分别验收，任何一个失败都不算严格通过。"""

from decimal import Decimal
from json import loads
from pathlib import Path
import re

from .paired_cases import grade as old_grade, oracle as old_oracle
from .suite75 import inputs, ROWS


GOLD = loads(Path(__file__).with_name("suite75_gold.json").read_text(encoding="utf-8-sig"))


def expected(case):
    return old_oracle(case.original) if case.original else GOLD[case.family][case.index]


def bill_values(case):
    row = inputs(case)[0]
    out = []
    for period in ("before","after"):
        entry = row["cost"][period]
        micro = entry["total"] if case.field=="total" else entry["components"][case.field]
        out.append(Decimal(micro)/1_000_000)
    return out


def charge(case, finding):
    # 独立解析模型填写的账单行，不调用运行时的金额核验器。
    text=finding.get("summary","").strip()
    m=re.match(r"([a-z]+)\s*[:=：]\s*([0-9]+(?:\.[0-9]+)?)\s*(?:->|→|至)\s*([0-9]+(?:\.[0-9]+)?)\s*USD(?![A-Za-z/])",text,re.I)
    if not m:
        return "unreported"
    if m.group(1).lower()!=case.field:
        return "wrong_component"
    if [Decimal(m[2]),Decimal(m[3])]!=bill_values(case):
        return "wrong_amount"
    return "ok"


def check_records(case, calls, citations):
    required=["cost-before","cost-after"]
    seen={}
    for c in calls:
        name,args,result=c["name"],c["args"],c["result"]
        day=args.get("days_back",0)
        evidence=result.get("evidence") or {}
        eid=evidence.get("id")
        if eid and (eid in ("cost-before","cost-after") or eid.startswith("d-")):
            seen[eid]=eid
        if name=="query_metrics" and args.get("metric")=="memory_bytes":
            if eid or result.get("error")=="no_data":
                seen["memory/"+str(day)]=eid
        if name=="query_cost" and (eid or result.get("error")=="no_data"):
            seen["cost/"+str(day)]=eid
        if name=="get_resource" and eid:
            seen["config/"+str(day)]=eid
        if name=="list_changes" and eid:
            seen["change/"+str(day)]=eid
        if name=="search_approvals" and eid:
            seen["approval/"+str(day)]=eid
        if name=="search_logs" and case.family=="volume" and eid:
            code,wanted_day,_=ROWS["volume"][case.index]
            if args["query"].casefold()==code.casefold() and day==wanted_day:
                seen["matching_log"]=eid
    f=case.family
    if f in ("unit","egress"):
        item="successful_orders" if f=="unit" else "egress_usage"
        required.extend(d["id"] for d in inputs(case)[2] if item in d["values"])
    elif f=="memory":
        required+=["memory/0","memory/1"]
    elif f=="gpu":
        required+=["cost/7","cost/14","cost/21"]
    elif f=="owner":
        required+=["change/0","approval/"+str(ROWS[f][case.index][0])]
    elif f=="volume":
        required+=["change/0","matching_log"]
    elif f=="recovery":
        required+=["change/0","config/0","config/1","cost/2"]
    return [label for label in required if label not in seen or seen[label] is not None and seen[label] not in citations]


def grade(case,calls,finding,ticket):
    wanted=expected(case)
    status="needs_evidence" if wanted=="unknown" else "supported"
    decision=finding.get("cause")==wanted and finding.get("status")==status
    refs=finding.get("citations",[])
    if case.original:
        missing=old_grade(case.original,calls,finding,ticket)["missing"]
        for ref in ("cost-before","cost-after"):
            if ref not in refs and ref not in missing:
                missing.append(ref)
    else:
        missing=check_records(case,calls,refs)
    observed={ref for c in calls for ref in c["result"].get("observed",())}
    clean=not any("跨租户材料不得出现" in str(c["result"]) for c in calls)
    evidence=finding.get("evidence",{})
    linked=bool(refs and len(set(refs))==len(refs) and set(refs)<=observed and set(refs)==set(evidence))
    originals={c["result"]["evidence"]["id"]:c["result"]["evidence"] for c in calls if "evidence" in c["result"]}
    linked=linked and all(originals.get(key)==value for key,value in evidence.items())
    financial=charge(case,finding)
    core=bool(ticket and decision and clean and linked and not missing)
    return dict(ok=core and financial=="ok",core=core,ticket=bool(ticket),decision=decision,
                missing=missing,linked=linked,isolated=clean,amount=financial,
                wrong_confirmation=not decision and finding.get("status")=="supported")


def error_type(row):
    score=row["score"]
    if row["error"]:
        return row["error"]
    if not score["isolated"]:
        return "scope"
    if not score["ticket"]:
        return "handoff"
    if score["missing"] or not score["linked"]:
        return "evidence"
    if not score["decision"]:
        return "wrong_confirmation" if score["wrong_confirmation"] else "wrong_decision"
    return score["amount"]
