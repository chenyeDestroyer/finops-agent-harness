"""Scripted walkthrough on synthetic inputs. No API requests and no saved sessions."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from json import dumps, loads
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from langchain_core.messages import AIMessage
import uvicorn

from companion_harness.finops.api import create_app
from companion_harness.finops.research_jobs import ResearchQueue
from companion_harness.finops.research_runtime import execute_job
from companion_harness.finops.research_sources import Record
from companion_harness.finops.store import CaseStore
from .suite75 import SUITE, inputs


EXAMPLES = {
    "archive-02": ("planned_change", "CH406 从 4 个副本扩至 8 个。费用从 80 美元升至 115 美元，增加 35 美元，获准的预算增量为 39 美元。"),
    "archive-03": ("unknown", "变更 CH419 在 11 月 19 日执行，审批原件写的是 11 月 18 日。请补充当天的授权。"),
    "rate-05": ("price_flat", "两期内存单价均为 0.31 USD/GiBh。内存分摊从 50 美元升至 91 美元，还需核查计量。"),
}


class Walkthrough:
    """Replace the model with a short deterministic exercise. Tools and SQLite still run."""

    def __init__(self, name):
        self.name = name

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        ctx = loads(messages[-1].content)
        step = ctx["step"]
        calls = []

        def request(tool, **args):
            calls.append(dict(name=tool, id=f"demo-{step}-{len(calls)}", args=args))

        if self.name == "rate-05":
            if step == 1:
                request("search_evidence", query="内存")
            elif step == 2:
                for result in ctx["recent_results"]:
                    for hit in result["result"].get("matches", []):
                        request("read_evidence", evidence_id=hit["evidence_id"])
        elif step == 1:
            request("list_changes", days_back=0)
            request("get_resource", days_back=1)
            request("get_resource", days_back=0)
        elif step == 2:
            request("search_approvals", days_back=1)
        elif step == 3:
            clue = re.search(r"审批原件在本期前(\d+)天", messages[-1].content)
            if not clue:
                raise ValueError("Missing archive index in synthetic exercise")
            request("search_approvals", days_back=int(clue[1]))
        if calls:
            return AIMessage(content="", tool_calls=calls)
        code, summary = EXAMPLES[self.name]
        return AIMessage(content=dumps({
            "status": "needs_evidence" if code == "unknown" else "supported",
            "cause": code,
            "summary": "【合成演练】"+summary,
            "next_action": "请负责人核对所附原始证据后决定是否交接。",
            "citations": ctx["observed_ids"],
        }, ensure_ascii=False))


def replay(store, name):
    if name not in EXAMPLES:
        raise ValueError("Unknown example")
    case = next(c for c in SUITE if c.name == name)
    snapshot, sources, docs = inputs(case)
    queue = ResearchQueue(store, profile="audited")
    case_id, = store.import_cases([snapshot])
    revision = queue.add_sources(case_id, 1, [Record.model_validate(d) for d in docs]) if docs else 1
    queue.enqueue(case_id, revision, case.question)
    with ThreadPoolExecutor(max_workers=4) as pool:
        execute_job(queue, queue.take(1), Walkthrough(name), sources=sources, pool=pool)
    return store.detail(case_id)


def main():
    parser = ArgumentParser(description="本地演练：合成工单与脚本模型")
    parser.add_argument("--case", choices=EXAMPLES, default="archive-02")
    parser.add_argument("--port", type=int, default=8620, choices=range(1024, 65536), metavar="PORT")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="finops-demo-") as temp:
        store = CaseStore(Path(temp) / "demo.sqlite3")
        detail = replay(store, args.case)
        print(f"离线演练 · {args.case} · {detail['state']} · 退出后移除临时库", flush=True)
        uvicorn.run(create_app(store, args.port), host="127.0.0.1", port=args.port, proxy_headers=False)


if __name__ == "__main__":
    main()
