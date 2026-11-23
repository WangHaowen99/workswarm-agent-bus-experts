// 专家团 (team-saved.png): saved teams; the drawer shows the graph the roster gets (design 11)
// with live online dots, or members by station when the stations are not the six.
// 重新探索 / 使用该专家团 start a task: the page (same-origin iframe) asks the WorkSwarm
// host for a new 集群模式 conversation with the expert-team skill chip and the request
// text in the input (host event jiuwen:new-conversation); outside the host the text is copied.
import { useState } from "react";
import { useEsc } from "../online/ExpertDrawer";
import { avatarUrl, type Store } from "../store";
import type { Expert, Team } from "../types";
import { TeamGraph } from "./TeamGraph";

function onlineOf(team: Team, store: Store) {
  const known = team.stations.flatMap((s) => s.members).map((m) => store.expert(m.agent_id)).filter((e): e is Expert => !!e);
  return { total: known.length, online: known.filter((e) => e.online > 0).length };
}
// Only a trial outcome explains a pick the list cannot show (online counts are in the pill);
// the recruiter's sentence is long, so the row says it in a few words and keeps it as a tooltip.
const whyOf = (reason?: string) => {
  if (!reason || !/试答/.test(reason)) return "";
  const score = /试答\s*(\d+)\s*分/.exec(reason);
  return score ? `试答 ${score[1]} 分胜出` : "试答胜出";
};
const pillClass = (online: number, total: number) => (online === 0 ? "pill off" : online < total ? "pill part" : "pill");

export function TeamsView({ store }: { store: Store }) {
  const [open, setOpen] = useState<string | null>(null);
  const team = store.teams.find((t) => t.id === open);
  return (
    <div className="tm">
      {store.teams.length === 0
        ? <div className="empty">还没有专家团</div>
        : <div className="grid3">{store.teams.map((t) => {
            const { online, total } = onlineOf(t, store);
            return (
              <div key={t.id} role="button" tabIndex={0} data-testid={`team-${t.id}`} className={`tcard${open === t.id ? " sel" : ""}`}
                style={{ cursor: "pointer" }} onClick={() => setOpen(t.id)} onKeyDown={(e) => { if (e.key === "Enter") setOpen(t.id); }}>
                <div className="top"><img className="ic" src={avatarUrl(t.avatar ?? "teamleader")} alt="" /><span className="nm">{t.name}</span>
                  {total > 0 && <span className={pillClass(online, total)}>{online}/{total} 在线</span>}</div>
                <div className="desc">{t.description}</div>
                <div className="stack">{t.stations.flatMap((s) => s.members).map((m, i) => <img key={i} src={avatarUrl(m.avatar)} alt="" />)}</div>
              </div>
            );
          })}</div>}
      {team && <TeamDrawer store={store} team={team} onClose={() => setOpen(null)} />}
    </div>
  );
}

// The host's own "new conversation with a skill" event (WorkSwarm App: jiuwen:new-conversation).
function startInHost(text: string): boolean {
  try {
    const host = window.parent as Window & typeof globalThis;
    if (host === window || !host.document) return false;
    host.dispatchEvent(new host.CustomEvent("jiuwen:new-conversation", {
      detail: { mode: "team", skillName: "expert-team", suffixText: ` ${text}`, resetAttachmentDrafts: true },
    }));
    return true;
  } catch {
    return false; // cross-origin or no host
  }
}

function TeamDrawer({ store, team, onClose }: { store: Store; team: Team; onClose: () => void }) {
  useEsc(onClose);
  const created = /^\d{4}-(\d{2})-(\d{2})/.exec(team.created_at ?? "");
  const meta = [created ? `${created[1]}-${created[2]}` : "", team.source === "loop-forest" ? "由 Loop Forest 探索生成" : ""].filter(Boolean).join(" ");
  const act = async (text: string) => {
    if (startInHost(text)) { onClose(); return; }
    try { await navigator.clipboard.writeText(text); store.toast("已复制，到任务里发送"); } catch { store.toast(text); }
  };
  const graph = team.graph?.rows.length ? team.graph : null;
  const reasons = Object.fromEntries(team.stations.flatMap((s) => s.members).filter((m) => whyOf(m.reason)).map((m) => [m.agent_id, whyOf(m.reason)]));
  return (
    <div className="dw" data-testid="team-drawer">
      <div className="mask" onClick={onClose} />
      <div className={`drawer${graph ? " wide" : ""}`}>
        <div className="hd"><img className="ic" src={avatarUrl(team.avatar ?? "teamleader")} alt="" />
          <div className="nm"><div className="a">{team.name}</div>{meta && <div className="b">{meta}</div>}</div>
          <button className="x" aria-label="关闭" onClick={onClose}>×</button></div>
        <div className="desc">{team.description}</div>
        {graph ? <div className="gbox"><TeamGraph graph={graph} store={store} reasons={reasons} /></div> : <>
        <div className="sec">专家团成员</div>
        <div className="members">{team.stations.map((s) => (
          <div className="station" key={s.station}><span className="lb">{s.station}</span>
            <div className="ms">{s.members.map((m) => {
              const e = store.expert(m.agent_id);
              return (
                <div className="mrow" key={m.agent_id}>
                  <div className={`avw${e && e.online === 0 ? " off" : ""}`}><img src={avatarUrl(m.avatar)} alt="" />{e && <i className={`dot${e.online ? "" : " off"}`} />}</div>
                  <span className="n" title={m.reason || undefined}>{m.display_name}{whyOf(m.reason) && <span className="why">{whyOf(m.reason)}</span>}</span>
                  {e && <span className={pillClass(e.online, e.total)}>{e.online}/{e.total} 在线</span>}
                </div>
              );
            })}</div>
          </div>
        ))}</div></>}
        <div className="acts">
          <button onClick={() => void act(`重新探索专家团「${team.name}」：${team.description}`)}>重新探索</button>
          <button className="pri" onClick={() => void act(`用专家团「${team.name}」完成：`)}>使用该专家团</button>
        </div>
      </div>
    </div>
  );
}
