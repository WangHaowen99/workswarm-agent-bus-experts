package com.expertbus.recruiter;

import java.io.IOException;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.BiConsumer;

/** In-memory RDC + service + Gateway: experts with cards, online counts and canned trial answers. */
final class FakeBus implements Bus {

    final Map<String, String> cards = new LinkedHashMap<>();
    final Map<String, Integer> online = new HashMap<>();
    final Map<String, Integer> totals = new HashMap<>();
    final Map<String, Double> loads = new HashMap<>();
    final Map<String, String> answers = new HashMap<>();
    final AtomicInteger asks = new AtomicInteger();
    final List<String> activity = Collections.synchronizedList(new ArrayList<>());
    volatile boolean rdcDown;
    volatile long askMillis;
    // step runs: the service's rank endpoint (contracts §9.4) with canned rule outcomes per step key
    final Map<String, List<String>> stepOrder = new LinkedHashMap<>();
    final Map<String, Map<String, Object>> stepRecords = new LinkedHashMap<>();
    final List<String> rankCalls = Collections.synchronizedList(new ArrayList<>());
    volatile boolean serviceDown;

    /** The rule's ranking of a step: the first agent is chosen; none = unfilled. */
    FakeBus rule(String stepKey, String... order) {
        stepOrder.put(stepKey, List.of(order));
        return this;
    }

    @Override
    public synchronized Map<String, Object> rank(String selectionId, String stepKey, Map<String, Object> body)
            throws IOException {
        if (serviceDown) {
            throw new IOException("connection refused");
        }
        rankCalls.add(stepKey + " " + Json.write(body));
        List<String> order = stepOrder.get(stepKey);
        if (order == null) {
            throw new IOException("rank HTTP 404");
        }
        String chosen = order.isEmpty() ? null : order.get(0);
        Map<String, Object> rec = stepRecords.computeIfAbsent(stepKey, k -> {
            List<Map<String, Object>> cands = new ArrayList<>();
            int i = 1;
            for (String a : order) {
                Map<String, Object> c = new LinkedHashMap<>(Json.map("agent_id", a, "display_name", a, "family", a,
                        "version", "1.0.0", "gates", Map.of("granted", true, "released", true, "online", true),
                        "evidence", Map.of("acceptance", Map.of("score", 100 - i), "runs", Map.of("calls", 0)),
                        "rank", i, "decision", i == 1 ? "chosen" : "rejected", "reason", "规则理由 " + a));
                cands.add(c);
                i++;
            }
            Map<String, Object> r = new LinkedHashMap<>(Json.map("key", k, "title", k, "capability", "cap." + k + "@1",
                    "kind", "process", "state", "ranked", "candidates", cands));
            r.put("model_reason", null);
            r.put("model_overruled", false);
            return r;
        });
        boolean closing = Boolean.TRUE.equals(body.get("final")) || body.get("choice") != null || body.get("reason") != null;
        if (closing && "ranked".equals(rec.get("state"))) {
            if (body.get("choice") != null || body.get("reason") != null) {
                String reason = Json.str(body.get("reason"));
                String choice = Json.str(body.get("choice"));
                boolean overruled = !choice.isEmpty() && !choice.equals(chosen);
                rec.put("model_reason", reason.isEmpty() ? null : reason);
                rec.put("model_overruled", overruled);
                if (!overruled && !reason.isEmpty() && chosen != null) {
                    for (Object c : Json.list(rec.get("candidates"))) {
                        @SuppressWarnings("unchecked")
                        Map<String, Object> m = (Map<String, Object>) c;
                        if (chosen.equals(m.get("agent_id"))) {
                            m.put("reason", reason);
                        }
                    }
                }
            }
            rec.put("state", chosen == null ? "empty" : "done");
        }
        boolean fin = !"ranked".equals(rec.get("state"));
        String ruleReason = null;
        for (Object c : Json.list(rec.get("candidates"))) {
            if (chosen != null && chosen.equals(Json.object(c).get("agent_id"))) {
                ruleReason = Json.str(Json.object(c).get("reason"));
            }
        }
        return Json.map("selection_id", selectionId, "final", fin, "order", order, "chosen", chosen,
                "rule_reason", ruleReason, "unfilled", chosen == null ? "没有候选过三关" : null,
                "step", Json.read(Json.write(rec)));
    }

    /** Adds an expert of the §1 directory with one station-tagged skill per task name. */
    FakeBus add(String agentId, int onlineCount, String... tasks) {
        Catalog.Entry e = Catalog.DIRECTORY.get(agentId);
        List<Map<String, Object>> skills = new ArrayList<>();
        int i = 0;
        for (String t : tasks) {
            skills.add(Json.map("id", agentId + "-skill-" + i++, "name", t, "description", t + "的说明",
                    "tags", List.of("station:" + e.station())));
        }
        Map<String, Object> card = Json.map("name", agentId, "description", e.displayName() + "的职责",
                "capabilities", Map.of("streaming", true, "extensions", List.of(Map.of("uri", Catalog.PROFILE_EXTENSION,
                        "params", Map.of("display_name", e.displayName(), "avatar", e.avatar(), "publisher", "测试团队")))),
                "skills", skills);
        cards.put(agentId, Json.write(card));
        online.put(agentId, onlineCount);
        return this;
    }

    @Override
    public List<Agent> agents() throws IOException {
        if (rdcDown) {
            throw new IOException("connection refused");
        }
        List<Agent> out = new ArrayList<>();
        cards.forEach((id, card) -> out.add(new Agent(id, card)));
        return out;
    }

    @Override
    public List<Instance> instances(String agentId) throws IOException {
        if (rdcDown) {
            throw new IOException("connection refused");
        }
        List<Instance> out = new ArrayList<>();
        for (int i = 0; i < online.getOrDefault(agentId, 0); i++) {
            out.add(new Instance("i-" + agentId + "-" + i, "test-machine", "ONLINE"));
        }
        return out;
    }

    @Override
    public Optional<Map<String, Object>> expert(String agentId) {
        int on = online.getOrDefault(agentId, 0);
        return Optional.of(Json.map("agent_id", agentId, "online", on, "total", totals.getOrDefault(agentId, Math.max(on, 1)),
                "load", loads.getOrDefault(agentId, 0.0), "instances", List.of()));
    }

    @Override
    public void activity(String instanceId, boolean busy, String sessionId, String taskTitle) {
        activity.add(instanceId + ":" + busy);
    }

    @Override
    public Trials.Answer ask(String agentId, String text, Map<String, Object> metadata, Duration timeout,
            BiConsumer<String, String> onStart) {
        asks.incrementAndGet();
        String inst = "i-" + agentId + "-0";
        onStart.accept(inst, "test-machine");
        if (askMillis > 0) {
            try {
                Thread.sleep(askMillis);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
        }
        return new Trials.Answer(answers.getOrDefault(agentId, ""), null, inst, "test-machine", "TASK_STATE_COMPLETED",
                "", 1.5);
    }

    /** The 分析 station of the demo: two rivals, one independent analyst online, one offline. */
    static FakeBus analysis() {
        FakeBus bus = new FakeBus()
                .add("finance-analyst", 1, "盈利能力分析", "收入结构分析")
                .add("fin-insight", 1, "财务要点速览")
                .add("risk-analyst", 1, "资产质量分析")
                .add("capital-analyst", 0, "资本充足分析");
        bus.totals.put("capital-analyst", 2);
        bus.answers.put("finance-analyst", "净利息收益率 1.28%〔p.16〕，较上年下降 14 个基点；成本收入比 28.05%〔p.16〕");
        bus.answers.put("fin-insight", "净利息收益率约 1.28%");
        return bus;
    }
}
