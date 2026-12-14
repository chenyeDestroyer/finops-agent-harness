/* 页面节点统一按 ID 获取。 */
const byId = (id) => document.getElementById(id);
/* 文本统一用 textContent 写入，来源文件中的标记不会进入 HTML。 */
const show = (id, value) => { byId(id).textContent = value; };
/* 将内部状态映射为工作人员看到的工单状态。 */
const labels = { queued: "待调查", running: "调查中", review: "待复核", failed: "调查失败", handed_off: "已交接", closed: "已复盘" };
/* 让录入助记用的来源名与真实采集一眼可区分。 */
const modes = { sample: "合成示例", export: "导入证据包", live: "OpenCost API" };
/* 显示接受审核的结构化模型结论。 */
const diagnoses = { rollout_correlated: "副本扩张与 CPU／内存费用上涨同时出现，交由服务负责人验证影响。", allocation_shift: "资源分量主导支出增长，交由成本负责人复核归属与分摊配置。", needs_evidence: "现有材料不足以解释增量，交接后需补充同期证据。", no_baseline: "基线缺少该工作负载，请补充历史分摊并核对是否为新增支出。" };
/* 用业务语言回放运行事件。 */
const eventTitles = { monitor_detected:"自动检测到异常", monitor_merged:"合并持续异常", monitor_recheck:"自动复查费用", imported: "已导入分摊", evidence_added: "已补齐发布证据", run_started: "开始调查", run_recovered: "接管中断调查", tool_read: "已读取证据", model_reply: "收到模型回复", proposal_saved: "已生成待复核结论", run_failed: "调查失败", handoff_approved: "已批准处置单", case_closed: "已完成处置复盘" };
/* 后台事件的真实参数与体积在轨迹中展开。 */
const researchTitles = { research_brief:"装配账单基线", research_sources_added:"已补充调查证据",research_queued:"已排队",research_started:"后台开始调查",research_resumed:"从检查点继续",research_context:"装配上下文",research_decision:"模型选择下一步",research_tool:"工具返回",research_rejected:"提议校验失败",research_proposal:"已保存待交付提议",research_stopped:"后台调查结束" };
/* 把 OpenCost 分量翻成账单操作员熟悉的标签。 */
const componentNames = { cpu: "CPU", gpu: "GPU", ram: "内存", pv: "持久卷", network: "网络", other: "其他" };
/* 工单选择与最新工作台能力由后端持久化记录驱动。 */
let selected = null;
/* 保存当前详情，以便审批绑定到页面实际显示的版本。 */
let detail = null;
/* 记录当前渲染的工单，切换时清除上次选择的模型或复盘草稿。 */
let renderedCaseId = null;
/* 保存最近一次获取的队列。 */
let queue = [];
/* 历史查找保存当前参数及本页的稳定游标。 */
let historyQuery = null;
/* 背景刷新沿用当前页位置。 */
let historyAfter = "";
/* 只有服务确认还有下一页才显示下一页按钮。 */
let historyNext = null;
/* 避免刷新覆盖进行中的审批或调查。 */
let busy = false;
/* 默认用离线规则，只有服务配置模型才显示模型开关。 */
let config = {};
/* 把整数微美元转换为两位小数的显示，正负保留在费用表。 */
const money = (value) => value == null ? "缺少基线" : new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: Math.abs(value) < 10000 ? 6 : 2 }).format(value / 1000000); // 小额实验账单保留最多六位小数。
/* 将采集时间和轨迹时间按本地时区显示。 */
const localTime = (value) => new Date(value).toLocaleString("zh-CN", { hour12: false });

/* api() 使用浏览器同源会话读取数据或提交 JSON，失败时向界面抛出服务端提示。 */
async function api(path, body) {
  const options = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json", "X-FinOps-Request": "1" }, body: JSON.stringify(body) }; // POST 使用项目现有请求标记。
  const response = await fetch(path, options); // 浏览器附带本机同源会话。
  const data = await response.json(); // 业务接口统一返回 JSON。
  if (!response.ok) throw new Error(data.error || "服务暂时无法完成请求"); // 显示后端提供的具体错误。
  return data; // 成功时返回业务数据。
}

/* node() 创建一项文本节点，供列表、表格和轨迹复用。 */
function node(tag, text, style) {
  const element = document.createElement(tag); // 用明确标签生成 DOM 对象。
  element.textContent = text; // 将成本名称和用户输入以普通文本展示。
  if (style) element.className = style; // 给金额或文本设置相应列布局。
  return element; // 由对应区域决定放在哪里。
}

/* setStatus() 将异步操作反馈发送给顶部可访问状态区。 */
function setStatus(message, error = false) {
  show("status", message); // 将处理结果展示给操作员。
  byId("status").classList.toggle("error", error); // 对错误增加可见文字色。
}

/* renderQueue() 根据状态筛选和当前选中工单重新生成队列。 */
function renderQueue() {
  const filter = byId("filter").value; // 读取用户正在查看的状态。
  const visible = queue.filter((item) => !filter || item.state === filter); // 从现有队列筛选，无需重读数据源。
  show("total", `${visible.length} / ${queue.length} 项`); // 显示筛选后数量及总数。
  const rows = visible.map((item) => { // 将每项转换为可访问的按钮。
    const button = node("button", "", "case-link"); // 浏览器提供默认键盘交互。
    button.type = "button"; // 阻止按钮被作为表单提交。
    button.setAttribute("aria-current", String(item.id === selected)); // 标记当前工单。
    button.append(node("strong", item.key[3], "case-name"), node("span", money(item.delta), item.delta == null ? "amount missing" : "amount")); // 标注工作负载与实际费用变化。
    const state = node("small", labels[item.state] || item.state, "case-state"); // 在队列里显示可阅读的业务状态。
    state.dataset.state = item.state; // 用轻量色彩标示状态。
    button.append(node("small", `${item.key[1]} · ${modes[item.mode] || item.mode}`), state); // 保留命名空间、来源和状态。
    button.addEventListener("click", () => perform(async () => { // 选择工单后重新加载证据。
      await refresh(item.id); // 读取所选工单并更新队列。
      byId("cases").querySelector('[aria-current="true"]')?.focus({ preventScroll:true }); // 恢复点击前的列表焦点，避免回到页面顶部。
    })); // 完成工单选择动作。
    const line = node("li", ""); // 保持队列列表语义。
    line.append(button); // 让按钮在当前行显示。
    return line; // 交给队列统一替换。
  }); // 完成队列渲染数据。
  byId("cases").replaceChildren(...(rows.length ? rows : [node("li", "当前没有匹配的工单。")])); // 合理展示空状态。
}

/* renderWindows() 根据工单的基线、异常和可选复盘分摊，绘出同一比例尺上的柱形。 */
function renderWindows(record) {
  const points = [ // 默认比较当前工单的两段核算。
    { label:"基线", value:record.cost.before?.total }, // 基线缺失时保留缺数据说明。
    { label:"异常期", value:record.cost.after.total, style:"spike" }, // 用洋红标记被调查的费用。
  ]; // 将记录中的两段原始金额交给显示层。
  const verification = record.resolution?.verification; // 只有核验回落的工单包含第三期真实费用。
  if (verification) points.push({ label:"复盘期", value:verification.allocation.total, style:"followup" }); // 用第三期分摊值补齐柱形。
  const values = points.flatMap((point) => point.value == null ? [] : [point.value]); // 缺失账单不参与比例尺。
  const minimum = Math.min(0, ...values); // 让抵扣值有位置显示在零线下。
  const span = Math.max(0, ...values) - minimum || 1; // 相同零值也能正常计算样式。
  const rows = points.map(({ label, value, style }) => { // 将每个窗口变成一个可读取的图形栏。
    const item = node("li", ""); // 保存柱形旁的金额和文字。
    const track = node("span", "", "column-track"); // 用 CSS 提供共享比例尺的辅助网格。
    track.setAttribute("aria-hidden", "true"); // 读屏直接读金额与时段。
    track.style.setProperty("--zero", `${-minimum / span * 100}%`); // 若发生抵扣，把零线移到正负分界处。
    if (value) { // 缺失或为零的费用没有柱高，金额文本仍保留各自含义。
      const bar = node("span", "", `column-bar ${style || ""}`); // 以阶段样式区分异常与复盘。
      bar.style.setProperty("--start", `${(Math.min(0, value) - minimum) / span * 100}%`); // 定位该金额与零线间的最低点。
      bar.style.setProperty("--count", `${Math.abs(value) / span * 100}%`); // 按绝对费用占比例尺的长度绘制。
      track.append(bar); // 加入当前窗口的比例柱。
    } // 缺基线时保留轨道与文字提示。
    item.append(node("strong", money(value), "chart-value"), track, node("span", label)); // 显示金额、图形与对应时段。
    return item; // 交给费用图表统一替换。
  }); // 生成所有已有核算期。
  byId("cost-windows").replaceChildren(...rows); // 把新工单的真实窗口替换进图表。
}

/* renderRunSummary() 从最近一次已保存的执行事件计算取证和 token，旧记录留在下方轨迹。 */
function renderRunSummary(events) {
  const last = events.findLast((event) => ["run_started","run_recovered","research_started","research_resumed","research_queued"].includes(event.kind)); // 获取最近一次同步或后台调查。
  const summary = byId("run-summary"); // 定位工作台的执行摘要。
  summary.hidden = !last?.payload.attempt; // 尚未启动时隐藏空统计。
  byId("trace-jump").hidden = summary.hidden; // 仅在存在执行记录时提供快捷定位。
  if (summary.hidden) return; // 当前没有可归属的执行尝试。
  const run = events.filter((event) => event.payload.attempt === last.payload.attempt); // 仅统计和最近一次运行同令牌的事件。
  const reads = run.filter((event) => event.kind === "tool_read" || event.kind === "research_tool").length; // 统计该执行的实际工具回执。
  const replies = run.filter((event) => event.kind === "model_reply" || event.kind === "research_decision"); // 找到同一运行的模型回复。
  const counts = replies.flatMap((event) => Number.isFinite(event.payload.usage?.total_tokens) ? [event.payload.usage.total_tokens] : []); // 只读取提供方明确返回的 token 用量。
  const usage = !replies.length ? "" : counts.length !== replies.length ? " · token 用量未完整返回" : ` · ${counts.reduce((sum, value) => sum + value, 0).toLocaleString("zh-CN")} token`; // 忠实显示确知的总用量。
  const reused = replies.reduce((n, e) => n + (e.payload.reused?.length ?? 0), 0);
  const background = last.kind.startsWith("research_"); // 同一后台运行的多次接管共享作业 ID。
  summary.textContent = `最近运行 · ${background ? "后台调查" : last.payload.mode === "model" ? "模型调查" : "规则调查"} · ${reads} 次${background ? "工具调用" : "证据读取"}${usage}${reused ? ` · 复用 ${reused} 次` : ""}`; // 保留旧调查的准确描述。
}

/* renderDetail() 展示冻结成本、发布证据及操作员可以执行的下一步。 */
function renderDetail(record) {
  byId("case-body").hidden = !record; // 没有选择时隐藏所有明细字段。
  byId("state").hidden = !record; // 无工单时不显示上一条状态。
  if (!record) { // 没有查询结果时也避免显示上一工单的标题。
    show("case-title","工单详情"); // 恢复默认标题。
    show("case-meta","选择工单以查看费用、变更和处理进展。"); // 提供下一步提示。
    return; // 等有实际选中项再显示详情。
  } // 保持空结果界面可读。
  if (renderedCaseId !== record.id) { // 变化的工单应使用自己的操作输入。
    byId("model").checked = false; // 模型选项必须由操作员对新工单重新选择。
    byId("history-offsets").value = ""; // 不把旧工单的强制窗口带入下一次调查。
    byId("research-question").value = ""; // 切换时清除另一工单的输入。
    byId("resolution-form").reset(); // 清理另一个工单未提交的复盘文本和文件。
    byId("followup-field").hidden = true; // 按默认结案方式收起第三期上传。
    renderedCaseId = record.id; // 记住已经完成初始化的工单。
  } // 同一工单刷新时保留正在输入的内容。
  show("case-title", record.key[3]); // 显示当前工作负载名。
  show("state", labels[record.state]); // 显示实际数据库状态。
  byId("state").dataset.state = record.state; // 根据文字状态使用相应颜色。
  const dataLabel = record.source === "finops-benchmark" ? "合成评测数据" : modes[record.mode]; // 避免将合成实验误读为真实集群。
  show("case-meta", `${record.key.slice(0, 3).join(" / ")} · ${dataLabel} · 负责人 ${record.change.after?.owner || "finops-triage"} · 版本 ${record.revision}`); // 展示资源归属与审核版本。
  show("before", money(record.cost.before?.total)); // 基线没有分摊时明确提示。
  show("after", money(record.cost.after.total)); // 显示当前窗口总量。
  show("delta", money(record.cost.delta)); // 显示程序算出的账单变化。
  byId("delta").classList.toggle("missing", record.cost.delta == null); // 用橙色和文字共同表示缺少基线。
  byId("monitor-case").hidden = !record.monitor;
  if (record.monitor) {
    const triggers = {increase:"费用突增", change:"部署变更后费用上涨", expiry:"临时授权到期后费用仍高"};
    const check = record.events.findLast(e=>e.kind==="monitor_recheck")?.payload;
    const text = {incomplete:"计量不完整，等待下期",still_high:"费用仍高于回落门槛",identity:"等待核实部署身份",not_restored:"副本尚未稳定恢复",recovered:"完整账期已确认回落"};
    const info = check ? text[check.status] : record.state==="handed_off" ? "等待交接后的完整账期" : "";
    show("monitor-case", [triggers[record.monitor.trigger], info].filter(Boolean).join(" · "));
  }
  renderWindows(record); // 显示此次业务处置的实际核算窗口。
  renderRunSummary(record.events); // 从存储的轨迹推导本次调查摘要。
  const period = record.resolution?.verification?.window; // 已核验的第三期也属于工单证据。
  const windows = period ? [...record.windows, period] : record.windows; // 将费用图中的所有核算期映射到完整时间段。
  const timeLabels = ["基线", "异常期", "复盘期"]; // 为同一顺序下的柱形标明各时段。
  byId("windows").replaceChildren(...windows.map((w, i) => node("li", `${timeLabels[i]} · ${localTime(w.start)} 至 ${localTime(w.end)}`))); // 保留每个核算窗的准确时间。
  const components = Object.entries(record.cost.components).sort((a,b) => Math.abs(b[1]) - Math.abs(a[1])); // 按变化绝对值展示主要费用分量。
  byId("components").replaceChildren(...components.map(([name, amount]) => { // 将各分量按接口保证的精度格式化。
    const row = node("tr", ""); // 新建对应证据行。
    row.append(node("td", componentNames[name] || name), node("td", money(amount))); // 第一列是可读分量，第二列是实际金额。
    return row; // 保持表格关联。
  })); // 把所有分量出现在同一张表。
  byId("deployment").replaceChildren(...["before", "after"].map((side) => { // 并排展示发布证据。
    const entry = record.change[side]; // 读取当前工单指定时点的发布快照。
    const view = node("div", ""); // 给短字段和原始资源请求预留空间。
    view.append(node("strong", side === "before" ? "变更前" : "变更后")); // 用最少文本标记时点。
    if (!entry) view.append(node("p", "暂无快照")); // 明确缺失发布证据。
    else view.append(node("p", `修订 ${entry.revision || "未知"} · ${entry.replicas} 个副本`), node("pre", JSON.stringify(entry.requests, null, 2))); // 展示可核对的资源申请。
    return view; // 在对应的证据区域展示。
  })); // 更新完整前后发布对照。
  const research = record.proposal?.research; // 后台调查额外提供结构化诊断。
  const decisionLabel = research?.status === "needs_evidence" ? "待补证" : "调查建议"; // 以提议状态区分待补材料与可以复核的判断。
  show("diagnosis", record.error || (research && `${decisionLabel} · ${research.summary} · 建议核对 ${research.next_action}`) || diagnoses[record.proposal?.diagnosis] ||
       (record.background ? "后台调查进行中，可以查看运行轨迹。" : record.recoverable ? "调查已中断，可以重新领取工单。" : "尚未完成调查。")); // 用正在运行或实际提议提示操作者。
  byId("citations").replaceChildren(); // 避免把上个工单的引用留在页面中。
  for (const id of record.proposal?.citations || []) { // 每种引用由服务验证确实读取过。
    if (research?.evidence[id]) { // 新来源展示可单独核对的证据对象。
      const panel = node("details",""); // 用原生展开控件展示数值和资料。
      panel.append(node("summary",research.evidence[id].title),node("pre",JSON.stringify(research.evidence[id],null,2))); // 展示实际引用内容。
      byId("citations").append(panel); // 放在提议下方。
      continue; // 旧证据仍可按固定位置跳转。
    } // 后台材料与旧入口证据兼容。
    const link = node("a", id === "COST" ? "费用证据" : "发布证据"); // 将内部引用转成界面可读文本。
    link.href = id === "COST" ? "#cost-proof" : "#deployment-proof"; // 在工作台中锚定相应证据。
    byId("citations").append(link, "　"); // 在提议下留下可点击入口。
  } // 完成工单引用展示。
  const canRun = ["queued", "failed"].includes(record.state) || record.recoverable; // 只有待调查、失败或租约过期时能再次运行。
  byId("model-field").hidden = !config.model || !canRun || record.recoverable; // 已有旧执行的恢复沿用旧入口。
  showResearchFields(record); // 为当前工单单独判断是否允许自定义必查窗口。
  byId("add-source").hidden = !["queued","failed","review"].includes(record.state); // 在允许变更证据的业务状态显示上传。
  byId("run").hidden = !canRun; // 防止用户在已完成工单上触发新调用。
  show("run", record.recoverable ? "接管并重跑" : record.state === "failed" ? "重新调查" : "开始调查"); // 按业务状态调整行为名称。
  byId("approve").hidden = record.state !== "review"; // 只开放审核实际可用的提议。
  byId("handoff").hidden = !record.handoff; // 批准后才呈现业务交付物。
  byId("handoff").href = `/api/cases/${record.id}/handoff`; // 从服务下载批准时保存的单据。
  show("handoff", record.handoff ? `下载 ${record.handoff.ticket}` : "下载处置单"); // 使用可见编号帮助跨团队交接。
  byId("resolution-panel").hidden = !record.handoff; // 只有已批准的工单可核算处置结果。
  byId("resolution-form").hidden = Boolean(record.resolution); // 关闭后的工单显示业务收据。
  const verification = record.resolution?.verification; // 取费用是否下降的程序复核结果。
  show("resolution-result", record.resolution ? `${verification ? `已核验回落 ${money(verification.reduction_micros)}` : "已确认预期变更"} · ${record.resolution.note}` : ""); // 显示复盘结果和核验金额。
  const opened = new Set([...byId("events").querySelectorAll("details[open]")].map((el) => el.dataset.event)); // 刷新时保留已展开的轨迹。
  byId("events").replaceChildren(...record.events.map((event,index) => { // 将持久化事件按原顺序放进轨迹。
    const line = node("li", ""); // 使用列表项保留读屏顺序。
    const extra = (event.payload.origin==="brief" ? "预读本工单账单" : "") || (event.payload.origin==="monitor" ? "监控层读取固定账单" : "") || event.payload.error || event.payload.ticket || (event.kind === "research_rejected" ? event.payload.reason : "") || event.payload.mode || (event.payload.usage?.total_tokens ? `${event.payload.usage.total_tokens} token` : ""); // 显示实际处理结果或模型用量。
    line.append(node("b", eventTitles[event.kind] || researchTitles[event.kind] || event.kind), "  ", node("time", localTime(event.at * 1000)), "  ", extra); // 轨迹同时显示动作和发生时间。
    if (event.kind === "research_context" && event.payload.context?.facts) {
      const { context, bytes, limit, final_reason } = event.payload;
      line.append(node("div", `关键事实 ${context.facts.length} 条 · 动态材料 ${bytes}/${limit} 字节` +
        (context.ledger?.length ? " · 对账辅助 "+context.ledger.length+" 条" : "") +
        (final_reason === "repair" ? " · 仅修正交付内容，不再取证" : "") +
        (final_reason === "no_progress" ? " · 连续两轮没有新证据，转入最终答复" : "")));
    }
    if (event.kind === "research_decision" && event.payload.reused?.length) {
      line.append(node("div", "复用已读证据 · " + event.payload.reused.map(r => r.id).join("、")));
    }
    if (event.kind === "research_proposal" && event.payload.escalation) {
      line.append(node("div", "转人工补证 · " + event.payload.escalation.reason));
    }
    if (event.kind === "research_stopped") {
      const reasons = { no_progress: "无新证据，未取得有效提议", token_budget: "已达到累计 token 限额", context_budget: "必要材料超过上下文上限" };
      if (reasons[event.payload.reason]) line.append(node("div", reasons[event.payload.reason]));
    }
    if (event.kind === "research_tool" && Number.isFinite(event.payload.elapsed_ms)) { // 旧轨迹缺少耗时字段时维持原样。
      const { result, elapsed_ms, parallel_batch } = event.payload; // 读取按调用顺序保存的执行数据。
      const source = result?.evidence; // 使用后端实际返回的来源，避免把查询请求当成证据。
      const label = result?.error || (source ? `${source.origin} · ${source.title}${result.cached ? "（复用工单）" : ""}` : ""); // 单独标明未命中及上游失败。
      line.append(node("div", [label, parallel_batch ? "同轮并发" : "顺序执行", `${elapsed_ms} ms`].filter(Boolean).join(" · "))); // 便于比较同轮调用及其实际耗时。
    } // 详细参数和原始回执仍可在下方展开。
    if (event.kind.startsWith("research_") || event.kind.startsWith("monitor_")) { // 展示当轮实际工具参数和输入证据。
      const definition = node("details",""); // 用可展开控件呈现结构化运行数据。
      definition.dataset.event = `${record.id}:${index}`; // 将展开状态绑定同一工单事件。
      definition.open = opened.has(definition.dataset.event); // 轮询不会关闭已经打开的条目。
      definition.append(node("summary",`查看详情${event.payload.step ? ` · 第 ${event.payload.step} 轮` : ""}${event.payload.name ? ` · ${event.payload.name}` : ""}`),  // 让用户选择关注的工具和轮次。
                        node("pre",JSON.stringify(event.payload,null,2))); // 无 HTML 解释地展示实际参数、上下文和结果。
      line.append(definition); // 添加到同一运行轨迹。
    } // 既有特定证据链接继续保留。
    if (event.payload.source_id) { // 对工具读证据的回执提供相应定位。
      const proofLink = node("a", event.payload.source_id === "COST" ? "费用" : "发布快照"); // 使用业务语言显示来源。
      proofLink.href = event.payload.source_id === "COST" ? "#cost-proof" : "#deployment-proof"; // 让用户通过轨迹回到证据内容。
      line.append("  ", proofLink); // 给回执附上可操作的证据定位。
    } // 结束工具证据回执的界面处理。
    return line; // 放回对应工单的运行记录。
  })); // 完成界面更新。
}

/* refresh() 重新读取队列与当前工单，保持前端基于数据库。 */
async function refresh(preferred = selected) {
  if (historyQuery) { // 已进入历史检索时按服务端过滤和游标分页。
    const params = new URLSearchParams({ ...historyQuery,state:byId("filter").value,after:historyAfter }); // 只把业务表单条件发给本机接口。
    const matches = await api(`/api/case-search?${params}`); // 取得当前页摘要。
    queue = matches.items; // 更新可点击工单。
    historyNext = matches.next; // 保留服务器给出的下页位置。
  } else { // 正常首页显示最近更新的工单。
    queue = await api("/api/cases"); // 既有入口仍可直接打开工单。
    historyNext = null; // 最近列表无需历史游标。
  } // 将下页与退出动作匹配当前浏览模式。
  byId("history-next").hidden = !historyNext; // 末页不提供无效动作。
  byId("history-reset").hidden = !historyQuery; // 用户可随时返回最近列表。
  selected = preferred || queue[0]?.id || null; // 初次打开时优先显示最新工单。
  detail = selected ? await api(`/api/cases/${selected}`) : null; // 取得待审批版本及证据。
  renderQueue(); // 更新队列和选择标记。
  renderDetail(detail); // 更新工单详情。
}

/* perform() 对一个异步界面动作加防重入保护并呈现错误。 */
async function perform(operation) {
  if (busy) return; // 避免多次点击并发改写页面。
  busy = true; // 将用户动作锁定到当前异步事务。
  for (const id of ["run", "approve", "sample", "refresh", "import-file","add-source"]) byId(id).disabled = true; // 防止重复授权和上传。
  try { await operation(); } // 运行当前用户实际点击的业务动作。
  catch (error) { setStatus(error.message, true); } // 保留错误让操作者按提示修改。
  finally { // 请求结束后恢复页面操作。
    busy = false; // 允许新的操作立即开始。
    for (const id of ["run", "approve", "sample", "refresh", "import-file","add-source"]) byId(id).disabled = false; // 恢复可见控件。
  } // 保持所有操作均能清除忙碌标记。
}

/* importFrom() 执行采集或导入，立即定位到首个命中的工单。 */
async function importFrom(path, bundle) {
  setStatus("正在读取费用窗口…"); // 告知上游可能需要等待。
  const result = await api(path, bundle); // 让后端做完整的风险和业务阈值检查。
  await refresh(result.cases[0] || selected); // 命中后打开工单，否则保留原先选择。
  setStatus(result.cases.length ? `已加载 ${result.cases.length} 个待核对的工作负载。` : "本批费用变化低于调查阈值。"); // 显示扫描结果。
}

/* 浏览器打开时加载后端能力和已有工单。 */
perform(async () => {
  config = await api("/api/config"); // 了解模型、采集和当前审批身份。
  show("actor", `本地操作员 · ${config.actor}`); // 将当前审核者展示在顶部。
  byId("collect").hidden = !config.opencost; // 只给实际连接配置提供采集入口。
  await refresh(); // 从持久化队列恢复首次显示。
}); // 结束页面初始化。
/* 载入固定的合成样例包以演示完整流程。 */
byId("sample").addEventListener("click", () => perform(() => importFrom("/api/sample", {})));
/* 按用户选择刷新界面和租约状态。 */
byId("refresh").addEventListener("click", () => perform(async () => { await refresh(); await loadMonitor(false); }));
/* 筛选当前队列状态。 */
byId("filter").addEventListener("change", () => { // 历史模式的筛选应用到整个工单库。
  if (!historyQuery) return renderQueue(); // 保留首页当前队列的常规筛选。
  perform(async () => { historyAfter = ""; await refresh(null); }); // 切换过滤条件从第一页开始。
}); // 让后端和当前页使用同一状态条件。
/* 按输入检索工作负载和历史工单。 */
byId("history-form").addEventListener("submit",(event) => {
  event.preventDefault(); // 检索留在当前工作台。
  perform(async () => { // 读取输入并用标记好的参数开始搜索。
    const data = Object.fromEntries(new FormData(byId("history-form"))); // 把业务表单字段读成查询参数。
    if (data.since) data.since = Math.floor(new Date(data.since).getTime()/1000); // 将本地时间换成数据库使用的秒。
    else delete data.since; // 无时间条件时查全部范围。
    historyQuery = data; // 保存后续翻页要用的同一组条件。
    historyAfter = ""; // 新检索进入第一页。
    await refresh(null); // 在查询结果中选择首条。
  }); // 使用既有的错误与进度提示。
}); // 注册服务端历史检索。
/* 翻到下一页时继续使用当前过滤条件。 */
byId("history-next").addEventListener("click",() => perform(async () => { historyAfter = historyNext || ""; await refresh(null); }));
/* 清除历史筛选并返回最近工单。 */
byId("history-reset").addEventListener("click",() => perform(async () => { historyQuery = null; historyAfter = ""; await refresh(null); }));
/* 只有用户启用模型时才展开调查问题。 */
function showResearchFields(record) { // 同步模型开关、工单归属和受支持的账期长度。
  const hidden = byId("model-field").hidden || !byId("model").checked; // 规则路径保留原布局。
  byId("research-question-field").hidden = hidden; // 模型开启时显示调查目标。
  const current = record?.windows?.[1]; // 选择异常期作为相对时间的基准。
  const canQuery = current && record.mode === "live" && record.key[0] === config.history_cluster && Date.parse(current.end)-Date.parse(current.start) <= 7*86400000; // 保持与服务端的授权范围一致。
  byId("history-offsets-field").hidden = hidden || !canQuery; // 离线材料不提供跨期读取入口。
} // 结束调查字段联动。
byId("model").addEventListener("change",() => showResearchFields(detail)); // 用户切换模型时立即更新可用字段。
/* 点击补证允许操作员选择一个实际 JSON 证据包。 */
byId("add-source").addEventListener("click",() => byId("source-file").click());
/* 发送当前工单和真实证据，由服务校验版本。 */
byId("source-file").addEventListener("change",() => perform(async () => {
  const input = byId("source-file"); // 读取实际选择的文件。
  const file = input.files[0]; // 浏览器授权读取当前文件。
  input.value = ""; // 同一文件可再次提交。
  if (!file) return; // 用户取消文件选择。
  if (file.size>4*1024*1024) throw new Error("证据文件不能超过 4 MiB"); // 避免处理超过后端上限的正文。
  const records = JSON.parse(await file.text()); // 文件应为通用证据对象数组。
  await api(`/api/cases/${detail.id}/sources`,{revision:detail.revision,records}); // 绑定用户刚看到的工单版本。
  await refresh(); // 刷新工单、作废旧提议后的业务状态。
  setStatus("证据已补进当前工单。"); // 向操作者确认写入完成。
})); // 处理本地证据文件。
/* 原生按钮同时支持键盘与鼠标打开浏览器文件选择器。 */
byId("import-file").addEventListener("click", () => byId("file").click());
/* 解析选中的导入文件，然后使用统一费用导入接口。 */
byId("file").addEventListener("change", () => perform(async () => {
  const file = byId("file").files[0]; // 从用户选择的文件句柄读取。
  byId("file").value = ""; // 允许再次选择同一个文件用于幂等重放。
  if (!file) return; // 取消文件选择时无需发请求。
  if (file.size > 4 * 1024 * 1024) throw new Error("请选择小于 4 MiB 的证据包"); // 在浏览器先校验体积。
  await importFrom("/api/import", JSON.parse(await file.text())); // 把账单与快照交给服务。
})); // 完成证据包选择逻辑。
/* 从页面选中的时间与可选 Deployment 快照采集真实费用。 */
byId("capture-form").addEventListener("submit", (event) => {
  event.preventDefault(); // 让浏览器保持在工作台。
  perform(async () => {
    const form = new FormData(event.currentTarget || byId("capture-form")); // 读取用户填入的四个时间和快照。
    const iso = (key) => new Date(form.get(key)).toISOString(); // 把本机时间转成带时区的 API 值。
    const request = { source_name: form.get("source_name"), baseline: { start: iso("baseStart"), end: iso("baseEnd") }, current: { start: iso("nowStart"), end: iso("nowEnd") }, min_delta_usd: form.get("min_delta_usd") }; // 按采集契约构造请求。
    const cluster = form.get("snapshot_cluster"); // 接收操作者填入的集群标识。
    if (cluster) request.snapshot_cluster = cluster; // 只有有标识时才随快照关联。
    for (const field of ["deployments_before", "deployments_after"]) { // 独立读取两个可选快照。
      const file = form.get(field); // 从表单取得文件对象。
      if (file.size > 4 * 1024 * 1024) throw new Error("发布快照超过 4 MiB"); // 防止浏览器处理大文件。
      if (file.size) request[field] = JSON.parse(await file.text()); // 将文件中的真实 DeploymentList 放入采集请求。
    } // 完成两份发布证据的校验。
    await importFrom("/api/collect", request); // 采集并打开首个工单。
  }); // 将异步结果反馈回工作台。
}); // 完成 OpenCost 表单监听。
/* 运行调查，审批内容仍以服务端产物为准。 */
byId("run").addEventListener("click", () => perform(async () => {
  if (config.model && byId("model").checked && !detail.recoverable) { // 显式开启模型才允许后台取证。
    const question = byId("research-question").value.trim(); // 用本案输入覆盖默认问题。
    const body = question ? {revision:detail.revision,question} : {revision:detail.revision}; // 保留服务端默认任务。
    const offsets = byId("history-offsets").value.trim(); // 只接收操作员主动指定的天数。
    if (!byId("history-offsets-field").hidden && offsets) { // 空白时保留模型自由选择的默认路径。
      const days = offsets.split(/[,，]/).map(value => Number(value.trim())); // 同时支持中文、英文逗号。
      if (days.length>6 || days.some(day=>!Number.isInteger(day) || day<1 || day>28)) throw new Error("请填 1 至 28 的整数，最多 6 个，用逗号分隔"); // 在提交前提示超出查询范围的输入。
      body.required_cost_offsets = [...new Set(days)]; // 对重复窗口只做一次覆盖检查。
    } // 已指定范围仍由服务端验证。
    await api(`/api/cases/${detail.id}/research`,body); // 请求只负责入队。
    await refresh(); // 页面立即显示后台执行状态。
    setStatus("已加入后台调查，可以继续查看其他工单。"); // 说明用户可继续操作。
    return; // 由后台队列继续执行。
  } // 旧规则路径仍可完成并立即返回。
  setStatus("正在调查并保存工具轨迹…"); // 展示影响当前工单的操作。
  const result = await api(`/api/cases/${detail.id}/investigate`, { revision: detail.revision }); // 旧规则模式按当前版本同步执行。
  await refresh(); // 读取已写入的全部运行轨迹。
  setStatus(result.error || "调查完成，等待人工复核。", Boolean(result.error)); // 说明实际结果。
})); // 完成调查动作。
/* 只刷新打开的后台工单，编辑与切换期间不覆盖页面。 */
setInterval(async () => {
  if (busy || document.hidden || !detail?.background) return; // 当前没有需要自动查看的进度。
  const before = detail; // 记录此请求起点，避免慢响应覆盖手动切换。
  try { // 后台刷新错误由操作员的刷新按钮可重新检查。
    const current = await api(`/api/cases/${before.id}`); // 读取新增持久化事件。
    if (busy || detail !== before || (current.revision === before.revision && current.events.length === before.events.length)) return; // 避免重复渲染和跨工单响应。
    detail = current; // 使用实际后台进度。
    renderDetail(current); // 展示新回执与最终可审核状态。
    if (!current.background) { // 调查退出后同步当前队列的状态标签。
      queue = queue.map((item) => item.id===current.id ? {...item,state:current.state,revision:current.revision} : item); // 修改当前页相符工单。
      renderQueue(); // 显示已待审或失败。
      setStatus(current.error || "后台调查结束，可以查看提议和轨迹。",Boolean(current.error)); // 更新当前执行结果。
    } // 后台运行期间保留操作者正在看的轨迹。
  } catch { /* 页面保持最近可用的调查状态。 */ } // 临时请求失败不覆盖其他内容。
},1500); // 以有界的间隔刷新当前工单。
/* 批准服务器确认的这一份提议并生成交接记录。 */
byId("approve").addEventListener("click", () => perform(async () => {
  const receipt = await api(`/api/cases/${detail.id}/approve`, { revision: detail.revision, proposal_digest: detail.proposal_digest }); // 将当前版本和指纹一起提交。
  await refresh(); // 让生效的票据和审核轨迹显示到页面。
  setStatus(`处置单 ${receipt.ticket} 已生成，负责人 ${receipt.owner}。`); // 反馈可交接的真实产物。
})); // 完成人工审批。
/* 选择实际回落时才要求上传后续分摊文件。 */
byId("decision").addEventListener("change", () => { byId("followup-field").hidden = byId("decision").value !== "verified_reduction"; });
/* 关闭工单前由后端核查第三段账单与异常费用。 */
byId("resolution-form").addEventListener("submit", (event) => {
  event.preventDefault(); // 保持用户停留在当前工单。
  perform(async () => {
    const decision = byId("decision").value; // 取人工选择的结案类型。
    const request = { revision: detail.revision, decision, note: byId("note").value }; // 绑定复盘到已交接的工作负载版本。
    if (decision === "verified_reduction") { // 实际回落必须通过第三期账单证明。
      const file = byId("followup").files[0]; // 读取操作者选中的原始分摊文件。
      if (!file || file.size > 4 * 1024 * 1024) throw new Error("请选择小于 4 MiB 的复核文件"); // 在交给服务前检查文件。
      const evidence = JSON.parse(await file.text()); // 解析出后续窗口和实际分摊。
      request.window = evidence.window; // 请求端只提供经过后端校验的窗口。
      request.allocation = evidence.allocation; // 保存对应原始费用返回。
    } // 关闭实际降费特有的输入路径。
    await api(`/api/cases/${detail.id}/resolve`, request); // 由交易式存储层保存证据和结果。
    byId("resolution-form").reset(); // 关闭后清理下一个工单不需要的输入。
    byId("followup-field").hidden = true; // 下次恢复默认的结案模式。
    await refresh(); // 刷新持久化工单和已保存的复盘。
    setStatus("复盘记录已保存，工单已关闭。"); // 显示操作真实结果。
  }); // 页面状态和错误统一在执行器处理。
}); // 结束复盘表单绑定。

let monitorPending = false;
let monitoring = true;
const stamp = value => value ? new Date(value*1000).toLocaleTimeString("zh-CN", {hour12:false}) : "—";

function renderMonitor(data) {
  byId("monitor").hidden = !data.enabled;
  byId("monitor-help").hidden = data.enabled;
  byId("scan-now").hidden = !data.enabled;
  monitoring = data.enabled;
  if (!data.enabled) return;
  const scan = data.scans[0];
  const totals = data.totals;
  const good = data.watch==="online";
  const signal = byId("watch-state");
  signal.dataset.ready = String(good);
  signal.textContent = {online:"Watch 在线",syncing:"重新同步",retrying:"等待重连",starting:"正在连接"}[data.watch];
  show("agent-state", data.auto ? "Agent 自动调查" : "自动建单 · 手动调查");
  show("monitor-scope", [data.cluster,data.namespace,data.workload].filter(Boolean).join(" / "));
  show("intro-copy", data.context+" · 每 "+data.interval/60+" 分钟核对费用与部署");
  show("scan-time",data.scan==="running" ? "正在扫描费用…" : "上次扫描 "+stamp(scan?.at)+"　下次 "+stamp(data.next_scan));
  byId("scan-now").disabled = data.scan==="running";
  const issues = [data.watch_error,data.scan_error];
  if (scan?.incomplete) issues.push(scan.incomplete+" 项缺少完整账单或部署记录，暂缓判断");
  if (scan && !scan.metered && !scan.incomplete) issues.push("未找到匹配的部署分摊，请检查集群名和监控范围");
  show("monitor-error",issues.filter(Boolean).join(" · "));
  byId("monitor-error").hidden = !issues.some(Boolean);
  show("monitor-cost",scan?.metered ? money(scan.amount) : "—");
  show("monitor-window",scan ? stamp(scan.end-data.interval).slice(0,5)+" – "+stamp(scan.end).slice(0,5)+" · "+scan.metered+" 项完整" : "等待首个完整账期");
  show("monitor-review",totals.review || 0);
  show("monitor-running",(totals.queued||0)+" 待查 · "+(totals.running||0)+" 进行中 · "+(totals.failed||0)+" 失败");
  show("monitor-follow",totals.handed_off || 0);
  show("monitor-closed",(totals.closed||0)+" 张监控工单已结案");
  show("monitor-merged",data.merged);
  show("monitor-cooling","结案冷却 "+data.cooldown/60+" 分钟");
  const max = Math.max(1,...data.scans.map(s=>s.amount));
  byId("trend").hidden = data.scans.length<2;
  byId("trend").replaceChildren(...data.scans.slice().reverse().map(s=>{
    const piece = node("i","");
    piece.style.height = Math.max(3, Math.round(36*s.amount/max))+"px";
    if (!s.metered) piece.className = "gap";
    return piece;
  }));
  const last = data.changes[0];
  show("last-observation", last ? last.name+" · "+last.description : "暂无部署观察记录");
  show("policy","触发门槛 ≥ $"+data.min_usd+" 且涨幅 ≥ "+data.percent+"%　·　采集延迟 "+data.lag+" 秒　·　自动复查要求完整账期费用降至基线的 110% 以内　·　统计仅含当前监控范围");
  const changes = data.changes.map(c=>node("li",localTime(c.at*1000)+"　"+c.name+" · "+c.description));
  const scans = data.scans.map(s=>node("li",localTime(s.end*1000)+"　"+(s.metered ? money(s.amount) : "缺数据")+" · "+s.created+" 新增 / "+s.merged+" 合并 / "+s.authorized+" 授权中"));
  byId("observations").replaceChildren(...(changes.length ? changes : [node("li","等待首次同步")]));
  byId("scan-list").replaceChildren(...(scans.length ? scans : [node("li","等待首轮扫描")]));
}

async function loadMonitor(syncQueue) {
  if (monitorPending) return;
  monitorPending = true;
  try {
    const data = await api("/api/monitor");
    renderMonitor(data);
    if (!data.enabled || !syncQueue || historyQuery || busy) return;
    const previous = detail;
    const items = await api("/api/cases");
    const id = selected || items[0]?.id;
    const current = id && !previous?.background ? await api("/api/cases/"+id) : null;
    if (busy || historyQuery || previous!==detail) return;
    if (JSON.stringify(items)!==JSON.stringify(queue)) {
      queue=items;
      selected=id || null;
      renderQueue();
    }
    if (current && (current.revision!==previous?.revision || current.events.length!==previous?.events.length)) {
      detail=current;
      renderDetail(detail);
    }
  } catch {
    byId("monitor").hidden=false;
    byId("monitor-error").hidden=false;
    show("watch-state","连接中断");
    byId("watch-state").dataset.ready="false";
    show("monitor-error","监控状态获取失败，显示上次数据。");
  } finally { monitorPending=false; }
}

byId("scan-now").addEventListener("click",()=>perform(async()=>{
  await api("/api/monitor/scan",{});
  setStatus("已提交扫描请求，相同账期会自动去重。");
  await loadMonitor(false);
}));
loadMonitor(false);
setInterval(()=>{ if (monitoring && !document.hidden && !busy) loadMonitor(true); },4000);
