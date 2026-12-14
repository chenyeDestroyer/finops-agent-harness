"""Offline transcript replay against fresh SQLite files; no network and no additional votes."""

from argparse import ArgumentParser
from collections import Counter
from hashlib import sha256
from json import dumps, loads

from langchain_core.messages import AIMessage

from companion_harness.finops.evidence import json_text
from .suite75_run import archive, run_one, ARMS, schedule, metadata
from .suite75_score import grade, expected
from .suite75_reference import verify_cases


def require(test, message):
    if not test:
        raise ValueError(message)


def load(path):
    return loads(path.read_text(encoding="utf8"))


def events(row,kind):
    return [e["payload"] for e in row["events"] if e["kind"]==kind]


def event_view(row):
    keep={"research_context","research_decision","research_brief","research_tool",
          "research_proposal","research_rejected","research_stopped"}
    return [(e["kind"],{k:v for k,v in e["payload"].items() if k not in ("attempt","elapsed_ms","finish")})
            for e in row["events"] if e["kind"] in keep]


class RecordedReplies:
    def __init__(self,row):
        self.rows=row["requests"]
        self.receipts=events(row,"research_decision")
        self.pos=0
        self.allowed=[]
        self.failure=None

    def bind_tools(self,tools):
        self.allowed=[t.name for t in tools]
        return self

    def invoke(self,messages):
        request=self.rows[self.pos]
        if (messages[0].content!=request["system"] or loads(messages[1].content)!=request["context"]
                or request["tools"]!=self.allowed):
            self.failure="replayed request does not match"
            raise ValueError(self.failure)
        self.allowed=[]
        self.pos+=1
        if "content" not in request:
            self.failure="no provider reply"
            raise TimeoutError(self.failure)
        invalid=[{"name":"unknown","args":"","error":"invalid","id":str(j),"type":"invalid_tool_call"}
                 for j in range(self.receipts[self.pos-1]["invalid_count"])]
        return AIMessage(content=request["content"],tool_calls=request["calls"],
                         invalid_tool_calls=invalid,usage_metadata=request.get("usage") or None)


def audit_case(case,profile,row,*,rerun=True):
    key=case.name+"-"+profile
    require((row["case"],row["family"],row["expected"],row["split"],row["profile"],row["invoice"])==
            (case.name,case.family,expected(case),case.split,profile,case.field),key+" metadata")
    require(row["arm"]=="single" and row["cycle"]==1,key+" arm")
    tools=events(row,"research_tool")
    frames=events(row,"research_context")
    replies=events(row,"research_decision")
    stops=events(row,"research_stopped")
    handoffs=events(row,"handoff_approved")
    require(len(handoffs)<=1 and len(stops)<=1,key+" repeated terminal event")
    if handoffs:
        require(stops and stops[0]["proposal"]["research"]==row["finding"],key+" handoff changed")
        require(handoffs[0]["ticket"] and handoffs[0]["operator"]=="simulated-review",key+" ticket")
    else:
        require(not row["finding"],key+" finding without handoff")
    require(len(tools)==row["tools"]<=18,key+" receipt budget")
    require(len(frames)==len(row["requests"])==row["model_calls"]<=9,key+" model budget")
    require(sum(c.get("final_reason")=="repair" for c in frames)<=1,key+" repair cap")
    require(len(replies)==sum("content" in x for x in row["requests"]),key+" model responses")
    for i,(frame,request) in enumerate(zip(frames,row["requests"],strict=True)):
        require(frame["context"]==request["context"] and request["context"]["question"]==case.question,
                key+" question/context drift")
        require(frame["profile"]==profile and frame["available_tools"]==request["tools"],key+" tool scope")
        require(frame["bytes"]==request["bytes"]==len(json_text(frame["context"]).encode())<=6400,key+" context budget")
        if frame["final_reason"] in ("repair","no_progress"):
            require(not request["tools"],key+" terminal tool access")
        if i<len(replies):
            decision=replies[i]
            require(decision["usage"]==request["usage"] and len(decision["calls"])<=4,key+" usage or batch")
            require(all(c["name"] in request["tools"] for c in decision["calls"]),key+" unauthorized dispatch")
    for item in tools:
        if item["step"]==0:
            require(item.get("origin")=="brief" and item["name"]=="read_evidence",key+" invalid preload")
        else:
            plan=replies[item["step"]-1]["calls"]
            require(any(all(c[k]==item[k] for k in ("name","args","call_id")) for c in plan),key+" unplanned receipt")
    usage=[r.get("usage",{}).get("total_tokens") for r in row["requests"]]
    require(row["tokens"]==(sum(usage) if usage and None not in usage else None),key+" total usage")
    require(grade(case,tools,row["finding"],bool(handoffs))==row["score"],key+" regrade")
    require(row["score"]["isolated"],key+" tenant boundary")
    if not rerun:
        return "checked"
    tape=RecordedReplies(row)
    result=run_one(tape,case,profile)
    require(tape.pos==len(row["requests"]),key+" calls missing in replay")
    require(tape.failure in (None,"no provider reply"),key+" replayed input drift")
    if tape.failure=="no provider reply":
        require(row["error"] and not row["score"]["ok"],key+" failed transport credited")
    else:
        require(row["error"]==result["error"],key+" replay termination drift")
    require(event_view(result)==event_view(row),key+" replayed event drift")
    require(all(row[k]==result[k] for k in ("score","finding","tokens","tools","model_calls")),key+" result drift")
    return "provider_missing" if tape.failure else "regenerated"


def audit_batch(folder,*,partial=False,rerun=True,arms=ARMS):
    manifest=load(folder/"manifest.json")
    plan=schedule(False,arms)
    require(manifest==metadata(plan,False),"protocol, inputs or implementation changed")
    files={f"{c.name}-{a}.json" for c,p in plan for a in p}
    existing={p.name for p in folder.glob("*-*.json") if p.stem.split("-")[-1] in ARMS}
    require(existing<=files and (partial or existing==files),"unexpected or missing runs")
    if not partial:
        require((folder/"transport.json").exists() and not list(folder.glob("*.part")),"incomplete archive")
    counts=Counter()
    checksums={}
    for c,order in plan:
        for arm in order:
            path=folder/f"{c.name}-{arm}.json"
            if partial and path.name not in existing:
                continue
            row=load(path)
            counts[audit_case(c,arm,row,rerun=rerun)]+=1
            checksums[path.name]=sha256(path.read_bytes()).hexdigest()
    result=dict(records=len(checksums),checks=counts,sha256=checksums,
                manifest_sha256=sha256((folder/"manifest.json").read_bytes()).hexdigest())
    if not partial and rerun:
        (folder/"audit.json").write_text(dumps(result,ensure_ascii=False,indent=2),encoding="utf8")
    print(folder.name,len(checksums),dict(counts),flush=True)
    return result


if __name__=="__main__":
    cli=ArgumentParser()
    cli.add_argument("--batch",type=int,default=1)
    cli.add_argument("--partial",action="store_true")
    cli.add_argument("--candidate-only",action="store_true")
    args=cli.parse_args()
    verify_cases()
    audit_batch(archive(args.batch),partial=args.partial,arms=("reconciled",) if args.candidate_only else ARMS)
