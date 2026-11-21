// 专家团 (team-saved.png): saved teams, members by station with live online counts.
// 重新探索 / 使用该专家团 belong to a task: the page asks the WorkSwarm host
// (postMessage expert-bus:re-explore / expert-bus:use-team, acked with
// expert-bus:ack); without a host that answers, the request text is copied.
import { useState } from "react";
import { useEsc } from "../online/ExpertDrawer";
import { avatarUrl, type Store } from "../store";
import type { Expert, Team } from "../types";

function onlineOf(team: Team, store: Store) {
  const known = team.stations.flatMap((s) => s.members).map((m) => store.expert(m.agent_id)).filter((e): e is Expert => !!e);
  return { total: known.length, online: known.filter((e) => e.online > 0).length };
}
// Only a trial outcome explains a pick the list cannot show; online counts are in the pill.
const whyOf = (reason?: string) => (reason && /试答/.test(reason) ? reason : "");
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

function askHost(type: string, detail: Record<string, unknown>): Promise<boolean> {
  if (window.parent === window) return Promise.resolve(false);
  return new Promise((resolve) => {
    const id = Math.random().toString(36).slice(2);
    const done = (ok: boolean) => { window.removeEventListener("message", onMsg); window.clearTimeout(timer); resolve(ok); };
    const onMsg = (e: MessageEvent) => { if (e.source === window.parent && e.data?.type === "expert-bus:ack" && e.data.id === id) done(true); };
    window.addEventListener("message", onMsg);
    const timer = window.setTimeout(() => done(false), 400);
    window.parent.postMessage({ type, id, ...detail }, location.origin);
  });
}

function TeamDrawer({ store, team, onClose }: { store: Store; team: Team; onClose: () => void }) {
  useEsc(onClose);
  const created = /^\d{4}-(\d{2})-(\d{2})/.exec(team.created_at ?? "");
  const meta = [created ? `${created[1]}-${created[2]}` : "", team.source === "loop-forest" ? "由 Loop Forest 探索生成" : ""].filter(Boolean).join(" ");
  const act = async (type: string, text: string) => {
    const handled = await askHost(type, { team_id: team.id, name: team.name, goal: team.description, stations: team.stations.map((s) => s.station) });
    if (handled) { onClose(); return; }
    try { await navigator.clipboard.writeText(text); store.toast("已复制，到任务里发送"); } catch { store.toast(text); }
  };
  return (
    <div className="dw" data-testid="team-drawer">
      <div className="mask" onClick={onClose} />
      <div className="drawer">
        <div className="hd"><img className="ic" src={avatarUrl(team.avatar ?? "teamleader")} alt="" />
          <div className="nm"><div className="a">{team.name}</div>{meta && <div className="b">{meta}</div>}</div>
          <button className="x" aria-label="关闭" onClick={onClose}>×</button></div>
        <div className="desc">{team.description}</div>
        <div className="sec">专家团成员</div>
        <div className="members">{team.stations.map((s) => (
          <div className="station" key={s.station}><span className="lb">{s.station}</span>
            <div className="ms">{s.members.map((m) => {
              const e = store.expert(m.agent_id);
              return (
                <div className="mrow" key={m.agent_id}>
                  <div className={`avw${e && e.online === 0 ? " off" : ""}`}><img src={avatarUrl(m.avatar)} alt="" />{e && <i className={`dot${e.online ? "" : " off"}`} />}</div>
                  <span className="n">{m.display_name}{whyOf(m.reason) && <span className="why">{whyOf(m.reason)}</span>}</span>
                  {e && <span className={pillClass(e.online, e.total)}>{e.online}/{e.total} 在线</span>}
                </div>
              );
            })}</div>
          </div>
        ))}</div>
        <div className="acts">
          <button onClick={() => void act("expert-bus:re-explore", `重新探索专家团「${team.name}」：${team.description}`)}>重新探索</button>
          <button className="pri" onClick={() => void act("expert-bus:use-team", `用专家团「${team.name}」完成：`)}>使用该专家团</button>
        </div>
      </div>
    </div>
  );
}
