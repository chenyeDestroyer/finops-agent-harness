"""启动本机云成本异常调查工作台。"""

from decimal import Decimal, InvalidOperation
from argparse import ArgumentParser  # 读取工作台端口、数据文件以及可选连接设置。
from pathlib import Path  # 定位项目配置与独立的业务数据库。
from urllib.parse import urlsplit  # 根据模型服务商选择兼容选项。

from dotenv import dotenv_values  # 只读取参数指定的项目配置。
from langchain_openai import ChatOpenAI  # 复用项目现有的 OpenAI 兼容模型接口。
import uvicorn  # 用新的入口启动 FastAPI 服务。

from companion_harness.finops.api import create_app  # 组装业务路由和同源页面。
from companion_harness.finops.fieldwork import Sources, read_activity  # 按管理员配置接入只读数据源。
from companion_harness.finops.store import CaseStore  # 打开独立调查数据库。


PROJECT = Path(__file__).resolve().parent  # 基于代码目录定位配置，不依赖终端当前目录。


def load_finops_model(path: Path):  # 从指定配置文件构建并返回有调用预算的模型客户端。
    config = dotenv_values(path)  # 配置中的密钥只传给兼容的模型服务。
    name, key, url = (config.get(item) for item in ("OPENAI_MODEL", "OPENAI_API_KEY", "OPENAI_BASE_URL"))  # 取齐 API 参数。
    if not name or not key:  # 发现配置不全时保留清晰的启动失败原因。
        raise ValueError("模型需要在配置中提供 OPENAI_MODEL 和 OPENAI_API_KEY")  # 不输出配置里的密钥。
    provider_options = {"extra_body": {"thinking": {"type": "disabled"}}} if urlsplit(url or "").hostname == "api.deepseek.com" else {}  # 给 DeepSeek 使用非思考工具调用。
    return ChatOpenAI(model=name, api_key=key, base_url=url or None, timeout=25, max_retries=0, max_tokens=650,  # 限定每次模型调用的等待与输出。
                      temperature=0, **provider_options)  # 减少非必要的评测波动。


def main():  # 解析用户输入并启动工作台，返回进程运行结果。
    parser = ArgumentParser(description="启动 Kubernetes 云成本异常调查工作台")  # 为命令提供中文入口说明。
    parser.add_argument("--port", type=int, default=8620)  # 设置工作台监听地址的端口。
    parser.add_argument("--db", type=Path, default=PROJECT / "data" / "finops.sqlite3")  # 默认使用与旧项目分开的数据库。
    parser.add_argument("--research-profile", choices=("audited","reconciled"), default="audited",help="新工单的调查策略，reconciled 打开金额核对与受限修正")
    parser.add_argument("--model", action="store_true")  # 启用页面上的模型调查选项。
    parser.add_argument("--workers",type=int,choices=range(1,21),default=4)  # 用有界工作池控制后台调查并发。
    parser.add_argument("--env", type=Path, default=PROJECT / ".env")  # 允许用另外的模型配置文件。
    parser.add_argument("--opencost-port", type=int)  # 启用已转发至本机的 OpenCost 采集。
    parser.add_argument("--research-cluster",help="只为此 OpenCost 集群的实际采集工单启用额外查询")  # 额外取证必须显式开启。
    parser.add_argument("--prometheus-port",type=int,help="单集群 Prometheus 的本机端口")  # 只允许本机转发。
    parser.add_argument("--activity-file",type=Path,help="已脱敏的活动 JSONL")  # 不自动访问企业日志。
    parser.add_argument("--tool-workers",type=int,choices=range(1,9),default=4)  # 共享线程池上限，一为串行。
    parser.add_argument("--monitor", action="store_true", help="启用只读 Watch、费用检测和交接后复查。配合 --model 会自动把异常材料发送给所配置的模型")
    parser.add_argument("--kube-context", default="docker-desktop")
    parser.add_argument("--namespace", default="finops-lab")
    parser.add_argument("--workload", default="", help="只监控一个 Deployment，默认扫描指定命名空间")
    parser.add_argument("--window-minutes",type=int,default=5)
    parser.add_argument("--settle-seconds",type=int,default=180)
    parser.add_argument("--cooldown-minutes",type=int,default=30)
    parser.add_argument("--min-delta-usd", default="0.0001")
    parser.add_argument("--min-increase-pct",type=int,default=30)
    parser.add_argument("--permits",type=Path,help="临时扩容授权 JSON 清单，每次扫描重新读取")
    args = parser.parse_args()
    if args.monitor and not args.research_cluster:
        args.research_cluster = "default-cluster"  # 读取当前启动参数。
    for port in (args.port, args.opencost_port, args.prometheus_port):  # 检查两个端口的范围。
        if port is not None and not 1 <= port <= 65535:  # 无效端口无法建立本机连接。
            parser.error("端口须在 1 至 65535 之间")  # 在启动监听前提示。
    ports = [p for p in (args.port,args.opencost_port,args.prometheus_port) if p is not None]  # 区分本机服务与两个上游。
    if len(ports)!=len(set(ports)):  # 阻止访问错误服务或递归访问。
        parser.error("工作台、监控和费用服务的端口必须不同")  # 请求用户纠正映射。
    if (args.prometheus_port or args.activity_file) and not args.research_cluster:  # 对监控与事件导出强制绑定集群。
        parser.error("额外查询须指定 --research-cluster")  # 防止跨集群混查。
    sources = None  # 默认沿用工单内调查。
    if args.research_cluster:  # 显式开启才能查询外部数据。
        activity = read_activity(args.activity_file) if args.activity_file else ()  # 不配置文件就不提供本地事件工具。
        sources = Sources(args.research_cluster,args.opencost_port,args.prometheus_port,activity)  # 固定运行范围及连接端口。
    model = load_finops_model(args.env) if args.model else None  # 用户主动开启时才创建模型。
    store = CaseStore(args.db)
    monitor = None
    if args.monitor:
        from companion_harness.finops.monitor.cluster import Settings
        from companion_harness.finops.monitor.service import Monitor
        try:
            policy = Settings(cluster=args.research_cluster,context=args.kube_context,namespace=args.namespace,
                              workload=args.workload,interval=args.window_minutes*60,lag=args.settle_seconds,
                              cooldown=args.cooldown_minutes*60,min_usd=Decimal(args.min_delta_usd),
                              percent=args.min_increase_pct,permits=args.permits)
        except (ValueError,InvalidOperation) as exc:
            parser.error(str(exc))
        monitor = Monitor(store,policy,auto=args.model,sources=sources)
    app = create_app(store, args.port, model=model, opencost_port=args.opencost_port,workers=args.workers,
                     sources=sources,tool_workers=args.tool_workers,monitor=monitor,research_profile=args.research_profile)
    uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False)  # 使用本机地址并拒绝代理伪造来源。


if __name__ == "__main__":  # 通过文件或模块执行时进入工作台。
    main()  # 将当前命令行要求交给启动函数。
