// Time-based motion, as in the approved mockups: every animated property is a
// pure function of "now" and the time a fact arrived. One rAF loop drives all
// registered frame callbacks; they write transform/opacity straight to DOM refs.
import { useEffect, useRef } from "react";

export const now = () => performance.now() / 1000;
export const clamp = (x: number, a = 0, b = 1) => Math.max(a, Math.min(b, x));
export const P = (t: number, a: number, b: number) => clamp((t - a) / (b - a));
export const eo = (x: number) => 1 - Math.pow(1 - x, 3);
export const eio = (x: number) => (x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2);

type Frame = (t: number) => void;
const frames = new Set<{ current: Frame }>();
let running = false;
function loop() {
  const t = now();
  for (const f of frames) f.current(t);
  if (frames.size) requestAnimationFrame(loop);
  else running = false;
}

/** Calls cb(t) every animation frame while the component is mounted. */
export function useFrame(cb: Frame) {
  const ref = useRef(cb);
  ref.current = cb;
  useEffect(() => {
    frames.add(ref);
    if (!running) { running = true; requestAnimationFrame(loop); }
    return () => { frames.delete(ref); };
  }, []);
}

export function style(el: HTMLElement | SVGElement | null | undefined, opacity: number, transform = "") {
  if (!el) return;
  el.style.opacity = String(opacity);
  el.style.transform = transform;
}
