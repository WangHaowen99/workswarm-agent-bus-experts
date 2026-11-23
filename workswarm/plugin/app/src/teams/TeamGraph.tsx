// The graph a saved team's roster gets (design 11): the rows and edges of the card's graph
// (service/cards/graph.part.html) before any run, so branch rows are dashed and no edge is taken;
// each expert carries its live online dot. The rows come from the service (GET /api/teams).
import { useLayoutEffect, useRef } from "react";
import { avatarUrl, type Store } from "../store";
import type { GraphNode, GraphView } from "../types";

const MAIN = ["data", "ana", "chart", "draft", "check"];
const LANE = new Set(["check", "revise", "recheck", "review", "final"]);
const C = { base: "#d3d6de", cold: "#e6e7eb" };
// 「财务分析专家」 → 「财务分析」 when a row is too narrow for full names
const nameParts = (name: string) => { const m = /^(.{2,}?)(专家|员)$/.exec(name); return m ? [m[1], m[2]] : [name, ""]; };

export function TeamGraph({ graph, store, reasons }: { graph: GraphView; store: Store; reasons: Record<string, string> }) {
  const box = useRef<HTMLDivElement>(null);
  const edges = useRef<SVGSVGElement>(null);
  useLayoutEffect(() => {
    const root = box.current, svg = edges.current;
    if (!root || !svg) return;
    const draw = () => drawEdges(root, svg, graph);
    draw();
    void document.fonts?.ready.then(draw);
    const ro = new ResizeObserver(draw);
    ro.observe(root);
    return () => ro.disconnect();
  }, [graph]);
  const branch = graph.rows.some((r) => r.key === "revise");
  return (
    <div className="tg" ref={box} data-testid="team-graph">
      <svg className="tg-edges" ref={edges} />
      {graph.rows.map((r) => (
        <div key={r.key} className={`tg-row${r.cond ? " cond" : ""}${branch && LANE.has(r.key) ? " lane" : ""}`} data-row={r.key}>
          <span className="tg-lb">{r.label}</span>
          <div className="tg-ns">{r.nodes.map((n) => <Node key={n.id} n={n} cond={r.cond} store={store} reason={reasons[n.agent_id]} />)}</div>
        </div>
      ))}
    </div>
  );
}

function Node({ n, cond, store, reason }: { n: GraphNode; cond: boolean; store: Store; reason?: string }) {
  const user = n.agent_id === "user";
  const e = user ? undefined : store.expert(n.agent_id);
  const away = !!e && e.online === 0;
  const [base, sfx] = nameParts(n.display_name);
  const tip = user ? "复核仍不通过时由你审阅" : [n.display_name, e ? `${e.online}/${e.total} 在线` : "", reason ?? ""].filter(Boolean).join(" · ");
  return (
    <div className={`tg-node${cond ? " cond" : ""}${away ? " away" : ""}`} data-id={n.id} title={tip}>
      <span className="tg-av"><img src={avatarUrl(user ? "user-in-team" : n.avatar)} alt="" />{e && <i className={`tg-dot${away ? " off" : ""}`} />}</span>
      <span className="tg-name">{base}{sfx && <span className="tg-sfx">{sfx}</span>}</span>
    </div>
  );
}

function drawEdges(root: HTMLElement, svg: SVGSVGElement, graph: GraphView) {
  root.querySelectorAll(".tg-label").forEach((e) => e.remove());
  root.querySelectorAll<HTMLElement>(".tg-row").forEach((row) => {
    row.classList.remove("tight");
    if ([...row.querySelectorAll<HTMLElement>(".tg-name")].some((e) => e.scrollWidth > e.clientWidth + 0.5)) row.classList.add("tight");
  });
  const g0 = root.getBoundingClientRect();
  type Box = { l: number; r: number; t: number; b: number; cx: number; cy: number };
  const box = (id?: string): Box | null => {
    const el = id ? root.querySelector(`[data-id="${CSS.escape(id)}"]`) : null;
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { l: r.left - g0.left, r: r.right - g0.left, t: r.top - g0.top, b: r.bottom - g0.top, cx: (r.left + r.right) / 2 - g0.left, cy: (r.top + r.bottom) / 2 - g0.top };
  };
  const ids = (k: string) => graph.rows.find((r) => r.key === k)?.nodes.map((n) => n.id) ?? [];
  let out = "";
  const dashed = (d: boolean) => (d ? ' stroke-dasharray="4 4"' : "");
  const curve = (a: Box | null, b: Box | null, color: string, dash = false) => {
    if (!a || !b) return;
    const m = (a.b + b.t) / 2;
    out += `<path d="M${a.cx},${a.b} C${a.cx},${m} ${b.cx},${m} ${b.cx},${b.t}" fill="none" stroke="${color}" stroke-width="1.5"${dashed(dash)}/>`;
  };
  const main = MAIN.filter((k) => ids(k).length);
  for (let i = 0; i + 1 < main.length; i++) ids(main[i]).forEach((a) => ids(main[i + 1]).forEach((b) => curve(box(a), box(b), C.base)));
  const fin = ids("final")[0];
  if (!graph.rows.some((r) => r.key === "revise")) {
    const last = main[main.length - 1];
    if (fin && last) ids(last).forEach((a) => curve(box(a), box(fin), C.base));
    svg.innerHTML = out;
    return;
  }
  const rv = ids("revise")[0], rw = ids("review")[0];
  ids("check").forEach((a) => curve(box(a), box(rv), C.cold, true));
  ids("recheck").forEach((b) => curve(box(rv), box(b), C.cold, true));
  ids("recheck").forEach((a) => curve(box(a), box(rw), C.cold, true));
  curve(box(rw), box(fin), C.cold, true);
  const F = box(fin), xr = g0.width - 20;
  // the 通过 lanes on the right: last checker → editor (the path taken when the checks pass), last re-checker → editor
  const pass = (from: string[], color: string, dash: boolean) => {
    const a = box(from[from.length - 1]);
    if (!a || !F) return;
    out += `<path d="M${a.r},${a.cy} H${xr - 10} Q${xr},${a.cy} ${xr},${a.cy + 10} V${F.cy - 10} Q${xr},${F.cy} ${xr - 10},${F.cy} H${F.r}" fill="none" stroke="${color}" stroke-width="1.5"${dashed(dash)}/>`;
  };
  pass(ids("recheck"), C.cold, true);
  pass(ids("check"), C.base, false);
  if (F) out += `<path d="M${F.r + 7},${F.cy - 4} L${F.r + 1},${F.cy} L${F.r + 7},${F.cy + 4}" fill="none" stroke="${C.base}" stroke-width="1.5"/>`;
  svg.innerHTML = out;
  const label = (text: string, x: number, y: number, cold: boolean) => {
    const d = document.createElement("div");
    d.className = `tg-label${cold ? " cold" : ""}`;
    d.textContent = text;
    d.style.left = `${x}px`;
    d.style.top = `${y}px`;
    root.appendChild(d);
  };
  const ck = box(ids("check").slice(-1)[0]), rb = box(rv), wb = box(rw), rc = box(ids("recheck").slice(-1)[0]);
  if (ck) label("通过", xr - 13, ck.cy + 24, false);
  if (rb) label("不通过", rb.l - 48, rb.t - 14, true);
  if (wb) label("仍不通过", wb.l - 60, wb.t - 14, true);
  if (rc) label("通过", xr - 13, rc.cy + 16, true);
}
