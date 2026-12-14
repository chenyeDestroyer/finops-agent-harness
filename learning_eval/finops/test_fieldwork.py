"""验证外查授权、实际调用范围、并发隔离、覆盖规则和旧记录重开。"""

from concurrent.futures import ThreadPoolExecutor  # 实际并发运行多个只读请求。
from dataclasses import replace  # 将越权干扰项放入另一范围。
from json import dumps  # 构造合法和不合法的提议并核对旧轨迹。
from pathlib import Path  # 隔离磁盘状态。
from tempfile import TemporaryDirectory  # 测试后自动回收临时库。
from threading import Barrier  # 两个读取须真正重叠才能通过。
from time import monotonic, sleep  # 限制后台接口等待时间。
import unittest  # 与现有工作流测试共用执行入口。
from unittest.mock import patch  # 仅替换上游接口，不跳过队列和落库。

import httpx  # 模拟单个来源超时。
from fastapi.testclient import TestClient  # 检验正式启动和入队接口。
from langchain_core.messages import AIMessage  # 构造可复现的错误答复。

from companion_harness.finops.api import create_app  # 使用与正式应用同样的生命周期。
from companion_harness.finops.fieldwork import extra_tools, read_activity  # 测试工具绑定和资料来源。
from companion_harness.finops.research_jobs import ResearchQueue  # 验证同版本幂等及恢复。
from companion_harness.finops.research_runtime import check_coverage, coverage, dispatch, execute_job, invoke_read, submit  # 调用正式校验和调度函数。
from companion_harness.finops.research_sources import Record, seed_records, source_tools  # 复用工单证据目录。
from companion_harness.finops.store import CaseStore, Conflict  # 检查持久化和租约边界。
from .fieldwork_eval import FixedCalls, QUESTION, Replay, WEEKS, snapshot, source_for  # 共用匿名账单和仿真数据源。


class Fieldwork(unittest.TestCase):  # 每个测试从独立的两期工单开始。
    def setUp(self):  # 初始化可重开的临时数据库及工单。
        directory = TemporaryDirectory()  # 避免写入用户历史。
        self.addCleanup(directory.cleanup)  # 清理本次测试自己的临时目录。
        self.path = Path(directory.name)/"jobs.sqlite3"  # 用真实文件检查重新打开行为。
        self.row = snapshot()  # 只含前后两期分摊。
        self.store = CaseStore(self.path,clock=lambda:100)  # 用可控时间触发接管。
        self.queue = ResearchQueue(self.store,lease_seconds=1)  # 测试租约一秒。
        self.case, = self.store.import_cases([self.row])  # 写入一条未分配工单。
        self.source = source_for(self.row,"signed")  # 提供监控、日志、审批和变更。
        self.records = {item.id:item for item in seed_records(self.row)}  # 存放两期基线和本期证据。
        self.task = {**self.row,"scope":self.row["key"],"checkpoint":{"observed":[]}}  # 单测工具时免去模型调用。
        self.tools = {t.name:t for t in extra_tools(self.task,self.source,self.records)}  # 绑定当前工单。

    def test_authorization_and_range(self):  # 样例、导入及跨集群工单无权访问上游。
        for change in ({"mode":"export"},{"mode":"sample"},{"scope":["other",*self.row["key"][1:]]}):  # 区分三种未授权来源。
            self.assertEqual(extra_tools({**self.task,**change},self.source,{}),[])  # 不注册外查工具。
        for args in ({"days_back":29},{"days_back":-1},{"days_back":True},{"days_back":1,"namespace":"other"}):  # 限制回看期和越权参数。
            result,_ = invoke_read(self.tools,{"name":"query_cost","args":args})  # 验证结构化工具参数。
            self.assertEqual(result["error"],"invalid_tool_arguments")  # 错误请求在访问来源前被拒。
        for day,ref in ((0,"cost-after"),(1,"cost-before")):  # 原始账单优先于上游重查。
            result = self.tools["query_cost"].invoke({"days_back":day})  # 请求原始两期。
            self.assertEqual(result["observed"],[ref])  # 复用相同引用。
            self.assertTrue(result["cached"])  # 不重复计量。
        forged = self.records["cost-after"].model_copy(update={"id":"ext-forged"})  # 模拟人工占用外查编号。
        with self.assertRaises(ValueError):  # 外部资料不可伪装成运行时的外查回执。
            self.queue.add_sources(self.case,1,[forged])  # 未授权资料不落库。

    def test_activity_filter_and_units(self):  # 测试时间、服务、事件类别和统计范围。
        events = self.source.activity  # 当前工单与变更审批。
        path = self.path.with_suffix(".jsonl")  # 保存受控测试导出。
        other = events[-1].model_copy(update={"scope":("other",*events[-1].scope[1:]),"text":"扩容不相关"})  # 放入字面相同的其他服务记录。
        path.write_text(chr(10).join(e.model_dump_json() for e in (*events,other)),encoding="utf-8")  # 模拟企业脱敏导出。
        tools = {t.name:t for t in extra_tools(self.task,replace(self.source,activity=read_activity(path)),self.records)}  # 按真实流程载入。
        self.assertEqual(len(tools),7)  # 七项新能力都受授权约束。
        self.assertEqual(tools["search_approvals"].invoke({})["error"],"no_match")  # 前一日审批不应混入当期。
        self.assertIn("CH17",tools["search_approvals"].invoke({"days_back":1})["evidence"]["text"])  # 自选前一天可取得批准范围。
        self.assertIn("CH17",tools["list_changes"].invoke({})["evidence"]["text"])  # 区分变更与审批入口。
        logs = tools["search_logs"].invoke({"query":"扩容"})["evidence"]["text"]  # 按关键词检索。
        self.assertIn("4个副本",logs)  # 匹配本服务。
        self.assertNotIn("不相关",logs)  # 不返回其他集群。
        aggregate = tools["aggregate_series"]  # 独立验证已读及口径条件。
        args = {"evidence_ids":list(self.records),"field":"cpu"}  # 汇总两期实际费用。
        self.assertIn("error",aggregate.invoke(args))  # 未读不允许绕过。
        self.task["checkpoint"]["observed"] = list(self.records)  # 记录已读取两份。
        self.assertEqual(aggregate.invoke(args)["mean"],"60000000")  # 以微美元给出精确平均值。
        self.records["cost-after"].values["cpu"].unit = "cores"  # 构造单位冲突。
        self.assertIn("error",aggregate.invoke(args))  # 不能把单价和核数混算。

    def test_parallel_timeout_order_and_contract(self):  # 单个来源超时不丢失其余已返回材料。
        self.queue.enqueue(self.case,1,QUESTION,[7,14])  # 要求两个窗口。
        task = self.queue.take(1)  # 从数据库分配给当前执行者。
        state = task["checkpoint"]  # 真实待执行计划和回执。
        state["pending"] = [{"name":"query_cost","args":{"days_back":d},"call_id":str(d)} for d in (7,14)]  # 两个独立窗口。
        wait = Barrier(2,timeout=3)  # 只有真实并发时两个线程才能同时到达。
        original = Replay.cost  # 保留正常分支取数。
        def read(source,key,window):  # 根据请求时刻让第一项变慢并超时。
            wait.wait()  # 串行执行将导致测试失败。
            if window.start.day==12:  # 11月19日回看7天是12日。
                sleep(.03)  # 强制第二项先完成。
                raise httpx.ReadTimeout("timed out")  # 错误应单独返回。
            return original(source,key,window)  # 其他窗口仍可正常引用。
        with patch.object(Replay,"cost",read), ThreadPoolExecutor(2) as pool:  # 只替换最外层的读取。
            dispatch(self.queue,task,self.tools,self.records,pool,lambda:False)  # 并发取数并按序提交。
        self.assertEqual([r["call_id"] for r in state["receipts"]],["7","14"])  # 完成先后与入库顺序解耦。
        self.assertEqual(state["receipts"][0]["result"]["error"],"source_timeout")  # 不把超时当成零。
        self.assertEqual(coverage(state)["unavailable"],[7])  # 样本缺失可见。
        proposal = {"diagnosis":"research_supported","citations":state["observed"]}  # 模拟模型忽略失败。
        with self.assertRaises(ValueError):  # 缺一项不接受确认性结论。
            check_coverage(state,proposal)  # 独立于模型再次校验。
        check_coverage(state,{**proposal,"diagnosis":"needs_evidence"})  # 允许携现有证据请求补查。

    def test_reopen_after_external_receipt(self):  # 验证接管时外部材料可重读且不会重复请求已提交窗口。
        first = self.queue.enqueue(self.case,1,QUESTION,WEEKS)  # 封存工单和必查范围。
        self.assertEqual(self.queue.enqueue(self.case,1,QUESTION,WEEKS[::-1]),first)  # 调整目标顺序不产生重复任务。
        with self.assertRaises(Conflict):  # 同一版本不允许改变要求。
            self.queue.enqueue(self.case,1,QUESTION,[7])  # 拦截不同覆盖范围。
        task = self.queue.take(1)  # 领取后运行到首个历史回执。
        execute_job(self.queue,task,FixedCalls(),lambda:len(task["checkpoint"]["receipts"])>=3,sources=self.source)  # 保存第一周后模拟停机。
        recovered = ResearchQueue(CaseStore(self.path,clock=lambda:102))  # 租约失效后重开数据库。
        job = recovered.take(1)  # 接管原任务。
        self.assertEqual(coverage(job["checkpoint"])["unqueried"],[14,21,28])  # 只留下三个未完成窗口。
        execute_job(recovered,job,FixedCalls(),sources=self.source)  # 从待处理调用继续。
        result = recovered.store.detail(self.case)  # 验证写入结果。
        self.assertEqual(result["state"],"review")  # 能引用停机前的历史材料。
        self.assertEqual([e["payload"]["args"]["days_back"] for e in result["events"] if e["kind"]=="research_tool" and e["payload"]["name"]=="query_cost"],list(WEEKS))  # 每项只提交一次。
        data = {k:Record.model_validate(v) for k,v in result["proposal"]["research"]["evidence"].items()}  # 恢复提议中的原始证据。
        old = next(k for k in data if k.startswith("ext-"))  # 第一笔外查材料。
        tools = {t.name:t for t in source_tools(data,lambda *_:[])}  # 重新绑定原有读取工具。
        self.assertEqual(tools["read_evidence"].invoke({"evidence_id":old})["observed"],[old])  # 取证编号依然可读。

    def test_distinguish_pattern_from_cause(self):  # 检查费用证明和物理归因之间的约束。
        history = self.tools["query_cost"].invoke({"days_back":7})["evidence"]  # 真实工具返回的模拟历史。
        self.records[history["id"]] = Record.model_validate(history)  # 记入当前目录。
        for cause in ("usage_growth","unit_rate_change","planned_change","recurring"):  # 单个历史样本不够确认这些结论。
            finding = {"status":"supported","cause":cause,"summary":"没有足够的依据。","next_action":"请继续核对资料。","citations":list(self.records)}  # 构造类型过度推断。
            with self.assertRaises(ValueError):  # 必须由运行时拒绝。
                submit(AIMessage(content=dumps(finding)),self.records,list(self.records))  # 不是查过账单就能提交所有原因。

    def test_incomplete_finding_returns_for_more_evidence(self):  # 拦截同一问题下只核对前三个窗口的过早提交。
        receipts = []  # 保存各期实际工具回执。
        for day in WEEKS:  # 对照逐个查询的真实历史凭据。
            args = {"days_back":day}  # 构造相同的时间选择。
            receipts.append({"name":"query_cost","args":args,"result":self.tools["query_cost"].invoke(args)})  # 只有拿到的材料可参加评分。
        state = {"required_cost_offsets":list(WEEKS),"receipts":receipts[:3]}  # 故意留一个缺口。
        proposal = {"diagnosis":"research_supported","citations":[r["result"]["evidence"]["id"] for r in receipts[:3]]}  # 已有三条引用仍不足。
        with self.assertRaisesRegex(ValueError,"必查账期不完整"):  # 需要继续取证。
            check_coverage(state,proposal)  # 验证提前结论被拒。
        state["receipts"] = receipts  # 加入最后一个账期。
        with self.assertRaisesRegex(ValueError,"引用必查账期"):  # 读过也必须注明引用。
            check_coverage(state,proposal)  # 防止查询完整但结论缺少出处。
        proposal["citations"].append(receipts[-1]["result"]["evidence"]["id"])  # 补齐引用。
        check_coverage(state,proposal)  # 同一份结论具备全量材料后可以继续。

    def test_api_and_legacy_checkpoint(self):  # 让正式服务运行一条模拟工单，检查轨迹和老记录兼容性。
        store = CaseStore(self.path)  # 使用实时租约时间。
        app = create_app(store,8620,model=FixedCalls(),sources=self.source,workers=1,tool_workers=4)  # 装配生产后台执行器。
        with TestClient(app,base_url="http://127.0.0.1:8620",client=("127.0.0.1",5000)) as client:  # 使用同源会话。
            self.assertEqual(client.get("/").status_code,200)  # 初始化会话。
            response = client.post(f"/api/cases/{self.case}/research",headers={"X-FinOps-Request":"1"},json={"revision":1,"question":QUESTION,"required_cost_offsets":list(WEEKS)})  # 进入正式路由。
            self.assertEqual(response.status_code,202)  # 调度成功。
            deadline = monotonic()+8  # 避免测试卡死。
            while store.detail(self.case)["state"]=="running" and monotonic()<deadline:  # 观察执行状态。
                sleep(.05)  # 给线程池执行时间。
            detail = client.get(f"/api/cases/{self.case}").json()  # 读取页面使用的同一份数据。
            self.assertEqual(detail["state"],"review")  # 成功进入待审。
            parallel = [e for e in detail["events"] if e["payload"].get("parallel_batch")]  # 只统计外查。
            self.assertEqual(len(parallel),4)  # 同一批四个请求进入池。
            self.assertTrue(all(e["payload"]["bytes"]<=6400 for e in detail["events"] if e["kind"]=="research_context"))  # 全部轮次的动态输入均在预算内。
        with store.write() as db:  # 在隔离副本移除新增字段，模拟上一版终态。
            db.execute("UPDATE finops_research_run SET checkpoint=json_remove(checkpoint,'$.required_cost_offsets')")  # 保留旧版检查点形状。
        old = ResearchQueue(CaseStore(self.path))  # 再次初始化不能破坏旧数据。
        self.assertEqual(old.enqueue(self.case,1,QUESTION),response.json()["run_id"])  # 旧请求可幂等回读。
        self.assertEqual(old.store.detail(self.case)["proposal"],detail["proposal"])  # 已提交结论保持一致。


if __name__=="__main__":  # 允许独立执行测试。
    unittest.main()  # 运行全部回归。
