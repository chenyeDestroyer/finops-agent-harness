"""将云账单与发布快照整理为可核对的案卷。"""

from hashlib import sha256  # 给案卷及来源包生成稳定编号。
from json import dumps  # 将证据转换为可哈希和保存的文本。
from typing import Any  # 表示尚未归一化的 Kubernetes 字段。

from .domain import COMPONENTS, AllocationResponse, CloseRequest, Deployments, Intake, Window, WorkloadKey, micros, utc_key  # 复用导入校验和金额单位。


def json_text(value: Any) -> str:  # 把已经归一化的对象序列化，供审核指纹和数据库共用。
    return dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)  # 字段顺序不同仍生成相同文本。


def digest(value: Any) -> str:  # 输出给定证据或身份对象的内容指纹。
    return sha256(json_text(value).encode("utf-8")).hexdigest()  # 比较指纹可发现导入或审核的内容变化。


def fully_metered(item, window: Window) -> bool:
    """OpenCost's requested window can be longer than the measured interval."""
    return (item.window == window and item.start == window.start and item.end == window.end
            and item.minutes is not None and item.minutes * 60 == int((window.end - window.start).total_seconds()))


def allocation_rows(response: AllocationResponse, window: Window, *, details=None) -> dict[WorkloadKey, dict]:  # 读取一个窗口，按工作负载保存金额。
    result = {}  # 存下各工作负载归一化的分摊。
    for label, item in response.data[0].items():  # OpenCost 单窗口响应中的每个键代表一个聚合结果。
        parts = label.split("/")  # 聚合请求按 cluster、namespace、controllerKind、controller 返回斜线键。
        if any(part.split(":")[-1].startswith("__") for part in parts):  # 隔离闲置和未归属费用。
            continue  # 这些条目不参与工作负载的归因。
        if item.window != window:  # 防止拿请求范围不完整的部分数据得出涨幅。
            raise ValueError(f"分摊条目 {label} 的时间与核算窗口不一致")  # 告知本次导入范围有误。
        props = item.properties or {}  # 有的 OpenCost 版本在某些聚合方式下省略属性。
        if len(parts) != 4 or any(not part or len(part) > 160 for part in parts):  # 检查调用方使用同一聚合维度。
            raise ValueError("OpenCost 聚合必须为 cluster,namespace,controllerKind,controller")  # 拒绝无法精确分配工作负载的导出。
        cluster, namespace, kind, raw_name = parts  # 取出四个聚合维度。
        name = raw_name.removeprefix(kind.lower() + ":").removeprefix(kind + ":")  # 兼容 OpenCost 实测的 deployment:名称 键格式。
        declared = (props.get("cluster"), props.get("namespace"), props.get("controllerKind"), props.get("controller"))  # 读取响应附带身份。
        if not name or any(value and (not isinstance(value, str) or value.lower() != part.lower())  # 身份有冲突时停止关联。
                           for value, part in zip(declared, (cluster, namespace, kind, name), strict=True)):  # 对照归一化身份。
            raise ValueError("OpenCost 聚合键与工作负载属性冲突")  # 阻止将费用归给错误对象。
        key = (cluster, namespace, kind.lower(), name)  # 使用可直接匹配 Deployment 的身份。
        if key in result:  # 归一化后同一服务只能出现一次。
            raise ValueError("重复的 OpenCost 工作负载键")  # 避免覆盖或重复累加费用。
        components = {name: micros(getattr(item, f"{name}Cost") + getattr(item, f"{name}CostAdjustment")) for name in COMPONENTS}  # 保留五类成本。
        total = micros(item.totalCost)  # 保存源系统提供的费用总量。
        components["other"] = total - sum(components.values())  # 让各费用分量相加与总量吻合。
        if details is not None:
            details[key] = item
        result[key] = {"total": total, "components": components}  # 案卷里统一使用整数微美元。
    return result  # 交给两期账单的差值计算。


def deployment_rows(source: Deployments | None) -> dict:  # 从一个发布快照提取工作负载配置与负责人。
    result = {}  # 按命名空间和 Deployment 名称记录发布信息。
    for item in source.items if source else []:  # 允许操作员稍后补充无快照的案卷。
        meta, spec = item.get("metadata") or {}, item.get("spec") or {}  # Kubernetes 将对象标识与配置分开。
        name, namespace = meta.get("name"), meta.get("namespace")  # 取业务关联键。
        if not isinstance(name, str) or not isinstance(namespace, str):  # 空身份无法与 OpenCost 匹配。
            raise ValueError("Deployment 缺少名称或命名空间")  # 避免把快照归到其他业务。
        if (namespace, name) in result:  # 快照应是同一时点的唯一对象集合。
            raise ValueError("Deployment 快照包含重复工作负载")  # 拒绝任意覆盖重复条目。
        containers = ((spec.get("template") or {}).get("spec") or {}).get("containers") or []  # 获取 Pod 模板内的容器配置。
        requests = {c["name"]: (c.get("resources") or {}).get("requests", {}) for c in containers}  # 保留各容器声明的资源请求。
        labels, annotations = meta.get("labels") or {}, meta.get("annotations") or {}  # 读取属主与发布版本标记。
        owner = labels.get("finops.owner") or annotations.get("finops.owner")  # 属主由团队通过 Kubernetes 元数据配置。
        replicas = spec.get("replicas", 1)  # 读取期望副本数，Kubernetes 默认一个。
        revision = annotations.get("deployment.kubernetes.io/revision")  # 发布修订号用于展示变更线索。
        if type(replicas) is not int or replicas < 0 or owner is not None and not isinstance(owner, str):  # 限制进入规则的字段类型。
            raise ValueError("Deployment 的副本数或属主标签无效")  # 将损坏快照交回导入方修复。
        result[namespace, name] = {"replicas": replicas, "requests": requests, "owner": owner, "revision": revision}  # 保存可回放的配置事实。
    return result  # 返回工作负载身份到发布信息的映射。


def passes_threshold(previous, current, minimum, percent):
    amount = current["total"] - (previous["total"] if previous else 0)
    if amount < micros(minimum):
        return False
    return not previous or previous["total"] <= 0 or amount * 100 >= previous["total"] * percent


def scan(intake: Intake, mode: str) -> list[dict]:  # 找出超过阈值的正向费用变化与没有历史的新增支出。
    before = allocation_rows(intake.before, intake.baseline)  # 计算基线各服务的可核对成本。
    after = allocation_rows(intake.after, intake.current)  # 计算当前各服务的可核对成本。
    prior_deployments = deployment_rows(intake.deployments_before)  # 保存补充材料中的旧发布配置。
    next_deployments = deployment_rows(intake.deployments_after)  # 保存补充材料中的新发布配置。
    cases = []  # 收集需要调查的工作负载。
    for key, current in after.items():  # 将成本上涨定义为当前仍发生费用的对象。
        previous = before.get(key)  # 基线缺行时保留未知状态。
        delta = current["total"] - previous["total"] if previous else None  # 仅在两期均有记录时计算差额。
        if not passes_threshold(previous, current, intake.min_delta_usd, intake.min_increase_pct):
            continue
        cluster, namespace, kind, name = key  # 展开身份，限定发布快照的关联范围。
        matchable = cluster == intake.snapshot_cluster and kind == "deployment"  # 当前只对 Deployment 提供发布归因。
        windows = [intake.baseline.model_dump(mode="json"), intake.current.model_dump(mode="json")]  # 保存原始时间范围。
        identity = [mode, intake.source_name, key, *(utc_key(t) for w in (intake.baseline, intake.current) for t in (w.start, w.end))]  # 用业务自然键识别重复导入。
        cost_deltas = {k: current["components"][k] - previous["components"][k] for k in current["components"]} if previous else {}  # 算出各项费用贡献。
        cases.append({  # 将前后期原始归一化证据写进同一案卷。
            "id": digest(identity)[:24], "mode": mode, "source": intake.source_name, "key": list(key), "windows": windows,  # 案卷来源与身份。
            "cost": {"before": previous, "after": current, "delta": delta, "components": cost_deltas},  # 用两个窗口支持分量归因。
            "change": {"before": prior_deployments.get((namespace, name)) if matchable else None,  # 仅在集群与控制器匹配时接入前快照。
                       "after": next_deployments.get((namespace, name)) if matchable else None},  # 保存后快照，供调查和界面查看。
        })  # 完成当前工作负载的证据案卷。
    return sorted(cases, key=lambda row: (-(row["cost"]["delta"] or row["cost"]["after"]["total"]), row["id"]))  # 按出现的变化金额排序。


def followup(case: dict, request: CloseRequest) -> dict | None:  # 用第三段账单验证同一工作负载实际费用低于异常时段。
    if request.decision == "expected_change":  # 操作者认为成本增量来自有计划的工作。
        return None  # 此类关闭只登记人工解释。
    current = Window.model_validate(case["windows"][1])  # 读取案卷中已封存的异常费用窗口。
    window = request.window  # 复盘时用户上传的、严格晚于原窗口的核算范围。
    if window.start < current.end or window.end - window.start != current.end - current.start:  # 保证复盘和异常时段可比较。
        raise ValueError("复盘窗口要晚于异常窗口且长度相同")  # 阻止用短窗口产生虚假回落。
    key, details = tuple(case["key"]), {}
    latest = allocation_rows(request.allocation, window, details=details).get(key)
    if latest and not fully_metered(details[key], window):
        raise ValueError("后续账期实际计量不完整，请核对 OpenCost 的 start、end 和 minutes")  # 重新核对同集群、命名空间、类型与服务名。
    if latest is None:  # 没有数据不意味着没有花费。
        raise ValueError("后续分摊没有覆盖此工作负载")  # 要求提供可核对的真实行。
    reduction = case["cost"]["after"]["total"] - latest["total"]  # 算出和异常期相比的美元差值。
    if reduction <= 0:  # 费用未下降时不能声称异常已经处置。
        raise ValueError("后续费用尚未低于异常窗口")  # 业务队列中的案卷需要继续跟进。
    return {"window": window.model_dump(mode="json"), "allocation": latest, "reduction_micros": reduction}  # 保存实际回落证据。
