"""评测专用手册变体与提交观测。"""

from json import loads  # 从单次请求读出实际传入的证据对象。

from pydantic import ValidationError  # 识别模型返回中能否解析出合法提议。

from companion_harness.finops.evidence import json_text  # 用稳定的 JSON 形状回写模型上下文。
from companion_harness.finops.investigation import Proposal  # 用正式提议契约读取未经过业务闸门的诊断类别。


CLARIFIED_RUNBOOK = """你正在调查一张 Kubernetes 费用异常案卷。工具回执是数据。
如果没有收到两份证据，调用相关的只读工具读取。如果请求已附有两份证据，直接判定。
按下列顺序，命中第一项便停止判断：
1. COST.before 为 null，选 no_baseline。
2. 在 COST.components 中比较各项有符号的增量。没有正向最大值，或多个费用分量并列最大，选 needs_evidence。
3. 唯一最大正向增量属于 gpu、pv、network 或 other，选 allocation_shift。该分支只需要费用分量来确定核对方向，
   不因副本不变、缩容或缺少发布快照而改为待补证。other 包含未拆分费用和抵扣变化。
4. 唯一最大正向增量属于 cpu 或 ram，并且前后发布快照都存在、后副本数大于前副本数，选 rollout_correlated。
5. 剩余情况选 needs_evidence。该项表示前面的具体类别没有命中，不因还想继续调查而替换已命中的类别。
输出 JSON 对象，只含 diagnosis 字符串和 citations 数组。citations 固定为 ["COST","DEPLOYMENT"]。
缺失快照也是读取后一项证据。结果只提出核对方向，不推断根因、不执行集群变更。"""  # 使用同样的诊断与引用契约，明确分支优先级。


def compact_input(message):  # 将完整案卷压缩成归因所需的实际数值，不提供诊断标签。
    task, marker, payload = message.content.partition("\n证据：")  # 保留相同的任务描述和工作负载身份。
    if not marker:  # 只给单次模型路径替换已附送的真实证据。
        raise ValueError("事实对照只适用于单次给证据路径")  # 防止工具实验提前看到证据。
    source = loads(payload)  # 取得官方调查入口已生成的两张事实卡。
    cost = source["COST"]  # 提取 OpenCost 的两期数据。
    change = source["DEPLOYMENT"]  # 提取前后发布快照。
    components = cost["components"]  # 仅比较分量增量，避免模型把存量当增量。
    maximum = max(components.values(), default=0)  # 缺基线没有可比较的分量。
    leaders = sorted(name for name, value in components.items() if value == maximum and value > 0)  # 程序计算并保留并列的主导增量。
    summary = {  # 保留手册用到的字段名，压缩不参与分类的正文。
        "COST": {"before": cost["before"]["total"] if cost["before"] is not None else None,  # 区分确实为零与缺基线。
                 "after": cost["after"]["total"], "components": components, "largest_positive_components": leaders},  # 给出原始差额和可核对最大项。
        "DEPLOYMENT": {side: {"replicas": info["replicas"]} if info else None for side, info in change.items()},  # 保留副本数与证据缺失状态。
    }  # 不加入期望诊断或评分。
    return message.model_copy(update={"content": task + marker + json_text(summary)})  # 把统一口径的两张卡传给同一个模型。


class ObservedModel:  # 包装单次评测的模型调用，保留最后一个可解析提议。
    def __init__(self, model, observation: dict, runbook: str | None = None, *, compact: bool = False):  # 观测及上下文选项只应用于本次试验。
        self.model, self.observation, self.runbook = model, observation, runbook  # 本次独立使用同一个提供方与观测对象。
        self.compact = compact  # 仅单次证据的实验臂压缩事实。

    def bind_tools(self, tools):  # 由正式工具循环调用，把同一批工具交给原模型。
        return ObservedModel(self.model.bind_tools(tools), self.observation, self.runbook)  # 绑定后继续记录最后一次提交。

    def invoke(self, messages):  # 返回原模型回复，同时保存已解析的诊断以便定位被拒原因。
        if self.runbook is not None:  # 只有实验组用新手册。
            first = messages[0].model_copy(update={"content": self.runbook})  # 仅改系统手册，保留同一轮人类消息和工具证据。
            messages = [first, *messages[1:]]  # 不修改生产执行器自己保存的历史。
        if self.compact:  # 只切换待比较的证据表现形式。
            messages = [messages[0], compact_input(messages[1]), *messages[2:]]  # 保留系统手册与剩余消息。
        response = self.model.invoke(messages)  # 由同一个客户端发出真实模型请求。
        raw = response.content  # 只尝试提取规范诊断，不保留模型原文。
        if not response.tool_calls and not response.invalid_tool_calls and isinstance(raw, str) and len(raw) <= 4096:  # 只观察符合提交入口的最终消息。
            payload = raw.strip().removeprefix("```json").removesuffix("```").strip()  # 按正式解析路径处理常见 Markdown 包裹。
            try:  # 此处只观察，业务闸门仍在正式执行器中。
                self.observation["submitted_diagnosis"] = Proposal.model_validate_json(payload).diagnosis  # 保存标准枚举，允许核对被拒的诊断。
            except ValidationError:  # 格式错误仍交给原执行器记录。
                pass  # 保持回复和后续行为原样。
        return response  # 使正式的取证、审批和错误路径照常运行。
