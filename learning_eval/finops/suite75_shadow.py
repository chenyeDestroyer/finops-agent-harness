"""Offline proposal check. Inspects evidence only, never changes a score or calls the model."""
from argparse import ArgumentParser
from json import dumps
import re

from companion_harness.finops.research_facts import log_hint
from .fieldwork_eval import REPORTS
from .suite75_audit import load, require


def check_log_citation(question,receipt_list,status,citations):
    if not status or "日志" not in question or "完整" not in question:
        return []
    issues=[]
    changes=[r["result"]["evidence"]["text"] for r in receipt_list
             if r["name"]=="list_changes" and "evidence" in r["result"]]
    validated=[]
    terminal=set()
    for call in receipt_list:
        if call["name"]!="search_logs":
            continue
        query=call["args"].get("query","")
        source=call["result"].get("evidence",{})
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{1,59}",query) or not any(ch.isdigit() for ch in query):
            continue
        if not any(log_hint(query,text)["exact_in_visible_rows"] for text in changes):
            continue
        if source.get("id") in citations:
            text=source.get("text","")
            info=log_hint(query,text)
            validated.append(info)
            chunks=text.split(" | ")
            for index in info["exact_in_visible_rows"]:
                terminal.update(re.findall(r"最终状态\s+([A-Z_]+)\b",chunks[index-1]))
    if not validated:
        issues.append("identifier_query_not_cited")
    elif status=="supported" and not any(x["exact_in_visible_rows"] for x in validated):
        issues.append("no_exact_id_in_cited_log")
    if status=="supported" and len(terminal)>1:
        issues.append("conflicting_terminal_states")
    return issues


def analyze(batch):
    root=REPORTS/f"finops-75-results-{batch}"
    report=load(root/"drilldown.json")
    require(report["arms"]==["audited","reconciled","review"] and not report["preview"],"incomplete run")
    alerts=[]
    for case in report["cases"]:
        for a,trial in case["runs"].items():
            receipts=[call for frame in trial["steps"] for call in frame["calls"]]
            flags=check_log_citation(case["question"],receipts,trial["status"],trial["citations"])
            if flags:
                alerts.append(dict(arm=a,case=case["name"],flags=flags,original_pass=trial["score"]["ok"]))
    data=dict(mode="post_hoc_shadow_only",inspected=len(report["cases"])*len(report["arms"]),
              matching_tasks=sum("日志" in c["question"] and "完整" in c["question"] for c in report["cases"]),
              alerts=alerts)
    (root/"shadow.json").write_text(dumps(data,ensure_ascii=False,indent=2),encoding="utf8")
    print(data)


if __name__=="__main__":
    cli=ArgumentParser()
    cli.add_argument("--batch",type=int,default=1)
    analyze(cli.parse_args().batch)
