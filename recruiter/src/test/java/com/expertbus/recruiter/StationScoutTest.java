package com.expertbus.recruiter;

import org.junit.jupiter.api.Test;

import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Executors;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

class StationScoutTest {

    private static Run run(String station) {
        return new Run("rec-test", "分析工商银行 2025 年报", List.of(station), null, null, Set.of());
    }

    private static StationScout scout(Run run, FakeBus bus) {
        return new StationScout(run, run.branches.get(0), bus, Trials.load(TrialsTest.SERVICE_TRIALS),
                Duration.ofSeconds(5), Executors.newCachedThreadPool(), 0);
    }

    private static Map<String, Object> cand(Run run, String agentId) {
        @SuppressWarnings("unchecked")
        List<Map<String, Object>> cs = (List<Map<String, Object>>) run.branches.get(0).view().get("candidates");
        return cs.stream().filter(c -> agentId.equals(c.get("agent_id"))).findFirst().orElseThrow();
    }

    @Test
    void scanListsCandidatesInDirectoryOrderWithSeats() throws Exception {
        Run run = run("分析");
        List<Map<String, Object>> list = scout(run, FakeBus.analysis()).scan();
        assertEquals(List.of("finance-analyst", "fin-insight", "risk-analyst", "capital-analyst"),
                list.stream().map(c -> c.get("agent_id")).toList());
        assertEquals("席位1", list.get(0).get("seat"));
        assertEquals(List.of("fin-insight"), list.get(0).get("rivals"));
        assertEquals("席位2", list.get(2).get("seat"));
        assertNull(list.get(3).get("seat"));
        assertEquals("scanning", run.branches.get(0).state);
        Map<String, Object> capital = cand(run, "capital-analyst");
        assertEquals(0, capital.get("online"));
        assertEquals(2, capital.get("total"));
        assertEquals("pending", capital.get("decision"));
    }

    @Test
    void rulesReproduceTheBuiltInExplorer() {
        Run run = run("分析");
        FakeBus bus = FakeBus.analysis();
        StationScout s = scout(run, bus);
        s.finish(null);
        assertEquals("离线：0/2 个实例在线", cand(run, "capital-analyst").get("reason"));
        assertEquals("试答 100 分，胜过财务洞察专家的 50 分", cand(run, "finance-analyst").get("reason"));
        assertEquals("chosen", cand(run, "finance-analyst").get("decision"));
        assertEquals("试答 50 分，不如财务分析专家的 100 分", cand(run, "fin-insight").get("reason"));
        assertEquals("在线 1/1 · 负载 0% · 能完成 资产质量分析", cand(run, "risk-analyst").get("reason"));
        assertEquals("done", run.branches.get(0).state);
        assertEquals("rules", run.branches.get(0).view().get("mode"));
        assertEquals(2, bus.asks.get()); // only the contested seat is trialed
        assertEquals(List.of("i-finance-analyst-0:true", "i-finance-analyst-0:false"),
                bus.activity.stream().filter(a -> a.startsWith("i-finance")).toList());
        @SuppressWarnings("unchecked")
        Map<String, Object> trial = (Map<String, Object>) cand(run, "finance-analyst").get("trial");
        assertEquals(100, trial.get("score"));
        assertEquals("关键数值全部答对（1.28、28.05），1.5 秒", trial.get("note"));
    }

    @Test
    void guardrailsKeepTheModelsDecisionsSound() throws Exception {
        Run run = run("分析");
        FakeBus bus = FakeBus.analysis();
        StationScout s = scout(run, bus);
        s.scan();
        assertTrue(err(s.decide("capital-analyst", "chosen", "资本很重要")).contains("没有在线实例"));
        assertTrue(err(s.decide("finance-analyst", "chosen", "能力全面")).contains("trial"));
        assertTrue(err(s.decide("fin-insight", "rejected", "发布方陌生")).contains("trial"));
        assertTrue(err(s.decide("nobody", "chosen", "x")).contains("不是工位"));
        assertTrue(err(s.decide("risk-analyst", "chosen", " ")).contains("reason"));
        assertEquals(100, s.trial("finance-analyst", "自由发挥的题目").get("score"));
        assertEquals(50, s.trial("fin-insight", null).get("score"));
        assertEquals(50, s.trial("fin-insight", null).get("score"));
        assertEquals(2, bus.asks.get()); // a candidate is trialed once
        assertEquals("trial", run.branches.get(0).state);
        assertTrue(err(s.decide("fin-insight", "chosen", "更快")).contains("应选 财务分析专家"));
        assertTrue(err(s.decide("finance-analyst", "rejected", "太慢")).contains("应 chosen"));
        assertEquals(true, s.decide("finance-analyst", "chosen", "试答满分").get("ok"));
        assertTrue(err(s.decide("fin-insight", "chosen", "也要")).contains("同一席位已选中"));
        assertTrue(err(s.decide("finance-analyst", "rejected", "反悔")).contains("不能更改"));
        assertEquals(true, s.decide("fin-insight", "rejected", "试答 50 分，不如财务分析专家").get("ok"));
        assertEquals(true, s.decide("capital-analyst", "rejected", "离线").get("ok"));
        Map<String, Object> last = s.decide("risk-analyst", "chosen", "覆盖资产质量");
        assertEquals(List.of(), last.get("pending"));
        assertEquals("done", last.get("station_state"));
        assertEquals("agent", run.branches.get(0).view().get("mode"));
        assertTrue(err(s.decide("risk-analyst", "rejected", "晚了")).contains("已经结束"));
    }

    @Test
    void aStationWithAnOnlineCandidateIsNeverLeftEmpty() throws Exception {
        Run run = run("写作");
        StationScout s = scout(run, new FakeBus().add("writer", 1, "撰写章节"));
        s.scan();
        assertTrue(err(s.decide("writer", "rejected", "不需要写作")).contains("至少要选中"));
    }

    @Test
    void rulesFinishWhatTheAgentLeftAndMarkIt() throws Exception {
        Run run = run("分析");
        StationScout s = scout(run, FakeBus.analysis());
        s.scan();
        s.decide("risk-analyst", "chosen", "目标需要资产质量判断");
        s.finish("模型调用失败：HTTP 500");
        assertEquals("目标需要资产质量判断", cand(run, "risk-analyst").get("reason"));
        assertEquals("试答 100 分，胜过财务洞察专家的 50 分" + StationScout.RULES_MARK, cand(run, "finance-analyst").get("reason"));
        assertEquals("离线：0/2 个实例在线" + StationScout.RULES_MARK, cand(run, "capital-analyst").get("reason"));
        Map<String, Object> view = run.branches.get(0).view();
        assertEquals("agent+rules", view.get("mode"));
        assertEquals("模型调用失败：HTTP 500", view.get("note"));
        assertTrue(err(s.decide("fin-insight", "chosen", "x")).contains("已经结束"));
    }

    @Test
    void seatReplacementOnlyLooksAtRivals() {
        Run run = new Run("rec-seat", "替补图表专家", List.of("图表"), null, "图表专家", Set.of("writer"));
        FakeBus bus = new FakeBus().add("chart", 0, "制作数据表").add("visualizer", 1, "画趋势图");
        StationScout s = scout(run, bus);
        s.finish(null);
        assertEquals("chart", run.seat.agentId());
        assertEquals("chosen", cand(run, "visualizer").get("decision"));
        assertEquals("顶替离线的图表专家：在线 1/1 · 负载 0% · 能完成 画趋势图", cand(run, "visualizer").get("reason"));
        assertEquals("rejected", cand(run, "chart").get("decision"));
    }

    @Test
    void unreachableRdcLeavesAnEmptyStation() {
        Run run = run("分析");
        FakeBus bus = FakeBus.analysis();
        bus.rdcDown = true;
        StationScout s = scout(run, bus);
        s.finish("x");
        assertTrue(s.scanFailed());
        assertEquals("empty", run.branches.get(0).state);
    }

    private static String err(Map<String, Object> result) {
        Object e = result.get("error");
        return e == null ? "<ok>" : String.valueOf(e);
    }
}
