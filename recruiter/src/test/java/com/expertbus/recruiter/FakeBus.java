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
        bus.answers.put("finance-analyst", "净利息收益率 1.28%〔p.16〕；成本收入比 28.05%〔p.16〕");
        bus.answers.put("fin-insight", "净利息收益率约 1.28%");
        return bus;
    }
}
