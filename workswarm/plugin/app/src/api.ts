// The page's only data boundary. LiveApi goes through the plugin WS methods
// (extension.py, prefix plugin.expert_bus.); MockApi (mock.ts) replays the
// approved mockups. Events are service event kinds (contracts §4 /events).
import { Gateway } from "./gateway";
import type { Expert, LaunchJobView, Snapshot, Team } from "./types";

export type EventFn = (kind: string, data: Record<string, unknown>) => void;

export interface Api {
  readonly mock: boolean;
  /** ms to wait before re-reading the snapshot after an event burst */
  readonly settleMs: number;
  snapshot(): Promise<Snapshot>;
  teams(): Promise<Team[]>;
  expert(agentId: string): Promise<Expert>;
  launch(req: { agent_id: string; machine_id: string; count: number }): Promise<{ job_id: string }>;
  launchStatus(jobId: string): Promise<LaunchJobView>;
  connect(url: string): Promise<{ agent_id: string; instance_id: string }>;
  onEvent(fn: EventFn): () => void;
  /** called after a lost connection comes back: state must be re-read */
  onReopen(fn: () => void): () => void;
}

const M = "plugin.expert_bus.";

export class LiveApi implements Api {
  readonly mock = false;
  readonly settleMs = 250;
  private gw = new Gateway();

  snapshot() { return this.gw.call<Snapshot>(M + "snapshot"); }
  async teams() { return (await this.gw.call<{ teams: Team[] }>(M + "teams")).teams ?? []; }
  async expert(agent_id: string) { return (await this.gw.call<{ expert: Expert }>(M + "expert", { agent_id })).expert; }
  launch(req: { agent_id: string; machine_id: string; count: number }) { return this.gw.call<{ job_id: string }>(M + "launch", req); }
  launchStatus(job_id: string) { return this.gw.call<LaunchJobView>(M + "launch_status", { job_id }); }
  connect(url: string) { return this.gw.call<{ agent_id: string; instance_id: string }>(M + "connect", { url }); }
  onEvent(fn: EventFn) {
    return this.gw.onEvent((event, payload) => {
      if (event !== "expert_bus.event") return;
      const p = payload as { kind?: string; data?: Record<string, unknown> };
      if (p?.kind) fn(p.kind, p.data ?? {});
    });
  }
  onReopen(fn: () => void) { return this.gw.onReopen(fn); }
}
