"""OpenCost 分摊与 Kubernetes 发布快照的输入契约。"""

from datetime import UTC, datetime, timedelta  # 比较两个核算窗口并统一时区。
from decimal import Decimal, ROUND_HALF_UP  # 用十进制计算，避免浮点误差污染金额。
from typing import Annotated, Any, Literal  # 为外部接口字段添加校验，同时保留厂商扩展。

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator  # 定义上传校验与时间约束。


Money = Annotated[Decimal, Field(allow_inf_nan=False, ge=-100_000_000, le=100_000_000)]  # 输入美元金额允许抵扣项。
WorkloadKey = tuple[str, str, str, str]  # 用集群、命名空间、控制器类型和名称定位一项工作负载。
COMPONENTS = ("cpu", "ram", "gpu", "pv", "network")  # 逐项读取可核对的 OpenCost 成本分量。


class Window(BaseModel):  # 保存带时区的起止点，确保两段费用可比较。
    start: AwareDatetime  # OpenCost 窗口起点。
    end: AwareDatetime  # OpenCost 窗口终点。


class Allocation(BaseModel):  # 对应 OpenCost 返回的某个工作负载分摊。
    properties: dict[str, Any] | None = None  # 来源属性可能缺失，例如闲置汇总行。
    window: Window  # 用分摊自身的窗口检测数据缺口。
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    minutes: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    cpuCoreRequestAverage: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    cpuCoreUsageAverage: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    totalCost: Money  # OpenCost 对该工作负载计算出的总费用，单位美元。
    cpuCost: Money = Decimal(0)  # CPU 费用。
    cpuCostAdjustment: Money = Decimal(0)  # CPU 调整额。
    ramCost: Money = Decimal(0)  # 内存费用。
    ramCostAdjustment: Money = Decimal(0)  # 内存调整额。
    gpuCost: Money = Decimal(0)  # GPU 费用。
    gpuCostAdjustment: Money = Decimal(0)  # GPU 调整额。
    pvCost: Money = Decimal(0)  # 持久卷费用。
    pvCostAdjustment: Money = Decimal(0)  # 持久卷调整额。
    networkCost: Money = Decimal(0)  # 网络费用。
    networkCostAdjustment: Money = Decimal(0)  # 网络调整额。


class AllocationResponse(BaseModel):  # 接收一次 OpenCost allocation API 原始响应。
    code: int = Field(default=200, ge=200, le=200)  # 将上游错误响应挡在导入层。
    data: list[dict[str, Allocation]] = Field(min_length=1, max_length=1)  # 只接受单一窗口汇总。


class Deployments(BaseModel):  # 接收 Kubernetes API 或 kubectl 导出的 Deployment 列表。
    apiVersion: Literal["apps/v1", "v1"]  # 接受 DeploymentList 的版本和 kubectl 通用列表版本。
    kind: Literal["DeploymentList", "List"]  # 区分资源 API 与命令行导出的列表。
    items: list[dict[str, Any]] = Field(max_length=5000)  # Kubernetes 对象稍后只保留业务字段。

    @model_validator(mode="after")  # 在读快照前检查程序使用的 Kubernetes 字段形状。
    def objects(self):  # 检查内部对象边界，确保坏文件能得到业务错误。
        if (self.apiVersion, self.kind) not in (("apps/v1", "DeploymentList"), ("v1", "List")):  # 检查表头对应的 Kubernetes 版本。
            raise ValueError("请导出 apps/v1 DeploymentList 或 kubectl 的 v1 List")  # 指出当前支持的两种导出形式。
        for item in self.items:  # 遍历 DeploymentList 包含的原始对象。
            if self.kind == "List" and (item.get("apiVersion"), item.get("kind")) != ("apps/v1", "Deployment"):  # 拒绝把其他类型混入部署快照。
                raise ValueError("kubectl List 只能包含 apps/v1 Deployment")  # 让操作员收窄真实导出范围。
            meta, spec = item.get("metadata"), item.get("spec")  # 读取真实对象的身份和配置。
            if not isinstance(meta, dict) or not isinstance(spec, dict):  # 身份与配置应该是 JSON 对象。
                raise ValueError("Deployment 的 metadata 和 spec 必须是对象")  # 对上传用户反馈缺失的结构。
            if any(meta.get(k) is not None and not isinstance(meta[k], dict) for k in ("labels", "annotations")):  # 只允许 Kubernetes 键值格式。
                raise ValueError("Deployment 的 labels 和 annotations 必须是对象")  # 阻止错误的归属信息。
            template = spec.get("template")  # 资源申请资料来自 Deployment 的模板。
            if template is None:  # 教学和离线回放允许只有副本数的精简快照。
                continue  # 不存在的模板表示没有容器资源明细。
            if not isinstance(template, dict) or not isinstance(template.get("spec"), dict):  # 校验嵌套模板。
                raise ValueError("Deployment 的 template.spec 必须是对象")  # 提示导出字段不完整。
            containers = template["spec"].get("containers")  # 查找即将读取的容器列表。
            if not isinstance(containers, list) or len(containers) > 100:  # 限定每项工作负载证据的体量。
                raise ValueError("Deployment 的 containers 列表格式或数量无效")  # 让用户调整导出范围。
            for container in containers:  # 核对每个容器身份和资源申请的形状。
                if not isinstance(container, dict) or not isinstance(container.get("name"), str):  # 每条记录需有可显示的容器名。
                    raise ValueError("Deployment 容器缺少有效名称")  # 禁止构造错误资源映射。
                resource = container.get("resources") or {}  # 兼容 Kubernetes 容器未声明资源的情况。
                if not isinstance(resource, dict) or not isinstance(resource.get("requests", {}), dict):  # 检查资源请求是键值对象。
                    raise ValueError("Deployment 的 resources.requests 必须是对象")  # 把损坏的资源输入交回导入层。
        return self  # 返回可安全提取发布证据的已校验快照。


class Capture(BaseModel):  # 描述操作员选取的核算窗口与发布快照。
    model_config = ConfigDict(extra="forbid")  # 拒绝拼错的输入字段。
    source_name: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9._-]+$")  # 标记费用数据来源。
    baseline: Window  # 业务用户选择的基线时间段。
    current: Window  # 本次异常发生的时间段。
    snapshot_cluster: str | None = Field(default=None, max_length=120)  # 指明部署快照属于哪个 OpenCost 集群。
    deployments_before: Deployments | None = None  # 变更前的 DeploymentList。
    deployments_after: Deployments | None = None  # 变更后的 DeploymentList。
    min_delta_usd: Money = Field(default=Decimal(5), ge=Decimal("0.000001"))  # 默认抑制小额噪声，实验集群可按微美元下调。
    min_increase_pct: int = Field(default=20, ge=1, le=10000)  # 涨幅阈值按整数百分比配置。

    @model_validator(mode="after")  # 等所有字段通过类型校验，再比对跨字段约束。
    def comparable(self):  # 校验自身的两个核算窗口和快照归属，返回可导入的自身。
        span = self.baseline.end - self.baseline.start  # 得到基线核算长度。
        if not timedelta(minutes=5) <= span <= timedelta(days=31) or self.current.end - self.current.start != span:  # 排除长度错误的对照。
            raise ValueError("费用窗口需等长，范围为 5 分钟至 31 天")  # 告诉操作员怎样修正。
        if self.current.start < self.baseline.end:  # 两个窗口重叠会扰乱对照。
            raise ValueError("当前窗口必须从基线窗口结束后开始")  # 阻止导入重叠数据。
        if (self.deployments_before or self.deployments_after) and not self.snapshot_cluster:  # 禁止跨集群误关联。
            raise ValueError("导入部署快照时须指定 snapshot_cluster")  # 让操作员声明集群归属。
        return self  # 把完成检查的输入交给归因逻辑。


class Intake(Capture):  # 在采集设置上增加需要导入的两段原始响应。
    before: AllocationResponse  # 基线 allocation 原始数据。
    after: AllocationResponse  # 当前 allocation 原始数据。


class CloseRequest(BaseModel):  # 接收处置结果和用于复核的第三期账单。
    model_config = ConfigDict(extra="forbid")  # 防止客户端声称写入金额与操作者。
    revision: int = Field(ge=1, strict=True)  # 操作者看到的交接案卷版本。
    decision: Literal["expected_change", "verified_reduction"]  # 预期增加和已核验费用回落分别登记。
    note: str = Field(min_length=4, max_length=500)  # 保存负责人实际复盘结论。
    window: Window | None = None  # 回落时提供相同时间长度的第三期窗口。
    allocation: AllocationResponse | None = None  # 回落时提供实际 OpenCost 响应。

    @model_validator(mode="after")  # 校验当前结果所需的输入材料。
    def verify_inputs(self):  # 确保回落带有窗口和账单，预期变更只登记文字。
        has_data = self.window is not None or self.allocation is not None  # 检查是否存在任一种费用复核材料。
        if self.decision == "verified_reduction" and (self.window is None or self.allocation is None):  # 回落必须有可机器验证的时段。
            raise ValueError("确认费用回落时需提供后续核算窗口与 OpenCost 响应")  # 引导操作员补齐。
        if self.decision == "expected_change" and has_data:  # 不把上传材料误写进预计变更结论。
            raise ValueError("确认预期变更时只需填写复盘记录")  # 让用户选择合适的关闭方式。
        if len(self.note.strip()) < 4:  # 排除空字符串或占位字符被当作人工复盘。
            raise ValueError("复盘记录至少需要四个有效字符")  # 请操作者补足业务说明。
        return self  # 把完成校验的数据交给业务状态机。


def micros(value: Decimal) -> int:  # 把十进制美元转为整数微美元供持久化和比较。
    return int((value * 1_000_000).to_integral_value(rounding=ROUND_HALF_UP))  # 以百万分之一美元为精度取整。


def utc_key(value: datetime) -> str:  # 把窗口的时间点转为一致的 UTC 字符串，供查询与去重。
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")  # 同一时刻使用相同的查询参数。
