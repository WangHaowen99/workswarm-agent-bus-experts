// launch.html toast: in over 0.3 s, out 2.3–2.6 s later.
import { useRef } from "react";
import { P, eo, useFrame } from "./motion";
import type { Store } from "./store";

export function Toasts({ store }: { store: Store }) {
  const refs = useRef(new Map<number, HTMLDivElement>());
  useFrame((t) => {
    for (const x of store.toasts) {
      const el = refs.current.get(x.id);
      if (!el) continue;
      const ti = eo(P(t, x.at, x.at + 0.3)), to = P(t, x.at + 2.3, x.at + 2.6);
      el.style.opacity = String(ti * (1 - to));
      el.style.transform = `translateY(${(1 - ti) * -8}px)`;
    }
  });
  return (
    <div className="toasts">
      {store.toasts.map((x) => (
        <div key={x.id} className="toast" data-testid="toast" ref={(el) => { if (el) refs.current.set(x.id, el); else refs.current.delete(x.id); }}>
          <span className={`live${x.bad ? " bad" : ""}`} />{x.text}
        </div>
      ))}
    </div>
  );
}
