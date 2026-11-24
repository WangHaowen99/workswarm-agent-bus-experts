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

class ForestEngineTest {

    private static Run run() {
        return new Run("rec-x", "目标", Catalog.STATIONS, null, null, Set.of());
    }

    @Test
    void aForkClaimsTheStationItNames() {
        Run run = run();
        ForestEngine.Claim c = ForestEngine.claim(run, "工位：图表\n把分析结果画成趋势图");
        assertEquals("图表", c.branch().station);
        assertTrue(ForestEngine.claim(run, "工位：图表 再来一次").error().contains("已经有分支"));
        assertEquals("核验", ForestEngine.claim(run, "核验工位：核对写作稿里的数字").branch().station);
        assertTrue(ForestEngine.claim(run, "做点别的").error().contains("工位："));
    }

    @Test
    void aStepForkClaimsTheStepItNames() {
        Run run = new Run("rec-s", "目标", "run-1", List.of(new Run.Step("data", "查经营指标", "report.metrics@1"),
                new Run.Step("data-2", "查客户", "customer.profile@1"), new Run.Step("write", "写报告", "report.write@1")));
        assertEquals("data-2", ForestEngine.claimStep(run, "步骤：data-2\n查客户资料").branch().stepKey);
        assertEquals("data", ForestEngine.claimStep(run, "步骤: data 查指标").branch().stepKey);
        assertTrue(ForestEngine.claimStep(run, "步骤：data 又一次").error().contains("已经有分支"));
        assertEquals("write", ForestEngine.claimStep(run, "把结论写报告").branch().stepKey);
        assertTrue(ForestEngine.claimStep(run, "做点别的").error().contains("步骤："));
        assertTrue(ForestEngine.stepHostInput(run).contains("- data-2：查客户（customer.profile@1）"));
    }

    @Test
    void hostInputListsStationsAndSeat() {
        Run seat = new Run("rec-s", "替补图表专家", List.of("图表"), null, "图表专家", Set.of());
        assertTrue(ForestEngine.hostInput(seat).contains("替补：图表专家"));
        assertTrue(ForestEngine.hostInput(run()).contains("查数、分析、图表、写作、核验、主编"));
    }

    @Test
    void branchToolsSpeakJsonAndStayOnTheirStation() throws Exception {
        Run run = new Run("rec-t", "目标", List.of("分析"), null, null, Set.of());
        StationScout s = new StationScout(run, run.branches.get(0), FakeBus.analysis(),
                Trials.load(TrialsTest.SERVICE_TRIALS), Duration.ofSeconds(5), Executors.newCachedThreadPool(), 0);
        List<BranchTools.ScoutTool> tools = BranchTools.create(s, "rec-t-b1");
        assertEquals(List.of("list_candidates", "inspect_card", "get_load", "trial", "decide"),
                tools.stream().map(t -> t.getCard().getName()).toList());
        assertEquals("decide@rec-t-b1", tools.get(4).getCard().getId());
        Map<String, Object> wrong = Json.object(Json.read((String) tools.get(0).invoke(Map.of("station", "图表"), Map.of())));
        assertTrue(Json.str(wrong.get("error")).contains("只负责工位 分析"));
        Map<String, Object> listed = Json.object(Json.read((String) tools.get(0).invoke(Map.of(), Map.of())));
        assertEquals(4, Json.list(listed.get("candidates")).size());
        Map<String, Object> card = Json.object(Json.read((String) tools.get(1).invoke(Map.of("agent_id", "fin-insight"), Map.of())));
        assertEquals("财务洞察专家", card.get("display_name"));
        Map<String, Object> trial = Json.object(Json.read((String) tools.get(3).invoke(Map.of("agent_id", "fin-insight"), Map.of())));
        assertEquals(50, trial.get("score"));
        Map<String, Object> decided = Json.object(Json.read((String) tools.get(4).invoke(
                Map.of("agent_id", "capital-analyst", "decision", "rejected", "reason", "离线"), Map.of())));
        assertEquals(true, decided.get("ok"));
        assertNull(decided.get("error"));
    }
}
