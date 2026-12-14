"""Offline countercheck for blind labels. Nothing here is imported by the runtime or by model runs."""

from decimal import Decimal
from statistics import mean
from .suite75 import NEW, ROWS, SUITE, DEVELOPMENT, inputs
from .suite75_score import expected


def reference(case):
    f=case.family
    fields=ROWS[f][case.index]
    def decimals(vals):
        return [Decimal(str(v)) for v in vals]
    if f=="unit":
        a,b,q1,q2=decimals(fields)
        if not q1 or not q2:
            return "unknown"
        return "unit_up" if b*q1*100>=a*q2*115 else "unit_ok"
    if f=="memory":
        first,last=fields
        if not first or not last:
            return "unknown"
        if mean(decimals(last))*4>=mean(decimals(first))*5:
            return "sustained"
        return "burst" if max(last)*2>=max(first)*3 else "steady"
    if f=="egress":
        a,b,q1,r1,q2,r2=decimals(fields[:-1])
        if fields[-1]!="GiB" or r1*q1!=a or r2*q2!=b:
            return "unknown"
        return {(True,True):"both_up",(True,False):"rate_only",(False,True):"traffic_only"}[(r2>r1,q2>q1)]
    if f=="volume":
        states=set(fields[2])
        return "detached" if states=={"DETACHED"} else "mounted" if states=={"BOUND"} else "unknown"
    if f=="gpu":
        current,prior=fields
        if None in prior:
            return "unknown"
        return "regular_run" if sorted(decimals(prior))[1]*5>=current*4 else "unusual_run"
    if f=="owner":
        _,code,team,ref,actual,action,day=fields
        if (code,team)!=(ref,actual):
            return "unknown"
        if action=="拒绝":
            return "transfer_denied"
        return "transfer_valid" if action=="批准" and day<=19 else "unknown"
    if f=="recovery":
        old,_,current,left,right=decimals(fields[:-1])
        if right>=left or fields[-1]!="回滚完成":
            return "unknown"
        return "recovered" if current*10<=old*11 else "still_high"
    raise ValueError(f)


def verify_cases():
    from companion_harness.finops.api import ResearchRequest
    from companion_harness.finops.research_sources import Record
    from .paired_policies import constraints_for
    identities=set()
    for c in SUITE+DEVELOPMENT:
        row,src,docs=inputs(c)
        ResearchRequest(revision=1,question=c.question,required_cost_offsets=list(c.offsets),
                        constraints=constraints_for(c.family))
        for doc in docs:
            Record.model_validate(doc)
        if row["id"] in identities or row["cost"]["delta"]<=0:
            raise ValueError(c.name)
        identities.add(row["id"])
    if len(SUITE)!=75 or len(set(c.name for c in SUITE))!=75 or len(NEW)!=39:
        raise ValueError("正式题库数量变化")
    for c in NEW:
        if expected(c)!=reference(c) or constraints_for(c.family):
            raise ValueError(c.name)
    print("75 unique tasks, 12 disjoint development inputs, 39 labels cross-checked")


if __name__=="__main__":
    verify_cases()
