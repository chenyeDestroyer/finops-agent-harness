"""Cross-check the exported casebook, bank, CSV and live counts from raw records only."""

from argparse import ArgumentParser
from collections import Counter
import csv
from hashlib import sha256
from json import loads, dumps
from pathlib import Path
import re

from .fieldwork_eval import REPORTS
from .suite75_audit import require, load
from .suite75_run import archive
from .suite75_review import folder as review_folder


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def check(batch=1):
    folder=REPORTS/f"finops-75-results-{batch}"
    casebook=load(folder/"drilldown.json")
    stats=load(folder/"metrics.json")
    details=casebook.pop("cases")
    require(casebook==stats and not stats["preview"] and stats["model"]=="MiniMax-M3","expected final M3 results")
    keys=[d["name"] for d in details]
    require(len(set(keys))==len(keys)==75 and len({d["family"] for d in details})==13,"case count")
    require(Counter(d["split"] for d in details)=={"regression":36,"new":39},"split")
    require(stats["formal"]==["audited","reconciled"] and stats["post_hoc"]==["review"],"group roles")
    with (folder/"cases.csv").open(encoding="utf-8-sig",newline="") as f:
        data=list(csv.reader(f))[1:]
    require([r[0] for r in data]==keys,"spreadsheet order")
    def lines(file):
        return [loads(line) for line in (folder/file).read_text(encoding="utf8").splitlines()]
    materials=lines("materials.jsonl")
    answers=lines("answer-key.jsonl")
    for dataset in [materials,answers]:
        require([row["case"] for row in dataset]==keys,"bank order")
    require(len({tuple(row["scope"]) for row in materials})==75,"scope re-used")
    require(all(not any(k in d for k in ("cause","expected","answer")) for d in materials),"embedded label")
    index=(folder/"工单索引.md").read_text(encoding="utf8")
    pages=list((folder/"cases").glob("*.md"))
    require(len(pages)==75 and all(f"(cases/{k}.md)" in index for k in keys),"casebook")
    roots=[archive(batch),review_folder(batch)]
    proof={root:load(root/"audit.json") for root in roots}
    counts=Counter()
    tickets={}
    for ix,arm in enumerate(stats["arms"]):
        root=roots[int(arm=="review")]
        good=set()
        usage,requests,core,incorrect,handed,complete=0,0,0,0,0,0
        for item,record,material,answer in zip(details,data,materials,answers,strict=True):
            key=item["name"]
            path=root/f"{key}-{arm}.json"
            require(proof[root]["sha256"][path.name]==sha(path),key+" archive differs")
            raw=path.read_text(encoding="utf8")
            require(not re.search(r"sk-[A-Za-z0-9_-]{30,}|Bearer \S{24,}|MINIMAX_API_KEY",raw),key+" credential-like content")
            obj=loads(raw)
            require(obj["case"]==key and obj["expected"]==answer["cause"]==record[4],key+" label")
            require(item["question"]==material["question"]==record[3],key+" material")
            require(item["usd"]==answer["amount_usd"]==record[6:8],key+" invoice")
            published=item["runs"][arm]
            require((folder/published["file"]).resolve()==path.resolve(),key+" raw link")
            page=(folder/"cases"/(key+".md")).read_text(encoding="utf8")
            require("(../"+published["file"]+")" in page,key+" page link")
            cells=record[8+ix*8:16+ix*8]
            require(cells[-1]==published["file"],key+" spreadsheet link")
            score=obj["score"]
            require(score==published["score"],key+" score changed")
            require(score["ok"]==(score["ticket"] and score["decision"] and not score["missing"] and
                    score["linked"] and score["isolated"] and score["amount"]=="ok"),key+" scoring")
            require((cells[1]=="通过")==score["ok"],key+" CSV verdict")
            values=[req.get("usage",{}).get("total_tokens") for req in obj["requests"]]
            val=sum(values) if None not in values else None
            require(len(obj["requests"])==len(published["steps"])==int(cells[4]),key+" usage count")
            cell_tokens=int(cells[5]) if cells[5] else None
            require(val==obj["tokens"]==cell_tokens==published["tokens"],key+" token sum")
            if val is not None:
                complete+=1
                usage+=val
            requests+=len(obj["requests"])
            if score["ok"]:
                good.add(key)
            core+=score["core"]
            incorrect+=score["wrong_confirmation"]
            handed+=score["ticket"]
            counts[arm]+=1
        tickets[arm]=good
        sums=stats["stats"][arm]
        require(sums["full_usage"]==complete,"missing usage count")
        require([sums[k] for k in ("n","passed","total_tokens","requests","core","wrong_confirmation","tickets")]==
                [75,len(good),usage,requests,core,incorrect,handed],arm+" totals drifted")
    for a,b,diff in [("audited","reconciled",stats["pairs"]["reconciled"]),
                     ("audited","review",stats["pairs"]["review"]),("reconciled","review",stats["followup"])]:
        require(set(diff["gains"])==tickets[b]-tickets[a] and set(diff["losses"])==tickets[a]-tickets[b],"paired differences")
    checks=dict(cases=len(keys),groups=dict(counts),reports={root.name:sha(root/"audit.json") for root in roots},
                outputs={file.relative_to(folder).as_posix():sha(file) for file in sorted(pages)+
                         [folder/filename for filename in ("cases.csv","materials.jsonl","answer-key.jsonl",
                                                             "metrics.json","drilldown.json","工单索引.md")]})
    (folder/"verified.json").write_text(dumps(checks,ensure_ascii=False,indent=2),encoding="utf8")
    print("verified",len(keys),dict(counts),len(checks["outputs"]),"exports")


if __name__=="__main__":
    cli=ArgumentParser()
    cli.add_argument("--batch",type=int,default=1)
    check(cli.parse_args().batch)
