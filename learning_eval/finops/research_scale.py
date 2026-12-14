"""验证万级历史分页以及后台调查的并发上限。"""

import json  # 输出可复核的验收数据。
from pathlib import Path  # 定位统一评测目录。
from statistics import quantiles  # 计算请求延迟的第 95 百分位。
from tempfile import TemporaryDirectory  # 将量测库与真实台账隔离。
from threading import Lock  # 并发模型调用共享计数。
from time import perf_counter, sleep  # 记录业务吞吐和模拟模型等待。

from fastapi.testclient import TestClient  # 用正式路由验证查找和入队。

from companion_harness.finops.api import create_app  # 启动工作台真实调度器。
from companion_harness.finops.domain import Intake  # 生成与正式扫描兼容的输入。
from companion_harness.finops.evidence import scan  # 从标准费用与部署输入生成案卷。
from companion_harness.finops.store import CaseStore  # 在隔离库中读取落盘终态。
from .benchmark import make_bundle  # 复用评测账单工厂。
from .test_research import BASE, ScriptedModel  # 复用可预期的真实工具循环输入。


CASES = 10_000  # 分页实验的合成历史规模。
JOBS = 60  # 入队数量大于后台可用并发数。
WORKERS = 20  # 两批作业共享的服务级上限。
PORT = 8622  # TestClient 使用工作台的本地访问约束。
OUTPUT = Path(__file__).parents[1] / "reports" / "finops-research-scale.json"  # 保存可比较的量测结果。


class TimedModel(ScriptedModel):  # 保持真实工具调用流程，避免真实供应商限流影响实验。
    def __init__(self):  # 设置线程安全的并发统计。
        self.lock = Lock()  # 只在更新计数时持锁。
        self.active = self.peak = self.calls = 0  # 分别记录当前、峰值和累计模型调用。

    def invoke(self, messages):  # 人为增加模型等待，便于观察重叠的任务。
        with self.lock:  # 序列化更新计数。
            self.active += 1  # 加入一条进行中的模型请求。
            self.calls += 1  # 计入实际模拟调用总量。
            self.peak = max(self.peak, self.active)  # 保存最高同时调用数。
        try:  # 即使模拟调用失败也归还计数。
            sleep(0.25)  # 为每次模型调用模拟固定外部延迟。
            return super().invoke(messages)  # 让相同运行时执行两次读取和提交。
        finally:  # 调用完成后回收活跃名额。
            with self.lock:  # 防止其他工作者同时修改计数。
                self.active -= 1  # 当前调用已退出。


def query_pages(client: TestClient, filters: dict, expected: set[str]) -> dict:  # 验证正式查询遍历精确的记录集合。
    cursor = None  # 第一页从头开始。
    ids, latencies = [], []  # 收集案卷身份和每页耗时。
    while True:  # 每次只查询最多 100 个摘要。
        params = {**filters, "limit": 100, "after": cursor or ""}  # 沿后端提供的游标翻页。
        start = perf_counter()  # 本地请求计时包括路由及序列化。
        response = client.get("/api/case-search", params=params)  # 使用工作台正式入口。
        latencies.append((perf_counter() - start) * 1000)  # 毫秒口径便于阅读。
        response.raise_for_status()  # 先验证 HTTP 成功。
        page = response.json()  # 读取实际响应。
        ids.extend(item["id"] for item in page["items"])  # 收集分页后的真实 ID。
        cursor = page["next"]  # 记录后端生成的后续位置。
        if cursor is None:  # 到达最后一页时停止。
            break  # 返回本轮查询结果。
        assert len(ids) <= len(expected), "分页多返回了案卷或游标未推进"  # 回归失败时避免无限循环。
    assert len(ids) == len(expected) and set(ids) == expected  # 同时检查漏查、串案及重复。
    return {"count": len(ids), "pages": len(latencies), "p95_ms": round(quantiles(latencies, n=20)[18], 2)}  # 返回观察值，不承诺线上延迟。


def main():  # 建立合成规模数据并从 API 执行验收。
    base, = scan(Intake.model_validate(make_bundle(BASE)), "export")  # 确保每条案卷形状与正式流程一致。
    target = {"cluster": "scale-a", "namespace": "ns-0", "workload": "worker-0", "state": "queued"}  # 组合筛选中的目标范围。
    snapshots = [{**base, "id": f"{i:024x}",  # 确定案卷身份，符合游标参数长度。
                  "key": [f"scale-{'ab'[i % 2]}", f"ns-{i % 5}", "deployment", f"worker-{i % 4}"]}  # 混合多个范围和服务。
                 for i in range(CASES)]  # 生成大于单页的合成历史。
    all_ids = {row["id"] for row in snapshots}  # 评价全量分页是否漏查。
    target_ids = {row["id"] for row in snapshots if [row["key"][i] for i in (0, 1, 3)] == list(target.values())[:3]}  # 用独立快照算出目标集合。
    with TemporaryDirectory() as folder:  # 保留最终 JSON，临时压力库自动清理。
        store = CaseStore(Path(folder) / "scale.sqlite3")  # 使用真实 SQLite 业务存储。
        store.import_cases(snapshots)  # 通过现有批量落盘逻辑准备测试数据。
        model = TimedModel()  # 批处理只使用带统计的模拟模型。
        app = create_app(store, PORT, model=model, workers=WORKERS)  # 启动真实限制和持久化逻辑。
        with TestClient(app, base_url=f"http://127.0.0.1:{PORT}", client=("127.0.0.1", 5000)) as client:  # 使用本地正式会话校验。
            client.get("/").raise_for_status()  # 建立写入所需 Cookie。
            full = query_pages(client, {}, all_ids)  # 查询万级数据的全部分页。
            filtered = query_pages(client, target, target_ids)  # 检查索引范围内的全部命中。
            jobs = [{"case_id": case_id, "revision": 1, "question": "核对两期账单并列出需要补查的材料。"}  # 每个作业引用独立案卷。
                    for case_id in sorted(all_ids)[:JOBS]]  # 选择可复现的待处理集合。
            begin = perf_counter()  # 计算从入队开始到全部完成的本地用时。
            run_ids = []  # 保存真实路由返回的 ID。
            for start in range(0, JOBS, 50):  # 遵循一次请求最多接收 50 项的约束。
                response = client.post("/api/research-batch", headers={"X-FinOps-Request": "1"}, json={"items": jobs[start:start + 50]})  # 用正式批量入口。
                assert response.status_code == 202, response.text  # 核对接收回执。
                run_ids.extend(row["run_id"] for row in response.json()["items"])  # 通过回执查找终态。
            assert len(set(run_ids)) == JOBS  # 多案的作业身份独立。
            pending = set(run_ids)  # 跟随每个后台作业的状态。
            while pending and perf_counter() - begin < 45:  # 本地测试设定有限等待时间。
                for run_id in list(pending):  # 不再查询已完成作业。
                    status = client.get(f"/api/research/{run_id}").json()  # 读取真实状态路由。
                    assert status["status"] in {"queued", "running", "done"}, status  # 立即暴露错误作业。
                    if status["status"] == "done":  # 正常保存了模型的审核提议。
                        pending.remove(run_id)  # 继续检查其它作业。
                if pending:  # 节制轮询开销。
                    sleep(0.1)  # 让后台任务继续运行。
            assert not pending and model.calls == JOBS * 2  # 所有模拟作业都从取证到提交。
            assert 1 < model.peak <= WORKERS  # 验证观察到并发且受上限约束。
            assert all(store.detail(job["case_id"])["state"] == "review" for job in jobs)  # 验收可回读的业务状态。
            elapsed = round(perf_counter() - begin, 2)  # 不包含库初始化和历史分页。
    report = {"source": "synthetic", "model": "scripted", "all": full, "filtered": filtered, "filter": target,  # 分开记录查询与后台工况。
              "jobs": {"submitted": JOBS, "finished": JOBS, "worker_limit": WORKERS, "peak_model_calls": model.peak,  # 汇报实际模拟并发。
                       "model_calls": model.calls, "fixed_model_wait_ms": 250, "elapsed_seconds": elapsed}}  # 标明延迟条件。
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)  # 创建统一报告目录。
    OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")  # 保存验收数据。
    print(json.dumps(report, ensure_ascii=False))  # 使自动执行器能记录当前结果。


if __name__ == "__main__":  # 支持用模块方式独立运行验收。
    main()  # 执行查询与后台并发测试。
