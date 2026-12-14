"""用 SQLite 管理后台调查的领用权、可恢复进度与案卷索引。"""

from contextlib import closing, nullcontext  # 每次短数据库查询结束后释放连接。
from json import loads  # 从 SQLite 读取既有快照和调查检查点。
from uuid import uuid4  # 给作业和每次执行租约独立生成编号。

from .evidence import json_text  # 按统一格式写入可回放状态。
from .research_checks import Constraint
from .research_memory import ENABLED
from .research_sources import Record, seed_records  # 冻结本案所有可见证据。
from .store import CaseStore, Conflict  # 复用现有案卷事务和版本保护。


MAX_RECORDS = 100  # 每案证据目录保持有界，全文档由原系统存放。
MAX_ATTEMPTS = 4  # 多次异常重启时保留可诊断的终态。


class ResearchQueue:  # 暴露取证作业与可索引的案卷查找。
    def __init__(self, store: CaseStore, *, lease_seconds: int = 90, profile: str = 'audited'):  # 复用同一个案卷库，测试可用独立时钟验证租约。
        if profile not in ENABLED:
            raise ValueError("未知的调查运行策略")
        self.profile = profile
        self.store, self.lease_seconds = store, lease_seconds  # 给后台和 HTTP 提供统一连接。
        with closing(store.connect()) as db:  # 启动时添加表和索引，已有数据不迁出。
            db.executescript("""
                CREATE TABLE IF NOT EXISTS finops_research_source (
                    case_id TEXT NOT NULL REFERENCES finops_case(id), id TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY(case_id,id)
                );
                CREATE TABLE IF NOT EXISTS finops_research_run (
                    id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES finops_case(id), request_revision INTEGER NOT NULL,
                    status TEXT NOT NULL, created REAL NOT NULL, lease_until REAL NOT NULL DEFAULT 0,
                    token TEXT, attempts INTEGER NOT NULL DEFAULT 0, step INTEGER NOT NULL DEFAULT 0,
                    checkpoint TEXT NOT NULL, evidence TEXT NOT NULL, question TEXT NOT NULL,
                    UNIQUE(case_id,request_revision)
                );
                CREATE INDEX IF NOT EXISTS finops_research_ready ON finops_research_run(status,lease_until,created);
                CREATE INDEX IF NOT EXISTS finops_case_scope ON finops_case(
                    json_extract(snapshot,'$.key[0]'),json_extract(snapshot,'$.key[1]'),id
                );
                CREATE INDEX IF NOT EXISTS finops_case_workload ON finops_case(json_extract(snapshot,'$.key[3]'),id);
                CREATE INDEX IF NOT EXISTS finops_case_owner ON finops_case(json_extract(snapshot,'$.change.after.owner'),id);
                CREATE INDEX IF NOT EXISTS finops_case_state ON finops_case(state,id);
            """)  # 两张新增表分别保存可复用证据和冻结后的运行状态。

    def add_sources(self, case_id: str, revision: int, records: list[Record]) -> int:  # 为当前版本补充真实来源记录并返回新版本。
        incoming = {item.id: item.model_dump_json() for item in records}  # 规范输入并确保记录编号唯一。
        if any(ref.startswith("ext-") for ref in incoming) or len(incoming) != len(records) or set(incoming) & {"cost-before","cost-after","deployment-before","deployment-after"}:  # 系统原生证据不接受覆盖。
            raise ValueError("证据编号重复或占用了系统来源编号")  # 用户可另选新编号。
        with self.store.write() as db:  # 保存材料与作废旧提议保持同一事务。
            row = self.store.row(db, case_id)  # 锁定需要补充的案卷。
            native = {r.id for r in seed_records(loads(row["snapshot"]))}
            if native.intersection(incoming):
                raise ValueError("不能覆盖系统采集证据")
            saved = dict(db.execute("SELECT id,body FROM finops_research_source WHERE case_id=?", (case_id,)))  # 读取现有记录以判定重试。
            if any(key in saved and saved[key] != body for key, body in incoming.items()):  # 附件已封存，只允许新增。
                raise Conflict("同编号证据内容已封存")  # 保持审批指向的旧证据不被更改。
            additions = {key: body for key, body in incoming.items() if key not in saved}  # 同一内容重复上传保持幂等。
            if not additions:  # 重复提交不会使审批版本过期。
                return row["revision"]  # 返回当前案卷版本。
            if row["revision"] != revision or row["state"] in {"running","closed","handed_off"}:  # 检查所见版本与当前状态。
                raise Conflict("当前案卷版本不能补充证据")  # 保护运行中和已交接的材料。
            if len(saved) + len(additions) > MAX_RECORDS - max(4, len(native)):
                raise ValueError("单案证据目录已达到容量上限")  # 明确本地系统的材料边界。
            db.executemany("INSERT INTO finops_research_source(case_id,id,body) VALUES(?,?,?)",  # 批量写入经核对的材料。
                           ((case_id, key, body) for key, body in additions.items()))  # 所有记录均绑定当前案卷。
            db.execute("UPDATE finops_case SET revision=revision+1,state='queued',proposal=NULL,error=NULL,updated=? WHERE id=?",  # 新证据需要重新调查。
                       (self.store.clock(), case_id))  # 推进版本以使旧审批失效。
            self.store.event(db, case_id, "research_sources_added", {"ids": sorted(additions), "revision": revision + 1})  # 保留用户补证的日志。
            return revision + 1  # 前端刷新并使用新版本启动。

    def enqueue(self, case_id: str, revision: int, question: str, required_cost_offsets=(), *, transaction=None, constraints=()) -> str:  # 将一个案卷版本加入后台队列，重复请求取回原作业。
        with (nullcontext(transaction) if transaction is not None else self.store.write()) as db:  # 让作业、案卷状态和事件原子生效。
            case = self.store.row(db, case_id)  # 确认请求指向已有案卷。
            if len(constraints)>6:
                raise ValueError("单个调查最多六组数值约束")
            checks = [Constraint.model_validate(rule).model_dump(mode="json") for rule in constraints]
            required = sorted(set(required_cost_offsets))  # 标准化调用方明确要求的账期偏移，顺序不改变调查含义。
            if len(required)>6 or any(type(d) is not int or not 1<=d<=28 for d in required):  # 为当期和基线保留引用位置。
                raise ValueError("必查窗口最多六个，范围为前 1 至 28 天")  # 拦截超出工具能力的目标。
            previous = db.execute("SELECT id,question,checkpoint FROM finops_research_run WHERE case_id=? AND request_revision=?", (case_id,revision)).fetchone()  # 查找同版本请求。
            if previous is not None:  # 浏览器重复点击时只登记一次。
                if loads(previous["checkpoint"]).get("constraints",[])!=checks:
                    raise Conflict("同版本工单的校验规则已经冻结")
                if previous["question"] != question or loads(previous["checkpoint"]).get("required_cost_offsets",[])!=required:  # 同一请求版本不得换调查内容。
                    raise Conflict("该案卷版本已经提交其他调查")  # 保留原作业。
                return previous["id"]  # 返回已建立的后台作业。
            if case["revision"] != revision or case["state"] not in {"queued","failed"}:  # 只接收明确待办或失败重跑的新版本。
                raise Conflict("案卷已更新，请刷新后提交调查")  # 阻止和旧调查抢占状态。
            snapshot = loads(case["snapshot"])  # 取真实窗口与证据。
            records = [r.model_dump(mode="json") for r in seed_records(snapshot)]  # 为案卷封存当时的基础证据。
            checkpoint = {"profile":self.profile,"constraints":checks,"pending":[],"receipts":[],"observed":[],"required_cost_offsets":required}
            if snapshot.get("monitor"):
                checkpoint["required_refs"] = [record["id"] for record in records]
                checkpoint["pending"] = [{"name":"read_evidence","args":{"evidence_id":ref},
                                          "call_id":"intake-"+ref,"origin":"monitor"}
                                         for ref in ("cost-before","cost-after")]
            records.extend(loads(row["body"]) for row in db.execute("SELECT body FROM finops_research_source WHERE case_id=? ORDER BY id",(case_id,)))  # 附上授权的补证。
            run_id, now = uuid4().hex, self.store.clock()  # 作业 ID 在接管时保持不变。
            db.execute("INSERT INTO finops_research_run(id,case_id,request_revision,status,created,checkpoint,evidence,question) VALUES(?,?,?,'queued',?,?,?,?)",  # 建立初始运行。
                       (run_id, case_id, revision, now, json_text(checkpoint), json_text(records), question))  # 等待执行器续写检查点。
            db.execute("UPDATE finops_case SET revision=revision+1,state='running',run_token=?,lease_until=0,error=NULL,updated=? WHERE id=?",  # 标记该案卷由后台调查接管。
                       ("research:" + run_id, now, case_id))  # 区别旧的同步调查拥有权。
            self.store.event(db, case_id, "research_queued", {"attempt": run_id, "revision": revision})  # 页面追踪排队到执行。
            return run_id  # 让调用方可查询作业。

    def status(self, run_id: str) -> dict:  # 读取工作台轮询所需的有限状态。
        with closing(self.store.connect()) as db:  # 快速读取单行。
            row = db.execute("SELECT id,case_id,status,attempts,step FROM finops_research_run WHERE id=?", (run_id,)).fetchone()  # 限制返回公开运行字段。
        if row is None:  # 任意未知编号仍由现有 HTTP 错误处理。
            raise KeyError(run_id)  # 不泄露其他信息。
        return dict(row)  # 显示运行状态和轮数。

    def take(self, concurrency: int) -> dict | None:  # 原子领取排队或失去租约的作业，限制同库并发。
        with self.store.write() as db:  # 多个线程争用时，只有一个能赠予新的令牌。
            now = self.store.clock()  # 比对队列中各租约。
            running = db.execute("SELECT count(*) FROM finops_research_run WHERE status='running' AND lease_until>?", (now,)).fetchone()[0]  # 并发以有效租约计算。
            if running >= concurrency:  # 到达全库并发预算。
                return None  # 等待下一次轮询。
            task = db.execute("SELECT * FROM finops_research_run WHERE status='queued' OR (status='running' AND lease_until<=?) ORDER BY created,id LIMIT 1",(now,)).fetchone()  # 按入队时间选待办。
            if task is None:  # 当前没有可执行作业。
                return None  # 不产生空运行轨迹。
            token = uuid4().hex  # 每次接管发放独立执行权。
            db.execute("UPDATE finops_research_run SET status='running',token=?,lease_until=?,attempts=attempts+1 WHERE id=?",  # 保存新租约和执行次数。
                       (token, now + self.lease_seconds, task["id"]))  # 防止被接管的执行者继续提交。
            db.execute("UPDATE finops_case SET lease_until=? WHERE id=?", (now + self.lease_seconds, task["case_id"]))  # 保持案卷和作业进度一致。
            snapshot = loads(self.store.row(db,task["case_id"])["snapshot"])  # 只从已入库账单确定允许查询的对象与时间。
            checkpoint = loads(task["checkpoint"])  # 直接加载上一执行者保存的待调用和已读事实。
            kind = "research_resumed" if task["attempts"] else "research_started"  # 展示是否从原检查点恢复。
            self.store.event(db, task["case_id"], kind, {"attempt":task["id"],"step":task["step"],  # 关联到同一次调查。
                             "pending":len(checkpoint["pending"]),"completed_calls":len(checkpoint["receipts"])})  # 保留接管时的实际进度。
            return {**dict(task),"token":token,"attempts":task["attempts"] + 1,"checkpoint":checkpoint,  # 交给执行循环。
                    "scope":snapshot["key"],"mode":snapshot["mode"],"windows":snapshot["windows"],
                    "monitor_trigger":snapshot.get("monitor",{}).get("trigger")}  # 恢复时沿用最初的账期和采集方式。

    def active(self, db, task):  # 所有进度和完成写入之前都验证当前执行者。
        row = db.execute("SELECT status,token,lease_until FROM finops_research_run WHERE id=?", (task["id"],)).fetchone()  # 找到现有租约。
        if row["status"] != "running" or row["token"] != task["token"] or row["lease_until"] <= self.store.clock():  # 识别晚返回或过期执行。
            raise Conflict("后台调查租约已失效")  # 废弃本次写入。

    def save(self, task: dict, kind: str, payload: dict):  # 原子保存待执行工具、观察和当次成功事件。
        with self.store.write() as db:  # 业务轨迹与恢复游标同时生效。
            self.active(db, task)  # 防止旧工作者推进游标。
            lease = self.store.clock() + self.lease_seconds  # 有实质进度时续租。
            db.execute("UPDATE finops_research_run SET checkpoint=?,step=?,lease_until=? WHERE id=?",  # 更新稳定检查点。
                       (json_text(task["checkpoint"]), task["step"], lease, task["id"]))  # 保存模型轮数与下一个可运行操作。
            db.execute("UPDATE finops_case SET lease_until=? WHERE id=?", (lease,task["case_id"]))  # 同步状态展示。
            self.store.event(db, task["case_id"], kind, {"attempt":task["id"],"step":task["step"],**payload})  # 持久化每一步展示信息。

    def finish(self, task, proposal: dict | None, reason: str):  # 完成调查并记录停止原因，成功产物进入已有审批流程。
        with self.store.write() as db:  # 后台任务终态与业务提议一起提交。
            self.active(db, task)  # 过期执行者不得写结果。
            db.execute("UPDATE finops_research_run SET status=?,token=NULL,lease_until=0 WHERE id=?",  # 重启时跳过已完成作业。
                       ("done" if proposal else "failed",task["id"]))  # 按是否有合法提议确定。
            db.execute("UPDATE finops_case SET revision=revision+1,state=?,proposal=?,error=?,run_token=NULL,lease_until=NULL,updated=? WHERE id=?",  # 恢复案卷的正常审批入口。
                       ("review" if proposal else "failed",json_text(proposal) if proposal else None,None if proposal else reason,self.store.clock(),task["case_id"]))  # 更新案卷到可审核或失败。
            self.store.event(db, task["case_id"], "research_stopped", {"attempt": task["id"], "step":task["step"],"reason":reason,  # 记录准确停止条件。
                             "proposal":proposal})  # 让工作台可以显示可核对的调查结果。

    def search(self, *, cluster="", namespace="", workload="", owner="", state="", after="", limit=40, since=None) -> dict:  # 为历史案卷按权限范围内的条件做游标分页。
        filters = {"json_extract(snapshot,'$.key[0]')":cluster,"json_extract(snapshot,'$.key[1]')":namespace,  # 聚合键和索引采用相同表达式。
                   "json_extract(snapshot,'$.key[3]')":workload,"json_extract(snapshot,'$.change.after.owner')":owner,"state":state}  # 提供精确字段的业务筛选。
        clauses, args = ["id>?"], [after]  # 用稳定案卷 ID 向后翻页。
        for key, value in filters.items():  # 有条件才加 SQL 过滤。
            if value:  # 使用绑定参数读数据库。
                clauses.append(key + "=?")  # 查询字段来自固定列表。
                args.append(value)  # 用户只控制绑定值。
        if since is not None:  # 支持按更新起点缩小历史查找窗口。
            clauses.append("updated>=?")  # 限定任意历史期的更新时间。
            args.append(since)  # 使用 UTC 的数值时间戳。
        with closing(self.store.connect()) as db:  # 分页只读取轻量摘要字段。
            rows = db.execute("""SELECT id,revision,state,updated,json_extract(snapshot,'$.key') AS scope,
                json_extract(snapshot,'$.mode') AS mode,json_extract(snapshot,'$.cost.delta') AS delta
                FROM finops_case WHERE """ + " AND ".join(clauses) + " ORDER BY id LIMIT ?", (*args,limit + 1)).fetchall()  # 多读一条判断是否还有下一页。
        items = [{**dict(row),"key":loads(row["scope"])} for row in rows[:limit]]  # 与原工作台案卷摘要格式兼容。
        return {"items":items,"next":items[-1]["id"] if len(rows) > limit else None}  # 后续请求使用最后一项编号。
