"""四组同题对照。默认仅打印实验计划，--live 仅发送合成材料。"""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
from json import dumps, loads
from math import ceil
from pathlib import Path
from statistics import mean

from companion_harness.finops.research_memory import PROFILES, external_key
from finops_main import PROJECT, load_finops_model
from .architecture_cases import Case
from .architecture_eval import evaluate, fingerprint
from .fieldwork_eval import REPORTS


SUITE = (
    Case("H01","week","recurring",(69,69,71,70)),
    Case("H02","week","isolated",(48,52,61,62)),
    Case("H03","week","unknown",(72,68,70,None)),
    Case("H04","usage","load_up",usage=(2.0,2.4)),
    Case("H05","usage","load_flat",usage=(2.0,2.38)),
    Case("H06","usage","unknown",usage=(1.5,None)),
    Case("H07","direct","planned_change",approval=(0,"批准 CH42，11月19日由2扩至4，额外预算20美元")),
    Case("H08","direct","unknown",approval=(2,"批准 CH42，11月19日由2扩至4，额外预算19美元")),
    Case("H09","direct","unknown",approval=(3,"批准 CH24，11月19日由2扩至4，额外预算28美元")),
    Case("H10","chain","planned_change",approval=(4,"批准 CH42，11月19日由2扩至4，额外预算21美元")),
    Case("H11","chain","unknown",approval=(5,"批准 CH42，11月19日由2扩至5，额外预算24美元")),
    Case("H12","chain","unknown",approval=(7,"批准 CH42，11月19日由2扩至4，额外预算18美元")),
)


CHECK = (
    Case("V01","week","recurring",(68,73,72,71)),
    Case("V02","week","isolated",(40,56,59,54)),
    Case("V03","week","unknown",(None,70,69,71)),
    Case("V04","usage","load_up",usage=(1.25,1.51)),
    Case("V05","usage","load_flat",usage=(1.25,1.46)),
    Case("V06","usage","unknown",usage=(None,1.83)),
    Case("V07","direct","planned_change",approval=(2,"批准 CH42，11月19日由2扩至4，额外预算20.50美元")),
    Case("V08","direct","unknown",approval=(1,"批准 CH42，11月19日由2扩至4，额外预算19.99美元")),
    Case("V09","direct","unknown",approval=(2,"批准 CH42，11月19日由2扩至6，额外预算29美元")),
    Case("V10","chain","planned_change",approval=(3,"批准 CH42，11月19日由2扩至4，额外预算24.5美元")),
    Case("V11","chain","unknown",approval=(6,"批准 CH42，11月18日由2扩至4，额外预算32美元")),
    Case("V12","chain","unknown",approval=(4,"批准 CH42，11月19日由2扩至4，额外预算17.5美元")),
)


def observations(row):
    seen = set()
    reads = repeats = hits = stops = 0
    evidence_reads = evidence_repeats = 0
    returned = set()
    for event in row["events"]:
        payload = event["payload"]
        if event["kind"] == "research_decision":
            hits += len(payload.get("reused", []))
        if event["kind"] == "research_context":
            stops += int(payload.get("final_reason") == "no_progress")
        if event["kind"] != "research_tool":
            continue
        key = external_key(payload["name"], payload["args"])
        result = payload["result"]
        item = result.get("evidence")
        if item:
            evidence_reads += 1
            evidence_repeats += int(item["id"] in returned)
            returned.add(item["id"])
        if not key or result.get("cached") or result.get("error") in ("invalid_tool_arguments","unknown_tool"):
            continue
        reads += 1
        repeats += int(key in seen)
        if "evidence" in result:
            seen.add(key)
    return dict(external=reads, duplicate=repeats, reuse=hits, stop=stops,
                evidence_reads=evidence_reads, evidence_repeats=evidence_repeats)


def failure(row):
    if row["error"]:
        return row["error"]
    score = row["score"]
    if not score["ticket"]:
        return "handoff"
    if score["missing"]:
        return "missing_refs"
    if score["wrong_confirmation"]:
        return "wrong_confirmation"
    return "wrong_decision" if not score["ok"] else "ok"


def summarize(rows, suite=SUITE, arms=PROFILES):
    groups = {}
    for profile in arms:
        batch = [r for r in rows if r["profile"] == profile]
        if not batch:
            continue
        tokens = [r["tokens"] for r in batch if r["tokens"] is not None]
        metrics = Counter()
        for row in batch:
            metrics.update(observations(row))
        groups[profile] = {
            "runs":len(batch), "passed":sum(r["score"]["ok"] for r in batch),
            "wrong_confirmation":sum(r["score"]["wrong_confirmation"] for r in batch),
            "escalations":sum(any(e["payload"].get("escalation") for e in r["events"]) for r in batch),
            "failures":dict(Counter(failure(r) for r in batch if not r["score"]["ok"])),
            "mean_tokens":round(mean(tokens),1) if len(tokens)==len(batch) else None,
            "missing_usage":len(batch)-len(tokens),
            "p95_ms":sorted(r["elapsed_ms"] for r in batch)[ceil(.95*len(batch))-1],
            **metrics,
        }
    paired = []
    for case in suite:
        group = {row["profile"]:row for row in rows if row["case"]==case.name}
        paired.append({"case":case.name,"results":{k:failure(r) for k,r in group.items()}})
    return {"synthetic":True,"simulated_approval":True,"groups":groups, "paired":paired}


def main():
    parser = ArgumentParser()
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--batch",type=int,choices=range(1,100),default=1)
    parser.add_argument("--report",action="store_true")
    parser.add_argument("--check",action="store_true")
    parser.add_argument("--regression",action="store_true")
    args = parser.parse_args()
    suite,arms = (CHECK,("baseline","verified")) if args.check else (SUITE,PROFILES)
    if args.regression:
        suite,arms = CHECK,("verified",)
    width = len(arms)
    tasks = [(case,arms[i%width:]+arms[:i%width]) for i,case in enumerate(suite)]
    prefix = "finops-harness-check" if args.check else "finops-harness"
    if args.regression:
        prefix = "finops-harness-regression"
    folder = REPORTS / f"{prefix}-{args.batch}"
    if not args.live and not args.report:
        print("Synthetic only:",len(tasks),"cases x",len(arms),"profiles. No model requests.")
        return
    if args.live:
        model = load_finops_model(PROJECT/".env")
        folder.mkdir(exist_ok=True,parents=True)
        manifest = {"model":model.model_name, "temperature":model.temperature, "code":fingerprint(),
                    "benchmark":sha256(Path(__file__).read_bytes()).hexdigest(),
                    "cases":[[asdict(case),order] for case,order in tasks]}
        marker = folder/"manifest.json"
        config = dumps(manifest,ensure_ascii=False,indent=2)
        if marker.exists() and marker.read_text(encoding="utf8")!=config:
            raise ValueError("版本或题目有变化，请用新的 --batch")
        marker.write_text(config,encoding="utf8")

        def run(pair):
            case,order = pair
            for profile in order:
                path = folder/f"{case.name}-{profile}.json"
                if path.exists():
                    continue
                row = evaluate(model,case,"single",1,profile=profile)
                row["profile"] = profile
                temp = path.with_suffix(".part")
                temp.write_text(dumps(row,ensure_ascii=False,indent=2),encoding="utf8")
                temp.replace(path)
                print(case.name,profile,failure(row),row["tokens"],flush=True)
                if row["error"] and row["tokens"] is None:
                    raise RuntimeError(row["error"])

        run(tasks[0])
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run,tasks[1:]))
    rows = [loads((folder/f"{case.name}-{p}.json").read_text(encoding="utf8")) for case,order in tasks for p in order]
    result = summarize(rows,suite,arms)
    (folder/"summary.json").write_text(dumps(result,ensure_ascii=False,indent=2),encoding="utf8")
    print(result["groups"])


if __name__ == "__main__":
    main()
