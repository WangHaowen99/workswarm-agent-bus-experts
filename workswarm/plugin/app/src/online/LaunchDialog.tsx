// 启动专家 (launch.html dialog): start an expert on a machine, or connect one
// that already runs elsewhere (POST /connect with its agent-card address).
import { useRef, useState } from "react";
import { P, eo, now, useFrame } from "../motion";
import { avatarUrl, pct, type Store } from "../store";
import { useEsc } from "./ExpertDrawer";

/** 卡片上的写法：主版本.次版本（1.0.0 → v1.0）。 */
const shortVersion = (v?: string) => {
  const m = /^v?(\d+)\.(\d+)/.exec(v ?? "");
  return m ? `v${m[1]}.${m[2]}` : v ?? "";
};

export function LaunchDialog({ store, onClose }: { store: Store; onClose: () => void }) {
  const experts = store.experts;
  const [mode, setMode] = useState<"launch" | "connect">("launch");
  const [agent, setAgent] = useState(() => (experts.find((e) => e.online === 0) ?? experts[0])?.agent_id ?? "");
  const [machine, setMachine] = useState("");
  const [count, setCount] = useState(1);
  const [menu, setMenu] = useState(false);
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const openAt = useRef(now()), closeAt = useRef<number | null>(null), selAt = useRef(0), closed = useRef(false);
  const backdrop = useRef<HTMLDivElement>(null), dlg = useRef<HTMLDivElement>(null);
  const opts = useRef(new Map<string, HTMLDivElement>());
  const close = () => { if (closeAt.current == null) closeAt.current = now(); };
  useEsc(close);

  useFrame((t) => {
    const din = eo(P(t, openAt.current, openAt.current + 0.35));
    const dout = closeAt.current == null ? 0 : P(t, closeAt.current, closeAt.current + 0.3);
    const dv = din * (1 - dout);
    if (backdrop.current) backdrop.current.style.opacity = String(dv);
    if (dlg.current) {
      dlg.current.style.opacity = String(dv);
      dlg.current.style.transform = `translateY(${(1 - din) * 12 + dout * 8}px) scale(${0.98 + 0.02 * din})`;
      dlg.current.style.pointerEvents = closeAt.current == null ? "auto" : "none";
    }
    for (const [id, el] of opts.current) {
      const s = id === machine ? eo(P(t, selAt.current, selAt.current + 0.25)) : 0;
      (el.querySelector(".on2") as HTMLElement).style.opacity = String(s);
      (el.querySelector(".chk") as HTMLElement).style.opacity = String(s);
    }
    if (dout >= 1 && !closed.current) { closed.current = true; onClose(); }
  });

  const e = experts.find((x) => x.agent_id === agent);
  const go = async () => {
    if (busy) return;
    setBusy(true);
    try {
      if (mode === "launch") {
        if (!agent || !machine) return;
        await store.launch(agent, machine, count);
      } else {
        if (!url.trim()) return;
        const r = await store.api.connect(url.trim());
        // 新接入的专家还不在列表里：先刷新，提示才能用它的显示名
        await store.reload();
        store.toast(`${store.expert(r.agent_id)?.display_name ?? r.agent_id}已连接`);
      }
      close();
    } catch (err) {
      store.toast((err as Error).message || "操作失败", true);
    } finally {
      setBusy(false);
    }
  };
  const ready = mode === "launch" ? !!agent && !!machine : !!url.trim();

  return (
    <div className="dg">
      <div className="backdrop" ref={backdrop} style={{ opacity: 0 }} onClick={close} />
      <div className="dlg" ref={dlg} style={{ opacity: 0 }} data-testid="launch-dialog" onClick={() => menu && setMenu(false)}>
        <div className="h">启动专家<button className="x" aria-label="关闭" onClick={close}>×</button></div>
        <div className="seg2">
          <button className={mode === "launch" ? "on" : ""} onClick={() => setMode("launch")}>在机器上启动</button>
          <button className={mode === "connect" ? "on" : ""} onClick={() => setMode("connect")}>连接已运行的专家</button>
        </div>
        {mode === "launch" ? <>
          <div className="fl">专家</div>
          <div className="pick">
            <button className="sel" data-testid="launch-expert" onClick={(ev) => { ev.stopPropagation(); setMenu(!menu); }}>
              {e && <><img src={avatarUrl(e.avatar)} alt="" /><b>{e.display_name}</b><span>{[shortVersion(e.version), e.category].filter(Boolean).join(" · ")}</span></>}
              <span style={{ marginLeft: "auto" }}>⌄</span>
            </button>
            {menu && <div className="menu">{experts.map((x) => (
              <button key={x.agent_id} className={x.agent_id === agent ? "on" : ""} onClick={() => { setAgent(x.agent_id); setMenu(false); }}>
                <img src={avatarUrl(x.avatar)} alt="" /><b>{x.display_name}</b>{x.version && <span>{shortVersion(x.version)}</span>}<span className="num">{x.online}/{x.total} 在线</span>
              </button>
            ))}</div>}
          </div>
          <div className="fl">机器</div>
          <div className="opts">{store.machines.map((m) => (
            <div key={m.id} role="button" data-testid={`launch-machine-${m.id}`} className={`opt${m.connected ? "" : " dis"}`}
              ref={(el) => { if (el) opts.current.set(m.id, el); else opts.current.delete(m.id); }}
              onClick={() => { if (m.connected && m.id !== machine) { setMachine(m.id); selAt.current = now(); } }}>
              <div className="n">{m.name}</div><div className="ip">{[m.address, m.region].filter(Boolean).join(" · ")}</div>
              <div className="ld">CPU <div className="bar"><div style={{ width: `${pct(m.cpu)}%` }} /></div><span className="num">{pct(m.cpu)}%</span></div>
              <i className="on2" /><span className="chk">✓</span>
            </div>
          ))}</div>
          <div className="fl">实例数</div>
          <div className="stp">
            <button aria-label="减少" onClick={() => setCount(Math.max(1, count - 1))}>−</button>
            <div className="num">{count}</div>
            <button aria-label="增加" onClick={() => setCount(Math.min(8, count + 1))}>＋</button>
          </div>
        </> : <>
          <div className="fl">地址</div>
          <input className="url" autoFocus value={url} onChange={(ev) => setUrl(ev.target.value)} data-testid="connect-url"
            placeholder="http://host:port/.well-known/agent-card.json" onKeyDown={(ev) => { if (ev.key === "Enter") void go(); }} />
        </>}
        <div className="ft">
          <button className="btn sec" onClick={close}>取消</button>
          <button className="btn pri" data-testid="launch-go" disabled={busy || !ready} style={!ready && !busy ? { opacity: 1 } : undefined} onClick={() => void go()}>
            {mode === "launch" ? "启动" : "连接"}
          </button>
        </div>
      </div>
    </div>
  );
}
