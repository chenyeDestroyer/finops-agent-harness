"""验证取证边界与真实子进程退出后的检查点恢复。"""

import json  # 读取实际发送给模型的本轮上下文。
import multiprocessing  # 在隔离子进程停止工作者。
import os  # 使用明确退出码触发不执行清理的故障。
from pathlib import Path  # 创建隔离测试数据库。
from tempfile import TemporaryDirectory  # 清理测试数据而不触碰已有案卷。
import unittest  # 提供统一测试入口。

from langchain_core.messages import AIMessage  # 用脚本模拟模型选择，控制每步可复核。

from companion_harness.finops.domain import Intake  # 输入按正式业务契约解析。
from companion_harness.finops.evidence import scan  # 用默认阈值生成本地测试案卷。
from companion_harness.finops.research_jobs import ResearchQueue  # 演示排队、领取和恢复。
from companion_harness.finops.research_runtime import CONTEXT_BYTES, context_for, execute_job  # 测试真实运行及上下文预算。
from companion_harness.finops.research_sources import Record, source_tools  # 检查证据 ACL 和数值比较。
from companion_harness.finops.store import CaseStore, Conflict  # 重新打开数据库验证业务结果。
from .benchmark import make_bundle  # 使用已有 OpenCost 合成输入工厂。


REPORTS = Path(__file__).parents[1] / "reports"  # 恢复轨迹按项目目录输出。
BASE = {"id":"recovery","before":[50,10,0,0,0,0],"after":[70,10,0,0,0,0],"replicas_before":3,"replicas_after":3}  # 创建有前后费用的案卷。


class ScriptedModel:  # 验证确定性流程的模拟模型，正式评测另用真实提供方。
    def bind_tools(self,_tools):  # 对齐工作台模型的绑定接口。
        return self  # 把给定测试脚本交回执行循环。

    def invoke(self,messages):  # 按用户可见上下文决定发送工具请求或终稿。
        frame = json.loads(messages[-1].content)  # 从真实提交内容读取已经获得的引用。
        if not frame["observed_ids"]:  # 首次计划依次读取前后两期费用。
            return AIMessage(content="",tool_calls=[{"name":"read_evidence","args":{"evidence_id":f"cost-{side}"},"id":f"cost-{side}"}  # 固定编号可验证完成和剩余动作。
                                                    for side in ("before","after")])  # 同一个模型回复发出两次工具调用。
        assert frame["observed_ids"] == ["cost-after","cost-before"]  # 恢复后模型必须收到已完成两步的证据。
        return AIMessage(content=json.dumps({"status":"needs_evidence","cause":"unknown","summary":"已核对两期费用，缺少使用量与分摊证据。",  # 模拟保守交接。
                                             "next_action":"请提供同期用量和价格记录。","citations":frame["observed_ids"]},ensure_ascii=False))  # 引用实际已读条目。


def crash_after_receipt(path: str):  # 子进程在第一条工具回执写入后直接退出。
    queue = ResearchQueue(CaseStore(Path(path),clock=lambda:1000),lease_seconds=1)  # 固定时间点用于租约模拟。
    task = queue.take(1)  # 由真实事务领取作业。

    def stop_after_one():  # 每个持久化边界检查退出条件。
        if len(task["checkpoint"]["receipts"])==1:  # 第一条回执已通过实际 SQLite 提交。
            os._exit(73)  # 模拟进程异常终止且跳过清理。
        return False  # 继续运行直到故障点。

    execute_job(queue,task,ScriptedModel(),stop_after_one)  # 运行同一个正式 Agent 执行器。


class ResearchWorkflow(unittest.TestCase):  # 验证可恢复运行和有界证据。
    def test_hard_exit_resumes_remaining_call(self):  # 第一个工具读完后停止子进程，再在父进程重新打开数据库。
        with TemporaryDirectory() as folder:  # 保持重启测试隔离。
            path = Path(folder) / "run.sqlite3"  # 子进程共享这个数据库文件。
            store = CaseStore(path,clock=lambda:1000)  # 建立已持久化案卷。
            queue = ResearchQueue(store,lease_seconds=1)  # 固定短租约，父进程用明确时钟跨过它。
            case_id, = store.import_cases(scan(Intake.model_validate(make_bundle(BASE)),"export"))  # 写入实测格式的合成数据。
            run = queue.enqueue(case_id,1,"请判断这两期资料能支持什么方向。")  # 入队后可在进程间领取。
            self.assertEqual(queue.enqueue(case_id,1,"请判断这两期资料能支持什么方向。"), run)  # 相同版本和任务重复提交只产生一个作业。
            proc = multiprocessing.get_context("spawn").Process(target=crash_after_receipt,args=(str(path),))  # 创建真正独立的解释器。
            proc.start()  # 运行实际取证直到异常退出。
            proc.join(20)  # 给本机进程启动和一个模型模拟动作留时间。
            if proc.is_alive():  # 超时情况明确终止这个测试子进程。
                proc.terminate()  # 避免失败测试遗留进程。
                proc.join()  # 回收操作系统句柄。
            self.assertEqual(proc.exitcode,73)  # 确认退出原因是注入的硬中断。
            self.assertIsNone(queue.take(1))  # 租约有效时保护原领取权。
            recovered = ResearchQueue(CaseStore(path,clock=lambda:1002),lease_seconds=1)  # 使用新存储对象跨过旧租约。
            task = recovered.take(1)  # 存储层加载中断前的待执行计划。
            self.assertEqual([c["call_id"] for c in task["checkpoint"]["pending"]],["cost-after"])  # 只保留第二条工具。
            saved = task["token"]  # 记录新执行令牌。
            with self.assertRaises(Conflict):  # 验证旧令牌不能写进度。
                recovered.save({**task,"token":"stale"},"research_tool",{})  # 模拟失去租约的旧执行者。
            self.assertEqual(task["token"],saved)  # 失败写入未更改新执行者。
            execute_job(recovered,task,ScriptedModel())  # 新执行者仅运行剩余工具与最终提交。
            result = recovered.store.detail(case_id)  # 从实际数据库读取终态。
            self.assertEqual(result["state"],"review")  # 调查已可以走人工流程。
            events = result["events"]  # 查找实际工具轨迹。
            calls = [e["payload"]["call_id"] for e in events if e["kind"]=="research_tool"]  # 比较执行的真实编号。
            self.assertEqual(calls,["cost-before","cost-after"])  # 已成功的读取从未重新执行。
            self.assertEqual([e["payload"]["completed_calls"] for e in events if e["kind"]=="research_resumed"],[1])  # 显示恢复点的实际进度。
            self.assertTrue(all(e["payload"]["bytes"]<=CONTEXT_BYTES for e in events if e["kind"]=="research_context"))  # 全部模型输入符合动态证据预算。
            REPORTS.mkdir(parents=True,exist_ok=True)  # 保持验证轨迹可供用户查看。
            (REPORTS / "finops-research-recovery.json").write_text(json.dumps({"model":"scripted","hard_exit_code":proc.exitcode,"case":result},ensure_ascii=False,indent=2),encoding="utf-8")  # 输出硬中断及恢复证据。

    def test_source_scope_and_units(self):  # 当前案卷查找受限，比较必须以相同单位计算。
        records = [Record.model_validate({"id":"left","kind":"metric","title":"CPU 费用","origin":"lab","values":{"n":{"value":"2","unit":"USD"}}}),  # 基准费用数值。
                   Record.model_validate({"id":"right","kind":"metric","title":"CPU 计量","origin":"lab","values":{"n":{"value":"3","unit":"hours"}}})]  # 不同单位的数值。
        tools = {x.name:x for x in source_tools(records,lambda *_:[])}  # 把同案两条记录提供给运行。
        self.assertEqual(tools["read_evidence"].invoke({"evidence_id":"foreign"})["error"],"evidence_not_found")  # 别案 ID 不能读取。
        self.assertIn("error",tools["compare_values"].invoke({"left_id":"left","right_id":"right","field":"n"}))  # 不允许把不同单位相减。
        self.assertEqual(tools["search_evidence"].invoke({"query":"费用"})["matches"][0]["evidence_id"],"left")  # 允许跨业务使用通用关键字。

    def test_context_omits_older_receipts(self):  # 强制超过上下文大小预算，检查保留当前事实指针。
        receipts = [{"name":"read_evidence","args":{"evidence_id":f"item-{i}"},"result":{"text":"账单异常"*240}} for i in range(7)]  # 模拟长工具回执。
        state = {"observed":["item-0","item-6"],"pending":[],"receipts":receipts}  # 保留旧回执定位。
        frame = context_for({"scope":["cluster","ns","deployment","job"],"question":"查账","step":3,"checkpoint":state})  # 组装真实动态上下文。
        self.assertGreater(frame["omitted_results"],0)  # 旧材料确实从提示中裁剪。
        self.assertEqual(frame["observed_ids"],state["observed"])  # 可按编号重新核对旧资料。
        self.assertEqual(frame["recent_results"][-1]["args"]["evidence_id"],"item-6")  # 最新工具回执优先保留。


if __name__=="__main__":  # 允许从命令行直接运行本组测试。
    unittest.main()  # 启动可重复的故障和边界验证。
