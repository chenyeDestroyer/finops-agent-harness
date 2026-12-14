"""补充实验，只澄清共同题面，冻结模型、架构、证据、评分和首轮顺序。"""

from argparse import ArgumentParser  # 默认只读，不消耗额外额度。
from concurrent.futures import ThreadPoolExecutor  # 与主实验保持相同并行度。
from hashlib import sha256  # 把新增的题面也纳入批次指纹。
from json import dumps, loads  # 每条结果单独保存。
from pathlib import Path  # 固定输出目录。

from finops_main import PROJECT, load_finops_model  # 使用原来的模型配置。
from .architecture_cases import CASES, Case  # 复用同一批工单和标签。
from .architecture_eval import REPORTS, evaluate, fingerprint, schedule  # 沿用真实执行、交接和计量。
from .compare_architectures import analyze, markdown, read_batch  # 离线独立核对全量记录。


CLARIFY = {  # 只根据公开题型说明判据，不含任何个案答案。
    "week":"recurring 和 isolated 都是有效的费用模式，分别满足对应条件时用 supported。无需另证物理原因或查审批。缺一期才按缺数处理。",  # 消除重复模式和孤立模式的歧义。
    "usage":"只判 CPU 均值涨幅，达到 20% 时 cause 必须为 load_up，否则为 load_flat。缺少任一期用 unknown。不要用通用归因类别替代本题分类。",  # 约定枚举优先级。
    "change":"以审批原文所列的执行日对比变更日，允许提前签发。索引只用于定位，明确批准的记录是原件。额外预算是上限。两期总额差除以 1000000 得到美元增量，增量小于等于批准额才算预算吻合。超限必须补证。",  # 明确时间角色、单位和预算边界。
}  # 三种编排收到同一份补充信息。


class Clarified(Case):  # 除了问题文本，其余材料从原案例复制。
    @property  # 保持所有公开属性只读。
    def question(self):  # 三组不额外获取样本标签或分类难度。
        return super().question+CLARIFY[self.topic]  # 只依赖公开问题类型。


TASKS = {c.name:Clarified(**vars(c)) for c in CASES}  # 复用原金额、记录、类型与答案。
FOLDER = REPORTS/"finops-architecture-contract"  # 与主实验完全分离。


def hashes():  # 核对所有运行代码和补充说明。
    script = Path(__file__).resolve()  # 定位当前文件。
    return {**fingerprint(),script.relative_to(PROJECT).as_posix():sha256(script.read_bytes()).hexdigest()}  # 使用与主实验一致的哈希算法。


def run():  # 只在显式指定时额外跑一轮。
    base = loads((REPORTS/"finops-architecture-main"/"manifest.json").read_text(encoding="utf-8"))  # 读取主实验的冻结条件。
    if base["code"]!=fingerprint():  # 三种策略与数据源均不可更改。
        raise ValueError("主实验执行代码已变化")  # 无法单独比较问题措辞。
    model = load_finops_model(PROJECT/".env")  # 实验只传合成材料。
    if (base["model"],base["temperature"])!=(model.model_name,model.temperature):  # 模型和温度须一致。
        raise ValueError("模型配置已变化")  # 不允许混用。
    plan = list(schedule(1))  # 沿用首轮相对顺序。
    meta = {**base,"code":hashes(),"repeat":1,"plan":[p for p in base["plan"] if p[0]==1],"variant":CLARIFY}  # 记录完整补充条款。
    FOLDER.mkdir(exist_ok=True)  # 已经完成的尝试不会重跑。
    manifest = FOLDER/"manifest.json"  # 续测时确认补充条款一致。
    if manifest.exists():  # 拒绝悄悄改变同批次条件。
        if loads(manifest.read_text(encoding="utf-8"))!=meta:  # 保护之前的结果。
            raise ValueError("补充实验配置已变化")  # 不覆盖旧数据。
    else:  # 首次运行先冻结条件再发请求。
        manifest.write_text(dumps(meta,ensure_ascii=False,indent=2),encoding="utf-8")  # 不含模型连接信息。

    def group(job):  # 组内按主实验首轮顺序依次执行。
        cycle,case,order = job  # 每组一张工单。
        for arm in order:  # 各组独立读取，避免跨任务记忆。
            path = FOLDER/f"{case.name}-{cycle}-{arm}.json"  # 文件名可与主实验配对。
            if path.exists():  # 开始前先检查已有结果。
                continue  # 失败结果同样不重抽。
            row = evaluate(model,TASKS[case.name],arm,cycle)  # 唯一变化是公开问题增加一句说明。
            temp = path.with_suffix(".part")  # 中断不污染完整记录。
            temp.write_text(dumps(row,ensure_ascii=False,indent=2),encoding="utf-8")  # 原样保存所有调用。
            temp.replace(path)  # 原子发布。
            print(case.name,arm,row["score"]["ok"],row["error"],row["tokens"],flush=True)  # 方便检查进度。
            if row["error"] and not any(q.get("usage") for q in row["requests"]):  # 发生持续连接失败时停止。
                raise RuntimeError(row["error"])  # 不重复浪费资源。

    with ThreadPoolExecutor(max_workers=base["workers"]) as pool:  # 与主实验相同的工单并行度。
        list(pool.map(group,plan))  # 全部完成后再审核汇总。


def main():  # 可以只对已保存的记录进行离线复核。
    parser = ArgumentParser()  # 默认无付费调用。
    parser.add_argument("--live",action="store_true")  # 显式启动一轮真实补测。
    if parser.parse_args().live:  # 复核已有数据时免读密钥。
        run()  # 每个试验只运行一次。
    meta,rows = read_batch(FOLDER,TASKS.values(),hashes())  # 必须每张工单都有记录。
    summary = analyze(rows)  # 保持原评分不变。
    out = REPORTS/f"{FOLDER.name}-summary.md"  # 补测成绩单独保存。
    out.write_text(markdown(FOLDER,meta,rows,summary),encoding="utf-8")  # 与主实验相同展示。
    out.with_suffix(".json").write_text(dumps(summary,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")  # 供离线统计。
    print(out)  # 返回阅读入口。


if __name__=="__main__":  # 导入时不执行付费流程。
    main()  # 命令行入口。
