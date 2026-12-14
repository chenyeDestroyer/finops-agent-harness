"""工单内证据复用与按字节装配。完整回执始终由检查点保管。"""

from .evidence import json_text
from .fieldwork import EXTERNAL


PROFILES = ("baseline", "layered", "reuse", "adaptive")
FOCUSED = ("focused", "audited", "grounded", "reconciled")
BRIEFING = ("brief", *FOCUSED)
ADAPTIVE = ("adaptive","verified",*FOCUSED)
REUSE = ("reuse", *ADAPTIVE)
ENABLED = (*PROFILES, "verified", *BRIEFING)
MAX_IDLE_ROUNDS = 2
TOKEN_LIMIT = 30000


def profile(state):
    return state.get("profile", "baseline")


def external_key(name, args):
    if name not in EXTERNAL or not isinstance(args, dict):
        return None
    normalized = dict(args)
    if name != "query_cost":
        normalized.setdefault("days_back", 0)
    if name == "search_logs" and isinstance(normalized.get("query"), str):
        normalized["query"] = normalized["query"].casefold()
    return name, json_text(normalized)


def evidence_cache(state):
    if profile(state) not in REUSE:
        return {}
    found = {}
    for row in state["receipts"]:
        key = external_key(row["name"], row["args"])
        item = row["result"].get("evidence")
        if key and item and item["id"] in state["observed"]:
            found[key] = item["id"]
        if item and profile(state) in FOCUSED and item["id"] in state["observed"]:
            found[("read_evidence", json_text({"evidence_id":item["id"]}))] = item["id"]
    return found


def note_progress(state, receipt):
    if profile(state) not in ADAPTIVE:
        return
    result = receipt["result"]
    if set(result.get("observed", ())) - set(state["observed"]):
        state["idle_rounds"] = 0
        return
    if "observed" in result and receipt["name"] not in ("compare_values", "aggregate_series"):
        return
    if result.get("error") not in (None, "no_match", "no_data"):
        return
    if not any(r["name"] == receipt["name"] and r["result"] == result for r in state["receipts"]):
        state["idle_rounds"] = 0


def stop_reason(state):
    if profile(state) in ADAPTIVE:
        if state.get("used_tokens", 0) >= TOKEN_LIMIT:
            return "token_budget"
        if state.get("idle_rounds", 0) >= MAX_IDLE_ROUNDS:
            return "no_progress"
    return None


def fact(item):
    fields = {k: [v["value"], v["unit"]] for k, v in item.get("values", {}).items()}
    return {k: v for k, v in (
        ("id", item["id"]), ("title", item["title"]), ("origin", item["origin"]),
        ("text", item.get("text")), ("values", fields)
    ) if v}


def layered_context(memory, state, limit):
    """按已读原件提取事实。材料过大时保留指针，避免半截 JSON 或截断审批内容。"""
    rows = state["receipts"]
    memory.update(facts=[], reused=state.get("reused", []))
    memory["value_format"] = ("[值,单位]，facts 和近期回执均已核实来源，可直接引用"
                              if profile(state) in BRIEFING else "[值,单位]，可用 read_evidence 按编号回读原件")
    def fits():
        return len(json_text(memory).encode()) <= limit

    if not fits():
        memory["feedback"] = "请核对已读证据和未完成的取证范围。"
        if not fits():
            raise ValueError("context_budget")

    items = {}
    for row in rows:
        item = row["result"].get("evidence")
        if item and item["id"] in state["observed"]:
            items[item["id"]] = item
    pinned = ["cost-before", "cost-after", *memory["reused"], *state.get("required_refs", []),
              *memory.get("coverage", {}).get("evidence_ids", [])]
    retained = set()
    for ref in dict.fromkeys(pinned):
        if ref not in items:
            continue
        item = fact(items[ref])
        if ref in ("cost-before", "cost-after") and "windows" in memory:
            item.pop("text", None)
        memory["facts"].append(item)
        if fits() and len(json_text(memory).encode()) <= limit - 1100:
            retained.add(ref)
        else:
            memory["facts"].pop()

    seen = set()
    for row in reversed(rows):
        result = row["result"]
        item = result.get("evidence")
        if item:
            ref = item["id"]
            if ref in seen:
                continue
            seen.add(ref)
            if ref in retained and not row.get("reread"):
                continue
            result = {"evidence": item if row.get("reread") else fact(item)}
        view = {"name":row["name"], "args":row["args"], "result":result}
        memory["recent_results"].insert(0, view)
        memory["omitted_results"] -= 1
        if not fits():
            memory["recent_results"].pop(0)
            memory["omitted_results"] += 1
            if item:
                pointer = {"name":row["name"], "result":{"id":item["id"], "detail":"原件超出剩余空间"}}
                memory["recent_results"].insert(0, pointer)
                if not fits():
                    memory["recent_results"].pop(0)
    return memory


def active_refs(context):
    ids = {r["id"] for r in context.get("facts",[])}
    for row in context["recent_results"]:
        if "evidence" in row["result"]:
            ids.add(row["result"]["evidence"]["id"])
    return ids


def receipt_key(name,args,state):
    if profile(state) in FOCUSED and name=="query_cost" and set(args)=={"days_back"}:
        ref = state.get("bill_days",{}).get(str(args["days_back"]))
        if ref:
            return "read_evidence",json_text({"evidence_id":ref})
    return external_key(name,args) or (name,json_text(args))


DISCOVERY = {
    "query_cost": ("费用","成本","账单","历史","周期","同期","cost"),
    "query_metrics": ("cpu","内存","负载","监控","使用","利用","资源","metrics"),
    "get_resource": ("部署","副本","扩容","缩容","配置","变更","deployment"),
    "list_changes": ("变更","发布","部署","扩容","缩容","审批","change"),
    "search_approvals": ("预算","审批","变更","授权","批件","批准","approval"),
    "search_logs": ("日志","故障","timeout","log"),
    "aggregate_series": ("汇总","统计","聚合","series"),
    "compare_values": ("比较","差值","对比","变化","价格"),
}


def tool_scope(task, tools):
    """首次只发相关工具描述。请求目录后展开同一任务已授权的全集。"""
    state = task["checkpoint"]
    if profile(state) not in FOCUSED or not task.get("extended"):
        return tools
    if any(r["name"]=="list_sources" and "error" not in r["result"] for r in state["receipts"]):
        return tools
    query = task["question"].casefold()
    choices = {name for name,terms in DISCOVERY.items() if any(t in query for t in terms)}
    if state.get("required_cost_offsets"):
        choices.add("query_cost")
    if task.get("monitor_trigger"):
        choices.update(("list_changes","search_approvals","get_resource","query_metrics"))
    if not choices:
        return tools
    choices.update(("list_sources","search_evidence","read_evidence"))
    return {k:v for k,v in tools.items() if k in choices}
