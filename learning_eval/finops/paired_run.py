"""同一合成工单、同一供应商配对，冻结批次配置。默认只打印计划。"""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from json import dumps, loads
from os import environ
from pathlib import Path
from random import Random
from threading import Event, Lock
from time import monotonic, sleep

from langchain_openai import ChatOpenAI

from finops_main import PROJECT, load_finops_model
from .architecture_eval import evaluate_materials, fingerprint
from .fieldwork_eval import REPORTS
from .harness_ablation import failure, summarize
from .paired_policies import constraints_for
from .paired_cases import DEV, TEST, grade, inputs, oracle


class Throttled:
    def __init__(self, client, clock=None):
        self.client = client
        self.clock = clock if clock is not None else {"lock":Lock(),"next":0,"retries":0}

    def __getattr__(self, name):
        return getattr(self.client, name)

    def bind_tools(self, tools):
        return Throttled(self.client.bind_tools(tools),self.clock)

    def invoke(self,*args,**kwargs):
        for attempt in range(4):
            with self.clock["lock"]:
                delay = max(0,self.clock["next"]-monotonic())
                if delay:
                    sleep(delay)
                self.clock["next"] = monotonic()+1.55
            try:
                return self.client.invoke(*args,**kwargs)
            except Exception as exc:
                if "ratelimit" not in type(exc).__name__.lower() or attempt>=3:
                    raise
                with self.clock["lock"]:
                    self.clock["retries"]+=1
                    self.clock["next"]=max(self.clock["next"], monotonic()+(12,30,62)[attempt])


def provider(name):
    if name == "m3":
        return Throttled(ChatOpenAI(model="MiniMax-M3",api_key=environ["MINIMAX_API_KEY"],
                          base_url="https://api.minimax.cn/v1",temperature=1,
                          max_tokens=850,timeout=70,max_retries=0,
                          extra_body={"thinking":{"type":"disabled"}}))
    return load_finops_model(PROJECT/".env")


def benchmark(model,case,profile):
    row,source,docs = inputs(case)
    result = evaluate_materials(model,case,"single",1,profile,row,source,docs,case.offsets,
                                grade,case.family,oracle(case),
                                constraints=constraints_for(case.family) if profile=="audited" else ())
    result["profile"] = profile
    return result


def main():
    cli = ArgumentParser()
    cli.add_argument("--live", action="store_true")
    cli.add_argument("--report", action="store_true")
    cli.add_argument("--test", action="store_true")
    cli.add_argument("--batch",type=int,choices=range(1,100),default=1)
    cli.add_argument("--provider",choices=("m3","deepseek"),default="m3")
    cli.add_argument("--profiles",nargs="+",default=["baseline"])
    cli.add_argument("--workers",type=int,choices=(1,2,3,4),default=3)
    args = cli.parse_args()
    from companion_harness.finops.research_memory import ENABLED
    if not set(args.profiles)<=set(ENABLED) or len(set(args.profiles))!=len(args.profiles):
        raise ValueError("未知或重复的运行策略")
    cases = TEST if args.test else DEV
    group = "test" if args.test else "dev"
    folder = REPORTS/f"finops-paired-{group}-{args.provider}-{args.batch}"
    ordered = list(cases)
    Random(17341).shuffle(ordered)
    arms = args.profiles
    plan = [(c, arms[i%len(arms):]+arms[:i%len(arms)]) for i,c in enumerate(ordered)]
    print(folder.name,len(cases),"cases",arms,flush=True)
    if args.report and not args.live:
        prior = loads((folder/"manifest.json").read_text(encoding="utf8"))
        if prior["profiles"]!=arms:
            raise ValueError("请按原始顺序指定同一批次的全部策略")
    if not (args.live or args.report):
        return
    if args.live:
        model = provider(args.provider)
        versions = fingerprint()
        for f in Path(__file__).parent.glob("paired*.py"):
            versions[f.relative_to(PROJECT).as_posix()] = sha256(f.read_bytes()).hexdigest()
        manifest = dict(model=model.model_name,temperature=model.temperature,profiles=arms,synthetic=True,
                        split=group,workers=args.workers,files=versions,plan=[(c.name,p) for c,p in plan])
        folder.mkdir(exist_ok=True,parents=True)
        mark = folder/"manifest.json"
        content = dumps(manifest,ensure_ascii=False,indent=2)
        if mark.exists() and mark.read_text(encoding="utf8")!=content:
            raise ValueError("批次配置不同，请用新批次")
        mark.write_text(content,encoding="utf8")
        halt = Event()
        def run(job):
            case,order = job
            for profile in order:
                target = folder/f"{case.name}-{profile}.json"
                if halt.is_set():
                    return
                if target.exists():
                    continue
                row = benchmark(model,case,profile)
                temp = target.with_suffix(".part")
                temp.write_text(dumps(row,ensure_ascii=False,indent=1),encoding="utf8")
                temp.replace(target)
                print(case.name,profile,failure(row),row["tokens"],row["model_calls"],flush=True)
                if row["error"] in ("AuthenticationError","PermissionDeniedError","BadRequestError","RateLimitError","OpenAIRateLimitError","InsufficientBalanceError"):
                    halt.set()
                    raise RuntimeError(row["error"])
        run(plan[0])
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(run,plan[1:]))
        if args.provider=="m3":
            (folder/"transport.json").write_text(dumps({"rate_retries":model.clock["retries"]}),encoding="utf8")
    rows = [loads((folder/f"{c.name}-{p}.json").read_text(encoding="utf8")) for c,o in plan for p in o]
    summary = summarize(rows,cases,arms)
    (folder/"summary.json").write_text(dumps(summary,indent=2),encoding="utf8")
    print(summary["groups"])


if __name__=="__main__":
    main()
