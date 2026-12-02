// 在线专家 page. Standalone (nav rail `app:expert-bus`): tabs 在线专家 / 专家团.
// Embedded (?embed=1, tab inside 专家管理): the host draws the title and tabs,
// so the page shows a 专家 / 专家团 switch only. ?mock=1 runs without the service (?mock=bank: the bank film's experts).
import { useState, useSyncExternalStore } from "react";
import { createRoot } from "react-dom/client";
import css from "./page.css?inline";
import { LiveApi } from "./api";
import { MockApi } from "./mock";
import { Store } from "./store";
import { OnlineView } from "./online/OnlineView";
import { LaunchDialog } from "./online/LaunchDialog";
import { TeamsView } from "./teams/TeamsView";
import { Toasts } from "./Toasts";

const q = new URLSearchParams(location.search);
const embed = q.get("embed") === "1";
const mock = q.get("mock");
const store = new Store(mock === "1" || mock === "bank" ? new MockApi(mock === "bank") : new LiveApi());
type Tab = "online" | "teams";
const TAB_KEY = "expert-bus:tab";

function App() {
  useSyncExternalStore(store.subscribe, store.getVersion);
  const [tab, setTabState] = useState<Tab>(() => {
    const t = q.get("tab") ?? (() => { try { return localStorage.getItem(TAB_KEY); } catch { return null; } })();
    return t === "teams" ? "teams" : "online";
  });
  const [launching, setLaunching] = useState(false);
  const setTab = (t: Tab) => {
    setTabState(t);
    try { localStorage.setItem(TAB_KEY, t); } catch { /* storage blocked */ }
    if (t === "teams") void store.loadTeams();
  };
  const launch = tab === "online" && (
    <button className="btn pri" data-testid="launch-open" onClick={() => setLaunching(true)}>
      <span style={{ fontSize: 16, lineHeight: 1 }}>＋</span>启动专家
    </button>
  );
  return (
    <div className={`page${embed ? " embed" : ""}`}>
      {embed ? (
        <div className="subrow">
          <div className="subtabs">
            <button className={tab === "online" ? "on" : ""} onClick={() => setTab("online")}>专家</button>
            <button className={tab === "teams" ? "on" : ""} onClick={() => setTab("teams")}>专家团</button>
          </div>
          <span className="sp" />{launch}
        </div>
      ) : (
        <div className="tabs">
          <button className={`tab${tab === "online" ? " on" : ""}`} onClick={() => setTab("online")}>在线专家</button>
          <button className={`tab${tab === "teams" ? " on" : ""}`} onClick={() => setTab("teams")}>专家团</button>
          <span className="sp" />{launch}
        </div>
      )}
      {tab === "online" ? <OnlineView store={store} /> : <TeamsView store={store} />}
      {launching && <LaunchDialog store={store} onClose={() => setLaunching(false)} />}
      <Toasts store={store} />
    </div>
  );
}

const style = document.createElement("style");
style.textContent = css;
document.head.appendChild(style);
store.start();
createRoot(document.getElementById("root")!).render(<App />);
