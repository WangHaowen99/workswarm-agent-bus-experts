// 在线专家 (launch.html): Agent Bus strip, machine cards with launch slots,
// expert cards; a card opens the expert drawer (experts-detail.png).
import { useRef, useState } from "react";
import { P, eo, useFrame } from "../motion";
import {
  PHASES, PHASE_DUR, PHASE_FRAC, PHASE_LABEL, avatarUrl, pct, shortName,
  type PhaseTimes, type Store,
} from "../store";
import type { Expert, Machine } from "../types";
import { ExpertDrawer } from "./ExpertDrawer";

export function OnlineView({ store }: { store: Store }) {
  const [open, setOpen] = useState<string | null>(null);
  return (
    <div className="ol">
      <BusStrip store={store} />
      {store.machines.length > 0 && (
        <div className="machines">{store.machines.map((m) => <MachineCard key={m.id} m={m} store={store} />)}</div>
      )}
      {store.loaded && !store.experts.length
        ? <div className="empty">{store.error || "Agent Bus 上还没有专家"}</div>
        : <div className="grid">{store.experts.map((e) => (
            <ExpertCard key={e.agent_id} e={e} store={store} selected={open === e.agent_id} onOpen={() => setOpen(e.agent_id)} />
          ))}</div>}
      {open && <ExpertDrawer store={store} agentId={open} onClose={() => setOpen(null)} />}
    </div>
  );
}

// ---- Agent Bus strip -------------------------------------------------------------------
const W = 380;

function sparkY(store: Store, t: number): number[] {
  if (store.api.mock) {
    // launch.html sparkPath: the mockup's own waveform
    return Array.from({ length: 77 }, (_, i) => { const k = i + t * 9; return 30 - 5 * Math.sin(k * 0.45) - 3 * Math.sin(k * 0.17 + 1) - 2 * Math.sin(k * 1.3); });
  }
  const { anchor, last0, counts } = store.hb;
  if (last0 < 0 || !counts.length) return Array.from({ length: 77 }, () => 30);
  // triangular smoothing over ±4 s: sparse beats read as a pulse, not as steps
  const sm = counts.map((_, k) => { let s = 0, n = 0; for (let j = k - 4; j <= k + 4; j++) if (j >= 0 && j < counts.length) { const w = 5 - Math.abs(j - k); s += counts[j] * w; n += w; } return s / n; });
  const at = (kf: number) => {
    const a = Math.max(0, Math.min(sm.length - 1, Math.floor(kf))), b = Math.max(0, Math.min(sm.length - 1, Math.ceil(kf)));
    return sm[a] + (sm[b] - sm[a]) * (kf - Math.floor(kf));
  };
  // 5 px per second, drawn 1.5 s behind so the newest bucket is complete
  const vals = Array.from({ length: 77 }, (_, i) => at(last0 + (t - 1.5 - (W - i * 5) / 5 - anchor)));
  const max = Math.max(1, ...vals) * 1.1;
  return vals.map((v) => 38 - 28 * (v / max));
}

function BusStrip({ store }: { store: Store }) {
  const ping = useRef<HTMLElement>(null), line = useRef<SVGPathElement>(null), fill = useRef<SVGPathElement>(null);
  const o = store.overview;
  const running = !store.error && o?.bus.status === "running";
  useFrame((t) => {
    const ph = (t % 2.0) / 1.2;
    if (ping.current) {
      ping.current.style.opacity = String(running && ph < 1 ? 1 - ph : 0);
      ping.current.style.transform = `scale(${1 + 1.2 * Math.min(ph, 1)})`;
    }
    const ys = sparkY(store, t);
    let d = "";
    ys.forEach((y0, i) => {
      const x = i * 5;
      const bump = store.bumps.reduce((s, b) => (t > b ? s + 12 * Math.exp(-Math.pow((x - (W - (t - b) * 45)) / 10, 2)) : s), 0);
      d += (i ? " L " : "M ") + x + " " + (y0 - bump).toFixed(1);
    });
    line.current?.setAttribute("d", d);
    fill.current?.setAttribute("d", d + ` L ${W} 44 L 0 44 Z`);
  });
  const kpi = (v: number | undefined) => (o && v != null ? v : "–");
  return (
    <div className="bus" data-testid="bus">
      <div className="id">
        <div className="mark"><svg width="20" height="20" viewBox="0 0 20 20"><circle cx="10" cy="10" r="2.6" fill="#fff" /><circle cx="3.5" cy="5" r="1.6" fill="#fff" opacity=".7" /><circle cx="16.5" cy="5" r="1.6" fill="#fff" opacity=".7" /><circle cx="10" cy="17" r="1.6" fill="#fff" opacity=".7" /></svg></div>
        <div>
          <div className="nm">Agent Bus</div>
          <div className="sub"><span className={`live${running ? "" : " off"}`}><i ref={ping} /></span>
            {running ? `运行中 · 心跳 ${o!.bus.heartbeat_interval_s} 秒` : store.loaded ? (store.error ? "未连接" : "已停止") : "连接中"}</div>
        </div>
      </div>
      <div className="kpi">
        <div><b className="num">{kpi(o?.machines)}</b><span>台机器</span></div>
        <div><b className="num" data-testid="kpi-instances">{kpi(o?.instances_online)}</b><span>个实例在线</span></div>
        <div><b className="num">{kpi(o?.expert_types_online)}</b><span>类专家</span></div>
      </div>
      <div className="spark"><span className="lb">心跳</span>
        <svg viewBox="0 0 380 44" preserveAspectRatio="none"><defs><linearGradient id="fg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stopColor="#18181b" stopOpacity=".10" /><stop offset="1" stopColor="#18181b" stopOpacity="0" /></linearGradient></defs>
          <path ref={fill} fill="url(#fg)" /><path ref={line} fill="none" stroke="#18181b" strokeOpacity=".55" strokeWidth="1.4" /></svg>
      </div>
    </div>
  );
}

// ---- machines --------------------------------------------------------------------------
const SRV = <svg width="16" height="16" viewBox="0 0 16 16"><rect x="2" y="2.5" width="12" height="4.5" rx="1.2" fill="none" stroke="#52525b" strokeWidth="1.2" /><rect x="2" y="9" width="12" height="4.5" rx="1.2" fill="none" stroke="#52525b" strokeWidth="1.2" /><circle cx="4.6" cy="4.75" r=".8" fill="#52525b" /><circle cx="4.6" cy="11.25" r=".8" fill="#52525b" /></svg>;
const MAX_SLOTS = 5;

type SlotSpec = { key: string; avatar: string; name: string; times?: PhaseTimes; off?: boolean };

function MachineCard({ m, store }: { m: Machine; store: Store }) {
  const slots: SlotSpec[] = store.visibleInstances(m).map((i) => ({
    key: i.instance_id, avatar: i.avatar, name: i.display_name, off: i.state === "offline", times: store.instT.get(i.instance_id),
  }));
  for (const j of store.jobs.filter((x) => x.machine_id === m.id)) {
    for (let k = 0; k < j.count; k++) slots.push({ key: `${j.job_id}-${k}`, avatar: j.avatar, name: j.name, times: j.t });
  }
  const shown = slots.length > MAX_SLOTS ? slots.slice(slots.length - (MAX_SLOTS - 1)) : slots;
  const more = slots.length - shown.length;
  const cpu = pct(m.cpu), mem = pct(m.mem);
  return (
    <div className="mc" data-testid={`machine-${m.id}`}>
      <div className="r1">
        <div className="srv">{SRV}</div>
        <div><div className="n">{m.name}</div><div className="ip">{[m.address, m.region].filter(Boolean).join(" · ")}</div></div>
        <span className="cn"><span className={`live${m.connected ? "" : " off"}`} />{m.connected ? <>已连接 · <span className="num">{Math.round(m.latency_ms)} ms</span></> : "未连接"}</span>
      </div>
      <div className="meters">
        <div className="meter">CPU<div className="bar"><div style={{ width: `${cpu}%` }} /></div><span className="num">{cpu}%</span></div>
        <div className="meter">内存<div className="bar"><div style={{ width: `${mem}%` }} /></div><span className="num">{mem}%</span></div>
      </div>
      <div className="ins">
        {more > 0 && <div className="in"><div className="more num">+{more}</div><span className="nm2" /></div>}
        {shown.map((s) => (s.times ? <Slot key={s.key} spec={s} /> : (
          <div key={s.key} className={`in${s.off ? " off" : ""}`}>
            <div className="avw"><img src={avatarUrl(s.avatar)} alt="" /><i className={`dot${s.off ? " off" : ""}`} /></div>
            <span className="nm2">{shortName(s.name)}</span>
          </div>
        )))}
      </div>
    </div>
  );
}

/** An instance on its way up (launch.html slot): ring = phase progress, label = phase. */
function Slot({ spec }: { spec: SlotSpec }) {
  const wrap = useRef<HTMLDivElement>(null), img = useRef<HTMLImageElement>(null), dot = useRef<HTMLElement>(null);
  const ring = useRef<SVGSVGElement>(null), arc = useRef<SVGCircleElement>(null), label = useRef<HTMLSpanElement>(null);
  useFrame((t) => {
    const ts = spec.times ?? {};
    const stamps = Object.values(ts).map(Number);
    const t0 = stamps.length ? Math.min(...stamps) : Infinity;
    const se = eo(P(t, t0, t0 + 0.4));
    if (wrap.current) { wrap.current.style.opacity = String(se); wrap.current.style.transform = `scale(${0.8 + 0.2 * se})`; }
    const tOn = ts.online, on = tOn != null && t >= tOn;
    const failed = ts.failed != null && t >= ts.failed;
    if (img.current) { img.current.style.filter = on ? "none" : "grayscale(1)"; img.current.style.opacity = on ? "1" : "0.55"; }
    if (dot.current) {
      const pop = on ? eo(P(t, tOn!, tOn! + 0.35)) : 0;
      dot.current.style.opacity = on ? "1" : "0";
      dot.current.style.transform = `scale(${on ? 0.4 + 0.6 * pop : 0})`;
    }
    let cur: (typeof PHASES)[number] | undefined;
    for (const p of PHASES) if (ts[p] != null && t >= ts[p]!) cur = p;
    let frac = cur ? PHASE_FRAC[cur]! : 0;
    const dur = cur ? PHASE_DUR[cur] : undefined;
    if (cur && dur && !on) {
      const next = PHASE_FRAC[PHASES[PHASES.indexOf(cur) + 1]]!;
      frac += (next - frac) * 0.9 * P(t, ts[cur]!, ts[cur]! + dur);
    }
    if (on) frac = 1;
    arc.current?.setAttribute("stroke-dashoffset", String(125.7 * (1 - frac)));
    arc.current?.setAttribute("stroke", failed ? "#dc2626" : "#18181b");
    if (ring.current) ring.current.style.opacity = String(on ? 1 - P(t, tOn!, tOn! + 0.5) : 1);
    if (label.current) {
      label.current.textContent = failed ? PHASE_LABEL.failed! : on ? shortName(spec.name) : PHASE_LABEL[cur ?? "queued"]!;
      label.current.style.color = failed ? "#dc2626" : on ? "#52525b" : "#a1a1aa";
    }
  });
  return (
    <div className="in" ref={wrap} style={{ opacity: 0 }} data-testid="launch-slot">
      <div className="avw">
        <img ref={img} src={avatarUrl(spec.avatar)} alt="" /><i className="dot" ref={dot} />
        <svg className="ring" ref={ring} viewBox="0 0 44 44"><circle cx="22" cy="22" r="20" fill="none" stroke="#f0f0f2" strokeWidth="2" />
          <circle ref={arc} cx="22" cy="22" r="20" fill="none" stroke="#18181b" strokeWidth="2" strokeLinecap="round" strokeDasharray="125.7" strokeDashoffset="125.7" /></svg>
      </div>
      <span className="nm2" ref={label} />
    </div>
  );
}

// ---- expert cards ----------------------------------------------------------------------
function ExpertCard({ e, store, selected, onOpen }: { e: Expert; store: Store; selected: boolean; onOpen: () => void }) {
  const gray = useRef<HTMLDivElement>(null), glow = useRef<HTMLDivElement>(null), pill = useRef<HTMLSpanElement>(null);
  const dot = useRef<HTMLElement>(null), img = useRef<HTMLImageElement>(null);
  const pillOn = (on: boolean) => (on ? `pill num${e.online < e.total ? " part" : ""}` : "pill num off");
  useFrame((t) => {
    let shown = e.online > 0, grayOp = shown ? 0 : 1, glowOp = 0;
    const lit = store.lit[e.agent_id];
    if (lit && lit.on === e.online > 0) {
      if (lit.on) {
        const c = eo(P(t, lit.at + 0.2, lit.at + 0.7));
        grayOp = 1 - c; shown = c > 0.5;
        const gl = P(t, lit.at + 0.2, lit.at + 2.2);
        glowOp = gl > 0 && gl < 1 ? Math.sin(Math.PI * gl) : 0;
      } else {
        const c = eo(P(t, lit.at, lit.at + 0.5));
        grayOp = c; shown = c < 0.5;
      }
    }
    if (gray.current) gray.current.style.opacity = String(grayOp);
    if (glow.current) glow.current.style.opacity = String(glowOp);
    if (pill.current) {
      pill.current.textContent = `${shown ? e.online : 0}/${e.total} 在线`;
      pill.current.className = pillOn(shown);
    }
    if (dot.current) dot.current.style.background = shown ? "#16a34a" : "#b8b8b8";
    if (img.current) img.current.style.filter = shown ? "none" : "grayscale(1)";
  });
  return (
    <div className={`card${selected ? " sel" : ""}`} role="button" tabIndex={0} data-testid={`expert-${e.agent_id}`}
      onClick={onOpen} onKeyDown={(ev) => { if (ev.key === "Enter") onOpen(); }} style={{ cursor: "pointer" }}>
      <div className="top">
        <div className="avw"><img ref={img} src={avatarUrl(e.avatar)} alt="" /><i className="dot" ref={dot} /></div>
        <span className="nm">{e.display_name}</span>
        <span ref={pill} className={pillOn(e.online > 0)}>{e.online}/{e.total} 在线</span>
      </div>
      <div className="desc">{e.description}</div>
      <div className="chips">{e.tasks.slice(0, 2).map((x) => <span key={x.id} className="chip">{x.name}</span>)}</div>
      <div className="gray" ref={gray} style={{ opacity: e.online > 0 ? 0 : 1 }} />
      <div className="glow" ref={glow} />
    </div>
  );
}
