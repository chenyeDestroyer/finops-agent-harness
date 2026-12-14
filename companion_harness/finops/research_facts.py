"""Optional calculations on visible, observed receipts only. No access to a task or its labels."""

import re
from collections import defaultdict
from decimal import Decimal

from .evidence import json_text


def order_fields(values):
    groups = defaultdict(lambda: defaultdict(list))
    for name, value in values.items():
        if name not in ("total","min","max","mean") and Decimal(value["value"]) != 0:
            groups[value["unit"]][Decimal(value["value"])].append(name)
    result = []
    for fields in groups.values():
        if sum(map(len,fields.values())) > 1:
            result.append(" > ".join(" = ".join(sorted(fields[v])) for v in sorted(fields,reverse=True)))
    return result


def log_hint(query, text):
    if not re.fullmatch(r"[A-Za-z0-9._-]{2,60}", query):
        return None
    # 明示可见文本中编号边界，不能因为检索返回了近似命中就假定精确命中。
    chunks = text.split(" | ")
    pattern = re.compile(r"(?<![A-Za-z0-9._-])"+re.escape(query)+r"(?![A-Za-z0-9._-])", re.I)
    return dict(keyword=query, exact_in_visible_rows=[i+1 for i,part in enumerate(chunks) if pattern.search(part)])


def enrich(context, state, byte_limit):
    visible = {i["id"] for i in context.get("facts",())}
    visible.update(r["result"]["evidence"]["id"] for r in context["recent_results"] if "evidence" in r["result"])
    allowed = visible.intersection(state["observed"])
    facts, series = [], defaultdict(dict)
    handled = set()
    for r in state["receipts"]:
        item = r["result"].get("evidence")
        if not item or item["id"] not in allowed or item["id"] in handled:
            continue
        ref = item["id"]
        handled.add(ref)
        values = item.get("values",{})
        params = r["args"]
        if r["name"] == "search_logs":
            tags = log_hint(params.get("query",""),item.get("text",""))
            if tags:
                facts.append(dict(ref=ref,**tags))
        ordering = order_fields(values)
        if ordering:
            facts.append(dict(ref=ref,order=ordering))
        if r["name"] in ("query_metrics","get_resource"):
            channel = (r["name"],params.get("metric"))
            series[channel][params.get("days_back",0)] = (ref,values)
    for channel,windows in series.items():
        if 0 not in windows:
            continue
        current, right = windows[0]
        for days,(base,left) in sorted(windows.items()):
            if not days:
                continue
            changes = {}
            for field in sorted(left.keys() & right.keys()):
                x,y = left[field],right[field]
                v = Decimal(x["value"])
                if v > 0 and x["unit"] == y["unit"]:
                    changes[field] = str(round((Decimal(y["value"])-v)*100/v,6))
            if changes:
                facts.append(dict(base=base,current=current,change_percent=changes))
    if facts:
        context["derived"] = []
        for entry in facts:
            context["derived"].append(entry)
            if len(json_text(context).encode())>byte_limit:
                context["derived"].pop()
        if not context["derived"]:
            del context["derived"]
    return context
