// ?mock=bank: the bank film's experts with the draft capability contracts (contracts §10, draft),
// so the expert drawer can be looked at without the service. Contract data: service/capability_contracts.draft.json.
import draft from "../../../../service/capability_contracts.draft.json";
import type { Contract, Expert } from "./types";

const contracts = draft.contracts as Record<string, Contract>;
const task = (id: string, name: string, description: string) => ({ id, name, description, contract: contracts[id] ?? null });
const instances = (agent: string, n: number) => Array.from({ length: n }, (_, k) => ({
  instance_id: `${agent}-${["bj-1", "bj-2", "sh-1"][k]}`, machine: k < 2 ? "bj-01" : "sh-02", online: true,
  last_heartbeat_s: 2 + 3 * k, busy: false, current: null }));

export function bankExperts(): Expert[] {
  return [
    { agent_id: "customer-data", display_name: "客户资料专家", avatar: "Team-2", category: "查数", publisher: "数据管理部", version: "v1.0",
      description: "按调用者的数据范围查询分行对公客户台账：客户经理只看本人管户，风险经理看全分行。", stations: ["查数"],
      tasks: [task("customer.overdue@1", "查逾期客户", "列出数据范围内贷款逾期的客户，按逾期天数排序"),
              task("customer.profile@1", "查客户资料", "查指定客户的贷款余额、逾期天数和五级分类")],
      online: 3, total: 3, instances: instances("customer-data", 3) },
    { agent_id: "risk-analyst", display_name: "风险分析专家", avatar: "Team-6", category: "分析", publisher: "风险管理部", version: "v1.0",
      description: "按客户资料给出风险等级和主要依据。", stations: ["分析"],
      tasks: [task("analysis.risk@1", "风险分析", "按逾期天数、五级分类等字段评风险等级")],
      online: 1, total: 1, instances: instances("risk-analyst", 1) },
  ];
}
