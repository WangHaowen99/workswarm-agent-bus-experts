// experts-detail.png: what the expert can do and each instance's heartbeat.
import { useEffect, useState } from "react";
import { avatarUrl, isLive, type Store } from "../store";
import type { Expert } from "../types";
import { now } from "../motion";

const hhmm = (secondsAgo: number) => {
  const d = new Date(Date.now() - secondsAgo * 1000);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
};

export function useEsc(onClose: () => void) {
  useEffect(() => {
    const f = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", f);
    return () => window.removeEventListener("keydown", f);
  }, [onClose]);
}

export function ExpertDrawer({ store, agentId, onClose }: { store: Store; agentId: string; onClose: () => void }) {
  const [fresh, setFresh] = useState<{ e: Expert; at: number } | null>(null);
  const [, tick] = useState(0);
  useEsc(onClose);
  useEffect(() => {
    let alive = true;
    const load = () => store.api.expert(agentId).then((e) => { if (alive) setFresh({ e, at: now() }); }).catch(() => undefined);
    void load();
    const poll = window.setInterval(load, 5000), clock = window.setInterval(() => tick((n) => n + 1), 1000);
    return () => { alive = false; window.clearInterval(poll); window.clearInterval(clock); };
  }, [agentId, store]);
  const listed = store.expert(agentId);
  const e = fresh && (!listed || fresh.at >= store.fetchedAt) ? fresh.e : listed;
  if (!e) return null;
  const age = now() - (fresh && e === fresh.e ? fresh.at : store.fetchedAt);
  const insts = [...e.instances].sort((a, b) => Number(isLive(b)) - Number(isLive(a)));
  const pill = e.online === 0 ? "pill off" : e.online < e.total ? "pill part" : "pill";
  return (
    <div className="dw" data-testid="expert-drawer">
      <div className="mask" onClick={onClose} />
      <div className="drawer">
        <div className="hd">
          <div className="avw"><img src={avatarUrl(e.avatar)} alt="" /><i className={`dot${e.online ? "" : " off"}`} /></div>
          <div className="nm"><div className="a">{e.display_name}</div><div className="b">@{e.agent_id}</div></div>
          <span className={pill} style={{ alignSelf: "center" }}>{e.online}/{e.total} 在线</span>
          <button className="x" aria-label="关闭" onClick={onClose}>×</button>
        </div>
        <div className="desc">{e.description}</div>
        {e.tasks.length > 0 && <>
          <div className="sec">能完成的任务</div>
          <div className="skills">{e.tasks.map((x) => (
            <div className="skill" key={x.id}><div className="s1">{x.name}</div>{x.description && <div className="s2">{x.description}</div>}</div>
          ))}</div>
        </>}
        {insts.length > 0 && <>
          <div className="sec">实例</div>
          <div className="inst">{insts.map((i) => {
            const live = isLive(i), ago = Math.max(0, Math.round(i.last_heartbeat_s + age));
            return (
              <div className={`ins${live ? "" : " off"}`} key={i.instance_id}>
                <div className="r1"><i className="d" />{i.instance_id}<span className="sp" />
                  <span className="h">{live ? `心跳 ${ago} 秒前` : `${hhmm(ago)} 起无心跳`}</span></div>
                <div className="r2">{!live ? "离线" : i.busy && i.current ? <>正在执行 <b>{i.current.task_title}</b></> : "空闲"}</div>
              </div>
            );
          })}</div>
        </>}
      </div>
    </div>
  );
}
