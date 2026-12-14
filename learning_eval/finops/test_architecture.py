"""离线检验三套实验编排、证据评分和模型计数，不产生模型费用。"""

from collections import Counter  # 核对试验各组出现频次。
from json import dumps, loads  # 检查干跑的角色输入与输出。
import unittest  # 沿用项目的标准库测试。

from langchain_core.messages import AIMessage  # 构造能走正式工具循环的回复。

from .architecture_cases import CASES, materials, score  # 与正式实验使用相同工单、权限和答案。
from .architecture_eval import evaluate, schedule  # 实际执行三套策略及交接。
from .architecture_policy import ARMS, fixed_plan  # 检查固定策略不读取隐藏场景。

from .compare_architectures import budget_replay, stats, validate  # 检验离线评分与预算复核。
from .recheck_contract import TASKS  # 补测不得改变原始材料。


class Simulated:  # 为简单负载问题返回预定工具与引用，只验证调度。
    def __init__(self,names=()):  # 在不同角色间隔离允许使用的方法。
        self.names = names  # 不保存真值。
    def bind_tools(self,tools):  # 模拟供应商的工具绑定。
        return Simulated(tuple(t.name for t in tools))  # 每个请求独立。
    def invoke(self,messages):  # 根据实际可见上下文组装演示输出。
        data = loads(messages[1].content)  # 只读模型可见内容。
        refs = data["observed_ids"]  # 必须通过真实工具获得证据编号。
        content,calls = "",[]  # 缺省不发出工具调用。
        if self.names and not refs and "query_cost" in self.names:  # 费用专员或单 Agent 首轮读取两期。
            calls = fixed_plan("usage")  # 固定四次取证以对照三个策略的调用账本。
        elif "只根据回执" in messages[0].content:  # 专员完成阶段。
            content = "已核对本角色所见资料。"  # 给主调查员一个事实交接。
        elif refs:  # 引用已读证据生成测试用的合法提议。
            absent = bool(data.get("coverage",{}).get("unavailable"))  # 覆盖校验发现上游缺样时只能生成待补证提议。
            content = dumps({"status":"needs_evidence" if absent else "supported","cause":"unknown" if absent else "load_up","summary":"CPU 均值提升超过两成。","next_action":"请核对业务负载。","citations":refs})  # 只覆盖 U1 的测试用预期。
        return AIMessage(content=content,tool_calls=calls,usage_metadata={"input_tokens":9,"output_tokens":1,"total_tokens":10})  # 用常数核验多角色总用量。


class Comparison(unittest.TestCase):  # 干跑不提供任何真实模型表现分数。
    def test_schedule(self):  # 每一轮的各组处于同等顺序位置。
        groups = list(schedule(2))  # 展开两次完整配对。
        self.assertEqual(len(groups),24)  # 十二张任务各出现两次。
        for cycle in (1,2):  # 分轮检验。
            orders = [o for c,_,o in groups if c==cycle]  # 当前轮次的全部顺序。
            self.assertEqual(set(Counter(orders).values()),{2})  # 全排列各重复两次。
            self.assertEqual(len(set(orders)),6)  # 六种顺序齐全。

    def test_same_input(self):  # 所有工单从相同费用和服务名出发。
        base = materials(CASES[0])[0]  # 对照基准仅两期费用。
        self.assertTrue(all(materials(c)[0]==base for c in CASES))  # 不按隐藏标签改变工单。
        self.assertEqual(len({c.question for c in CASES if c.topic=="change"}),1)  # 直接和跨期审批问题一致。

    def test_budgets_and_roles(self):  # 验证角色交接、数据库重开及三组预算。
        case = next(c for c in CASES if c.name=="U1")  # 一张有两期 CPU 证据的工单。
        for arm in ARMS:  # 完整执行三套策略。
            result = evaluate(Simulated(),case,arm,1)  # 只替换模型。
            self.assertTrue(result["score"]["ok"],(arm,result["score"],result["error"]))  # 三组能得到同样的可交接结果。
            self.assertEqual(result["model_calls"],{"fixed":1,"single":2,"multi":6}[arm])  # 固定计划不算模型请求，专员和复核都计入。
            self.assertEqual(result["tokens"],result["model_calls"]*10)  # 覆盖所有角色。
            self.assertEqual(result["tools"],4)  # 验证实际读取数量。
            self.assertTrue(all(t["bytes"]<=6400 for t in result["requests"]))  # 交接也受预算限制。
            if arm=="multi":  # 检查输入隔离。
                roles = [m["role"] for m in result["requests"]]  # 专员各两次、主调查与审核各一次。
                self.assertEqual(Counter(roles),Counter(finance=2,operations=2,lead=1,review=1))  # 复核不能被省略。
                self.assertFalse(any(m["context"]["observed_ids"] for m in result["requests"] if m["role"]=="operations"))  # 运维角色看不到费用角色的回执。
                self.assertTrue("draft" in result["requests"][-1]["context"])  # 审核员实际收到初稿。

    def test_no_shortcuts(self):  # 拦截猜对答案、只查索引、未落库和错误确认。
        case = CASES[-1]  # 需要提前七天核对真实批准。
        calls = [{"name":"search_approvals","args":{"days_back":1},"result":{"evidence":{"id":"index"}}}]  # 仅找到审批索引。
        answer = {"status":"supported","cause":"planned_change","citations":["index"]}  # 未取到原件。
        grade = score(case,calls,answer,True)  # 比较业务事实和引用。
        self.assertFalse(grade["ok"])  # 不能只按正确标签通过。
        self.assertIn("approval/7",grade["missing"])  # 明确指出漏查的原件。
        self.assertTrue(score(CASES[7],calls,answer,True)["wrong_confirmation"])  # 超预算的场景不应被批准。
        self.assertFalse(score(case,calls,answer,False)["ok"])  # 无处置单时记失败。

    def test_fixed_coverage(self):  # 所有固定工作流都能触达到正确资料，避免故意削弱对照组。
        for case in CASES:  # 包括两个缺失样本和三种跨期追查。
            result = evaluate(Simulated(),case,"fixed",1)  # 模型的固定类别不用于此项验收。
            self.assertIsNone(result["error"],case.name)  # 预设步骤正常交接。
            self.assertEqual(result["score"]["missing"],[],case.name)  # 所需证据都可查且被脚本引用。
            self.assertLessEqual(result["tools"],18)  # 不扩大工具预算。
            ids = {r["result"]["evidence"]["id"] for r in result["requests"][0]["context"]["recent_results"] if "evidence" in r["result"]}  # 写报告时实际可见的材料。
            self.assertEqual(ids,set(result["finding"]["citations"]),case.name)  # 检查旧回执未被裁掉。


    def test_recheck_only_clarifies(self):  # 题面变长也不能把固定流程必需的证据挤出上下文。
        for case in CASES:  # 同一问题中所有样本补充相同判据。
            other = TASKS[case.name]  # 用公开题型对应的说明。
            self.assertEqual(materials(case),materials(other))  # 原始资料逐项相同。
            self.assertEqual(case.expected,other.expected)  # 不修改评分真值。
            self.assertTrue(other.question.startswith(case.question))  # 保留原问题。
            trial = evaluate(Simulated(),other,"fixed",1)  # 固定流程一次输入全部证据。
            self.assertEqual(trial["score"]["missing"],[])  # 仍可完整引用。
            self.assertEqual(trial["requests"][0]["context"]["omitted_results"],0)  # 检查没有发生裁剪。
            validate(trial,other,1,"fixed")  # 离线核验与实际运行一致。

    def test_summary_rejects_drift(self):  # 禁止少算调用、补写成绩或假设未知 Token 为零。
        case = CASES[3]  # 使用脚本能正确处理的 CPU 样例。
        row = evaluate(Simulated(),case,"single",1)  # 实际运行两次假模型请求。
        validate(row,case,1,"single")  # 先验证合法输入。
        for changed in ({"model_calls":1},{"tokens":0},{"score":{**row["score"],"ok":False}},{"case":"W1"}):  # 分别篡改计数、用量、成绩与身份。
            with self.assertRaises(ValueError):  # 每一种不一致均应被发现。
                validate({**row,**changed},case,1,"single")  # 原结果保持不变。
        totals = stats([row,{**row,"tokens":None}])  # 部分用量未知仍保留在总尝试中。
        self.assertEqual((totals["tokens_known"],totals["tokens_mean"],totals["n"]),(1,20,2))  # 避免分母扩大后低估开销。

    def test_budget_replay(self):  # 只根据实际被引用的材料比较预算，金额等于上限时通过。
        row = evaluate(Simulated(),CASES[7],"fixed",1)  # 同时提取两期费用、干扰审批和十五美元授权。
        row["finding"].update(status="supported",cause="planned_change")  # 模拟错误放行的提议。
        self.assertEqual(budget_replay(row),"over")  # 实付增量二十美元大于授权额。
        cited = row["finding"]["citations"]  # 检查没有原始账单时不会推断。
        row["finding"]["citations"] = [v for v in cited if v!="cost-before"]  # 未被引用的材料不允许偷看。
        self.assertEqual(budget_replay(row),"manual")  # 保留待人工处理。
        same = evaluate(Simulated(),CASES[9],"fixed",1)  # 原件额度等于实际增加费用。
        same["finding"].update(status="supported",cause="planned_change")  # 模拟一份可以交接的提议。
        self.assertEqual(budget_replay(same),"within")  # 验证边界和单位换算。


if __name__=="__main__":  # 支持单独验证编排逻辑。
    unittest.main()  # 运行所有本地测试。
