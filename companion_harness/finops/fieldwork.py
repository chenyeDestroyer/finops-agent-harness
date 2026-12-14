"""提供当前工作负载的只读账单、监控和活动记录，工具无法自选主机或查询语句。"""

from dataclasses import dataclass, field  # 固定管理员启动时配置的数据源。
from collections.abc import Callable
from datetime import UTC, datetime, timedelta  # 依照异常账期回溯相同长度的时间段。
from decimal import Decimal  # 统计金额时避免引入二进制浮点误差。
from json import loads  # 只在本地解析受限大小的响应及事件导出。
from math import isfinite  # 排除监控缺样时返回的非数字。
from pathlib import Path  # 活动文件由操作员指定。
from typing import Annotated, Literal  # 将可选监控指标与回看天数写进工具契约。

import httpx  # 只连接本机已转发的服务。
from pydantic import AwareDatetime, BaseModel, Field  # 校验导入的事件格式和时间。

from agent_core.tool_contracts import tool  # 与现有取证工具共用严格参数校验。
from .domain import AllocationResponse, Window, WorkloadKey, utc_key  # 沿用工作台的时间和工作负载口径。
from .evidence import allocation_rows, digest, fully_metered, json_text  # 将 OpenCost 原始结果转换成微美元并核对身份。
from .research_sources import Record, Reference  # 外查结果使用同一引用与读取格式。


Day = Annotated[int, Field(ge=0, le=28)]  # 按异常期向前移动，可选当期或前四周。
Metric = Literal["replicas", "cpu_cores", "memory_bytes"]  # 限制监控语句模板。
EXTERNAL = {"query_cost", "query_metrics", "get_resource", "list_changes", "search_logs", "search_approvals"}  # 只有这些独立只读操作允许并发。


class Activity(BaseModel):  # 定义经操作员脱敏导出的单条事件。
    scope: WorkloadKey  # 依次为集群、命名空间、类型和名称。
    at: AwareDatetime  # 事件发生时间必须包含时区。
    kind: Literal["log", "approval", "change"]  # 变更和批准分开检索，避免误当作同一事实。
    text: str = Field(min_length=1, max_length=180)  # 只接受简短的已脱敏摘要。


def read_activity(path: Path) -> tuple[Activity, ...]:  # 启动时读取指定的小型 JSONL 导出，返回不可追加的事件集合。
    if path.stat().st_size > 4 * 1024 * 1024:  # 为本机演示限制导出量。
        raise ValueError("活动文件超过 4 MiB，请先按时间拆分")  # 避免把全文日志库读入进程。
    with path.open(encoding="utf-8-sig") as stream:  # 兼容 Windows 导出文件的字节序标记。
        return tuple(Activity.model_validate_json(line) for line in stream if line.strip())  # 不接受格式不明的原始日志行。


def local_json(port: int, endpoint: str, params: dict) -> dict:  # 由固定连接器发出本机只读请求，返回已解析的响应。
    with httpx.Client(timeout=6, trust_env=False, follow_redirects=False) as client:  # 不通过代理且不跟随上游重定向。
        with client.stream("GET", f"http://127.0.0.1:{port}/{endpoint}", params=params) as response:  # 主机、路径和端口均不由模型控制。
            response.raise_for_status()  # 让运行时区分接口失败和正常无记录。
            data = bytearray()  # 分块读取以控制上游数据量。
            for part in response.iter_bytes():  # 逐段检查实际字节数。
                data.extend(part)  # 累加当前响应。
                if len(data) > 4 * 1024 * 1024:  # 超过上限即提前关闭请求。
                    raise ValueError("响应过大")  # 禁止截断后的数据参与归因。
    return loads(data)  # 解析完整 JSON。


def metric_query(key: WorkloadKey, metric: Metric) -> str:  # 用工单身份构造固定查询，精确关联 Deployment 所属副本集和 Pod。
    _, namespace, _, name = key  # 连接配置绑定单一集群，工单提供其余维度。
    ns, dep = json_text(namespace), json_text(name)  # 使用转义后的字面量，不接受正则表达式。
    if metric == "replicas":  # 读取期望运行副本数。
        return f'max(kube_deployment_spec_replicas{{namespace={ns},deployment={dep}}})'  # 多采集端只保留一个值。
    owners = f'kube_replicaset_owner{{namespace={ns},owner_kind="Deployment",owner_name={dep},owner_is_controller="true"}}'  # 查到本部署所管理的副本集。
    pods = f'kube_pod_owner{{namespace={ns},owner_kind="ReplicaSet",owner_is_controller="true"}}'  # 限定同命名空间内由副本集控制的 Pod。
    linked = f'label_replace({pods},"replicaset","$1","owner_name","(.+)") * on(namespace,replicaset) group_left() max by(namespace,replicaset) ({owners})'  # 根据归属链精确匹配，避免相似名称串单。
    labels = f'namespace={ns},container!="",container!="POD"'  # 排除虚拟父容器和基础容器。
    usage = f'rate(container_cpu_usage_seconds_total{{{labels}}}[5m])' if metric == "cpu_cores" else f'container_memory_working_set_bytes{{{labels}}}'  # CPU 使用速率与内存工作集分开计量。
    return f'sum(max by(namespace,pod,container) ({usage}) * on(namespace,pod) group_left() max by(namespace,pod) ({linked}))'  # 按容器去重，汇总本服务用量。


@dataclass(frozen=True)  # 进程内多个线程共享同一组只读配置。
class Sources:  # 只给明确授权的集群提供补充材料。
    cluster: str  # 必须与工单中的集群名称精确匹配。
    cost_port: int | None = None  # 未配置时不注册费用查询。
    metrics_port: int | None = None  # 未配置时隐藏监控能力。
    activity: tuple[Activity, ...] = ()  # 可选的本地脱敏事件集合。

    transport: Callable | None = field(default=None, kw_only=True)
    change_reader: Callable | None = field(default=None, kw_only=True)
    allows: Callable | None = field(default=None, kw_only=True)

    def fetch(self, port, endpoint, params):
        if port:
            return local_json(port, endpoint, params)
        if self.transport:
            return self.transport(endpoint, params)
        raise ValueError("未配置只读数据源")

    def cost(self, key: WorkloadKey, window: Window) -> dict | None:  # 查询指定账期，只返回当前工作负载的一条分摊。
        params = {"window": f"{utc_key(window.start)},{utc_key(window.end)}", "aggregate":"cluster,namespace,controllerKind,controller",  # 使用同一分摊维度。
                  "accumulate":"true","includeIdle":"false","shareIdle":"false"}  # 单独排除闲置费用。
        response = AllocationResponse.model_validate(self.fetch(self.cost_port, "allocation", params))  # 校验 OpenCost 的响应结构。
        info = {}
        row = allocation_rows(response, window, details=info).get(key)
        if row and self.allows and not fully_metered(info[key], window):
            raise ValueError("历史分摊覆盖不完整")
        return row  # 其他服务的金额不返回给模型。

    def samples(self, key: WorkloadKey, window: Window, metric: Metric, snapshot=False) -> list[float]:  # 获取监控区间采样值或期末的单点。
        end = window.end - timedelta(seconds=1)  # 账期右边界不属于当前期。
        params = {"query":metric_query(key,metric)}  # 固定查询模板，拒绝自由输入 PromQL。
        if snapshot:  # 查当时的部署配置，避免拿现在的配置解释过去的异常。
            params["time"] = utc_key(end)  # 指定时间点。
        else:  # 在账期内最多取约 121 个采样点。
            params.update(start=utc_key(window.start),end=utc_key(end),step=max(15,int((end-window.start).total_seconds()/120)+1))  # 步长以秒计。
        response = self.fetch(self.metrics_port, "api/v1/query" if snapshot else "api/v1/query_range", params)  # 查询对应的 Prometheus 接口。
        if response["status"] != "success" or response.get("warnings"):  # 有部分结果警告时不使用数据。
            raise ValueError("监控读取不完整")  # 回传受控错误。
        series = response["data"]["result"]  # 服务级聚合至多产生一条序列。
        if not series:  # 没有采样和实际为零含义不同。
            return []  # 由调用方标明证据缺失。
        row, = series  # 拒绝未经聚合的多条序列。
        points = [row["value"]] if snapshot else row["values"]  # 统一为点列表。
        values = [float(value) for _, value in points]  # 保留真实返回点。
        if not all(isfinite(n) and n >= 0 for n in values):  # 排除无效的负值和缺样标记。
            raise ValueError("无效监控样本")  # 避免隐式将缺样改成零。
        return values  # 仅按实际样本计算统计量。


def extra_tools(task: dict, sources: Sources | None, records: dict[str, Record]) -> list:  # 仅对当前实时工单生成带授权的只读工具。
    if not sources or task.get("mode") != "live" or task["scope"][0] != sources.cluster:  # 防止演示工单或其他集群触达真实服务。
        return []  # 保留原来的五项离线工具。
    key = tuple(task["scope"])  # 绑定集群、命名空间、类型及名称。
    if sources.allows and not sources.allows(key):
        return []
    current = Window.model_validate(task["windows"][1])  # 以当前异常账期为统一参照。
    if current.end > datetime.now(UTC) or current.end-current.start > timedelta(days=7):  # 外查仅面向已完成且最长一周的账期。
        return []  # 长账期仍可查导入材料。
    tools = []  # 只返回已配置来源的操作。

    def shift(days: int) -> Window:  # 将异常账期等长向前移动指定天数。
        offset = timedelta(days=days)  # 使用固定二十四小时作为一天。
        return Window(start=current.start-offset,end=current.end-offset)  # 保留相同的起止时刻。

    def evidence(kind, origin, label, window, values, note="", tag="") -> dict:  # 把成功查询转换为一个稳定、可重读的证据条目。
        scope = [key,kind,label,window.model_dump(mode="json"),tag]  # 同一查询条件只分配一个编号。
        item = Record(id="ext-"+digest(scope)[:12],kind=kind,title=label,origin=origin,  # 不允许模型自报来源或证据编号。
                      text=f"{utc_key(window.start)} 至 {utc_key(window.end)} {note}".strip(),values=values)  # 带上实际时间和计量单位。
        return {"evidence":item.model_dump(mode="json"),"observed":[item.id]}  # 运行时核验后才放入可引用目录。

    @tool  # 开放相对时间参数，保留服务身份控制权。
    def query_cost(days_back: Day) -> dict:  # 请求同一服务过去某个等长账期。
        """读本服务等长 OpenCost 账单，0 为当前工单，1 至 28 表示回看天数，账期相同则复用原始账单。"""
        window = shift(days_back)  # 账期由服务端算出。
        for index,ref in enumerate(("cost-before","cost-after")):  # 已封存的两期费用优先使用，避免历史对账基准被改写。
            if ref in records and window==Window.model_validate(task["windows"][index]):  # 必须整段起止时刻完全相同。
                return {"evidence":records[ref].model_dump(mode="json"),"observed":[ref],"cached":True}  # 与本地读取共享可引用编号。
        row = sources.cost(key,window)  # 仅取本服务账单。
        if row is None:  # 账单系统无记录时明确告知模型。
            return {"error":"no_data","days_back":days_back}  # 不能作为零费用引用。
        values = {k:{"value":v,"unit":"microUSD"} for k,v in {"total":row["total"],**row["components"]}.items()}  # 和原始两期使用同一金额单位。
        return evidence("history","OpenCost",f"前 {days_back} 天的同期费用",window,values)  # 额外历史与当期原始账单分开。

    @tool  # 只允许查询预定义指标。
    def query_metrics(metric: Metric, days_back: Day = 0) -> dict:  # 返回选定指标的样本统计，零天为异常期。
        """查指定天数前的等长监控窗口。replicas 为期望副本，cpu_cores 为实际使用核数，memory_bytes 为工作集。"""
        window = shift(days_back)  # 统一与费用时间对齐。
        points = sources.samples(key,window,metric)  # 读取服务级采样序列。
        if not points:  # 监控没有数据时保留未知状态。
            return {"error":"no_data","metric":metric,"days_back":days_back}  # 允许模型换来源或要求补证。
        unit = {"replicas":"replicas","cpu_cores":"cores","memory_bytes":"bytes"}[metric]  # 明确用途和单位。
        stats = {"min":min(points),"max":max(points),"mean":sum(points)/len(points)}  # 统计实际采样点，不推算整期分配量。
        values = {name:{"value":round(value,8),"unit":unit} for name,value in stats.items()}  # 保留合理精度。
        return evidence("metrics","Prometheus",f"{metric} · 前 {days_back} 天",window,values,f"{len(points)} 个采样点")  # 结果可供再次核对。

    @tool  # 借助 kube-state-metrics 查询历史 Deployment 状态。
    def get_resource(days_back: Day = 0) -> dict:  # 提供账期末期望副本快照。
        """读取当前 Deployment 在指定账期末的期望副本数，数据来自 kube-state-metrics。"""
        window = shift(days_back)  # 选择历史快照时点。
        points = sources.samples(key,window,"replicas",snapshot=True)  # 按期末查询单点。
        if not points:  # 没有时点快照时保留缺失信息。
            return {"error":"no_data","days_back":days_back}  # 禁止臆造配置。
        return evidence("deployment","Prometheus / kube-state-metrics",f"前 {days_back} 天期末配置",window,{"replicas":{"value":points[0],"unit":"replicas"}})  # 只返回可核验字段。

    def activity(kind, days_back, query="") -> dict:  # 仅检索对应工单和选定账期内的脱敏事件。
        window = shift(days_back)  # 过滤事件发生时间。
        entries = sources.activity
        if kind=="change" and sources.change_reader:
            entries += tuple(sources.change_reader(key, window))
        matches = [e for e in entries if e.scope==key and e.kind==kind and window.start<=e.at<window.end and query.casefold() in e.text.casefold()]  # 先校验范围再筛关键词。
        if not matches:  # 无命中不会获得可引用凭据。
            return {"error":"no_match","kind":kind,"days_back":days_back}  # 未发现不等于未发生。
        latest = sorted(matches,key=lambda e:e.at,reverse=True)[:3]  # 每次至多返回三条事件。
        note = " | ".join(f"{utc_key(e.at)} {e.text}" for e in latest)  # 保留事件原始时间和摘要。
        return evidence(kind,"部署历史与活动导出" if kind=="change" and sources.change_reader else "活动导出",f"{kind} · 命中 {len(matches)} 条",window,{},note,query)  # 将实际命中的材料作为证据。

    @tool  # 暴露变更检索入口。
    def list_changes(days_back: Day = 0) -> dict:  # 查询范围内的变更记录。
        """查询本服务选定账期内的发布和配置变更摘要。"""
        return activity("change",days_back)  # 只读变更导出。

    @tool  # 审批查询与变更实施记录独立。
    def search_approvals(days_back: Day = 0) -> dict:  # 查询指定账期发生的审批。
        """查本服务在选定账期发生的审批记录，可向前查询提前审批。"""
        return activity("approval",days_back)  # 只返回审批类材料。

    @tool  # 日志只检索脱敏后的本地摘要。
    def search_logs(query: Annotated[str,Field(min_length=1,max_length=60)], days_back: Day = 0) -> dict:  # 关键词按字面量匹配。
        """按关键词查选定账期内的本服务日志摘要。"""
        return activity("log",days_back,query)  # 复用同一时间与身份校验。

    @tool  # 只对实际取得的多个数值做确定性运算。
    def aggregate_series(evidence_ids: Annotated[list[Reference],Field(min_length=2,max_length=8)],field: Reference) -> dict:  # 根据证据编号与字段计算统计量。
        """汇总 2 至 8 份已读取的同字段同单位数值，返回最小、最大、平均值，引用原始证据。"""
        if len(set(evidence_ids))!=len(evidence_ids) or not set(evidence_ids)<=set(task["checkpoint"]["observed"]):  # 避免重复计数和跳过读取。
            return {"error":"unread_or_duplicate"}  # 提醒模型先读取材料。
        entries = [records[ref].values.get(field) for ref in evidence_ids]  # 只取指定字段。
        if any(v is None for v in entries) or len({v.unit for v in entries})!=1:  # 拒绝缺字段和单位不兼容的数据。
            return {"error":"values_missing_or_incompatible"}  # 不拼接无意义的统计。
        numbers = [v.value for v in entries]  # 取得十进制原始数值。
        return {"field":field,"unit":entries[0].unit,"count":len(numbers),"min":str(min(numbers)),"max":str(max(numbers)),  # 指明口径。
                "mean":str(sum(numbers)/Decimal(len(numbers))),"observed":evidence_ids}  # 保持原始引用链。

    if sources.cost_port or sources.transport:  # 启用本机费用源时才能回查账单。
        tools.append(query_cost)  # 日期交给模型选择。
    if (sources.metrics_port or sources.transport) and key[2]=="deployment":  # 监控查询仅支持 Deployment。
        tools.extend([query_metrics,get_resource])  # 暴露区间与时点两种视角。
    for kind,entry in [("change",list_changes),("log",search_logs),("approval",search_approvals)]:  # 依据管理员给出的资料类型决定能力。
        if (kind=="change" and sources.change_reader) or any(e.kind==kind and e.scope==key for e in sources.activity):  # 当前服务没有此类数据时不暴露该工具。
            tools.append(entry)  # 添加已授权的事件查询。
    return tools+[aggregate_series] if tools else []  # 保持旧配置可用，额外注册统计运算。
