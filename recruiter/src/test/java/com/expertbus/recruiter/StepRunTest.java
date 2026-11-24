package com.expertbus.recruiter;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

/** Step runs (contracts §9.4): the service's rules choose, the recruiter's agents only write the reasons. */
class StepRunTest {

    private final List<Recruiter> open = new ArrayList<>();

    private static final List<Run.Step> STEPS = List.of(new Run.Step("data", "查经营指标", "report.metrics@1"),
            new Run.Step("fin", "财务分析", "analysis.finance@1"), new Run.Step("credit", "查审批记录", "credit.history@1"));

    @AfterEach
    void close() {
        open.forEach(Recruiter::close);
    }

    private Recruiter recruiter(FakeBus bus, Engine engine) {
        Recruiter r = new Recruiter(Config.forTests(), bus, engine);
        open.add(r);
        return r;
    }

    private static FakeBus service() {
        return new FakeBus().rule("data", "material").rule("fin", "finance-analyst", "fin-insight").rule("credit");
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

    private static Map<String, Object> branch(Map<String, Object> view, String step) {
        return list(view.get("stations")).stream().filter(s -> step.equals(s.get("step"))).findFirst().orElseThrow();
    }

    @Test
    void withoutAModelEveryStepIsClosedWithTheServiceRules() throws Exception {
        FakeBus bus = service();
        Recruiter r = recruiter(bus, null);
        Map<String, Object> v = await(r, r.submitSteps("年报解读", "run-abc", STEPS).id);
        assertEquals("done", v.get("state"));
        assertEquals("run-abc", v.get("selection_id"));
        assertEquals("未配置模型", v.get("degraded"));
        assertEquals(List.of("data {\"final\":true}", "fin {\"final\":true}", "credit {\"final\":true}"),
                bus.rankCalls.stream().sorted((a, b) -> Integer.compare(order(a), order(b))).toList());
        Map<String, Object> fin = branch(v, "fin");
        assertEquals("finance-analyst", fin.get("chosen"));
        assertEquals("规则理由 finance-analyst", fin.get("reason"));
        assertEquals("done", fin.get("state"));
        assertEquals(false, fin.get("model_overruled"));
        Map<String, Object> credit = branch(v, "credit");
        assertEquals("empty", credit.get("state"));
        assertNull(credit.get("chosen"));
        assertEquals("没有候选过三关", credit.get("unfilled"));
        assertEquals(List.of("material", "finance-analyst"),
                list(v.get("roster")).stream().map(m -> m.get("agent_id")).toList());
    }

    private static int order(String call) {
        return call.startsWith("data") ? 0 : call.startsWith("fin") ? 1 : 2;
    }

    @Test
    void theModelWritesTheReasonAndTheRuleStillDecides() throws Exception {
        FakeBus bus = service();
        Engine writer = new Engine() {
            public String name() {
                return "writer";
            }

            public void explore(Run run, Map<Run.Branch, StationScout> scouts) {
                throw new AssertionError("a step run never explores stations");
            }

            @Override
            public void exploreSteps(Run run, Map<Run.Branch, StepScout> scouts) throws Exception {
                StepScout data = scouts.get(run.step("data"));
                assertEquals("material", data.ranking().get("rule_choice"));
                assertEquals("ranked", run.step("data").state);
                data.submit("material", "数据管理部指定的指标源");
                StepScout fin = scouts.get(run.step("fin"));
                Map<String, Object> ranking = fin.ranking();
                assertEquals(List.of("finance-analyst", "fin-insight"), ranking.get("order"));
                assertEquals(99, list(ranking.get("candidates")).get(0).get("acceptance"));
                fin.submit("fin-insight", "洞察专家更快"); // disagrees with the rule
                assertTrue(fin.submit("fin-insight", "再改一次").containsKey("error")); // a closed step stays closed
                // "credit" is left to the rules
            }
        };
        Recruiter r = recruiter(bus, writer);
        Map<String, Object> v = await(r, r.submitSteps("年报解读", "run-abc", STEPS).id);
        assertEquals("done", v.get("state"));
        assertNull(v.get("degraded"));
        Map<String, Object> data = branch(v, "data");
        assertEquals("数据管理部指定的指标源", data.get("reason"));
        assertEquals(false, data.get("model_overruled"));
        Map<String, Object> fin = branch(v, "fin");
        assertEquals("finance-analyst", fin.get("chosen"));
        assertEquals(true, fin.get("model_overruled"));
        assertEquals("洞察专家更快", fin.get("model_reason"));
        assertEquals("规则理由 finance-analyst", fin.get("reason"));
        assertTrue(bus.rankCalls.contains("fin {\"choice\":\"fin-insight\",\"reason\":\"洞察专家更快\"}"), bus.rankCalls::toString);
        assertTrue(bus.rankCalls.contains("credit {\"final\":true}"));
        assertEquals("主代理没有分叉这个步骤", branch(v, "credit").get("note"));
    }

    @Test
    void anUnreachableServiceFailsTheRunSoTheServiceFinishesItself() throws Exception {
        FakeBus bus = service();
        bus.serviceDown = true;
        Recruiter r = recruiter(bus, null);
        Map<String, Object> v = await(r, r.submitSteps("年报解读", "run-abc", STEPS).id);
        assertEquals("failed", v.get("state"));
        assertEquals("expert-bus 服务不可达", v.get("error"));
    }

    @Test
    void stepToolsReadTheRankingAndWriteTheReason() throws Exception {
        FakeBus bus = service();
        Run run = new Run("rec-s", "目标", "run-abc", STEPS);
        StepScout s = new StepScout(run, run.step("fin"), bus);
        List<BranchTools.ScoutTool> tools = BranchTools.createForStep(s, "rec-s-b2");
        assertEquals(List.of("get_ranking", "write_reason"), tools.stream().map(t -> t.getCard().getName()).toList());
        assertEquals("write_reason@rec-s-b2", tools.get(1).getCard().getId());
        Map<String, Object> ranking = Json.object(Json.read((String) tools.get(0).invoke(Map.of(), Map.of())));
        assertEquals("finance-analyst", ranking.get("rule_choice"));
        Map<String, Object> empty = Json.object(Json.read((String) tools.get(1).invoke(Map.of("choice", "x"), Map.of())));
        assertTrue(Json.str(empty.get("error")).contains("reason"));
        Map<String, Object> wrote = Json.object(Json.read((String) tools.get(1).invoke(
                Map.of("choice", "finance-analyst", "reason", "验收分最高"), Map.of())));
        assertEquals(true, wrote.get("ok"));
        assertEquals("验收分最高", wrote.get("reason"));
        assertEquals("done", run.step("fin").state);
    }
}
