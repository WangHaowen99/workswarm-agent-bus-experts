package com.expertbus.recruiter;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

class RecruiterTest {

    private final List<Recruiter> open = new ArrayList<>();

    @AfterEach
    void close() {
        open.forEach(Recruiter::close);
    }

    private Recruiter recruiter(Config cfg, FakeBus bus, Engine engine) {
        Recruiter r = new Recruiter(new Config(cfg.bindHost(), 0, "", "", "expert-bus", "", "", "", "", "", "", "", "", "",
                false, 30, TrialsTest.SERVICE_TRIALS, cfg.runTimeoutSeconds(), 5, 6, 14, 0), bus, engine);
        open.add(r);
        return r;
    }

    private static Map<String, Object> await(Recruiter r, String id) throws InterruptedException {
        long until = System.currentTimeMillis() + 20_000;
        while (System.currentTimeMillis() < until) {
            Map<String, Object> v = r.view(id).orElseThrow();
            if ("done".equals(v.get("state")) || "failed".equals(v.get("state"))) {
                return v;
            }
            Thread.sleep(20);
        }
        throw new AssertionError("run did not finish: " + r.view(id));
    }

    @SuppressWarnings("unchecked")
    private static List<Map<String, Object>> list(Object o) {
        return (List<Map<String, Object>>) o;
    }

    private static FakeBus team() {
        FakeBus bus = FakeBus.analysis()
                .add("material", 1, "查询指标")
                .add("chart", 1, "制作数据表")
                .add("visualizer", 1, "画趋势图");
        bus.answers.put("chart", "画折线图，净利息收益率逐年下降");
        bus.answers.put("visualizer", "用柱状图");
        return bus;
    }

    @Test
    void withoutAModelTheRulesStaffEveryStation() throws Exception {
        Recruiter r = recruiter(Config.forTests(), team(), null);
        Run run = r.submit("组建年报分析团队", List.of("查数", "分析", "图表"), null, null);
        Map<String, Object> v = await(r, run.id);
        assertEquals("done", v.get("state"));
        assertEquals("loop-forest", v.get("explorer"));
        assertEquals("未配置模型", v.get("degraded"));
        List<Map<String, Object>> roster = list(v.get("roster"));
        assertEquals(List.of("material", "finance-analyst", "risk-analyst", "chart"),
                roster.stream().map(m -> m.get("agent_id")).toList());
        assertTrue(String.valueOf(roster.get(3).get("reason")).startsWith("试答 100 分，胜过可视化专家的 0 分"));
        for (Map<String, Object> s : list(v.get("stations"))) {
            assertEquals("done", s.get("state"));
            assertEquals("rules", s.get("mode"));
        }
    }

    @Test
    void aFailingModelIsFinishedByRulesAndMarked() throws Exception {
        Engine boom = new Engine() {
            public String name() {
                return "boom";
            }

            public void explore(Run run, Map<Run.Branch, StationScout> scouts) throws Exception {
                StationScout first = scouts.get(run.branches.get(0));
                first.scan();
                first.decide("material", "chosen", "唯一的查数专家");
                throw new IllegalStateException("model HTTP 503");
            }
        };
        Recruiter r = recruiter(Config.forTests(), team(), boom);
        Map<String, Object> v = await(r, r.submit("组建团队", List.of("查数", "分析"), null, null).id);
        assertEquals("done", v.get("state"));
        assertEquals("模型调用失败：model HTTP 503", v.get("degraded"));
        Map<String, Object> material = list(list(v.get("stations")).get(0).get("candidates")).get(0);
        assertEquals("唯一的查数专家", material.get("reason"));
        Map<String, Object> analysis = list(v.get("stations")).get(1);
        assertEquals("模型调用失败：model HTTP 503", analysis.get("note"));
        for (Map<String, Object> c : list(analysis.get("candidates"))) {
            assertTrue(String.valueOf(c.get("reason")).endsWith(StationScout.RULES_MARK), String.valueOf(c));
        }
    }

    @Test
    void runsQueueInOrderAndReportQueued() throws Exception {
        CountDownLatch release = new CountDownLatch(1);
        List<String> order = new ArrayList<>();
        Engine slow = new Engine() {
            public String name() {
                return "slow";
            }

            public void explore(Run run, Map<Run.Branch, StationScout> scouts) throws Exception {
                synchronized (order) {
                    order.add(run.goal);
                }
                release.await(10, TimeUnit.SECONDS);
            }
        };
        Recruiter r = recruiter(Config.forTests(), team(), slow);
        Run a = r.submit("第一次", List.of("查数"), null, null);
        Run b = r.submit("第二次", List.of("查数"), null, null);
        long until = System.currentTimeMillis() + 5000;
        while (!"running".equals(a.state()) && System.currentTimeMillis() < until) {
            Thread.sleep(10);
        }
        Map<String, Object> queued = r.view(b.id).orElseThrow();
        assertEquals("queued", queued.get("state"));
        assertEquals(1, queued.get("queue_position"));
        assertEquals("pending", list(queued.get("stations")).get(0).get("state"));
        assertEquals(a.id, r.health().get("running"));
        release.countDown();
        assertEquals("done", await(r, a.id).get("state"));
        assertEquals("done", await(r, b.id).get("state"));
        assertEquals(List.of("第一次", "第二次"), order);
        assertNull(r.view(b.id).orElseThrow().get("queue_position"));
    }

    @Test
    void aModelPastTheDeadlineIsStoppedAndTheRunStillEnds() throws Exception {
        Engine stuck = new Engine() {
            public String name() {
                return "stuck";
            }

            public void explore(Run run, Map<Run.Branch, StationScout> scouts) throws Exception {
                while (run.cancelled() == null) { // an agent honours the stop before its next model call
                    Thread.sleep(20);
                }
            }
        };
        Config cfg = Config.forTests().withRunTimeout(1);
        Recruiter r = recruiter(cfg, team(), stuck);
        Map<String, Object> v = await(r, r.submit("组建团队", List.of("查数"), null, null).id);
        assertEquals("done", v.get("state"));
        assertEquals("超过 1 秒", v.get("degraded"));
        assertEquals("material", list(v.get("roster")).get(0).get("agent_id"));
    }

    @Test
    void anUnreachableRegistryFailsTheRunSoTheServiceCanFallBack() throws Exception {
        FakeBus bus = team();
        bus.rdcDown = true;
        Recruiter r = recruiter(Config.forTests(), bus, null);
        Map<String, Object> v = await(r, r.submit("组建团队", List.of("查数", "分析"), null, null).id);
        assertEquals("failed", v.get("state"));
        assertEquals("RDC 不可达", v.get("error"));
    }

    @Test
    void theSnapshotShowsProgressWhileTheAgentsWork() throws Exception {
        CountDownLatch scanned = new CountDownLatch(1);
        CountDownLatch go = new CountDownLatch(1);
        Engine stepwise = new Engine() {
            public String name() {
                return "stepwise";
            }

            public void explore(Run run, Map<Run.Branch, StationScout> scouts) throws Exception {
                StationScout s = scouts.get(run.branches.get(0));
                s.scan();
                scanned.countDown();
                go.await(5, TimeUnit.SECONDS);
                s.decide("material", "chosen", "查数唯一人选");
            }
        };
        Recruiter r = recruiter(Config.forTests(), team(), stepwise);
        Run run = r.submit("组建团队", List.of("查数"), null, null);
        assertTrue(scanned.await(5, TimeUnit.SECONDS));
        Map<String, Object> mid = r.view(run.id).orElseThrow();
        assertEquals("running", mid.get("state"));
        Map<String, Object> station = list(mid.get("stations")).get(0);
        assertEquals("scanning", station.get("state"));
        assertEquals("pending", list(station.get("candidates")).get(0).get("decision"));
        go.countDown();
        Map<String, Object> v = await(r, run.id);
        assertEquals("查数唯一人选", list(v.get("roster")).get(0).get("reason"));
        assertNull(v.get("degraded"));
        assertNotNull(v.get("trace"));
    }

    @Test
    void theServicesSeatReExplorationIsRecognised() throws Exception {
        FakeBus bus = new FakeBus().add("chart", 0, "制作数据表").add("visualizer", 1, "画趋势图");
        Recruiter r = recruiter(Config.forTests(), bus, null);
        Map<String, Object> v = await(r, r.submit("替补图表专家", List.of("图表"), null, null).id);
        assertEquals("chart", ((Map<?, ?>) v.get("seat")).get("agent_id"));
        assertTrue(String.valueOf(list(v.get("roster")).get(0).get("reason")).startsWith("顶替离线的图表专家："));
    }
}
