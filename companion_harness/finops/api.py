"""给浏览器提供导入、调查、审批与轨迹 API。"""

from asyncio import gather, to_thread  # 应用关闭时异步等待工作者释放数据库。
from contextlib import asynccontextmanager  # 将后台执行器与工作台的生命周期开关绑定。
from datetime import UTC, datetime  # 用 UTC 检查实时核算期是否已经完成。
from getpass import getuser  # 读取启动工作台的本地操作者。
from json import loads  # 读取上游 Allocation JSON 和预置历史样例。
from pathlib import Path  # 取工作台静态资源位置。
from secrets import token_urlsafe  # 为本机工作台创建独立会话。
from typing import Annotated  # 将可选历史窗口的逐项边界公开给请求校验器。
from types import SimpleNamespace  # 为既有本机 HTTP 中间件提供工作台设置。

from fastapi import FastAPI, HTTPException, Query  # 创建同源页面，并限制历史检索参数。
from fastapi.exceptions import RequestValidationError  # 将上传失败转换为可读的中文提示。
from fastapi.responses import FileResponse, JSONResponse  # 交付界面、错误信息和处置单。
import httpx  # 在用户请求后只读查询预配置的 OpenCost。
from pydantic import BaseModel, ConfigDict, Field  # 校验调查、审批及查询请求。

from web_api.security import LocalOnlyMiddleware  # 沿用项目的同源、会话、JSON 正文约束。
from .domain import Capture, CloseRequest, Intake, utc_key  # 校验业务导入与处置复盘输入。
from .evidence import scan  # 扫出需要调查的工作负载。
from .investigation import investigate  # 运行案卷专用的工具循环。
from .research_checks import Constraint
from .research_jobs import MAX_RECORDS, ResearchQueue  # 用现有案卷库管理后台调查与待补证据。
from .research_runtime import ResearchWorkers  # 在应用生命周期内启动有界工作线程。
from .research_sources import Record  # 校验提交给调查 Agent 的外部事实。
from .store import CaseStore, Conflict  # 更新案件状态和处置单回执。


ROOT = Path(__file__).resolve().parents[2]  # 查找仓库根目录中的浏览器资源。
MAX_SOURCE_BYTES = 4 * 1024 * 1024  # 每次上游响应及浏览器导入的大小预算。


class ResearchRequest(BaseModel):  # 绑定当前案卷版本和具体的调查问题。
    model_config = ConfigDict(extra="forbid",strict=True)  # 后台范围由案卷确定。
    revision: int = Field(ge=1)  # 用户确认的版本。
    constraints: list[Constraint] = Field(default_factory=list,max_length=6)
    required_cost_offsets: list[Annotated[int,Field(ge=1,le=28)]] = Field(default_factory=list,max_length=6)  # 不指定则由模型自主选择时间。
    question: str = Field(default="查清主要费用变化，给出有证据的调查方向或待补材料。",min_length=5,max_length=500)  # 限制调查问题的体积。


class BatchItem(ResearchRequest):  # 批量工具只接收明确的案卷标识。
    case_id: str = Field(pattern=r"^[0-9a-f]{24}$")  # 使用扫描输出的业务案卷 ID。


class BatchRequest(BaseModel):  # 批量队列请求给每个案卷返回独立结果。
    items: list[BatchItem] = Field(min_length=1,max_length=50)  # 一次请求最多提交 50 个案卷。


class SourcesRequest(BaseModel):  # 将通用资料补进已选择案卷。
    model_config = ConfigDict(extra="forbid",strict=True)  # 拒绝未约定的输入字段。
    revision: int = Field(ge=1)  # 下载或查看材料时的案卷版本。
    records: list[Record] = Field(min_length=1,max_length=MAX_RECORDS-4)  # 每案保留原生费用及快照的空间。


class ReviewRequest(BaseModel):  # 绑定用户确认时看到的提议版本。
    model_config = ConfigDict(extra="forbid", strict=True)  # 操作者从本地服务身份获取。
    revision: int = Field(ge=1)  # 页面读取的案卷版本。
    proposal_digest: str = Field(pattern="^[0-9a-f]{64}$")  # 页面核对的提议指纹。


class RunRequest(BaseModel):  # 通知服务对指定案卷版本开始调查。
    model_config = ConfigDict(extra="forbid", strict=True)  # 服务端控制模型与权限。
    revision: int = Field(ge=1)  # 用户界面当前所见的版本。
    use_model: bool = False  # 只有操作员选择时才发送案卷证据。


def read_allocation(port: int, start, end) -> dict:  # 在预配置的本机端口按时间读取实际 OpenCost 分摊。
    params = {  # 让导入文件与实时读取都遵守相同的 OpenCost 范围。
        "window": f"{utc_key(start)},{utc_key(end)}", "aggregate": "cluster,namespace,controllerKind,controller",  # 保留多维业务身份。
        "accumulate": "true", "includeIdle": "false", "shareIdle": "false",  # 请求窗口总量，并让闲置单独留在账单源。
    }  # 完成请求参数。
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:  # 只允许指定的环回服务，关闭代理和重定向。
        with client.stream("GET", f"http://127.0.0.1:{port}/allocation", params=params) as response:  # 发出无生产副作用的查询。
            response.raise_for_status()  # 上游失败时停止导入，避免将错误视为空账单。
            data = bytearray()  # 累积预算范围内的上游数据。
            for chunk in response.iter_bytes():  # 逐块接收 JSON。
                data.extend(chunk)  # 将当前块附加到响应。
                if len(data) > MAX_SOURCE_BYTES:  # 避免大规模账单拖垮本地服务。
                    raise ValueError("OpenCost 查询过大，请缩短窗口或减少集群范围")  # 引导操作者缩小采集范围。
    return loads(data)  # 返回原始 allocation 响应交给统一业务校验。


def execute_investigation(store, case_id, revision, model=None) -> dict:  # 对一个版本取证，将结果保存到数据库后返回业务详情。
    case, token = store.claim(case_id, revision, "model" if model else "rules")  # 抢占执行权并固定运行输入。

    def log(kind, data):  # 接收工具和模型回执，保存到本次调查轨迹。
        store.trace(case_id, token, kind, data)  # 将对应案卷和令牌交给持久化层核对。

    try:  # 将调查的常见错误保存给用户重新执行。
        proposal = investigate(case, log, model)  # 从冻结案卷取证并提交结构化诊断。
    except Conflict:  # 租约已被接管时旧执行器不能改写失败状态。
        raise  # 让 API 返回版本冲突。
    except ValueError as error:  # 业务校验未接受模型诊断。
        store.finish(case_id, token, None, str(error))  # 保存可解释错误与轨迹。
    except Exception as error:  # 连接失败时保留异常类别，避免误写服务凭据。
        store.finish(case_id, token, None, "模型或运行环境调用失败：" + type(error).__name__)  # 标为可重跑。
    else:  # 调查正常提交合规提议。
        store.finish(case_id, token, proposal)  # 保存待人工审核版本。
    return store.detail(case_id)  # 将最新状态和证据交还页面。


def create_app(store: CaseStore, port: int, *, model=None, opencost_port: int | None = None, workers: int = 4, sources=None, tool_workers: int = 4, monitor=None, research_profile: str = "audited") -> FastAPI:  # 安装页面和有界后台执行器。
    if monitor is not None:
        if monitor.store is not store or monitor.auto != (model is not None):
            raise ValueError("监控实例与工作台的数据库或模型开关不一致")
        sources = monitor.sources
    research = ResearchQueue(store,profile=research_profile)
    if monitor is not None and research_profile != "audited":
        monitor.detector.queue = research

    @asynccontextmanager  # 服务器启动后再领取调查，保持测试和命令行行为清晰。
    async def lifespan(_app):  # 应用关闭时让执行器停在最近已持久化的边界。
        pool = ResearchWorkers(research,model,workers,sources,tool_workers) if model is not None else None  # 只在启用模型时启动后台。
        if pool:  # 异步调查可用时启动固定工作者。
            for thread in pool.threads:  # 依次启动各线程。
                thread.start()  # 线程从同一数据库有界领取作业。
        try:  # 让 Uvicorn 继续处理页面与 API。
            if monitor:
                monitor.start()
            yield  # 挂载生命周期中的请求处理。
        finally:  # 关闭请求入口后通知工作者保留进度。
            if monitor:
                await to_thread(monitor.close)
            if pool:  # 未启用模型通常没有工作者。
                pool.stop.set()  # 若进程结束，未提交操作由下一次启动接管。
                await gather(*(to_thread(thread.join,30) for thread in pool.threads))  # 等已运行的同步步骤释放 Windows 文件句柄。
                if pool.read_pool is not None:  # 先退出作业循环再回收共享的只读线程池。
                    await to_thread(pool.read_pool.shutdown,cancel_futures=True)  # 清理尚未开始的并行请求。

    app = FastAPI(title="云成本异常调查", docs_url=None, redoc_url=None, openapi_url=None,lifespan=lifespan)  # 业务 API 由同源页面使用。
    cookie = "finops_session"  # 使用独立名字避免和旧应用会话冲突。
    service = SimpleNamespace(port=port, _cookie=token_urlsafe(32), session_cookie_name=cookie,  # 创建服务重启后会更新的会话。
                              session_required_message="请先打开云成本调查工作台", MAX_JSON_BYTES=MAX_SOURCE_BYTES)  # 复用旧中间件的验证流程。
    app.add_middleware(LocalOnlyMiddleware, service=service)  # 强制浏览器同源且只从本机访问。
    actor = getuser()  # 使用启动服务的操作系统账号登记人工审批。
    assets = ROOT / "web" / "finops"  # 页面资源保存在现有 web 目录的独立子目录。

    @app.exception_handler(KeyError)  # 将业务案卷缺失映射为 404。
    async def not_found(_request, _error):  # 接收 FastAPI 请求与内部错误，隐藏未知案卷编号。
        return JSONResponse({"error": "案卷或交接单不存在"}, status_code=404)  # 通过统一错误对象提示界面。

    @app.exception_handler(Conflict)  # 处理案卷版本和执行租约冲突。
    async def conflict(_request, error):  # 将存储层的冲突提示交回当前业务操作。
        return JSONResponse({"error": str(error)}, status_code=409)  # 让前端可刷新案卷。

    @app.exception_handler(ValueError)  # 处理上游格式和业务字段问题。
    async def invalid(_request, error):  # 用无凭据的首行提示说明本次导入失败原因。
        return JSONResponse({"error": str(error).splitlines()[0][:180]}, status_code=400)  # 不回显长输入和上游响应。

    @app.exception_handler(RequestValidationError)  # 将 Pydantic 请求校验错误转为字段提示。
    async def bad_request(_request, error):  # 返回相关字段位置，保留输入内容在客户端。
        fields = [".".join(map(str, item["loc"][1:])) for item in error.errors()[:5]]  # 取前五个需要复查的位置。
        return JSONResponse({"error": "请检查请求字段 " + "、".join(fields)}, status_code=422)  # 将错误定位传回导入表单。

    @app.get("/")  # 用户从浏览器进入工作台并建立本机会话。
    def home():  # 返回静态工作台首页与后续 API 请求的 Cookie。
        response = FileResponse(assets / "index.html",media_type="text/html")  # 浏览器直接加载工作台。
        response.set_cookie(cookie, service._cookie, httponly=True, samesite="strict")  # 页面脚本可调用同源接口而无法读取密钥。
        return response  # 交给共享中间件写入安全响应头。

    reports = ROOT / "learning_eval" / "reports" / "finops-ui"

    @app.get("/evaluation")
    def evaluation():
        if not (reports/"index.html").is_file():
            raise HTTPException(status_code=404,detail="请先生成评测报告")
        return FileResponse(reports/"index.html",media_type="text/html")

    @app.get("/evaluation/{name}")
    def evaluation_asset(name: str):
        if name not in {"theme.css","view.js","data.js"} or not (reports/name).is_file():
            raise HTTPException(status_code=404)
        return FileResponse(reports/name,media_type="text/css" if name=="theme.css" else "text/javascript")

    @app.get("/static/{name}")  # 只服务本工作台所用脚本和样式。
    def static_asset(name: str):  # 获取明确的资源文件名。
        if name not in {"desk.js", "desk.css"}:  # 禁止任意路径或其他目录文件。
            raise HTTPException(status_code=404)  # 返回未找到。
        return FileResponse(assets / name,media_type="text/css" if name=="desk.css" else "text/javascript")  # 返回工作台的静态资源。

    @app.get("/api/config")  # 给页面提供可用的数据源和模型选项。
    def capabilities():  # 返回当前工作台运行配置的公开部分。
        return {"model": model is not None, "opencost": opencost_port is not None, "actor": actor,  # 旧客户端继续识别原有字段。
                "history_cluster":sources.cluster if sources and (sources.cost_port or sources.transport) else None}  # 输出功能和当前审核提供者。

    @app.get("/api/monitor")
    def monitoring():
        return monitor.status() if monitor else {"enabled":False}

    @app.post("/api/monitor/scan", status_code=202)
    def rescan(_body: dict):
        if not monitor:
            raise ValueError("请用 --monitor 启用自动监控")
        monitor.request_scan()
        return {"requested":True}

    @app.get("/api/cases")  # 打开最近的调查队列。
    def get_queue():  # 返回最近更新的案卷摘要。
        return store.queue()  # 获取已持久化的状态和费用。

    @app.get("/api/case-search")  # 提供按范围和业务字段的历史案卷查找。
    def search_cases(cluster:str=Query("",max_length=160),namespace:str=Query("",max_length=160),workload:str=Query("",max_length=160),  # 限制检索输入长度。
                     owner:str=Query("",max_length=160),state:str=Query("",max_length=32),after:str=Query("",max_length=24),  # 按状态和游标分页。
                     limit:int=Query(40,ge=1,le=100),since:float|None=Query(None,ge=0,le=1e12)):  # 使用有界数值参数。
        return research.search(cluster=cluster,namespace=namespace,workload=workload,owner=owner,state=state,after=after,limit=limit,since=since)  # 查询摘要，不加载全部材料。

    @app.post("/api/cases/{case_id}/sources")  # 供操作者向当前案卷添加可检索证据。
    def add_sources(case_id:str,request:SourcesRequest):  # 版本和来源约束由同一个写事务核对。
        return {"revision":research.add_sources(case_id,request.revision,request.records)}  # 回传用户应使用的更新版本。

    @app.post("/api/cases/{case_id}/research",status_code=202)  # 立即接受调查，模型在后台执行。
    def enqueue(case_id:str,request:ResearchRequest):  # 创建唯一作业并返回轮询编号。
        if model is None:  # 未启用模型时保留既有规则执行入口。
            raise ValueError("请在启动工作台时启用模型调查")  # 不把无法执行的请求放入队列。
        return {"run_id":research.enqueue(case_id,request.revision,request.question,request.required_cost_offsets,constraints=request.constraints)}  # 浏览器可以在调查期间继续查看其他案卷。

    @app.post("/api/research-batch",status_code=202)  # 支持有界地批量提交案卷。
    def enqueue_batch(request:BatchRequest):  # 提交一个已验证的案卷列表，每项各有一条结果。
        if model is None:  # 没有执行器时不要累积待办。
            raise ValueError("请在启动工作台时启用模型调查")  # 指明实际依赖。
        results = []  # 汇集成功和冲突。
        for item in request.items:  # 按案卷独立安排。
            try:  # 部分版本过期时继续接收其他案卷。
                results.append({"case_id":item.case_id,"run_id":research.enqueue(item.case_id,item.revision,item.question,item.required_cost_offsets,constraints=item.constraints)})  # 入队并保留回执。
            except (Conflict,KeyError) as error:  # 记录业务可行动错误。
                results.append({"case_id":item.case_id,"error":str(error)})  # 明确哪一条需要刷新再试。
        return {"items":results}  # 输出逐项结果。

    @app.get("/api/research/{run_id}")  # 提供后台调查状态，正文继续从案卷详情获取。
    def research_status(run_id:str):  # 返回公共作业身份和进展。
        return research.status(run_id)  # 按运行 ID 读取有界响应。

    @app.post("/api/import")  # 导入与 OpenCost 和 Kubernetes 兼容的文件包。
    def import_bundle(bundle: Intake):  # 验证 JSON 文件并返回本次命中的案卷编号。
        return {"cases": store.import_cases(scan(bundle, "export"))}  # 上报来源为操作者导入的文件。

    @app.post("/api/collect")  # 从本地配置的 OpenCost 服务采集两期数据。
    def collect(capture: Capture):  # 使用已校验的窗口和可选发布快照生成待调查案卷。
        if opencost_port is None:  # 只有启动服务时显式添加端口才允许采集。
            raise ValueError("请在启动工作台时指定 OpenCost 本机端口")  # 提示接入步骤。
        if capture.current.end > datetime.now(UTC):  # 当前费用仍在累积时比较会使数字偏低。
            raise ValueError("请选择已经结束的 OpenCost 费用窗口")  # 防止不完整窗口被固化成基线。
        try:  # 读取两期完整数据后才把扫描结果交给存储层。
            before = read_allocation(opencost_port, capture.baseline.start, capture.baseline.end)  # 读取基线账单。
            after = read_allocation(opencost_port, capture.current.start, capture.current.end)  # 读取当前账单。
            bundle = Intake(**capture.model_dump(), before=before, after=after)  # 实际响应与上传格式共用业务校验。
        except httpx.HTTPError as exc:  # 上游服务不可达时保留可重试 API 错误。
            raise ValueError("OpenCost 查询失败，请检查端口和采集窗口") from exc  # 让前端显示排查方向。
        return {"cases": store.import_cases(scan(bundle, "live"))}  # 标注案卷来源于实际 API 连接。

    @app.post("/api/sample")  # 装载工作台随附的演示案卷。
    def sample(_body: dict):  # 从固定文件读取合成账单并创建待调查案卷。
        bundle = Intake.model_validate_json(Path(__file__).with_name("sample.json").read_text(encoding="utf-8"))  # 从当前包读取样例。
        return {"cases": store.import_cases(scan(bundle, "sample"))}  # 保留演示数据身份，避免与导入账单混淆。

    @app.get("/api/cases/{case_id}")  # 展开单个案卷的证据和运行轨迹。
    def case_detail(case_id: str):  # 按浏览器选中的编号取出冻结版本。
        return store.detail(case_id)  # 同时返回建议和已批准交接。

    @app.post("/api/cases/{case_id}/investigate")  # 启动或恢复一次调查。
    def run(case_id: str, request: RunRequest):  # 由操作者明确决定此案是否使用模型。
        if request.use_model and model is None:  # 检查启动时是否提供模型。
            raise ValueError("请在启动工作台时启用模型")  # 保留规则模式供离线演示。
        return execute_investigation(store, case_id, request.revision, model if request.use_model else None)  # 在案卷轨迹保留结果及原因。

    @app.post("/api/cases/{case_id}/approve")  # 人工审核并持久化处置单。
    def approve(case_id: str, request: ReviewRequest):  # 将本地操作者与其核准的版本一同登记。
        return store.approve(case_id, request.revision, request.proposal_digest, actor)  # 多次提交同一审批会返回原交接收据。

    @app.post("/api/cases/{case_id}/resolve")  # 接收负责人处置后的费用复核。
    def resolve(case_id: str, request: CloseRequest):  # 用当前操作者登记解释或后续账单。
        return store.resolve(case_id, request, actor)  # 由程序核查金额，并在数据库同时写回结案状态和事件。

    @app.get("/api/cases/{case_id}/handoff")  # 为后续交接工作下载审批产物。
    def handoff(case_id: str):  # 读取已经生效的交接单。
        case = store.detail(case_id)  # 在同一读快照获取交接以及最终复盘。
        receipt = case["handoff"]  # 从持久化结果读取业务处置记录。
        if receipt is None:  # 人工未审批时没有交接物。
            raise KeyError(case_id)  # 交给应用的 404 响应处理。
        content = {**receipt, "resolution": case["resolution"]} if case["resolution"] else receipt  # 完成复盘后随原交接单导出结果。
        return JSONResponse(content, headers={"Content-Disposition": f'attachment; filename="{receipt["ticket"]}.json"'})  # 带审计编号下载准确证据。

    return app  # 交由现有 Uvicorn 环境运行工作台。
