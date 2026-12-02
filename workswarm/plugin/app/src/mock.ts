// ?mock=1: the page without the service. Data equal to the approved mockups
// (launch.html machines, experts.html / experts-detail.png experts,
// team-saved.html teams); a launch replays launch.html's phase timing.
import type { Api, EventFn } from "./api";
import { bankExperts } from "./mock_bank";
import type { Expert, GraphView, LaunchJobView, Machine, Overview, Phase, Snapshot, Team } from "./types";

const clone = <T>(v: T): T => JSON.parse(JSON.stringify(v)) as T;
const iso = () => new Date().toISOString();

function secondsSince(h: number, m: number) {
  const d = new Date(), at = new Date(d);
  at.setHours(h, m, 0, 0);
  const s = (d.getTime() - at.getTime()) / 1000;
  return Math.round(s >= 0 ? s : s + 86400);
}

type Row = [id: string, name: string, avatar: string, desc: string, tasks: [string, string][], online: number, total: number, stations: string[]];
const ROWS: Row[] = [
  ["material", "资料专家", "Team-3", "导入年报和公告，查指标并给出原文页码。", [["资料导入", "导入年报、公告和监管披露，按页建索引。"], ["指标查询", "按口径查经营指标，返回数值与出处。"], ["原文定位", "给出每个数字所在的原文页码。"]], 1, 1, ["查数"]],
  ["finance-analyst", "财务分析专家", "Team-5", "分析盈利能力、收入结构和净息差。", [["盈利分析", "营业收入、净利润及同比变化。"], ["净息差拆解", "拆到资产端收益率和负债端成本率。"], ["收入结构", "利息净收入与非息收入占比。"]], 2, 2, ["分析"]],
  ["risk-analyst", "风险分析专家", "Team-6", "分析资产质量、不良生成和拨备覆盖。", [["资产质量", "不良贷款率、关注类贷款与迁徙率。"], ["拨备覆盖", "拨备覆盖率和贷款拨备率的变化。"], ["不良率分析", "不良生成率与核销处置。"]], 1, 1, ["分析"]],
  ["capital-analyst", "资本分析专家", "Team-6", "分析资本充足、风险加权资产和分红。", [["资本充足率", "核心一级、一级、总资本充足率及同比变化，对照监管下限。"], ["风险加权资产", "拆分信用、市场、操作风险加权资产，解释增减原因。"], ["分红政策", "分红总额、派息率和对资本的影响。"]], 1, 2, ["分析"]],
  ["chart", "图表专家", "Team-5", "把指标做成表格和图表。", [["表格生成", "按章节把指标排成表格，标注来源。"], ["趋势图", "多期指标的趋势图。"], ["结构图", "收入与资产结构图。"]], 1, 1, ["图表"]],
  ["writer", "写作专家", "Team-3", "按章节模板成稿，数字都带引用。", [["章节成稿", "按模板写成章节，每个数字带引用。"], ["定向修订", "按核验意见只改被指出的段落。"]], 2, 2, ["写作"]],
  ["numeric-checker", "数值核验员", "Team-6", "按规则 N1–N7 核对正文数值。", [["数值一致", "正文数值与原文一致。"], ["口径核对", "口径与报告期一致。"], ["单位换算", "金额单位和小数位一致。"]], 1, 1, ["核验"]],
  ["citation-checker", "引用核验员", "Team-5", "按规则 C1–C2 检查引用是否支撑论断。", [["引用支撑", "引用页确实支撑论断。"], ["主体归属", "数字归属的主体正确。"]], 1, 1, ["核验"]],
  ["editor-in-chief", "主编", "Team-4", "统稿并复核结论，汇总核验结果。", [["统稿", "统一术语、口径和行文。"], ["交付复核", "交付前汇总核验结论。"]], 1, 1, ["主编"]],
  ["disclosure-officer", "披露专家", "Team-2", "核对监管要求的披露项是否齐全。", [["披露清单", "对照监管清单逐项核对。"], ["合规用语", "检查表述是否合规。"]], 0, 1, ["披露"]],
];

function experts(): Expert[] {
  return ROWS.map(([agent_id, display_name, avatar, description, tasks, online, total, stations]) => ({
    agent_id, display_name, avatar, description, stations, online, total,
    category: agent_id === "disclosure-officer" ? "合规与法律" : "银行年报",
    version: agent_id === "disclosure-officer" ? "v1.2" : "v1.0",
    publisher: agent_id === "fin-insight" ? "另一团队" : "年报组",
    tasks: tasks.map(([name, d], i) => ({ id: `${agent_id}-${i + 1}`, name, description: d })),
    instances: agent_id === "capital-analyst"
      ? [{ instance_id: "capital-analyst-b", machine: "sh-02", online: true, last_heartbeat_s: 3, busy: true, current: { session_id: "s-icbc", task_title: "工行 2025 年报 · 资本充足与分红" } },
         { instance_id: "capital-analyst-a", machine: "sh-02", online: false, last_heartbeat_s: secondsSince(19, 41), busy: false, current: null }]
      : Array.from({ length: total }, (_, k) => ({ instance_id: `${agent_id}-${"abc"[k]}`, machine: "", online: k < online, last_heartbeat_s: k < online ? 2 + k : 600, busy: false, current: null })),
  }));
}

const inst = (agent_id: string, n: string, k: string, avatar: string, state: Phase = "online") =>
  ({ agent_id, instance_id: `${agent_id}-${k}`, display_name: n, avatar, state });

function machines(): Machine[] {
  return [
    { id: "bj-01", name: "bj-01", address: "10.8.1.21", region: "北京", cpu: 62, mem: 58, latency_ms: 6, connected: true, last_seen_s: 1,
      instances: [inst("material", "资料专家", "a", "Team-2"), inst("finance-analyst", "财务分析专家", "a", "Team-3"), inst("finance-analyst", "财务分析专家", "b", "Team-3"), inst("risk-analyst", "风险分析专家", "a", "Team-4")] },
    { id: "sh-02", name: "sh-02", address: "10.8.2.17", region: "上海", cpu: 48, mem: 51, latency_ms: 9, connected: true, last_seen_s: 2,
      instances: [inst("capital-analyst", "资本分析专家", "a", "Team-5", "offline"), inst("capital-analyst", "资本分析专家", "b", "Team-5"), inst("chart", "图表专家", "a", "Team-6"), inst("writer", "写作专家", "a", "Team-2")] },
    { id: "sz-03", name: "sz-03", address: "10.8.3.40", region: "深圳", cpu: 21, mem: 33, latency_ms: 12, connected: true, last_seen_s: 1,
      instances: [inst("writer", "写作专家", "b", "Team-2"), inst("numeric-checker", "数值核验员", "a", "Team-3"), inst("citation-checker", "引用核验员", "a", "Team-4"), inst("editor-in-chief", "主编", "a", "Team-6")] },
  ];
}

const member = (agent_id: string, reason = "") => {
  const r = ROWS.find((x) => x[0] === agent_id)!;
  return { agent_id, display_name: r[1], avatar: r[2], reason, card_digest: "mock" };
};

// GET /api/teams adds the graph of each roster (runs.Plans.preview); the PPT team's stations are not the six: no rows.
function annualGraph(): GraphView {
  const people: [string, string[]][] = [["data", ["material"]], ["ana", ["finance-analyst", "risk-analyst", "capital-analyst"]], ["chart", ["chart"]],
    ["draft", ["writer"]], ["check", ["numeric-checker", "citation-checker"]], ["revise", ["writer"]],
    ["recheck", ["numeric-checker", "citation-checker"]], ["review", ["user"]], ["final", ["editor-in-chief"]]];
  const label: Record<string, string> = { data: "查数", ana: "分析", chart: "图表", draft: "写作", check: "核验", revise: "修订", recheck: "复核", review: "审阅", final: "主编" };
  const id = (row: string, aid: string) => (row === "review" ? "review" : `${row}-${aid}`);
  const ids = (row: string) => people.find(([r]) => r === row)![1].map((aid) => id(row, aid));
  const inputs: Record<string, string[]> = { data: [], ana: ids("data"), chart: ids("ana"), draft: [...ids("ana"), ...ids("chart")], check: ids("draft"),
    revise: ids("check"), recheck: ids("revise"), review: ids("recheck"), final: ids("check") };
  return { rows: people.map(([row, aids]) => {
    const cond = ["revise", "recheck", "review"].includes(row);
    return { key: row, label: label[row], cond, active: !cond, nodes: aids.map((aid) => {
      const r = ROWS.find((x) => x[0] === aid);
      return { id: id(row, aid), member: aid, agent_id: aid, display_name: r ? r[1] : "你", avatar: r ? r[2] : "", state: "pending",
        active: !cond, inputs: inputs[row], title: `${label[row]}：${r ? r[1] : "审阅"}` };
    }) };
  }) };
}

function teams(): Team[] {
  return [
    { id: "team-annual", name: "年报经营分析团", description: "银行年报经营分析章节：查数、分析、图表、写作、核验、主编。",
      created_at: "2026-11-20T19:52:00.000+08:00", source: "loop-forest", avatar: "teamleader",
      stations: [
        { station: "查数", members: [member("material")] },
        { station: "分析", members: [member("finance-analyst", "两位候选中试答更准"), member("risk-analyst"), member("capital-analyst")] },
        { station: "图表", members: [member("chart")] },
        { station: "写作", members: [member("writer")] },
        { station: "核验", members: [member("numeric-checker"), member("citation-checker")] },
        { station: "主编", members: [member("editor-in-chief")] },
      ], graph: annualGraph() },
    { id: "team-ppt", name: "PPT 生成专家团", description: "从目标、受众和材料出发设计 PPT 叙事、页面与演讲提示。",
      created_at: "2026-11-18T10:05:00.000+08:00", source: "manual", avatar: "Team-3",
      stations: [
        { station: "叙事", members: [{ agent_id: "ppt-story", display_name: "叙事专家", avatar: "Team-3" }] },
        { station: "页面", members: [{ agent_id: "ppt-pages", display_name: "页面专家", avatar: "Team-4" }] },
        { station: "演讲", members: [{ agent_id: "ppt-notes", display_name: "演讲提示专家", avatar: "Team-6" }] },
      ] },
  ];
}

// launch.html: click 启动 4.4 → slot 5.2, 拉起进程 5.6, 加载模型 6.9, 登记 Bus 8.2, 首次心跳 9.3, 上线 10.1
const LAUNCH: [number, Phase][] = [[0.8, "queued"], [1.2, "spawning"], [2.5, "loading"], [3.8, "registering"], [4.9, "heartbeat"], [5.7, "online"]];

export class MockApi implements Api {
  readonly mock = true;
  readonly settleMs = 0;
  private ex: Expert[];
  private ms = machines();
  private ts = teams();
  private listeners = new Set<EventFn>();
  private jobs = new Map<string, LaunchJobView>();
  /** bank: the bank film's experts with draft contracts (mock_bank.ts) instead of the annual-report mockups */
  constructor(bank = false) { this.ex = bank ? bankExperts() : experts(); }

  private overview(): Overview {
    const online = this.ex.reduce((n, e) => n + e.online, 0);
    return { bus: { status: "running", heartbeat_interval_s: 8 }, machines: this.ms.length, instances_online: online,
      expert_types_online: this.ex.filter((e) => e.online > 0).length, heartbeat: [] };
  }
  private later<T>(sec: number, v: () => T) { return new Promise<T>((r) => window.setTimeout(() => r(v()), sec * 1000)); }
  private fire(kind: string, data: Record<string, unknown>) { this.listeners.forEach((f) => f(kind, data)); }

  snapshot(): Promise<Snapshot> { return Promise.resolve(clone({ overview: this.overview(), machines: this.ms, experts: this.ex })); }
  teams() { return Promise.resolve(clone(this.ts)); }
  expert(id: string) { return Promise.resolve(clone(this.ex.find((e) => e.agent_id === id)!)); }
  launchStatus(id: string) { return Promise.resolve(clone(this.jobs.get(id)!)); }
  onEvent(fn: EventFn) { this.listeners.add(fn); return () => { this.listeners.delete(fn); }; }
  onReopen() { return () => undefined; }

  launch(req: { agent_id: string; machine_id: string; count: number }) {
    const job_id = `job-${this.jobs.size + 1}`;
    const view: LaunchJobView = { job_id, agent_id: req.agent_id, machine_id: req.machine_id, phases: [], state: "queued" };
    this.jobs.set(job_id, view);
    const e = this.ex.find((x) => x.agent_id === req.agent_id)!;
    const m = this.ms.find((x) => x.id === req.machine_id)!;
    const ids = Array.from({ length: req.count }, (_, k) => `${req.agent_id}-n${this.jobs.size}${k}`);
    for (const [at, phase] of LAUNCH) {
      window.setTimeout(() => {
        view.phases.push({ phase, at: iso() });
        view.state = phase;
        if (phase === "queued") ids.forEach((id) => m.instances.push({ agent_id: e.agent_id, instance_id: id, display_name: e.display_name, avatar: e.avatar, state: phase }));
        else m.instances.forEach((i) => { if (ids.includes(i.instance_id)) i.state = phase; });
        if (phase === "loading") m.cpu += 6;
        if (phase === "online") {
          e.online += req.count;
          e.total = Math.max(e.total, e.online);
          e.instances.push(...ids.map((instance_id) => ({ instance_id, machine: m.name, online: true, last_heartbeat_s: 0, busy: false, current: null })));
        }
        this.fire("launch.phase", { job_id, phase, at: iso() });
        this.fire("machine.update", { id: m.id });
      }, at * 1000);
    }
    return this.later(0.2, () => ({ job_id }));
  }

  connect(url: string) {
    const e = this.ex.find((x) => x.agent_id === "material")!;
    return this.later(0.6, () => {
      e.online += 1;
      e.total += 1;
      this.fire("instance.online", { agent_id: e.agent_id, url });
      return { agent_id: e.agent_id, instance_id: "material-ext" };
    });
  }
}
