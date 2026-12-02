// Shapes of the expert-bus service API (docs/contracts.md §4).
export type Phase = "queued" | "spawning" | "loading" | "registering" | "heartbeat" | "online" | "offline" | "failed";

export interface Overview {
  bus: { status: string; heartbeat_interval_s: number };
  machines: number;
  instances_online: number;
  expert_types_online: number;
  heartbeat: { t: string | number; count: number }[];
}

export interface MachineInstance { agent_id: string; instance_id: string; display_name: string; avatar: string; state: Phase }

export interface Machine {
  id: string; name: string; address: string; region: string;
  cpu: number; mem: number; latency_ms: number; connected: boolean; last_seen_s: number;
  instances: MachineInstance[];
}

export interface ExpertInstance {
  instance_id: string; machine: string; last_heartbeat_s: number; busy: boolean; online?: boolean;
  current: { session_id: string; task_title: string } | null;
}

/** One field of a capability contract (contracts §10.1, draft). */
export interface ContractField {
  key: string; label: string; type: string; unit?: string; values?: string[];
  /** default true */
  required?: boolean;
  /** the authoritative source of the value, e.g. 对公贷款台账 */
  source?: string;
}
/** What a capability takes and hands over (contracts §10.1, draft); null when the catalog has none yet. */
export interface Contract { version: string; input: ContractField[]; output: ContractField[] }

export interface Expert {
  agent_id: string; display_name: string; avatar: string; category: string; description: string;
  publisher: string; version?: string; stations: string[];
  tasks: { id: string; name: string; description: string; contract?: Contract | null }[];
  online: number; total: number; instances: ExpertInstance[];
}

export interface TeamMember { agent_id: string; display_name: string; avatar: string; reason?: string; card_digest?: string }

export interface GraphNode {
  id: string; member: string; agent_id: string; display_name: string; avatar: string;
  state: string; active: boolean; inputs: string[]; title: string;
}
export interface GraphRow { key: string; label: string; cond: boolean; active: boolean; nodes: GraphNode[] }
/** The graph a roster gets (contracts §4.2 view rows, no states); no rows when the stations are not the six. */
export interface GraphView { rows: GraphRow[] }

export interface Team {
  id: string; name: string; description: string; created_at: string; source: string; avatar?: string;
  stations: { station: string; members: TeamMember[] }[];
  graph?: GraphView;
}

export interface Snapshot { overview: Overview; machines: Machine[]; experts: Expert[] }

export interface LaunchJobView { job_id: string; agent_id: string; machine_id: string; phases: { phase: Phase; at: string }[]; state: Phase }
