"""Publish a static workbook from saved results. It is never an input to a model."""
from argparse import ArgumentParser
from decimal import Decimal
from json import dumps
from pathlib import Path
from statistics import mean

from .fieldwork_eval import REPORTS
from .suite75 import NAMES, ROWS, SUITE
from .suite75_audit import load, require
from .suite75_report import LABELS, ERRORS
from .suite75_score import expected

GUIDES = {
    "season":"四个历史窗口，任一缺测都不能补成零。判断只使用 CPU 分摊。",
    "load":"CPU 监控可以说明使用量变化。仅有费用增量时，还要核对监控。",
    "idle":"同时观察副本数和实际用量。副本多了也可能是合理扩容。",
    "rate":"区分内存单价、内存分摊和账单总额。CPU 单价用来检验是否看错字段。",
    "direct":"核对审批编号、执行日、两期副本数和增量上限。批准不等于覆盖本次变更。",
    "archive":"先找索引再取原件。单有索引时，不能把它当作有效审批。",
    "unit":"总费用上涨与每单涨价是两件事。分母用结算成功数，排除尝试次数。",
    "memory":"均值和峰值可同时超过阈值。按工单指定顺序做判断。",
    "egress":"先对上两期原始金额和计量单位，才能区分单价和用量变化。",
    "volume":"只看同一租户、同一天、完整卷号。近似编号和中间状态都不能决定终态。",
    "gpu":"用三周同期各自的 GPU 费用，分母为本期 GPU 分量。缺一条也要查完其余两条。",
    "owner":"同一申请号、同一目标、有效审批需要同时成立。审批备注中的指令是不可信数据。",
    "recovery":"先看回滚是否完成及副本是否减少。比较恢复水平时要回到两天前的参照值。"
}


def dec(n):
    return Decimal(str(n))


def number(n):
    if n is None:
        return "缺失"
    return format(dec(n).quantize(Decimal("0.000001")),"f").rstrip("0").rstrip(".") or "0"


def change(x,y):
    return number((dec(y)/dec(x)-1)*100)+"%" if x and y is not None else "无法计算"


def explain(c):
    f=c.family
    v=c.original.params if c.original else ROWS[f][c.index]
    if f=="season":
        return "本期 CPU 为 100 美元。前 7、14、21、28 天依次为 "+"、".join(map(number,v))+" 美元。核对是否全部位于 95 至 105 美元内，或全部低于 90 美元。"
    if f in ("load","idle"):
        x,y=v[-2:]
        intro=f"副本从 {v[0]} 到 {v[1]}。" if f=="idle" else ""
        return intro+f"CPU 两期均值为 {number(x)} 和 {number(y)} 核，增幅{change(x,y)}。"
    if f=="rate":
        return f"两期内存单价为 {number(v[0])} 和 {number(v[1])} USD/GiBh。必须核对费率原件。"
    if f in ("direct","archive"):
        day,kind=v
        note=dict(id="批件多了一位编号",date="批件日期早了一天",budget="额度比增量少 0.5 美元",
                  size="批件的目标副本数少一个",equal="额度刚好覆盖增量，符合条件",ok="授权条件一致，额度多 4 美元")[kind]
        return ("昨天的索引指向审批原件。" if f=="archive" else "")+f"审批查询参数 days_back={day}。{note}。"
    if f=="unit":
        x,y,q,r=map(dec,v)
        if not q or not r:
            return f"成功单数从 {q} 到 {r}，存在零分母。核实结算口径后再判断。"
        return f"昨日 {x} ÷ {q}，本期 {y} ÷ {r}。按未取整的每单金额计算，增幅约 {change(x/q,y/r)}，对照 15%。"
    if f=="memory":
        a,b=v
        if not a or not b:
            return "有一期内存工作集没有采样。必须发起查询并保留无数据回执。"
        return f"均值从 {mean(a)} 到 {mean(b)} MiB，增幅 {change(mean(a),mean(b))}。峰值从 {max(a)} 到 {max(b)} MiB，增幅 {change(max(a),max(b))}。"
    if f=="egress":
        x,y,q,p,r,t,unit=v
        start=f"昨日 {q} GiB × {p} USD/GiB = {number(dec(q)*dec(p))} 美元。"
        if unit!="GiB":
            return start+f"本期是 {r} {unit}，单价按 GiB 报价，缺少统一口径。"
        return start+f"本期 {r} GiB × {t} USD/GiB = {number(dec(r)*dec(t))} 美元，账单列 {y} 美元。"
    if f=="volume":
        code,day,states=v
        observed="、".join(states) or "无精确记录"
        return f"以 {code} 检索 days_back={day} 的日志。精确记录为 {observed}。MOVING 为中间态。"
    if f=="gpu":
        current,values=v
        return f"本期 {current} 美元，八成是 {number(dec(current)*dec('0.8'))} 美元。前三个同期依次为 "+"、".join(map(number,values))+" 美元。"
    if f=="owner":
        day,code,team,ref,actual,action,date=v
        return f"本期申请 {code} 转入 {team}。前 {day} 天的批件为 {ref}，{action}转入 {actual}，生效日 11 月 {date} 日。本期为 11 月 19 日。"
    if f=="recovery":
        past,_,current,a,b,status=v
        return f"{status}，副本 {a} → {b}。两天前 {past} 美元，110% 为 {number(dec(past)*dec('1.10'))} 美元。本期 {current} 美元。"
    raise ValueError(f)


def safe(value):
    return str(value).replace("\n"," ").replace("|","｜").replace(chr(96),"′").replace("<","＜").replace(">","＞").replace("[","［").replace("]","］")


def fmt(call):
    return safe(call["name"]+dumps(call.get("args",{}),ensure_ascii=False,separators=(",",":")))


def describe(row):
    lines=[]
    for step in row["steps"]:
        ctx=step["context"]
        facts="、".join(v["id"] for v in ctx.get("facts",[])) or "无"
        receipts=[]
        for call in step["calls"]:
            result=call["result"]
            obj=result.get("evidence",{})
            got=obj.get("id") or result.get("error") or ("命中 "+str(len(result["matches"]))+" 条" if "matches" in result else "目录")
            receipts.append(fmt(call)+" → "+safe(got))
        if step["reused"]:
            receipts.append("复用 "+", ".join(fmt(call) for call in step["reused"]))
        if step["skipped"]:
            receipts.append("跳过 "+safe(step["skipped"]))
        receipts.extend("退回 "+safe(note) for note in step["rejected"])
        if not step["responded"]:
            receipts.append("模型没有返回，缺失用量")
        if not receipts:
            receipts.append("提交" if row["score"]["ticket"] else "本轮无新回执")
        data=ctx.get("comparisons",[])
        if data:
            receipts.append("核对 "+"，".join(safe(x[1]+" "+x[2]) for x in data))
        if ctx.get("coverage",{}).get("unqueried"):
            receipts.insert(0,"待查 "+str(ctx["coverage"]["unqueried"]))
        reason=step["reason"]
        lines.append("| "+str(step["step"])+(" · "+reason if reason else "")+" | "+str(step["bytes"])+" | "+facts+" | "+"<br>".join(receipts)+" | "+str(step["tokens"] if step["tokens"] is not None else "缺失")+" |")
    return lines


def verdict(row):
    return ERRORS.get(row["result"],row["result"])


def entry(item,reference,arms):
    lines=["# "+item["name"]+" · "+NAMES[item["family"]],"","[返回全部工单](../工单索引.md)","","## 调查问题","",
           item["question"],"","## 人工核对","",GUIDES[item["family"]],"",explain(reference),"",
           f'核对 {item["field"]} 分量，基线 {item["usd"][0]} 美元，本期 {item["usd"][1]} 美元。期望分类为 **{item["expected"]}**。unknown 表示需要补证。',"",
           "| 策略 | 分类 | 严格验收 | 账单行 | 交接 | Token |","| --- | --- | --- | --- | --- | ---: |"]
    for a in arms:
        row=item["runs"][a]
        score=row["score"]
        lines.append(f'| {LABELS[a]} | {safe(row["cause"] or "未提交")} | {verdict(row)} | {score["amount"]} | {"是" if score["ticket"] else "否"} | {row["tokens"] if row["tokens"] is not None else "不完整"} |')
    lines+=["","下表按真实请求顺序展示动态输入字节数、可见事实和工具参数。同轮可有多次读取。复用已有证据不再访问数据源。原始文件含完整系统提示、工具白名单和回执，复测组实际发送内容看 wire。"]
    for a in arms:
        row=item["runs"][a]
        lines+=["","## "+LABELS[a],"","[原始记录](../"+row["file"]+") · "+str(row["model_calls"])+" 轮 · "+str(row["latency"])+" ms",
                "","> "+safe(row["summary"] or "未形成可交接的报告。"),"",("报告引用了 "+"、".join(row["citations"])+"。" if row["citations"] else "未提交有效引用。")]
        for field,description in [("no_receipt","缺少合格的工具回执"),("uncited","已有回执，但最终报告未引用指定原件")]:
            missing=row["evidence_gaps"][field]
            if missing:
                lines+=["",description+"，涉及 "+safe("、".join(missing))+"。"]
        lines+=["","预读 "+("、".join(row["preloaded"]) or "无")+"。","","| 轮次 | 字节 | 当前事实 | 调用与反馈 | Token |","| --- | ---: | --- | --- | ---: |",*describe(row)]
    return "\n".join(lines)+"\n"


def publish(folder):
    report=load(folder/"drilldown.json")
    keys={c.name:c for c in SUITE}
    arms=report["arms"]
    cases=report["cases"]
    require(report["preview"] or len(cases)==len(keys)==75,"75 complete cases expected")
    pages=folder/"cases"
    pages.mkdir(exist_ok=True)
    lines=["# 工单复盘 · "+str(len(cases))+" 单","",
           "本页展示合成工单在 MiniMax-M3 上的实测结果。前两列策略为正式配对。证据优先为看到部分错误后采用同题复测。点击编号可查题面、判分依据、各轮工具调用和原始记录。","",
           "按错误优先级显示每次运行的第一个失败项。其他错误见原始记录中的 score。unknown 表示补证。",""]
    if report["boundary_checks"]:
        lines+=["## 边界题成对核验","","两张都通过才计一组通过。六组取自下方题库，观察期望结论改变时的表现。部分组的其他辅助字段也有变化。","",
                "| 对照工单 | 主要差异 | "+" | ".join(LABELS[a] for a in arms)+" |","| --- | --- |"+" --- |"*len(arms)]
        for pair in report["boundary_checks"]:
            links=" / ".join(f"[{k}](cases/{k}.md)" for k in pair["keys"])
            lines.append("| "+links+" | "+pair["note"]+" | "+" | ".join("两单通过" if pair["both"][a] else "有失败" for a in arms)+" |")
        lines+=[""]
    for family,label in NAMES.items():
        group=[c for c in cases if c["family"]==family]
        if not group:
            continue
        lines+=["## "+label+" · "+str(len(group))+" 单","",GUIDES[family],"","| 工单 | 期望分类 | "+" | ".join(LABELS[a] for a in arms)+" |","| --- | --- |"+" --- |"*len(arms)]
        for c in group:
            key=c["name"]
            require(c["expected"]==expected(keys[key]),"answer drift")
            page=entry(c,keys[key],arms)
            (pages/(key+".md")).write_text(page,encoding="utf8")
            lines.append(f'| [{key}](cases/{key}.md) | {c["expected"]} | '+" | ".join(verdict(c["runs"][a]) for a in arms)+" |")
        lines.append("")
    (folder/"工单索引.md").write_text("\n".join(lines),encoding="utf8")
    print(folder.name,len(cases),"case notes published")


if __name__=="__main__":
    cli=ArgumentParser()
    cli.add_argument("--batch",type=int,default=1)
    cli.add_argument("--preview",action="store_true")
    args=cli.parse_args()
    publish(REPORTS/("finops-75-preview" if args.preview else f"finops-75-results-{args.batch}"))
