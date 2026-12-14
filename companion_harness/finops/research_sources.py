"""把来源整理成可以检索、读取和比较的案卷证据。"""

from decimal import Decimal  # 跨来源比较时精确保留用户给出的数字。
from typing import Annotated  # 将工具参数的边界公开到 Schema。

from pydantic import BaseModel, ConfigDict, Field  # 检查证据索引和数值格式。

from agent_core.tool_contracts import tool  # 复用项目的工具参数校验。


Reference = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]  # 案卷内的稳定证据编号。
Number = Annotated[Decimal, Field(allow_inf_nan=False, ge=-1e15, le=1e15, decimal_places=9)]  # 防止异常数字压垮比较或序列化。
LookupLimit = Annotated[int, Field(ge=1, le=8)]  # 一次搜索最多给模型八条线索。


class Measurement(BaseModel):  # 数字必须携带单位，以便跨证据安全比较。
    model_config = ConfigDict(extra="forbid")  # 拒绝未知数据字段。
    value: Number  # 证据来源记录的数值。
    unit: str = Field(min_length=1, max_length=32)  # 例如 USD、CPU core-hour 或 replicas。


class Record(BaseModel):  # 统一表示一条可查找的观测、变更、文档或其他事实。
    model_config = ConfigDict(extra="forbid")  # 防止输入的额外字段变成工具参数。
    id: Reference  # 引用只能解析到当前案卷的一条材料。
    kind: Reference  # 由数据提供方标记资料类型，工具保持通用。
    title: str = Field(min_length=1, max_length=120)  # 给搜索和使用者的简短标题。
    origin: str = Field(min_length=1, max_length=180)  # 说明具体系统、导出或人工记录来源。
    text: str = Field(default="", max_length=900)  # 给模型的单段事实，原始材料仍由供数方留存。
    values: dict[Reference, Measurement] = Field(default_factory=dict, max_length=12)  # 可供比较的实际数值。


def seed_records(case: dict) -> list[Record]:  # 从已经核验的业务快照建立账单和部署的通用证据条目。
    records = []  # 展开不同时段的材料供模型分别引用。
    for index, side in enumerate(("before", "after")):  # 以原始核算窗口区分前后。
        cost = case["cost"][side]  # 取得该时段的账单。
        if cost is not None:  # 缺材料时不生成虚构记录。
            window = case["windows"][index]  # 保留真实数据范围。
            values = {name: Measurement(value=value, unit="microUSD") for name, value in {"total": cost["total"], **cost["components"]}.items()}  # 按来源保留成本分量。
            records.append(Record(id=f"cost-{side}", kind="allocation", title=f"OpenCost {side} 成本分摊", origin=case["source"],  # 为这段账单生成可引用编号。
                                  text=f"{window['start']} 至 {window['end']}", values=values))  # 保留费用窗口和数值。
        deploy = case["change"][side]  # 读取同范围的发布快照。
        if deploy is not None:  # 快照需要在该时点实际存在。
            records.append(Record(id=f"deployment-{side}", kind="deployment", title=f"Kubernetes {side} 部署快照", origin="Kubernetes DeploymentList",  # 建立通用变更证据。
                                  text=f"修订 {deploy['revision']} · 团队 {deploy['owner']}",  # 源头团队和修订供人工定位。
                                  values={"replicas": Measurement(value=deploy["replicas"], unit="replicas")}))  # 保留可比较的副本数。
    for item in case.get("monitor", {}).get("records", []):
        records.append(Record.model_validate(item))
    return records  # 交给后台作业冻结本案资料版本。


def source_tools(records: list[Record] | dict[str,Record], find_cases) -> list:  # 绑定已冻结的案卷资料和受限的历史案卷查询。
    lookup = records if isinstance(records,dict) else {record.id: record for record in records}  # 读证据时只能使用索引里的真实编号。

    @tool  # 公开轻量目录，允许模型按类型发现可用材料。
    def list_sources() -> dict:  # 给调查返回类型和数量。
        """列出当前案卷有哪些材料类型与记录数。"""
        kinds = {item.kind for item in lookup.values()}  # 发现每个实际存在的资料类型。
        return {"kinds": {kind: sum(item.kind == kind for item in lookup.values()) for kind in sorted(kinds)}}  # 给模型一个小型目录。

    @tool  # 让模型按关键字和资料类型主动寻找下一份材料。
    def search_evidence(query: Annotated[str, Field(max_length=100)] = "", kind: str = "", limit: LookupLimit = 5) -> dict:  # 返回被选中的证据摘要，不自动打开正文。
        """按标题、来源、词或资料类型找当前案卷证据；query 留空可按 kind 列出。结果含 evidence_id。"""
        terms = query.casefold().split()  # 把搜索内容拆成可匹配词项。
        candidates = [item for item in lookup.values() if not kind or item.kind == kind]  # 先约束资料种类。
        matches = []  # 收集相关标题和排序分数。
        for item in candidates:  # 在当前案卷目录内进行有界匹配。
            haystack = f"{item.id} {item.kind} {item.title} {item.origin} {item.text} {' '.join(item.values)}".casefold()  # 允许用指标名或来源查资料。
            hits = sum(term in haystack for term in terms)  # 用匹配词数排相关度。
            if hits or not terms:  # 空查询列目录，有词时只展示命中材料。
                matches.append((hits, item))  # 先保留排序信息。
        selected = sorted(matches, key=lambda pair: (-pair[0], pair[1].id))[:limit]  # 结果按相关性和稳定编号排序。
        return {"matches": [{"evidence_id": item.id, "kind": item.kind, "title": item.title, "origin": item.origin,  # 只把轻量定位信息交给模型。
                             "fields": sorted(item.values)} for _, item in selected], "total": len(matches)}  # 按需继续打开真实证据。

    @tool  # 打开搜索结果，记录真正观察的证据引用。
    def read_evidence(evidence_id: Reference) -> dict:  # 返回指定案卷条目及其实际数值。
        """读取当前案卷指定证据的来源、事实和数值。用 search_evidence 获得真实编号。"""
        item = lookup.get(evidence_id)  # 用模型提交的 ID 查已绑定目录。
        if item is None:  # 未找到或不属于案卷时只返回缺失回执。
            return {"error": "evidence_not_found"}  # 告知模型换一条搜索路线。
        return {"evidence": item.model_dump(mode="json"), "observed": [item.id]}  # 返回可引用事实和实际读取记录。

    @tool  # 将常见数值推导交给有明确单位规则的程序。
    def compare_values(left_id: Reference, right_id: Reference, field: Reference) -> dict:  # 返回同名字段的后值减前值与百分比。
        """对比两个已找到证据中的同名数值。left_id 为基准，right_id 为对照；必须同单位。"""
        left, right = lookup.get(left_id), lookup.get(right_id)  # 从当前案卷查两张对应材料。
        a = left.values.get(field) if left else None  # 取基准材料的有单位数值。
        b = right.values.get(field) if right else None  # 取对照材料的有单位数值。
        if a is None or b is None or a.unit != b.unit:  # 资料缺失、字段缺失与单位冲突保留为不确定。
            return {"error": "values_missing_or_incompatible"}  # 禁止输出没有业务含义的差额。
        difference = b.value - a.value  # 用精确十进制计算业务差额。
        return {"field": field, "unit": a.unit, "before": str(a.value), "after": str(b.value), "delta": str(difference),  # 给模型可核对的结果。
                "percent": str(round(difference / abs(a.value) * 100, 4)) if a.value else None, "observed": [left_id, right_id]}  # 基准为零时保留未知比例。

    @tool  # 提供在同集群和命名空间内查历史处置的能力。
    def search_cases(workload: Annotated[str, Field(max_length=160)] = "", limit: LookupLimit = 5) -> dict:  # 返回同范围已复盘记录的摘要。
        """查询同集群、同命名空间的历史已复盘案卷。workload 可指定工作负载名称，历史结果只作线索。"""
        return {"matches": find_cases(workload, limit)}  # 权限和过滤固定在服务端。

    return [list_sources, search_evidence, read_evidence, compare_values, search_cases]  # 各个操作可被同一循环自由组合。
