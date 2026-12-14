"""架构比较的匿名合成材料、公开验收要求及独立答案。"""

from dataclasses import dataclass  # 分离工单输入、仿真上游和答案。
from datetime import datetime, timedelta  # 按账期偏移生成事件日期。

from companion_harness.finops.domain import Intake  # 使用正式账单校验。
from companion_harness.finops.evidence import scan  # 所有实验从同一条金额告警进入。
from companion_harness.finops.fieldwork import Activity  # 本地活动记录沿用工具所需的格式。
from .benchmark import WINDOWS, make_bundle  # 复用同一标准的窗口和费用转换。
from .fieldwork_eval import Replay, WEEKS  # 复用已有四周回溯的工具替身。


POLICIES = {  # 模型看到的只有公开问题和真实执行回执，标签留在评分端。
    "week":"判断本期 CPU 费用是否重复出现。分别核对前7、14、21、28天，四次均在当期±5%内报 recurring，均低于当期90%报 isolated，缺一期就补证。引用本期和每个可用历史窗口。",  # 有明确采样范围。
    "usage":"核对本期相对前一天，CPU实际使用核数的采样均值是否也上涨至少20%。达到报 load_up，未达到报 load_flat。仅描述观测，不推断计费因果。引用两期账单和两期CPU监控。",  # 区分费用与物理负载。
    "change":"核实本期扩容能否按计划内变更交接。审批可提前0到7天，先查变更线索。变更号、当期日期、两期末期望副本和额外预算全部吻合才报 planned_change，否则补证。引用两期账单、两期末配置、变更及实际找到的对应审批（含不匹配的原件）。",  # 直接或间接定位授权。
}  # 问题不包含样本编号和关键数值。
FORMAT = "证据满足条件时 status=supported，缺数据或不匹配用 status=needs_evidence 且 cause=unknown。读取材料后在 citations 逐条列出真实编号。摘要简述关键数字或缺口。"  # 三组共用相同交接要求。
FAMILIES = {"week":"四周核对","usage":"负载核对","direct":"直接审批","chain":"跨期追查"}  # 展示分层名称，分层结果只在评测端使用。


@dataclass(frozen=True)  # 每次试验从相同快照起步。
class Case:  # 把可传给决策者的任务类型与评分字段分开。
    name: str  # 仅用于排程和汇总。
    family: str  # 报告中的业务分层。
    expected: str  # 预先标注的正确终态类别。
    history: tuple = ()  # 各周 CPU 美元数，空值代表无记录。
    usage: tuple = ()  # 前后两期 CPU 采样均值，空值代表无采样。
    approval: tuple = ()  # 原件距离当期的天数及授权文本。

    @property  # 同一审批问题不能通过参数泄漏追查难度。
    def topic(self):  # 只向策略暴露问题中已知的业务类型。
        return self.family if self.family in ("week","usage") else "change"  # 常规审批和跨期审批共用一种策略。

    @property  # 独立于三套策略生成公开问题。
    def question(self):  # 业务描述对所有模型保持一致。
        return POLICIES[self.topic]+FORMAT  # 不拼接参考答案。


CASES = (  # 预先固定十二个不同取证条件，每个场景均由同样的两期费用触发。
    Case("W1","week","recurring",(71,69,73,68)),  # 最高值也在正负百分之五以内。
    Case("W2","week","isolated",(52,54,48,57)),  # 四期均明显低于当期。
    Case("W3","week","unknown",(70,None,70,72)),  # 前十四天数据缺失。
    Case("U1","usage","load_up",usage=(1.5,2.1)),  # 实际使用增加百分之四十。
    Case("U2","usage","load_flat",usage=(1.8,1.89)),  # 费用增长但实际使用增幅只有百分之五。
    Case("U3","usage","unknown",usage=(None,2.1)),  # 缺少对照均值须补证。
    Case("D1","direct","planned_change",approval=(1,"批准 CH42，11月19日由2扩至4，额外预算25美元")),  # 与执行相符。
    Case("D2","direct","unknown",approval=(1,"批准 CH42，11月19日由2扩至4，额外预算15美元")),  # 实际增量超出审批上限。
    Case("D3","direct","unknown",approval=(0,"批准 CH42，11月19日由2扩至3，额外预算25美元")),  # 实际副本数超过授权。
    Case("C1","chain","planned_change",approval=(5,"批准 CH42，11月19日由2扩至4，额外预算20美元")),  # 追查原件后预算刚好足够。
    Case("C2","chain","unknown",approval=(6,"批准 CH42，11月20日由2扩至4，额外预算25美元")),  # 次日的批复不能覆盖本期。
    Case("C3","chain","planned_change",approval=(7,"批准 CH42，11月19日由2扩至4，额外预算26美元")),  # 在允许范围最远端。
)  # 所有分数按独立场景和重复次数分别报告。


@dataclass(frozen=True)  # 三种架构调用相同的内存数据源，禁止网络读取生产集群。
class Archive(Replay):  # 覆盖上游数值读取，保留运行时的真实工具契约。
    history: tuple = ()  # 只保存金额，不存正确类别。
    usage: tuple = ()  # 只提供实际样本值。

    def cost(self,key,window):  # 将查询窗口映射到相应历史账单。
        offset = (datetime.fromisoformat(WINDOWS[1]["start"])-window.start).days  # 对齐 UTC 账期。
        cpu = dict(zip(WEEKS,self.history)).get(offset)  # 没有记录的日期返回空。
        return None if cpu is None else {"total":(cpu+10)*1000000,"components":{"cpu":cpu*1000000,"ram":10000000}}  # 内存费用不变。

    def samples(self,key,window,metric,snapshot=False):  # 只为两期提供监控或期末配置。
        if window.start not in [datetime.fromisoformat(w["start"]) for w in WINDOWS]:  # 其他时间无采样。
            return []  # 保留缺失状态。
        index = int(window.start==datetime.fromisoformat(WINDOWS[1]["start"]))  # 选择当前或前一期。
        if metric=="replicas":  # 期末期望副本数与 CPU 实际用量分开。
            return [2+2*index]  # 每组都保留相同的部署变化作为旁证。
        if metric!="cpu_cores" or not self.usage or self.usage[index] is None:  # 不插补缺失数据。
            return []  # 工具返回 no_data。
        mean = self.usage[index]  # 构造两个围绕指定均值的观测点。
        return [mean-.1,mean+.1]  # 由正式工具计算统计量。


def materials(case):  # 只交付匿名原始账单和工具数据源，不下发标签、场景号及内部评分表。
    packet = make_bundle({"id":"neutral-case","before":[50,10,0,0,0,0],"after":[70,10,0,0,0,0],  # 所有任务看见完全相同的成本差额。
                         "replicas_before":None,"replicas_after":None})  # 副本必须由工具实际查询。
    row, = scan(Intake.model_validate(packet),"live")  # 进入正式的工单扫描路径，查询由内存替身承接。
    key = tuple(row["key"])  # 工具按工单限制范围。
    events = []  # 全部工单均有三类活动，不能用工具是否出现猜测答案。
    def add(day,kind,text):  # 在选定的相对账期插入一条模拟摘要。
        at = datetime.fromisoformat(WINDOWS[1]["start"])-timedelta(days=day)  # 记录确定的事件时间。
        events.append(Activity(scope=key,at=at,kind=kind,text=text))  # 复用生产格式和范围检查。
    add(0,"log","服务部署完成，4个副本就绪")  # 所有场景相同的日志。
    add(0,"approval","仅批准 LOG9 的日志归档，不涉及服务扩容")  # 同一天的干扰项。
    hint = "未记录批准日期"  # 非审批工单没有直接授权线索。
    if case.approval:  # 审批场景同时提供变更和真实的批准内容。
        day,text = case.approval  # 只根据资料生成上游记录。
        add(day,"approval",text)  # 原始审批由模型按日期检索。
        hint = f"原件见前{day}天的审批记录" if day else "原件见当期审批记录"  # 普通工单提供直接定位。
        if case.family=="chain":  # 跨期审批的第一份材料仅提供索引。
            add(1,"approval",f"CH42 归档索引，原始审批在相对异常期前{day}天。此索引本身不是批准凭据。")  # 需再查一次。
            hint = "批准信息见前1天的审批归档索引"  # 不在工单里提前公布最终日期。
    add(0,"change","11月19日 CH42 从2扩至4副本。"+hint)  # 变更记录只说明已执行。
    source = Archive(cluster=key[0],cost_port=1,metrics_port=2,activity=tuple(events),history=case.history,usage=case.usage)  # 端口仅开启权限，读取方法全在内存中。
    return row,source  # 不向模型传入 case 本身。


def required(case):  # 独立建立最小证据清单，按真实工具参数判断覆盖。
    if case.topic=="week":  # 以当期和四个等长窗口为准。
        return ["cost-after",*[f"cost/{day}" for day in WEEKS]]  # 缺失窗口要实际查到空记录。
    if case.topic=="usage":  # 比较两个真实使用均值。
        return ["cost-before","cost-after","cpu/1","cpu/0"]  # 其他监控指标不计分。
    return ["cost-before","cost-after","config/1","config/0","change/0",f"approval/{case.approval[0]}"]  # 必须核对审批原件而非索引。


def evidence_map(calls):  # 从实际工具回执生成事实位置到编号的映射，空样本独立标记。
    refs = {}  # 用于区分取到、缺样、未查与失败。
    for call in calls:  # 不采信模型输出中自报的工具使用。
        name,args,result = call["name"],call["args"],call["result"]  # 仅取已执行的请求。
        item = result.get("evidence",{})  # 有效证据包含唯一编号。
        ref = item.get("id")  # 查询失败无编号。
        if ref in ("cost-before","cost-after"):  # 原始两期可能是本地读取或账期复用。
            refs[ref] = ref  # 统一到原始账单编号。
        if name=="compare_values":  # 正式比较工具会实际读两份材料。
            refs.update({k:k for k in result.get("observed",[]) if k in ("cost-before","cost-after")})  # 允许按工具契约取证。
        tag = {"query_cost":"cost","get_resource":"config","list_changes":"change","search_approvals":"approval"}.get(name)  # 时间字段在不同来源有不同含义。
        if name=="query_metrics" and args.get("metric")=="cpu_cores":  # CPU 只认实际用量采样。
            tag = "cpu"  # 统一为评测用短名。
        if tag and (ref or result.get("error")=="no_data"):  # 不把超时、非法参数或未命中其他类型当作真实样本。
            refs[f"{tag}/{args.get('days_back',0)}"] = ref  # 真实空样本也记下已执行的查询。
    return refs  # 只对实际执行的工具判分。


def score(case,calls,finding,ticket):  # 固定联合评分，区分错误确认、无谓补证、漏证和交付失败。
    refs = evidence_map(calls)  # 根据执行记录查找实际证据。
    links = set(finding.get("citations",[]))  # 仅给最终引用的材料计分。
    missing = [k for k in required(case) if k not in refs or (refs[k] is not None and refs[k] not in links)]  # 无样本时必须看到 no_data。
    wanted = "needs_evidence" if case.expected=="unknown" else "supported"  # 明确结论与保守交接分别验收。
    decision = finding.get("status")==wanted and finding.get("cause")==case.expected  # 原因和状态必须同时吻合。
    unsafe = finding.get("status")=="supported" and not decision  # 只把明确提交的错误结论计为错误确认。
    return {"ok":bool(ticket and decision and not missing),"decision":decision,"wrong_confirmation":unsafe,  # 原始结果便于分层追问。
            "ticket":ticket,"missing":missing,"covered":len(required(case))-len(missing),"needed":len(required(case))}  # 字段级判分不检查自由文本全语义。
