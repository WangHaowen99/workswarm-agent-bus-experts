package com.expertbus.recruiter;

import java.io.IOException;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Everything that can happen to one station's branch: scan the candidates, inspect them, trial
 * them, decide on them, and finish the branch deterministically.
 *
 * <p>The branch agent reaches these operations through tools; the rules path ({@link #finish})
 * uses the same operations, so a run finishes with the built-in explorer's rules whatever the
 * model did. Guardrails make the model's decisions at least as good as the rules: an offline
 * expert is never chosen, a contested seat is decided only after every rival was trialed and only
 * in score order, a seat gets one member and a station with an online candidate is never left empty.
 */
final class StationScout {

    static final String RULES_MARK = "（规则补全）";

    private final Run run;
    private final Run.Branch b;
    private final Bus bus;
    private final Map<String, Trials.Trial> trials;
    private final Duration trialTimeout;
    private final Executor pool;
    private final double pace;
    private final Map<String, CompletableFuture<Map<String, Object>>> trialRuns = new ConcurrentHashMap<>();
    private final Object scanLock = new Object();
    private volatile boolean scanned;
    private volatile boolean scanFailed;
    private CompletableFuture<Void> finishing;

    StationScout(Run run, Run.Branch branch, Bus bus, Map<String, Trials.Trial> trials, Duration trialTimeout,
            Executor pool, double pace) {
        this.run = run;
        this.b = branch;
        this.bus = bus;
        this.trials = trials;
        this.trialTimeout = trialTimeout;
        this.pool = pool;
        this.pace = pace;
    }

    Run.Branch branch() {
        return b;
    }

    boolean scanFailed() {
        return scanFailed;
    }

    // ---- scan -------------------------------------------------------------------------------------

    /** Lists the station's candidates from RDC (+ total/load from the service); new ones join the snapshot. */
    List<Map<String, Object>> scan() throws IOException {
        synchronized (scanLock) {
            List<Bus.Agent> agents;
            try {
                agents = bus.agents();
            } catch (IOException e) {
                scanFailed = !scanned;
                throw e;
            }
            Map<String, Catalog.Profile> profiles = new LinkedHashMap<>();
            for (Bus.Agent a : agents) {
                profiles.put(a.agentId(), Catalog.parseCard(a.agentId(), a.rawCard()));
            }
            resolveSeat(profiles);
            Run.Seat seat = run.seat;
            Catalog.Profile seatProfile = seat == null ? null
                    : profiles.getOrDefault(seat.agentId(), Catalog.parseCard(seat.agentId(), null));
            List<Catalog.Profile> picked = new ArrayList<>();
            for (Catalog.Profile p : profiles.values()) {
                if (!p.stations().contains(b.station) || run.exclude.contains(p.agentId())) {
                    continue;
                }
                if (seatProfile != null && !p.agentId().equals(seatProfile.agentId()) && !Catalog.compete(p, seatProfile)) {
                    continue;
                }
                picked.add(p);
            }
            picked.sort(Comparator.comparing(Catalog.Profile::agentId, Catalog.BY_ORDER));
            synchronized (run) {
                if ("pending".equals(b.state)) {
                    b.state = "scanning";
                }
            }
            if (!scanned) {
                run.note(b.branchId, "tool", b.station + "：在 RDC 里找到 " + picked.size() + " 位候选");
            }
            for (Catalog.Profile p : picked) {
                int online = (int) instances(p.agentId()).stream().filter(Bus.Instance::online).count();
                Optional<Map<String, Object>> svc = bus.expert(p.agentId());
                int total = Math.max(Math.max(online, 1), svc.map(e -> Json.integer(e.get("total"), 0)).orElse(0));
                double load = svc.map(e -> Json.number(e.get("load"), 0.0)).orElse(0.0);
                boolean added;
                synchronized (run) {
                    Run.Cand c = b.find(p.agentId());
                    added = c == null;
                    if (added) {
                        b.candidates.add(new Run.Cand(p, online, total, load));
                    } else {
                        c.online = online;
                        c.total = total;
                        c.load = load;
                    }
                }
                if (added) {
                    sleep(0.35);
                }
            }
            synchronized (run) {
                assignSeats();
            }
            scanned = true;
            synchronized (run) {
                List<Map<String, Object>> out = new ArrayList<>();
                for (Run.Cand c : b.candidates) {
                    out.add(toolView(c));
                }
                return out;
            }
        }
    }

    private List<Bus.Instance> instances(String agentId) throws IOException {
        try {
            return bus.instances(agentId);
        } catch (IOException first) {
            sleep(0.5);
            return bus.instances(agentId); // one retry: a transient RDC error must not drop a candidate
        }
    }

    private void resolveSeat(Map<String, Catalog.Profile> profiles) {
        String hint = run.seatHint();
        if (run.seat != null || hint == null) {
            return;
        }
        for (Catalog.Profile p : profiles.values()) {
            if (p.agentId().equals(hint) || p.displayName().equals(hint)) {
                run.resolveSeat(new Run.Seat(p.agentId(), p.displayName()));
                return;
            }
        }
        for (Map.Entry<String, Catalog.Entry> e : Catalog.DIRECTORY.entrySet()) {
            if (e.getKey().equals(hint) || e.getValue().displayName().equals(hint)) {
                run.resolveSeat(new Run.Seat(e.getKey(), e.getValue().displayName()));
                return;
            }
        }
    }

    private void ensureScanned() throws IOException {
        if (!scanned) {
            scan();
        }
    }

    /** Seats among live candidates (caller holds the run monitor). */
    private List<List<Run.Cand>> seats() {
        List<Run.Cand> live = new ArrayList<>();
        for (Run.Cand c : b.candidates) {
            if (c.online > 0 && !isReplacedSeat(c)) {
                live.add(c);
            }
        }
        if (run.seat != null) {
            return live.isEmpty() ? List.of() : List.of(live);
        }
        return Catalog.seats(live, c -> c.profile, c -> c.agentId);
    }

    private boolean isReplacedSeat(Run.Cand c) {
        return run.seat != null && run.seat.agentId().equals(c.agentId);
    }

    private void assignSeats() {
        for (Run.Cand c : b.candidates) {
            c.seat = null;
        }
        int i = 1;
        for (List<Run.Cand> g : seats()) {
            String label = "席位" + i++;
            for (Run.Cand c : g) {
                c.seat = label;
            }
        }
    }

    private List<Run.Cand> seatOf(Run.Cand c) {
        for (List<Run.Cand> g : seats()) {
            if (g.contains(c)) {
                return g;
            }
        }
        return List.of(c);
    }

    private static List<Run.Cand> rank(List<Run.Cand> group) {
        List<Run.Cand> out = new ArrayList<>(group);
        out.sort(Comparator.comparingInt((Run.Cand c) -> -c.score()).thenComparingDouble(c -> c.load)
                .thenComparing(c -> c.agentId, Catalog.BY_ORDER));
        return out;
    }

    private Map<String, Object> toolView(Run.Cand c) {
        List<String> rivals = new ArrayList<>();
        for (Run.Cand o : seatOf(c)) {
            if (o != c) {
                rivals.add(o.agentId);
            }
        }
        return Json.map("agent_id", c.agentId, "display_name", c.displayName, "online", c.online, "total", c.total,
                "load", c.load, "seat", c.seat, "rivals", c.online > 0 ? rivals : null,
                "publisher", c.profile.publisher(), "description", c.profile.description(),
                "tasks", c.profile.taskNames(), "decision", c.decision,
                "reason", c.reason.isEmpty() ? null : c.reason,
                "trial", c.trial == null ? null : Json.map("score", c.trial.get("score"), "note", c.trial.get("note")));
    }

    // ---- inspect -----------------------------------------------------------------------------------

    Map<String, Object> card(String agentId) throws IOException {
        ensureScanned();
        Run.Cand c;
        synchronized (run) {
            c = b.find(agentId);
            if (c == null) {
                return notCandidate(agentId);
            }
        }
        List<Map<String, Object>> instances = new ArrayList<>();
        for (Bus.Instance i : bus.instances(agentId)) {
            instances.add(Json.map("instance_id", i.instanceId(), "machine", i.region(), "health", i.health()));
        }
        Catalog.Profile p = c.profile;
        List<Map<String, Object>> tasks = new ArrayList<>();
        for (Catalog.Task t : p.tasks()) {
            tasks.add(Json.map("name", t.name(), "description", t.description()));
        }
        run.note(b.branchId, "tool", "查看" + c.displayName + "的能力卡片");
        return Json.map("agent_id", agentId, "display_name", p.displayName(), "publisher", p.publisher(),
                "category", p.category(), "description", p.description(), "stations", p.stations(), "tasks", tasks,
                "instances", instances);
    }

    Map<String, Object> load(String agentId) throws IOException {
        ensureScanned();
        synchronized (run) {
            if (b.find(agentId) == null) {
                return notCandidate(agentId);
            }
        }
        Optional<Map<String, Object>> svc = bus.expert(agentId);
        if (svc.isEmpty()) {
            return Json.map("agent_id", agentId, "error", "expert-bus 服务暂时取不到负载，按 0 计");
        }
        Map<String, Object> e = svc.get();
        List<Map<String, Object>> instances = new ArrayList<>();
        int busy = 0;
        for (Object raw : Json.list(e.get("instances"))) {
            Map<String, Object> i = Json.object(raw);
            if (!Boolean.TRUE.equals(i.get("online"))) {
                continue;
            }
            boolean isBusy = Boolean.TRUE.equals(i.get("busy"));
            busy += isBusy ? 1 : 0;
            Map<String, Object> current = Json.object(i.get("current"));
            instances.add(Json.map("instance_id", i.get("instance_id"), "machine", i.get("machine"), "busy", isBusy,
                    "task", Json.str(current.get("task_title")).isEmpty() ? null : current.get("task_title"),
                    "last_heartbeat_s", i.get("last_heartbeat_s")));
        }
        double load = Json.number(e.get("load"), 0.0);
        synchronized (run) {
            Run.Cand c = b.find(agentId);
            c.load = load;
            c.online = Json.integer(e.get("online"), c.online);
            c.total = Math.max(c.total, Json.integer(e.get("total"), c.total));
        }
        run.note(b.branchId, "tool", "查看" + agentId + "的负载：" + Math.round(load * 100) + "%");
        return Json.map("agent_id", agentId, "online", e.get("online"), "total", e.get("total"), "load", load,
                "busy_instances", busy, "instances", instances);
    }

    // ---- trial ----------------------------------------------------------------------------------

    /** Asks the station's trial question through the Gateway; one trial per candidate, shared by agent and rules. */
    Map<String, Object> trial(String agentId, String question) throws IOException {
        ensureScanned();
        Trials.Trial t;
        synchronized (run) {
            Run.Cand c = b.find(agentId);
            if (c == null) {
                return notCandidate(agentId);
            }
            if (c.online == 0 && !trialRuns.containsKey(agentId)) {
                return Json.map("agent_id", agentId, "error", "离线，无法试答");
            }
            if (b.closed && !trialRuns.containsKey(agentId)) {
                return Json.map("agent_id", agentId, "error", "本工位已经结束");
            }
            t = trialFor(question);
            if (!b.closed && ("pending".equals(b.state) || "scanning".equals(b.state))) {
                b.state = "trial";
            }
        }
        CompletableFuture<Map<String, Object>> f = trialRuns.computeIfAbsent(agentId,
                k -> CompletableFuture.supplyAsync(() -> runTrial(agentId, t), pool));
        try {
            return f.get(trialTimeout.toSeconds() + 15, TimeUnit.SECONDS);
        } catch (TimeoutException e) {
            return Json.map("agent_id", agentId, "error", "试答超时");
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return Json.map("agent_id", agentId, "error", "中断");
        } catch (ExecutionException e) {
            return Json.map("agent_id", agentId, "error", "试答失败：" + e.getCause());
        }
    }

    private Trials.Trial trialFor(String question) {
        Trials.Trial t = Trials.forStation(trials, b.station);
        if (!t.expect().isEmpty()) {
            return t; // scored question: every rival gets exactly this one
        }
        if (b.customQuestion == null && question != null && !question.isBlank()) {
            b.customQuestion = Json.head(question.strip(), 200);
        }
        return b.customQuestion == null ? t : new Trials.Trial(b.station, b.customQuestion, List.of());
    }

    private Map<String, Object> runTrial(String agentId, Trials.Trial t) {
        run.note(b.branchId, "trial", "试答 " + agentId + "：" + Json.cut(t.question(), 50));
        AtomicReference<String> instance = new AtomicReference<>("");
        Trials.Answer ans = bus.ask(agentId, t.question(), Json.map("task_id", "trial", "upstream", Json.head(run.goal, 80)),
                trialTimeout, (inst, machine) -> {
                    instance.set(inst);
                    bus.activity(inst, true, "trial", "试答：" + Json.head(t.question(), 30));
                });
        if (!instance.get().isEmpty()) {
            bus.activity(instance.get(), false, "", "");
        }
        Trials.Score s = Trials.score(t, ans);
        synchronized (run) {
            Run.Cand c = b.find(agentId);
            c.trial = Json.map("score", s.score(), "note", s.note(), "question", t.question(), "seconds", ans.seconds(),
                    "instance", ans.instance(), "machine", ans.machine());
        }
        run.note(b.branchId, "trial", agentId + " 试答 " + s.score() + " 分：" + s.note());
        return Json.map("agent_id", agentId, "question", t.question(), "score", s.score(), "note", s.note(),
                "seconds", ans.seconds(), "answer", Json.cut(ans.text(), 300));
    }

    // ---- decide ---------------------------------------------------------------------------------

    /** The branch agent's decision; returns {"error": ...} with a correction hint when a guardrail stops it. */
    Map<String, Object> decide(String agentId, String decision, String reason) throws IOException {
        ensureScanned();
        synchronized (run) {
            if (b.closed) {
                return Json.map("error", "本工位已经结束，不能再改", "station_state", b.state);
            }
            if (b.closing) {
                return Json.map("error", "本工位已转由规则补全，不能再改");
            }
            Run.Cand c = b.find(agentId);
            if (c == null) {
                return notCandidate(agentId);
            }
            if (!"chosen".equals(decision) && !"rejected".equals(decision)) {
                return Json.map("error", "decision 只能是 chosen 或 rejected");
            }
            if (!"pending".equals(c.decision)) {
                return Json.map("error", c.displayName + " 已经是 " + c.decision + "，决定不能更改");
            }
            String why = reason == null ? "" : reason.strip();
            if (why.isEmpty()) {
                return Json.map("error", "reason 不能为空：用一句话写明依据");
            }
            String stop = guard(c, decision);
            if (stop != null) {
                return Json.map("error", stop);
            }
            c.decision = decision;
            c.reason = Json.cut(why, 120);
            b.decidedByAgent.add(c.agentId);
            run.note(b.branchId, "decision", c.displayName + " → " + decision + "：" + c.reason);
            List<String> pending = new ArrayList<>();
            for (Run.Cand o : b.candidates) {
                if ("pending".equals(o.decision)) {
                    pending.add(o.agentId);
                }
            }
            if (pending.isEmpty()) {
                close("");
            }
            return Json.map("ok", true, "agent_id", agentId, "decision", decision, "pending", pending,
                    "station_state", b.state);
        }
    }

    /** Why a decision may not stand, or null (caller holds the run monitor). */
    private String guard(Run.Cand c, String decision) {
        if ("chosen".equals(decision) && c.online == 0) {
            return c.displayName + " 没有在线实例，不能选中";
        }
        if (c.online == 0 || isReplacedSeat(c)) {
            return null;
        }
        List<Run.Cand> seat = seatOf(c);
        for (Run.Cand o : seat) {
            if (o != c && "chosen".equals(o.decision) && "chosen".equals(decision)) {
                return "同一席位已选中 " + o.displayName + "，一个席位只选一位";
            }
        }
        if (seat.size() > 1 && seat.stream().noneMatch(o -> "chosen".equals(o.decision))) {
            List<String> untried = new ArrayList<>();
            for (Run.Cand o : seat) {
                if (o.trial == null) {
                    untried.add(o.agentId);
                }
            }
            if (!untried.isEmpty()) {
                return c.seat + " 有 " + seat.size() + " 位在线候选在竞争，先对 " + String.join("、", untried)
                        + " 调用 trial，再按得分决定";
            }
            Run.Cand top = rank(seat).get(0);
            if ("chosen".equals(decision) && top != c) {
                return "按试答排序应选 " + top.displayName + "（" + top.score() + " 分，负载 " + pct(top.load) + "），"
                        + c.displayName + " 是 " + c.score() + " 分";
            }
            if ("rejected".equals(decision) && top == c) {
                return c.displayName + " 在" + c.seat + "试答排第一，应 chosen";
            }
        }
        if ("rejected".equals(decision) && b.chosen().isEmpty()) {
            boolean another = b.candidates.stream().anyMatch(o -> o != c && o.online > 0 && "pending".equals(o.decision)
                    && !isReplacedSeat(o));
            if (!another) {
                return "本工位至少要选中一位在线专家，" + c.displayName + " 是最后一位在线候选";
            }
        }
        return null;
    }

    // ---- finish (rules) --------------------------------------------------------------------------

    /**
     * Decides every pending candidate with the built-in explorer's rules and closes the branch.
     * Idempotent; decisions made here carry {@link #RULES_MARK} when {@code cause} is given.
     *
     * @param cause why the rules step in (shown on the branch), or null for a plain rules run
     */
    void finish(String cause) {
        CompletableFuture<Void> mine;
        CompletableFuture<Void> other;
        synchronized (this) {
            other = finishing;
            mine = other == null ? new CompletableFuture<>() : null;
            if (other == null) {
                finishing = mine;
            }
        }
        if (other != null) {
            try {
                other.get(trialTimeout.toSeconds() * 2 + 30, TimeUnit.SECONDS); // someone else is finishing it
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            } catch (ExecutionException | TimeoutException e) {
                // the other finisher failed or hangs; the branch view stays as it is
            }
            return;
        }
        try {
            synchronized (run) {
                if (b.closed) {
                    return;
                }
                b.closing = true;
            }
            applyRules(cause);
        } finally {
            mine.complete(null);
        }
    }

    private void applyRules(String cause) {
        try {
            ensureScanned();
        } catch (IOException e) {
            synchronized (run) {
                scanFailed = scanFailed || b.candidates.isEmpty();
                close("RDC 不可达：" + e.getMessage());
            }
            return;
        }
        String mark = cause == null ? "" : RULES_MARK;
        String seatName = run.seat == null ? null : run.seat.displayName();
        List<Run.Cand> offline = new ArrayList<>();
        synchronized (run) {
            for (Run.Cand c : b.candidates) {
                if ("pending".equals(c.decision) && (c.online == 0 || isReplacedSeat(c))) {
                    offline.add(c);
                }
            }
        }
        for (Run.Cand c : offline) {
            synchronized (run) {
                rule(c, "rejected", (c.online == 0 ? "离线：0/" + c.total + " 个实例在线" : "正在被替补") + mark);
            }
            sleep(0.25);
        }
        List<List<Run.Cand>> groups;
        synchronized (run) {
            groups = seats();
        }
        for (List<Run.Cand> g : groups) {
            decideSeat(g, mark, seatName);
            sleep(0.4);
        }
        synchronized (run) {
            close(b.decidedByRules.isEmpty() || cause == null ? "" : cause);
        }
    }

    private void decideSeat(List<Run.Cand> g, String mark, String seatName) {
        Run.Cand already;
        List<Run.Cand> pending = new ArrayList<>();
        synchronized (run) {
            already = g.stream().filter(c -> "chosen".equals(c.decision)).findFirst().orElse(null);
            for (Run.Cand c : g) {
                if ("pending".equals(c.decision)) {
                    pending.add(c);
                }
            }
        }
        if (pending.isEmpty()) {
            return;
        }
        if (already != null) {
            for (Run.Cand c : pending) {
                synchronized (run) {
                    rule(c, "rejected", (c.trial != null && already.trial != null
                            ? "试答 " + c.score() + " 分，不如" + already.displayName + "的 " + already.score() + " 分"
                            : "同一席位已选中" + already.displayName) + mark);
                }
                sleep(0.25);
            }
            return;
        }
        if (g.size() == 1) {
            Run.Cand c = g.get(0);
            synchronized (run) {
                String tasks = Json.head(c.profile.taskNames(), 40);
                String reason = "在线 " + c.online + "/" + c.total + " · 负载 " + pct(c.load)
                        + (tasks.isEmpty() ? "" : " · 能完成 " + tasks);
                rule(c, "chosen", (seatName != null ? "顶替离线的" + seatName + "：" : "") + reason + mark);
            }
            return;
        }
        List<CompletableFuture<Map<String, Object>>> running = new ArrayList<>();
        for (Run.Cand c : g) {
            boolean need;
            synchronized (run) {
                need = c.trial == null;
            }
            if (need) {
                running.add(CompletableFuture.supplyAsync(() -> {
                    try {
                        return trial(c.agentId, null);
                    } catch (IOException e) {
                        return Map.of("error", String.valueOf(e.getMessage()));
                    }
                }, pool));
            }
        }
        CompletableFuture.allOf(running.toArray(CompletableFuture[]::new)).join();
        synchronized (run) {
            for (Run.Cand c : g) {
                if (c.trial == null) {
                    c.trial = Json.map("score", 0, "note", "试答没有结果");
                }
            }
        }
        List<Run.Cand> ranked;
        synchronized (run) {
            ranked = rank(g);
        }
        Run.Cand win = ranked.get(0);
        Run.Cand second = ranked.get(1);
        int ws = win.score();
        int os = second.score();
        String lead;
        if (ws > os) {
            lead = "试答 " + ws + " 分，胜过" + second.displayName + "的 " + os + " 分";
        } else if (win.load < second.load) {
            lead = "试答同为 " + ws + " 分，负载更低";
        } else {
            lead = "试答同为 " + ws + " 分，按目录顺序选中";
        }
        if (seatName != null) {
            lead = "顶替离线的" + seatName + "；" + lead;
        }
        synchronized (run) {
            if ("pending".equals(win.decision)) {
                rule(win, "chosen", lead + mark);
            }
        }
        for (Run.Cand c : ranked.subList(1, ranked.size())) {
            boolean decided;
            synchronized (run) {
                decided = "pending".equals(c.decision);
                if (decided) {
                    rule(c, "rejected", "试答 " + c.score() + " 分，不如" + win.displayName + "的 " + ws + " 分" + mark);
                }
            }
            if (decided) {
                sleep(0.25);
            }
        }
    }

    private void rule(Run.Cand c, String decision, String reason) {
        if (!"pending".equals(c.decision)) {
            return;
        }
        c.decision = decision;
        c.reason = reason;
        b.decidedByRules.add(c.agentId);
        run.note(b.branchId, "rule", c.displayName + " → " + decision + "：" + reason);
    }

    /** Closes the branch (caller holds the run monitor). */
    private void close(String note) {
        if (b.closed) {
            return;
        }
        b.closed = true;
        b.state = b.chosen().isEmpty() ? "empty" : "done";
        if (note != null && !note.isEmpty()) {
            b.note = note;
        }
        run.note(b.branchId, "station", b.station + "：" + ("done".equals(b.state) ? "选中 "
                + String.join("、", b.chosen().stream().map(c -> c.displayName).toList()) : "没有可用的专家"));
    }

    /** One line per candidate for the host agent. */
    String summary() {
        synchronized (run) {
            StringBuilder s = new StringBuilder("工位 " + b.station + "（" + b.state + "）：");
            for (Run.Cand c : b.candidates) {
                s.append("\n- ").append(c.displayName).append("（").append(c.agentId).append("）")
                        .append("chosen".equals(c.decision) ? " 选中：" : "rejected".equals(c.decision) ? " 淘汰：" : " 待定")
                        .append(c.reason);
            }
            return s.toString();
        }
    }

    private Map<String, Object> notCandidate(String agentId) {
        List<String> ids = new ArrayList<>();
        for (Run.Cand c : b.candidates) {
            ids.add(c.agentId);
        }
        return Json.map("error", agentId + " 不是工位 " + b.station + " 的候选；候选有：" + String.join("、", ids));
    }

    static String pct(double load) {
        return (long) Math.rint(load * 100) + "%";
    }

    private void sleep(double seconds) {
        if (pace <= 0) {
            return;
        }
        try {
            Thread.sleep((long) (seconds * pace * 1000));
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }
}
