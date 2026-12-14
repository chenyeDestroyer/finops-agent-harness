"""可配置的取证约束。只校验原件中的数值，不为模型补造引用或猜测诊断。"""

from decimal import Decimal
from operator import lt, le, ge, gt
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .research_sources import Reference


Day = Annotated[int,Field(ge=0,le=28)]
OPS = {"<":lt,"<=":le,">":gt,">=":ge}


class Comparison(BaseModel):
    model_config = ConfigDict(extra="forbid",strict=True)
    signal: Literal["total","cpu","ram","cpu_cores","memory_bytes","replicas"]
    day: Day
    base: Day
    op: Literal["<", "<=", ">", ">="]
    percent: float = Field(allow_inf_nan=False, ge=-100, le=100000)


class Constraint(BaseModel):
    model_config = ConfigDict(extra="forbid",strict=True)
    cause: Reference
    mode: Literal["all","any"]="all"
    rules: list[Comparison] = Field(min_length=1,max_length=10)


def observed_values(state):
    values = {}
    for receipt in state["receipts"]:
        item = receipt["result"].get("evidence")
        if not item or item["id"] not in state["observed"]:
            continue
        args = receipt["args"]
        day = args.get("days_back",0)
        name = receipt["name"]
        if item["id"] in ("cost-before","cost-after"):
            actual = next((int(k) for k,v in state.get("bill_days",{}).items() if v==item["id"]),None)
            if actual is None:
                continue
            day = actual
            name = "query_cost"
        if name=="query_cost":
            columns = [(k,k) for k in ("total","cpu","ram")]
        elif name=="query_metrics" and args["metric"] in ("cpu_cores","memory_bytes"):
            columns = [(args["metric"],"mean")]
        elif name=="get_resource":
            columns = [("replicas","replicas")]
        else:
            continue
        for signal,column in columns:
            raw = item.get("values",{}).get(column)
            if raw:
                values[signal,day] = (Decimal(str(raw["value"])),raw["unit"],item["id"])
    return values


def verify(state,finding):
    if not state.get("constraints") or finding["status"]!="supported":
        return
    values = observed_values(state)
    links = set(finding["citations"])
    for group in state["constraints"]:
        if group["cause"]!=finding["cause"]:
            continue
        outcomes = []
        errors = []
        for rule in group["rules"]:
            signal,d,b = rule["signal"],rule["day"],rule["base"]
            left,right = values.get((signal,d)),values.get((signal,b))
            if not left or not right or {left[2],right[2]} - links:
                raise ValueError(f"{signal} 缺少前 {d} 天或前 {b} 天的取证及引用，请补齐或提交补证。")
            value,unit,_ = left
            base,base_unit,_ = right
            if base<=0 or unit!=base_unit:
                raise ValueError("计量单位不同或比较基数无效，请补证。")
            pct = Decimal(str(rule["percent"]))
            passed = OPS[rule["op"]]((value-base)*100,base*pct)
            outcomes.append(passed)
            if not passed:
                errors.append(f"{signal} 前{d}天 {value} 相对前{b}天 {base} 变化 {(value/base-1)*100:.3f}%，不满足 {rule['op']}{pct}%。")
        valid = all(outcomes) if group["mode"]=="all" else any(outcomes)
        if not valid:
            raise ValueError("分类与原始数字冲突。"+"".join(errors[:2])+"请按题面重新核对类别，证据不足再补证。")
