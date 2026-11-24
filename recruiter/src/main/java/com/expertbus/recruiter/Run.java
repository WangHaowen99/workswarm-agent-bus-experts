package com.expertbus.recruiter;

import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Deque;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.CountDownLatch;

/**
 * One exploration run and its live snapshot (contracts §4 /explore). Every change happens under the
 * run's monitor and is visible to the next GET at once, so the service mirrors it as events while
 * the agents work. Decisions are final: a candidate leaves "pending" exactly once.
 *
 * <p>Step mode (contracts §9): one branch per step of the service's selection {@link #selectionId};
 * the service holds candidates and decisions, a branch only keeps what the service answered.
 */
final class Run {

    /** One step of a step run (contracts §9.6). */
    record Step(String key, String title, String capability) {
    }

    static final String EXPLORER = "loop-forest";
    private static final int TRACE_KEEP = 300;

    /** A seat replacement (readiness check): only rivals of {@code agentId} are candidates. */
    record Seat(String agentId, String displayName) {
    }

    final String id;
    final String goal;
    final List<Branch> branches = new ArrayList<>();
    final Set<String> exclude;
    /** Step mode: the service's selection id (its run id); null for a station run. */
    final String selectionId;
    volatile Seat seat;
    private String seatHint;

    private String state = "queued"; // queued | running | done | failed
    private String error = "";
    private String summary = "";
    private String degraded = "";
    private List<Map<String, Object>> roster;
    private final long createdAt = System.currentTimeMillis();
    private long startedAt;
    private long finishedAt;
    private final Deque<Map<String, Object>> trace = new ArrayDeque<>();
    private volatile String cancelled;
    private final CountDownLatch finished = new CountDownLatch(1);

    Run(String id, String goal, List<String> stations, Seat seat, String seatHint, Set<String> exclude) {
        this.id = id;
        this.goal = goal;
        this.seat = seat;
        this.seatHint = seatHint;
        this.exclude = Set.copyOf(exclude);
        this.selectionId = null;
        int i = 1;
        for (String s : stations) {
            branches.add(new Branch(this, s, "b" + i++));
        }
    }

    /** A step run: one branch per step of the service's selection. */
    Run(String id, String goal, String selectionId, List<Step> steps) {
        this.id = id;
        this.goal = goal;
        this.exclude = Set.of();
        this.selectionId = selectionId;
        int i = 1;
        for (Step s : steps) {
            Branch b = new Branch(this, s.title(), "b" + i++);
            b.stepKey = s.key();
            b.capability = s.capability();
            branches.add(b);
        }
    }

    boolean stepMode() {
        return selectionId != null;
    }

    Branch step(String key) {
        for (Branch b : branches) {
            if (key.equals(b.stepKey)) {
                return b;
            }
        }
        return null;
    }

    // ---- lifecycle ------------------------------------------------------------------------------

    synchronized String state() {
        return state;
    }

    synchronized void start() {
        state = "running";
        startedAt = System.currentTimeMillis();
        note(null, "run", "开始探索：" + Json.cut(goal, 60));
    }

    synchronized void finish(String finalState, String err) {
        if (finishedAt != 0) {
            return;
        }
        state = finalState;
        error = err == null ? "" : err;
        roster = buildRoster();
        finishedAt = System.currentTimeMillis();
        note(null, "run", "结束：" + finalState + (error.isEmpty() ? "" : "，" + error));
        finished.countDown();
    }

    synchronized long finishedAtMillis() {
        return finishedAt;
    }

    boolean isFinished() {
        return finished.getCount() == 0;
    }

    boolean await(long millis) throws InterruptedException {
        return finished.await(millis, java.util.concurrent.TimeUnit.MILLISECONDS);
    }

    /** Asks every agent of the run to stop before its next model call. */
    void cancel(String why) {
        if (cancelled == null) {
            cancelled = why;
            note(null, "run", "停止模型：" + why);
        }
    }

    String cancelled() {
        return cancelled;
    }

    synchronized void summary(String text) {
        summary = text == null ? "" : Json.cut(text, 1200);
    }

    synchronized void degrade(String why) {
        if (degraded.isEmpty()) {
            degraded = why;
        }
    }

    synchronized String degraded() {
        return degraded;
    }

    synchronized String seatHint() {
        return seatHint;
    }

    synchronized void resolveSeat(Seat resolved) {
        seat = resolved;
        seatHint = null;
    }

    /** Appends a line to the run's trace (what the agents did), kept short and bounded. */
    synchronized void note(String branchId, String kind, String text) {
        trace.addLast(Json.map("t", iso(System.currentTimeMillis()), "branch_id", branchId, "kind", kind,
                "text", Json.cut(text, 240)));
        while (trace.size() > TRACE_KEEP) {
            trace.removeFirst();
        }
    }

    Branch branch(String station) {
        for (Branch b : branches) {
            if (b.station.equals(station)) {
                return b;
            }
        }
        return null;
    }

    private List<Map<String, Object>> buildRoster() {
        List<Map<String, Object>> out = new ArrayList<>();
        if (stepMode()) {
            for (Branch b : branches) {
                if (b.chosenAgent != null) {
                    out.add(Json.map("station", b.station, "step", b.stepKey, "capability", b.capability,
                            "agent_id", b.chosenAgent, "reason", b.chosenReason));
                }
            }
            return out;
        }
        for (Branch b : branches) {
            for (Cand c : b.candidates) {
                if ("chosen".equals(c.decision)) {
                    out.add(Json.map("station", b.station, "agent_id", c.agentId, "display_name", c.displayName,
                            "avatar", c.avatar, "reason", c.reason));
                }
            }
        }
        return out;
    }

    /** The run model of GET /explore/{id}, plus a few recruiter-only fields. */
    synchronized Map<String, Object> view(int queuePosition) {
        List<Object> stations = new ArrayList<>();
        for (Branch b : branches) {
            stations.add(b.view());
        }
        long end = finishedAt != 0 ? finishedAt : System.currentTimeMillis();
        Map<String, Object> v = new java.util.LinkedHashMap<>();
        v.put("run_id", id);
        v.put("goal", goal);
        v.put("state", state);
        v.put("error", error);
        v.put("explorer", EXPLORER);
        v.put("stations", stations);
        v.put("roster", roster == null ? null : new ArrayList<>(roster));
        if (stepMode()) {
            v.put("selection_id", selectionId);
        }
        v.putAll(Json.map(
                "seat", seat == null ? null : Json.map("agent_id", seat.agentId(), "display_name", seat.displayName()),
                "queue_position", "queued".equals(state) ? queuePosition : null,
                "degraded", degraded.isEmpty() ? null : degraded,
                "summary", summary.isEmpty() ? null : summary,
                "created_at", iso(createdAt),
                "started_at", startedAt == 0 ? null : iso(startedAt),
                "finished_at", finishedAt == 0 ? null : iso(finishedAt),
                "elapsed_s", startedAt == 0 ? 0.0 : Math.round((end - startedAt) / 100.0) / 10.0,
                "trace", new ArrayList<>(trace)));
        return v;
    }

    static String iso(long millis) {
        return Instant.ofEpochMilli(millis).truncatedTo(ChronoUnit.MILLIS).toString();
    }

    // ---- branch -------------------------------------------------------------------------------

    /** One station's exploration branch. Guarded by the run's monitor. */
    static final class Branch {
        final Run run;
        final String station;
        final String branchId;
        final List<Cand> candidates = new ArrayList<>();
        String state = "pending"; // pending | scanning | trial | done | empty
        boolean claimed;           // a Loop Forest branch agent took this station
        boolean closing;           // the rules took over; the agent may no longer decide
        boolean closed;            // final: no more decisions
        String note = "";
        String customQuestion;     // first free question, only for stations without a scored trial
        final Set<String> decidedByRules = new LinkedHashSet<>();
        final Set<String> decidedByAgent = new LinkedHashSet<>();
        // step mode: what the service answered for this step
        String stepKey;
        String capability;
        List<String> order = List.of();
        String chosenAgent;
        String chosenReason;
        String modelReason;
        boolean modelOverruled;
        String unfilled;

        Branch(Run run, String station, String branchId) {
            this.run = run;
            this.station = station;
            this.branchId = branchId;
        }

        Cand find(String agentId) {
            for (Cand c : candidates) {
                if (c.agentId.equals(agentId)) {
                    return c;
                }
            }
            return null;
        }

        List<Cand> chosen() {
            List<Cand> out = new ArrayList<>();
            for (Cand c : candidates) {
                if ("chosen".equals(c.decision)) {
                    out.add(c);
                }
            }
            return out;
        }

        String mode() {
            if (decidedByAgent.isEmpty() && decidedByRules.isEmpty()) {
                return claimed ? "agent" : "";
            }
            if (decidedByRules.isEmpty()) {
                return "agent";
            }
            return decidedByAgent.isEmpty() ? "rules" : "agent+rules";
        }

        Map<String, Object> view() {
            if (stepKey != null) {
                Map<String, Object> v = Json.map("station", station, "branch_id", branchId, "step", stepKey,
                        "capability", capability, "state", state, "order", new ArrayList<>(order),
                        "chosen", chosenAgent, "reason", chosenReason, "unfilled", unfilled,
                        "model_reason", modelReason, "note", note.isEmpty() ? null : note);
                v.put("model_overruled", modelOverruled);
                v.put("candidates", List.of());
                return v;
            }
            List<Object> cs = new ArrayList<>();
            for (Cand c : candidates) {
                cs.add(c.view());
            }
            return Json.map("station", station, "branch_id", branchId, "state", state, "candidates", cs,
                    "mode", mode().isEmpty() ? null : mode(), "note", note.isEmpty() ? null : note);
        }
    }

    // ---- candidate ----------------------------------------------------------------------------

    /** One candidate expert of a station. Guarded by the run's monitor. */
    static final class Cand {
        final String agentId;
        final Catalog.Profile profile;
        final String displayName;
        final String avatar;
        int online;
        int total;
        double load;
        Map<String, Object> trial;
        String decision = "pending"; // pending | chosen | rejected
        String reason = "";
        String seat;                 // seat label among live candidates; null when offline

        Cand(Catalog.Profile profile, int online, int total, double load) {
            this.agentId = profile.agentId();
            this.profile = profile;
            this.displayName = profile.displayName();
            this.avatar = profile.avatar();
            this.online = online;
            this.total = total;
            this.load = load;
        }

        int score() {
            return trial == null ? 0 : Json.integer(trial.get("score"), 0);
        }

        Map<String, Object> view() {
            Map<String, Object> v = new java.util.LinkedHashMap<>();
            v.put("agent_id", agentId);
            v.put("display_name", displayName);
            v.put("avatar", avatar);
            v.put("online", online);
            v.put("total", total);
            v.put("load", load);
            v.put("trial", trial == null ? null : new java.util.LinkedHashMap<>(trial));
            v.put("decision", decision);
            v.put("reason", reason);
            if (seat != null) {
                v.put("seat", seat);
            }
            return v;
        }
    }
}
