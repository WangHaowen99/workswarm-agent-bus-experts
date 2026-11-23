// Page state. Facts come from the snapshot (overview + machines + experts)
// and from service events; every fact that animates is stamped with the
// client time it is shown at (now()), and the frame callbacks derive all
// motion from those stamps, as the mockups derive it from their timeline.
import type { Api } from "./api";
import { now } from "./motion";
import type { Expert, Machine, MachineInstance, Overview, Phase, Snapshot, Team } from "./types";

export const PHASES: Phase[] = ["queued", "spawning", "loading", "registering", "heartbeat", "online"];
export const PHASE_FRAC: Partial<Record<Phase, number>> = { queued: 0, spawning: 0.25, loading: 0.55, registering: 0.8, heartbeat: 0.95, online: 1 };
// Typical time spent in a phase (launch.html STEPS); the ring creeps to 90 % of
// the next step over it. queued and heartbeat hold still, as in the mockup.
export const PHASE_DUR: Partial<Record<Phase, number>> = { spawning: 1.3, loading: 1.3, registering: 1.1 };
export const PHASE_LABEL: Partial<Record<Phase, string>> = {
  queued: "排队中", spawning: "拉起进程", loading: "加载模型", registering: "登记 Bus", heartbeat: "首次心跳", failed: "启动失败",
};
const STAGGER = 0.35; // phases that arrive together are still shown one after another

export type PhaseTimes = Partial<Record<Phase, number>>;

export interface Job {
  job_id: string; agent_id: string; machine_id: string; count: number;
  name: string; avatar: string; machineName: string;
  t: PhaseTimes; detail?: string;
  baseline: Set<string>;
}

export interface Toast { id: number; text: string; at: number; bad?: boolean }
interface Boost { base: number; count: number; until: number }

export const shortName = (n: string) => (n.length > 4 ? n.replace(/(专家|员)$/, "") : n);
const AVATARS = new Set(["Team-2", "Team-3", "Team-4", "Team-5", "Team-6", "teamleader", "user-in-team"]);
export const avatarUrl = (a?: string) => `img/${a && AVATARS.has(a) ? a : "Team-2"}.png`;
export const pct = (v: number) => Math.round(v > 0 && v < 1 ? v * 100 : v);
export const isLive = (i: { online?: boolean; last_heartbeat_s: number }) => i.online ?? i.last_heartbeat_s <= 15;

export class Store {
  overview: Overview | null = null;
  machines: Machine[] = [];
  experts: Expert[] = [];
  teams: Team[] = [];
  loaded = false;
  error = "";
  jobs: Job[] = [];
  /** agent_id -> time its card switched online (on) or offline */
  lit: Record<string, { at: number; on: boolean }> = {};
  toasts: Toast[] = [];
  bumps: number[] = [];
  /** heartbeats per second; counts[last0] is the second that ended at anchor */
  hb = { anchor: 0, last0: -1, counts: [] as number[] };
  /** instance_id -> first-seen rank, keeps the machine slots in place */
  private seen = new Map<string, number>();
  /** in-progress instances not started from this page: phase stamps */
  instT = new Map<string, PhaseTimes>();
  fetchedAt = 0;

  private version = 0;
  private subs = new Set<() => void>();
  private boosts = new Map<string, Boost>();
  private early = new Map<string, { phase: Phase; detail?: string }[]>();
  private refreshTimer = 0;
  private toastSeq = 0;

  constructor(readonly api: Api) {}

  subscribe = (fn: () => void) => { this.subs.add(fn); return () => { this.subs.delete(fn); }; };
  getVersion = () => this.version;
  emit() { this.version++; this.subs.forEach((f) => f()); }

  start() {
    this.api.onEvent((kind, data) => this.onEvent(kind, data));
    this.api.onReopen(() => { void this.reload(); void this.loadTeams(); });
    void this.reload();
    void this.loadTeams();
    window.setInterval(() => { void this.reload(); }, 5000);
    window.setInterval(() => this.retireJobs(), 1000);
  }

  async reload() {
    try {
      this.apply(await this.api.snapshot());
      this.error = "";
    } catch (e) {
      this.error = (e as Error).message || "连不上 expert-bus 服务";
    }
    this.loaded = true;
    this.emit();
  }

  async loadTeams() {
    try { this.teams = (await this.api.teams()) ?? []; this.emit(); } catch { /* keep the last list */ }
  }

  private scheduleRefresh() {
    window.clearTimeout(this.refreshTimer);
    this.refreshTimer = window.setTimeout(() => { void this.reload(); }, this.api.settleMs);
  }

  expert(agentId: string) { return this.experts.find((e) => e.agent_id === agentId); }

  // ---- snapshot -------------------------------------------------------------------------
  private apply(snap: Snapshot) {
    const t = now();
    const prev = new Map(this.experts.map((e) => [e.agent_id, e.online]));
    const overview = { ...snap.overview };
    const experts = (snap.experts ?? []).map((e) => ({ ...e }));
    for (const e of experts) {
      const b = this.boosts.get(e.agent_id);
      if (!b) continue;
      const want = b.base + b.count;
      if (e.online >= want || t > b.until) { this.boosts.delete(e.agent_id); continue; }
      overview.instances_online += want - e.online;
      if (e.online === 0) overview.expert_types_online += 1;
      e.online = want;
      e.total = Math.max(e.total, want);
    }
    if (this.loaded) {
      for (const e of experts) {
        const was = prev.get(e.agent_id) ?? 0;
        if (was === 0 && e.online > 0 && !(this.lit[e.agent_id]?.on && t - this.lit[e.agent_id].at < 5)) this.lit[e.agent_id] = { at: t, on: true };
        if (was > 0 && e.online === 0) this.lit[e.agent_id] = { at: t, on: false };
      }
    }
    for (const m of snap.machines ?? []) {
      for (const i of m.instances) {
        if (!this.seen.has(i.instance_id)) this.seen.set(i.instance_id, this.seen.size);
        if (i.state !== "online" && i.state !== "offline") this.stampInstance(i, t);
        else if (this.instT.has(i.instance_id)) this.stampInstance(i, t);
      }
    }
    this.overview = overview;
    this.experts = experts;
    this.machines = snap.machines ?? [];
    this.fetchedAt = t;
    const series = overview.heartbeat ?? [];
    if (series.length) this.hb = { anchor: t, last0: series.length - 1, counts: series.map((p) => p.count) };
    this.retireJobs();
  }

  private stampInstance(i: MachineInstance, t: number) {
    const stamps = this.instT.get(i.instance_id) ?? {};
    if (stamps[i.state] == null) {
      const last = Math.max(0, ...Object.values(stamps).map(Number));
      stamps[i.state] = this.loaded ? Math.max(t, last + STAGGER) : t - 10;
    }
    this.instT.set(i.instance_id, stamps);
  }

  /** Instances shown on a machine card: first-seen order, minus those a launch slot stands for. */
  visibleInstances(m: Machine): MachineInstance[] {
    const hidden = new Set<string>();
    for (const j of this.jobs) {
      if (j.machine_id !== m.id) continue;
      let left = j.count;
      for (const i of m.instances) {
        if (left > 0 && i.agent_id === j.agent_id && !j.baseline.has(i.instance_id) && !hidden.has(i.instance_id)) { hidden.add(i.instance_id); left--; }
      }
    }
    return m.instances
      .filter((i) => !hidden.has(i.instance_id) && i.state !== "failed")
      .sort((a, b) => (this.seen.get(a.instance_id) ?? 0) - (this.seen.get(b.instance_id) ?? 0));
  }

  // ---- events ---------------------------------------------------------------------------
  onEvent(kind: string, d: Record<string, unknown>) {
    if (kind === "launch.phase") {
      const id = String(d.job_id ?? "");
      const job = this.jobs.find((j) => j.job_id === id);
      const ev = { phase: d.phase as Phase, detail: typeof d.detail === "string" ? d.detail : undefined };
      if (job) this.setPhase(job, ev.phase, ev.detail);
      else if (id) this.early.set(id, [...(this.early.get(id) ?? []), ev]);
      this.scheduleRefresh();
    } else if (kind === "instance.heartbeat") {
      this.beat();
    } else if (kind === "instance.online") {
      const agent = String(d.agent_id ?? "");
      if (!this.jobs.some((j) => j.agent_id === agent && j.t.online != null && now() - j.t.online < 3)) this.bumps.push(now());
      this.scheduleRefresh();
    } else if (kind === "instance.offline" || kind === "machine.update") {
      this.scheduleRefresh();
    } else if (kind === "team.saved" || kind === "team.deleted") {
      void this.loadTeams();
    }
  }

  private beat() {
    const h = this.hb;
    if (h.last0 < 0) return;
    const k = h.last0 + Math.max(1, Math.ceil(now() - h.anchor));
    while (h.counts.length <= k) h.counts.push(0);
    h.counts[k] += 1;
  }

  // ---- launch ---------------------------------------------------------------------------
  async launch(agentId: string, machineId: string, count: number) {
    const e = this.expert(agentId);
    const m = this.machines.find((x) => x.id === machineId);
    const { job_id } = await this.api.launch({ agent_id: agentId, machine_id: machineId, count });
    const job: Job = {
      job_id, agent_id: agentId, machine_id: machineId, count,
      name: e?.display_name ?? agentId, avatar: e?.avatar ?? "", machineName: m?.name ?? machineId, t: {},
      baseline: new Set((m?.instances ?? []).filter((i) => i.agent_id === agentId).map((i) => i.instance_id)),
    };
    this.jobs.push(job);
    for (const ev of this.early.get(job_id) ?? []) this.setPhase(job, ev.phase, ev.detail);
    this.early.delete(job_id);
    this.emit();
    // The slot shows even if no phase event comes through; the service is polled as a fallback.
    window.setTimeout(() => { if (job.t.queued == null && !job.t.failed) this.setPhase(job, "queued"); }, 1000);
    if (!this.api.mock) void this.pollJob(job);
  }

  private async pollJob(job: Job) {
    for (let n = 0; n < 200 && this.jobs.includes(job) && job.t.online == null && job.t.failed == null; n++) {
      await new Promise((r) => window.setTimeout(r, 1500));
      try {
        const v = await this.api.launchStatus(job.job_id);
        for (const p of v.phases ?? []) this.setPhase(job, p.phase);
        if (v.state === "failed") this.setPhase(job, "failed");
      } catch { /* the event stream may still deliver */ }
    }
  }

  setPhase(job: Job, phase: Phase, detail?: string) {
    if (job.t[phase] != null || job.t.failed != null || job.t.online != null) return;
    if (phase !== "failed" && !PHASES.includes(phase)) return;
    const last = Math.max(0, ...Object.values(job.t).map(Number));
    const t = Math.max(now(), last + (last ? STAGGER : 0));
    if (phase !== "failed" && phase !== "queued" && job.t.queued == null) job.t.queued = t;
    job.t[phase] = t;
    if (phase === "failed") {
      job.detail = detail;
      window.setTimeout(() => this.toast(`${job.name}启动失败${detail ? "：" + detail : ""}`, true), (t - now()) * 1000);
    }
    if (phase === "online") window.setTimeout(() => this.jobOnline(job, t), Math.max(0, (t - now()) * 1000));
    this.emit();
  }

  private jobOnline(job: Job, t: number) {
    const e = this.expert(job.agent_id);
    const m = this.machines.find((x) => x.id === job.machine_id);
    const counted = (m?.instances ?? []).filter((i) => i.agent_id === job.agent_id && i.state === "online" && !job.baseline.has(i.instance_id)).length;
    if (e && counted >= job.count) {
      if (e.online === job.count && !(this.lit[job.agent_id]?.on && t - this.lit[job.agent_id].at < 5)) this.lit[job.agent_id] = { at: t, on: true };
    } else if (e) {
      const base = e.online;
      if (this.overview) {
        this.overview = { ...this.overview, instances_online: this.overview.instances_online + job.count,
          expert_types_online: this.overview.expert_types_online + (base === 0 ? 1 : 0) };
      }
      e.online = base + job.count;
      e.total = Math.max(e.total, e.online);
      this.boosts.set(job.agent_id, { base, count: job.count, until: t + 20 });
      if (base === 0) this.lit[job.agent_id] = { at: t, on: true };
    }
    this.bumps.push(t);
    this.toast(`${job.name}已在 ${job.machineName} 上线`, false, t + 0.3);
    this.emit();
  }

  private retireJobs() {
    const t = now();
    const keep = this.jobs.filter((j) => {
      if (j.t.failed != null) return t < j.t.failed + 6;
      if (j.t.online == null) return true;
      if (t > j.t.online + 30) return false;
      if (t < j.t.online + 2.5) return true;
      const m = this.machines.find((x) => x.id === j.machine_id);
      const fresh = (m?.instances ?? []).filter((i) => i.agent_id === j.agent_id && i.state === "online" && !j.baseline.has(i.instance_id));
      return fresh.length < j.count;
    });
    if (keep.length !== this.jobs.length) { this.jobs = keep; this.emit(); }
    this.bumps = this.bumps.filter((b) => t - b < 12);
  }

  toast(text: string, bad = false, at = now()) {
    const id = ++this.toastSeq;
    this.toasts = [...this.toasts, { id, text, at, bad }];
    this.emit();
    window.setTimeout(() => { this.toasts = this.toasts.filter((x) => x.id !== id); this.emit(); }, (at - now() + 3.2) * 1000);
  }
}
