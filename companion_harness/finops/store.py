"""调查案卷、取证轨迹与人工审核的事务存储。"""

from contextlib import closing, contextmanager, nullcontext  # 离开作用域时关闭 SQLite 连接。
from json import loads  # 将已保存的案卷、轨迹和交接单解码给应用。
from pathlib import Path  # 接收独立业务数据库文件。
import sqlite3  # 在同一事务更新状态、事件与交接单。
from time import time  # 使用可跨进程比较的时间判断执行租约。
from uuid import uuid4  # 区分同一个案卷不同次调查的执行者。

from .domain import CloseRequest  # 校验交接后的人工复盘请求。
from .evidence import digest, followup, json_text  # 保证审核指纹和回落账单与已保存的内容一致。
from .investigation import ACTIONS, facts  # 用核准动作和原始事实生成交接单。


LEASE_SECONDS = 180  # 执行者超过三分钟未续租时允许另一次调查接手。


class Conflict(ValueError):  # 将业务版本冲突与输入错误分开返回。
    pass  # 冲突由具体状态分支提供解释。


class CaseStore:  # 为 Web 界面和评测提供统一的持久化操作。
    def __init__(self, path: Path, *, clock=time):  # path 指定数据库，clock 可在恢复测试中推进时间。
        path.parent.mkdir(parents=True, exist_ok=True)  # 首次启动时创建数据目录。
        self.path, self.clock = path, clock  # 保存每次事务连接的路径与计算租约时钟。
        with closing(self.connect()) as db:  # 初始化数据库并在每次构造结束时关闭连接。
            db.execute("PRAGMA journal_mode = WAL")  # 允许读界面在短写事务期间查看历史。
            db.executescript("""
                CREATE TABLE IF NOT EXISTS finops_case (
                    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, state TEXT NOT NULL,
                    snapshot TEXT NOT NULL, proposal TEXT, error TEXT, run_token TEXT,
                    lease_until REAL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS finops_event (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL REFERENCES finops_case(id),
                    kind TEXT NOT NULL, at REAL NOT NULL, payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS finops_event_case ON finops_event(case_id, seq);
                CREATE TABLE IF NOT EXISTS finops_handoff (
                    case_id TEXT PRIMARY KEY REFERENCES finops_case(id), receipt TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS finops_resolution (
                    case_id TEXT PRIMARY KEY REFERENCES finops_case(id), receipt TEXT NOT NULL
                );
            """)  # 案卷只有一份状态和至多一个交接单，取证历史按序号追加。

    def connect(self):  # 打开一个启用外键检查的连接，调用处负责及时关闭。
        db = sqlite3.connect(self.path, timeout=10)  # 给短并发写锁留出有限等待时间。
        db.row_factory = sqlite3.Row  # 按字段名读取持久化状态。
        db.execute("PRAGMA foreign_keys = ON")  # 确保不存在脱离案卷的事件和交接单。
        return db  # 返回当前操作专用的连接。

    @contextmanager  # 调用处通过 with 使用完整事务。
    def write(self):  # 获取数据库写锁，异常时回滚业务写入及对应事件。
        with closing(self.connect()) as db, db:  # 先由 SQLite 提交或回滚，再关闭连接。
            db.execute("BEGIN IMMEDIATE")  # 在检查版本前锁定写事务。
            yield db  # 交给业务操作执行全部检查与写入。

    def event(self, db, case_id, kind, payload):  # 在调用方的事务里保存一个带时间的案卷事件。
        db.execute("INSERT INTO finops_event(case_id, kind, at, payload) VALUES (?, ?, ?, ?)",  # 轨迹与业务写入共享提交。
                   (case_id, kind, self.clock(), json_text(payload)))  # 保存来源、错误或操作回执的小型载荷。

    def import_cases(self, snapshots: list[dict], *, transaction=None) -> list[str]:  # 保存扫描结果或给尚未交接的原案卷补齐发布快照。
        with (nullcontext(transaction) if transaction is not None else self.write()) as db:  # 整个导入批次同时提交。
            for source in snapshots:  # 各工作负载独立落为一个案卷。
                case_id = source["id"]  # 由账单来源、核算窗口和工作负载确定。
                old = db.execute("SELECT * FROM finops_case WHERE id=?", (case_id,)).fetchone()  # 检查是否已导入相同身份。
                if old is None:  # 第一次见到这个业务自然键。
                    db.execute("INSERT INTO finops_case(id,revision,state,snapshot,updated) VALUES(?,1,'queued',?,?)",  # 建立第一版案卷。
                               (case_id, json_text(source), self.clock()))  # 保存不可变的费用基线和当前分摊。
                    self.event(db, case_id, "imported", {"revision": 1, "source": source["source"], "mode": source["mode"]})  # 记录首次采集的业务来源。
                    continue  # 继续导入剩余工作负载。
                prior = loads(old["snapshot"])  # 取出已经审核过或正待处理的材料。
                if digest(prior["cost"]) != digest(source["cost"]):  # 防止从旧版账单覆盖已经判读的金额。
                    raise Conflict("相同窗口的费用已封存；账单更正请使用新的来源标识")  # 明确区分另一批账单。
                change = dict(prior["change"])  # 在原材料基础上只补空位。
                for side, incoming in source["change"].items():  # 分别核对前后两个快照。
                    if incoming is None:  # 允许重复上传只含原始账单的包。
                        continue  # 已上传的发布证据继续保留。
                    if change[side] is not None and change[side] != incoming:  # 同一快照身份已经存在具体内容。
                        raise Conflict("发布快照与封存内容不同；请核对采集时点")  # 阻止改写既有证据。
                    change[side] = incoming  # 把新采集的快照补进空位。
                if change == prior["change"]:  # 整个重放没有提供新证据。
                    continue  # 保持原版本和原轨迹，实现导入幂等。
                if old["state"] in ("running", "handed_off", "closed"):  # 调查中及交接后的证据须稳定。
                    raise Conflict("当前状态无法补充发布快照")  # 让操作者先完成调查或新建核算批次。
                revision = old["revision"] + 1  # 新证据使旧结论和审核版本过期。
                db.execute("UPDATE finops_case SET snapshot=?,state='queued',revision=?,proposal=NULL,error=NULL,updated=? WHERE id=?",  # 最初材料与新快照生成待调查版本。
                           (json_text({**prior, "change": change}), revision, self.clock(), case_id))  # 让前端重新 fetch 该案卷。
                self.event(db, case_id, "evidence_added", {"revision": revision})  # 展示补证发生及审核版本失效。
        return [source["id"] for source in snapshots]  # 让导入页面打开匹配的案卷。

    def claim(self, case_id: str, revision: int, mode: str) -> tuple[dict, str]:  # 原子领取调查，返回同一版本的材料和租约令牌。
        with self.write() as db:  # 在同一事务检查版本并登记执行者。
            row = self.row(db, case_id)  # 获取当前案卷状态。
            now = self.clock()  # 比较旧租约与当前时间。
            if (row["run_token"] or "").startswith("research:"):  # 后台任务有自己的检查点和领用权。
                raise Conflict("本案正在后台调查，等待领取或恢复")  # 禁止旧同步入口重置同一案卷。
            if row["revision"] != revision or row["state"] in ("review", "handed_off", "closed"):  # 阻止复用过期操作或重跑已提交的提议。
                raise Conflict("案卷已更新，请刷新后继续")  # 让前端重新加载有效版本。
            if row["state"] == "running" and row["lease_until"] > now:  # 旧执行者仍在许可的工作窗口。
                raise Conflict("调查仍在运行，请稍后查看轨迹")  # 避免两个工作者同时完成同一案卷。
            token = uuid4().hex  # 每次启动生成独立执行令牌。
            kind = "run_recovered" if row["state"] == "running" else "run_started"  # 轨迹区分恢复与首次调查。
            db.execute("UPDATE finops_case SET state='running',revision=revision+1,run_token=?,lease_until=?,updated=?,error=NULL WHERE id=?",  # 启动新的执行权。
                       (token, now + LEASE_SECONDS, now, case_id))  # 旧执行者此后无法提交。
            self.event(db, case_id, kind, {"attempt": token, "mode": mode})  # 将后续各工具调用串到本次运行。
            return loads(row["snapshot"]), token  # 返回已冻结的调查数据。

    def trace(self, case_id: str, token: str, kind: str, data: dict):  # 为拥有有效租约的调查保存事件并续租。
        with self.write() as db:  # 将续租与工具回执原子提交。
            self.active(db, case_id, token)  # 拒绝过期执行器继续写轨迹。
            db.execute("UPDATE finops_case SET lease_until=? WHERE id=?", (self.clock() + LEASE_SECONDS, case_id))  # 调查取得进展时延长租约。
            self.event(db, case_id, kind, {"attempt": token, **data})  # 附加本次执行的事件。

    def finish(self, case_id: str, token: str, proposal: dict | None, error: str | None = None):  # 保存有效提议或失败信息，释放执行权。
        with self.write() as db:  # 将案卷结果与完成事件放在一起。
            self.active(db, case_id, token)  # 确认当前执行器仍拥有提交权限。
            state = "review" if proposal is not None else "failed"  # 有诊断提议时等待人工审核。
            db.execute("UPDATE finops_case SET state=?,revision=revision+1,proposal=?,error=?,run_token=NULL,lease_until=NULL,updated=? WHERE id=?",  # 提交结果并关闭租约。
                       (state, json_text(proposal) if proposal else None, error, self.clock(), case_id))  # 保留合法结构或可重试错误。
            payload = {"proposal": proposal, "digest": digest(proposal)} if proposal else {"error": error}  # 为运行历史保留当时的结论版本。
            self.event(db, case_id, "proposal_saved" if proposal else "run_failed", {"attempt": token, **payload})  # 写入本次运行结果。

    def approve(self, case_id: str, revision: int, proposal_digest: str, operator: str) -> dict:  # 人工确认指定版本后返回持久化交接单。
        with self.write() as db:  # 审核检查、交接单及事件一并提交。
            row = self.row(db, case_id)  # 取画面上正在审核的案卷。
            existing = db.execute("SELECT receipt FROM finops_handoff WHERE case_id=?", (case_id,)).fetchone()  # 先确认是否已有交接单。
            if existing is not None:  # 用户可能因页面重试而重复提交同一次批准。
                receipt = loads(existing["receipt"])  # 查回原交接收据。
                if (receipt["review_revision"], receipt["proposal_digest"], receipt["operator"]) == (revision, proposal_digest, operator):  # 确认是同一个审核请求。
                    return receipt  # 返回同一张单据，保持幂等。
                raise Conflict("案卷已有其他交接审批记录")  # 阻止替换生效的原审批。
            if row["state"] != "review" or row["revision"] != revision or digest(loads(row["proposal"])) != proposal_digest:  # 校验审核绑定的案卷和提议。
                raise Conflict("审核版本已过期，请刷新后核对新提议")  # 避免审核之后被替换内容。
            case, proposal = loads(row["snapshot"]), loads(row["proposal"])  # 使用经程序校验且已持久化的数据。
            deploy = case["change"]["after"] or {}  # 提取发布后的归属信息。
            receipt = {  # 交付可另存、可查证的人工处置单。
                "ticket": "COST-" + case_id[:12].upper(), "case_id": case_id, "workload": case["key"], "source": case["source"],  # 保存业务归属键。
                "mode": case["mode"], "owner": deploy.get("owner") or "finops-triage", "operator": operator, "approved_at": self.clock(),  # 记录责任人和本地审批身份。
                "review_revision": revision, "proposal_digest": proposal_digest, "diagnosis": proposal["diagnosis"],  # 绑定人工所见的版本。
                "next_action": proposal["research"]["next_action"] if "research" in proposal else ACTIONS[proposal["diagnosis"]],  # 保留通过复核的后续动作。
                "evidence": facts(case),  # 保留既有账单与快照。
            }  # 完成交接单内容。
            if "research" in proposal:  # 后台调查的额外出处已冻结在同一提议。
                receipt["research"] = proposal["research"]  # 让下载文件可独立核对扩展证据。
            db.execute("INSERT INTO finops_handoff(case_id, receipt) VALUES (?, ?)", (case_id, json_text(receipt)))  # 唯一键约束每个案卷只出一张单。
            db.execute("UPDATE finops_case SET state='handed_off',revision=revision+1,updated=? WHERE id=?", (self.clock(), case_id))  # 刷新界面所见的业务状态。
            self.event(db, case_id, "handoff_approved", {"ticket": receipt["ticket"], "operator": operator, "revision": revision})  # 展示审批发生的时间与票据。
            return receipt  # 将交接单返回给审核用户。

    def resolve(self, case_id: str, request: CloseRequest, operator: str, *, transaction=None) -> dict:  # 根据已交接案卷版本登记并返回复盘收据。
        with (nullcontext(transaction) if transaction is not None else self.write()) as db:  # 复盘写入与案卷结束状态同时提交。
            row = self.row(db, case_id)  # 锁定本次操作对应的案卷。
            input_digest = digest(request.model_dump(mode="json"))  # 将确认信息与账单指纹绑定。
            existing = db.execute("SELECT receipt FROM finops_resolution WHERE case_id=?", (case_id,)).fetchone()  # 读取可能由之前请求生成的收据。
            if existing is not None:  # 复盘请求允许安全重放。
                receipt = loads(existing["receipt"])  # 恢复生效的复盘记录。
                # V0 关闭记录的摘要未包含新增的计量覆盖字段，旧收据只读重放。
                added = {"start","end","minutes","cpuCoreRequestAverage","cpuCoreUsageAverage"}
                legacy = request.model_dump(mode="json", exclude={"allocation":{"data":{"__all__":{"__all__":added}}}})
                if receipt["input_digest"] in {input_digest, digest(legacy)} and receipt["operator"] == operator:  # 检查同一个本地操作者与同一份结果。
                    return receipt  # 幂等返回首次生效的结果。
                raise Conflict("案卷已由其他复盘操作关闭")  # 防止覆盖审计历史。
            if row["state"] != "handed_off" or row["revision"] != request.revision:  # 只有已交接的案卷当前版本允许复盘关闭。
                raise Conflict("请先批准交接并刷新案卷版本")  # 让页面读到一致流程。
            case = loads(row["snapshot"])  # 从封存异常数据取得工作负载和比较窗口。
            receipt = {  # 生成可交接、可复核的最终操作记录。
                "decision": request.decision, "note": request.note.strip(), "operator": operator,  # 记录人工认定及身份。
                "verification": followup(case, request), "input_digest": input_digest, "closed_at": self.clock(),  # 保存程序按三期费用核对的结果。
            }  # 完成复盘来源与结论。
            db.execute("INSERT INTO finops_resolution(case_id,receipt) VALUES (?,?)", (case_id, json_text(receipt)))  # 保证每个案卷只有一次正式关闭。
            db.execute("UPDATE finops_case SET state='closed',revision=revision+1,updated=? WHERE id=?", (self.clock(), case_id))  # 保留新的可重开的历史状态。
            self.event(db, case_id, "case_closed", {"decision": request.decision, "operator": operator})  # 给轨迹追加复盘结论。
            return receipt  # 返回保存的业务收据。

    def row(self, db, case_id):  # 在现有连接内获取案卷，缺失时交给 HTTP 层返回 404。
        row = db.execute("SELECT * FROM finops_case WHERE id=?", (case_id,)).fetchone()  # 只查询明确的案卷 ID。
        if row is None:  # 查无对应业务记录。
            raise KeyError(case_id)  # 告诉调用方案卷不存在。
        return row  # 供现有事务继续处理。

    def active(self, db, case_id, token):  # 检查运行仍在活跃状态且令牌与租约都有效。
        row = self.row(db, case_id)  # 取得当前业务状态。
        if row["state"] != "running" or row["run_token"] != token or row["lease_until"] <= self.clock():  # 识别已被接管的执行。
            raise Conflict("调查租约已失效")  # 阻止晚返回的模型改写新结果。

    def detail(self, case_id: str) -> dict:  # 在同一读快照组装案卷、证据、事件和交接单。
        with closing(self.connect()) as db, db:  # 确保读取后正常清理连接。
            db.execute("BEGIN")  # 固定各表读取的一致视图。
            row = self.row(db, case_id)  # 读取单一案卷状态。
            proposal = loads(row["proposal"]) if row["proposal"] else None  # 解析当前待审核提议。
            events = db.execute("SELECT kind,at,payload FROM finops_event WHERE case_id=? ORDER BY seq", (case_id,)).fetchall()  # 回放调查执行历史。
            ticket = db.execute("SELECT receipt FROM finops_handoff WHERE case_id=?", (case_id,)).fetchone()  # 查询已生成的交接单。
            resolution = db.execute("SELECT receipt FROM finops_resolution WHERE case_id=?", (case_id,)).fetchone()  # 查找复盘关闭记录。
            background = (row["run_token"] or "").startswith("research:")  # 识别由后台自动处理的运行。
            return {  # 把工作台需要的内容集中在一个响应里。
                **loads(row["snapshot"]), "revision": row["revision"], "state": row["state"], "error": row["error"],  # 附上看板状态及版本。
                "recoverable": row["state"] == "running" and not background and row["lease_until"] <= self.clock(),  # 只有旧同步调查由用户重新领取。
                "background": background,  # 页面可按当前案卷选择轮询进度。
                "proposal": proposal, "proposal_digest": digest(proposal) if proposal else None,  # 将审核绑定信息返回前端。
                "events": [{"kind": e["kind"], "at": e["at"], "payload": loads(e["payload"])} for e in events],  # 显示证据与运行轨迹。
                "handoff": loads(ticket["receipt"]) if ticket is not None else None,  # 完成审批时提供可导出的单据。
                "resolution": loads(resolution["receipt"]) if resolution is not None else None,  # 已关闭案卷示出第三段费用或预期说明。
            }  # 结束业务详情响应。

    def queue(self) -> list[dict]:  # 返回最近的案卷摘要，供前端形成调查队列。
        with closing(self.connect()) as db:  # 查询结束后释放数据库连接。
            rows = db.execute("SELECT id,revision,state,snapshot FROM finops_case ORDER BY updated DESC,id LIMIT 100").fetchall()  # 以最新更新排序。
        items = []  # 只返回队列展示需要的小型字段。
        for row in rows:  # 从冻结案卷提取工作负载和费用变化。
            source = loads(row["snapshot"])  # 解码已保存的成本事实。
            items.append({"id": row["id"], "revision": row["revision"], "state": row["state"], "key": source["key"],  # 摘要保留路由到详情所需字段。
                          "delta": source["cost"]["delta"], "mode": source["mode"]})  # 区分费用变化与数据来源。
        return items  # 前端拿到独立队列。
