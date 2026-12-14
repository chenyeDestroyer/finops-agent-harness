"""通过正式 FastAPI 与 SQLite 路径验证调查、恢复、人工审批。"""

from concurrent.futures import ThreadPoolExecutor  # 用多线程复现并行审批。
from pathlib import Path  # 在隔离目录中重新打开业务数据库。
from tempfile import TemporaryDirectory  # 创建可丢弃的测试数据库。
import unittest  # 运行确定性回归测试。

from fastapi.testclient import TestClient  # 调用浏览器使用的 FastAPI 接口。
from langchain_core.messages import AIMessage  # 模拟模型在工具阶段可能返回的数据。

from companion_harness.finops.api import create_app, execute_investigation  # 走正式项目入口和执行器。
from companion_harness.finops.domain import Intake  # 验证测试数据使用同一合同。
from companion_harness.finops.evidence import scan  # 从 OpenCost 和发布格式得到待办案卷。
from companion_harness.finops.store import CaseStore, Conflict, LEASE_SECONDS  # 运行持久化隔离与恢复。
from .benchmark import make_bundle  # 复用评测的外部证据形状。


BASE = {"id": "traffic-router", "before": [22, 8, 0, 0, 0, 0], "after": [56, 12, 0, 0, 0, 0], "replicas_before": 1, "replicas_after": 3}  # 固定覆盖副本扩张。
HEADER = {"X-FinOps-Request": "1"}  # 保留现有客户端约定的跨站请求标记。


class SpoofedModel:  # 生成没有执行读工具就伪造引用的模型结果。
    def bind_tools(self, _tools):  # 用假对象承接正式工具绑定。
        return self  # 将假模型的 invoke 装入工具循环。

    def invoke(self, _messages):  # 在被测工具循环里提交格式正确但无证据的提议。
        return AIMessage(content='{"diagnosis":"rollout_correlated","citations":["COST","DEPLOYMENT"]}')  # 预期必须阻止假引用进入审核。


class StalledModel(SpoofedModel):  # 模拟尝试通过受限参数寻找其他集群的模型。
    def invoke(self, _messages):  # 返回携带越权参数的调用。
        return AIMessage(content="", tool_calls=[{"name": "read_cost", "args": {"cluster": "foreign"}, "id": "fake1"}])  # 当前只读工具要求零参数。


class FinOpsWorkflow(unittest.TestCase):  # 验证工作台的完整、异常和并发业务路径。
    def setUp(self):  # 建立全新数据库、冻结测试时间及带同源会话的浏览器。
        temp = TemporaryDirectory()  # 每个用例获得自己的数据文件。
        self.addCleanup(temp.cleanup)  # 用例结束时清理隔离目录。
        self.path = Path(temp.name) / "test.sqlite3"  # 与项目数据分离。
        self.now = 1000.0  # 以可推进的本地时钟模拟重启。
        self.store = CaseStore(self.path, clock=lambda: self.now)  # 连接正式持久化代码。
        self.client = TestClient(create_app(self.store, 8620), base_url="http://127.0.0.1:8620", client=("127.0.0.1", 5000))  # 模拟浏览器连接。
        self.addCleanup(self.client.close)  # 释放 ASGI 客户端。
        self.assertEqual(self.client.get("/api/cases").status_code, 403)  # 尚未访问首页时阻止读取业务资料。
        self.assertEqual(self.client.get("/").status_code, 200)  # 加载首页建立会话。

    def post(self, path, body):  # 带真实请求标记和会话提交接口数据。
        return self.client.post(path, headers=HEADER, json=body)  # 让测试遵守工作台同个安全边界。

    def test_browser_api_approval_and_reopen(self):  # 一张处置单重启后仍可下载并具备幂等语义。
        data = make_bundle(BASE)  # 导入费用和发布两类证据。
        response = self.post("/api/import", data)  # 通过业务入口扫描。
        self.assertEqual(response.status_code, 200, response.text)  # 确认导入成功。
        case_id, = response.json()["cases"]  # 取得唯一案卷编号。
        self.assertEqual(self.post("/api/import", data).json()["cases"], [case_id])  # 重复导入返回同一编号。
        path = f"/api/cases/{case_id}"  # 形成后续标准业务路径。
        self.assertEqual(self.client.get(path + "/handoff").status_code, 404)  # 审批前不存在交付物。
        result = self.post(path + "/investigate", {"revision": 1}).json()  # 在后端执行真实调查并读取轨迹。
        self.assertEqual(result["proposal"]["diagnosis"], "rollout_correlated")  # 核查已保存的诊断。
        self.assertEqual(result["cost"]["delta"], 38_000_000)  # 核对与模型无关的定点金额。
        self.assertEqual(self.post(path + "/approve", {"revision": result["revision"], "proposal_digest": "0" * 64}).status_code, 409)  # 阻止不同的内容指纹。
        approval = {"revision": result["revision"], "proposal_digest": result["proposal_digest"]}  # 绑定用户读到的提议。
        first = self.post(path + "/approve", approval).json()  # 生成真实持久化的处置单。
        self.assertEqual(first, self.post(path + "/approve", approval).json())  # 重试交回原票据。
        reopened = CaseStore(self.path)  # 模拟程序完全关闭后重新打开数据库。
        self.assertEqual(reopened.detail(case_id)["handoff"], first)  # 记录仍然完整且唯一。
        self.assertEqual(self.client.get(path + "/handoff").json(), first)  # 浏览器下载的单据与审批一样。

    def test_supplement_invalidates_review(self):  # 缺少快照时能补证，并拒绝旧审核。
        full = make_bundle(BASE)  # 准备最终能够获得的资料包。
        partial = {k: v for k, v in full.items() if not k.startswith("deployments_")}  # 首次只有沿用的账单。
        case_id, = self.post("/api/import", partial).json()["cases"]  # 建立缺少发布快照的案卷。
        old = execute_investigation(self.store, case_id, 1)  # 获得待补证提议。
        self.assertEqual(old["proposal"]["diagnosis"], "needs_evidence")  # 核对材料缺失会降级。
        self.assertEqual(self.post("/api/import", full).json()["cases"], [case_id])  # 新资料进入同一案卷。
        current = self.store.detail(case_id)  # 加载补证后的版本。
        self.assertEqual(current["state"], "queued")  # 旧审核已取消，进入可重查状态。
        with self.assertRaises(Conflict):  # 检查审批服务真正拒绝之前的旧版本。
            self.store.approve(case_id, old["revision"], old["proposal_digest"], "tester")  # 尝试二次提交。
        result = execute_investigation(self.store, case_id, current["revision"])  # 在补充证据后再次调查。
        self.assertEqual(result["proposal"]["diagnosis"], "rollout_correlated")  # 得到有据可追的更具体结论。

    def test_interrupted_run_recovers_with_fencing(self):  # 模拟运行中断、租约过期与旧执行者晚提交。
        rows = scan(Intake.model_validate(make_bundle(BASE)), "export")  # 使用同一扫描程序建立案卷。
        case_id, = self.store.import_cases(rows)  # 为测试持久化案卷。
        _, token = self.store.claim(case_id, 1, "rules")  # 模拟被中断的工作者开始运行。
        self.store.trace(case_id, token, "tool_read", {"source_id": "COST"})  # 先写入一条持久化取证回执。
        new_process = CaseStore(self.path, clock=lambda: self.now)  # 重新实例化存储模拟再次启动。
        with self.assertRaises(Conflict):  # 租约有效时拒绝领取。
            new_process.claim(case_id, 2, "rules")  # 使用合法但仍被占用的案卷版本。
        self.now += LEASE_SECONDS + 1  # 推进时钟到恢复边界后。
        self.assertTrue(new_process.detail(case_id)["recoverable"])  # 页面能够识别恢复机会。
        result = execute_investigation(new_process, case_id, 2)  # 接管并完成调查。
        self.assertIn("run_recovered", [event["kind"] for event in result["events"]])  # 核对旧轨迹未被删除。
        with self.assertRaises(Conflict):  # 验证旧工作者的结果无法覆盖新状态。
            self.store.finish(case_id, token, None, "obsolete")  # 模拟网络延迟导致的晚返回。

    def test_concurrent_approve_has_one_receipt(self):  # 复现两个审核请求同时抵达。
        case_id, = self.store.import_cases(scan(Intake.model_validate(make_bundle(BASE)), "export"))  # 导入真实业务形状数据。
        record = execute_investigation(self.store, case_id, 1)  # 获得相同的待审核提议。
        with ThreadPoolExecutor(max_workers=2) as pool:  # 创建两个并行审核执行者。
            results = list(pool.map(lambda _: self.store.approve(case_id, record["revision"], record["proposal_digest"], "tester"), range(2)))  # 同时确认同一内容。
        self.assertEqual(results[0], results[1])  # 两次调用读取相同交接结果。
        approvals = [event for event in self.store.detail(case_id)["events"] if event["kind"] == "handoff_approved"]  # 检查实际数据库轨迹。
        self.assertEqual(len(approvals), 1)  # 只允许一个生效的审批动作。

    def test_followup_requires_comparable_lower_spend(self):  # 核对实际费用回落后的关闭动作。
        source = make_bundle(BASE)  # 原案卷基线 30 美元，异常期 68 美元。
        case_id, = self.post("/api/import", source).json()["cases"]  # 从 HTTP 入口建立案卷。
        record = execute_investigation(self.store, case_id, 1)  # 执行调查并保存提议。
        self.store.approve(case_id, record["revision"], record["proposal_digest"], "tester")  # 先通过人工审批。
        revision = self.store.detail(case_id)["revision"]  # 取得处置后可操作的最新版本。
        window = {"start": "2026-11-20T00:00:00Z", "end": "2026-11-21T00:00:00Z"}  # 第三段与前两段长度相等。
        key, = source["after"]["data"][0]  # 对照一模一样的集群和目标工作负载。
        row = {**source["before"]["data"][0][key], "window": window, **window, "minutes": 1440}  # 模拟回落到 30 美元。
        path = f"/api/cases/{case_id}/resolve"  # 使用正式关闭接口。
        close = {"revision": revision, "decision": "verified_reduction", "note": "服务团队回滚副本并确认费用回落。", "window": window,  # 保存人工说明。
                 "allocation": {"code": 200, "data": [{key: row}]}}  # 保存原始 OpenCost 形状。
        invalid = {**close, "allocation": {"code": 200, "data": [{key: {**row, "totalCost": 100}}]}}  # 模拟滞后数据证明费用还在增长。
        self.assertEqual(self.post(path, invalid).status_code, 400)  # 不能宣称费用已经回落。
        partial = {**close, "allocation": {"data": [{key: {**row, "minutes": 1}}]}}
        self.assertEqual(self.post(path, partial).status_code, 400)
        result = self.post(path, close).json()  # 用该工作负载真实可比的费用证明关闭。
        self.assertEqual(result["verification"]["reduction_micros"], 38_000_000)  # 由后端算出 38 美元。
        self.assertEqual(result, self.post(path, close).json())  # 重试返回已有的结案收据。
        self.assertEqual(CaseStore(self.path).detail(case_id)["state"], "closed")  # 重启后案卷仍已关闭。

    def test_model_without_real_sources_or_scope_is_blocked(self):  # 保证模型输出不能绕过来源与工具权限控制。
        case_id, = self.store.import_cases(scan(Intake.model_validate(make_bundle(BASE)), "export"))  # 创建合法业务案卷。
        for model in (SpoofedModel(), StalledModel()):  # 覆盖假引用和越权工具参数两个错误。
            result = execute_investigation(self.store, case_id, self.store.detail(case_id)["revision"], model)  # 沿实际模型路径验证。
            self.assertEqual(result["state"], "failed")  # 错误的诊断不能进入待审核状态。
            self.assertIsNone(result["proposal"])  # 没有可让用户误批的内容。
            self.assertIsNone(result["handoff"])  # 审计链中也没有业务副作用。

    def test_import_comparison_and_csrf(self):  # 拒绝错误时间窗、损坏格式和跨站调用。
        data = make_bundle(BASE)  # 从可导入包开始构造错误输入。
        data["after"]["data"][0][next(iter(data["after"]["data"][0]))]["window"] = data["baseline"]  # 模拟标签指向错误时间范围。
        self.assertEqual(self.post("/api/import", data).status_code, 400)  # 防止错误期间导致误报。
        self.assertEqual(self.client.post("/api/sample", json={}).status_code, 403)  # 缺少项目写入标记时请求被拒绝。
        self.assertEqual(self.client.post("/api/sample", json={}, headers={**HEADER, "Origin": "https://outside.example"}).status_code, 403)  # 阻止跨站写入。

    def test_native_kubectl_list(self):  # 回归在实测集群发现的 kubectl 通用 List 响应。
        data = make_bundle(BASE)  # 准备包含两份调用前后快照的合法账单。
        for side in ("before", "after"):  # 分别按 kubectl JSON 形状封装。
            items = data["deployments_" + side]["items"]  # 读取前后工作负载对象。
            data["deployments_" + side] = {"apiVersion": "v1", "kind": "List",  # kubectl 默认生成 v1 List。
                "items": [{**row, "apiVersion": "apps/v1", "kind": "Deployment"} for row in items]}  # 每项带有真正的 Kubernetes 资源类型。
        response = self.post("/api/import", data)  # 使用正式 HTTP 入口导入原生结构。
        self.assertEqual(response.status_code, 200, response.text)  # 防止未来升级恢复到只接收 DeploymentList。
        case_id, = response.json()["cases"]  # 获取单个候选案卷。
        self.assertEqual(self.store.detail(case_id)["change"]["after"]["replicas"], 3)  # 发布快照能跨 OpenCost 的控制器前缀正确匹配。
        data["deployments_after"]["items"][0]["kind"] = "StatefulSet"  # 构造 List 混入错误资源类型。
        self.assertEqual(self.post("/api/import", data).status_code, 422)  # 防止错误归因。


if __name__ == "__main__":  # 支持直接运行该测试模块。
    unittest.main()  # 执行固定回归用例。
