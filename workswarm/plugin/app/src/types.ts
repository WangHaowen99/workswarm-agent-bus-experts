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

export interface Expert {
  agent_id: string; display_name: string; avatar: string; category: string; description: string;
  publisher: string; version?: string; stations: string[];
  tasks: { id: string; name: string; description: string }[];
  online: number; total: number; instances: ExpertInstance[];
}

export interface TeamMember { agent_id: string; display_name: string; avatar: string; reason?: string; card_digest?: string }

export interface Team {
  id: string; name: string; description: string; created_at: string; source: string; avatar?: string;
  stations: { station: string; members: TeamMember[] }[];
}

export interface Snapshot { overview: Overview; machines: Machine[]; experts: Expert[] }

export interface LaunchJobView { job_id: string; agent_id: string; machine_id: string; phases: { phase: Phase; at: string }[]; state: Phase }
