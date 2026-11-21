package com.expertbus.recruiter;

import org.junit.jupiter.api.Test;

import java.nio.file.Path;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

class TrialsTest {

    static final Path SERVICE_TRIALS = Path.of("../service/trials.json");

    private static Trials.Answer text(String body, double seconds) {
        return new Trials.Answer(body, null, "i-1", "m", "TASK_STATE_COMPLETED", "", seconds);
    }

    @Test
    void loadsTheServiceTrialsAndFallsBackToGeneric() {
        Map<String, Trials.Trial> trials = Trials.load(SERVICE_TRIALS);
        assertTrue(trials.containsKey("分析") && trials.containsKey("图表") && trials.containsKey("*"));
        // the 分析 trial asks for a value and its year-over-year change: two expected tokens
        assertEquals("1.28", trials.get("分析").expect().get(0).get(0));
        assertTrue(trials.get("分析").expect().get(1).contains("14个基点"));
        assertEquals(List.of("下降", "回落", "收窄", "下行"), trials.get("图表").expect().get(1));
        assertEquals("*", Trials.forStation(trials, "写作").station());
        assertEquals(Trials.GENERIC, Trials.forStation(Trials.load(Path.of("missing.json")), "分析"));
    }

    @Test
    void normalizesLikeThePythonScorer() {
        assertEquals("1234.5%", Trials.normalize("1,234.5 %"));
        assertEquals("1.28%", Trials.normalize("１．２８％"));
        assertEquals("abc", Trials.normalize(" A　b\nC "));
    }

    @Test
    void scoresSharesOfExpectedTokens() {
        // scoring is tested on a fixed trial so it does not move with the demo's trials.json
        Trials.Trial t = new Trials.Trial("分析", "试答", List.of(List.of("1.28"), List.of("28.05")));
        assertEquals(new Trials.Score(100, "关键数值全部答对（1.28、28.05），9.46 秒"),
                Trials.score(t, text("净利息收益率 1.28%；成本收入比 28.05%", 9.46)));
        assertEquals(new Trials.Score(50, "答对 1.28，缺 28.05"), Trials.score(t, text("净利息收益率 1.28%", 3)));
        assertEquals(new Trials.Score(0, "没答出 1.28、28.05"), Trials.score(t, text("不知道", 3)));
        Trials.Answer structured = new Trials.Answer("见附表", Map.of("metrics", List.of(Map.of("text", "1.28"),
                Map.of("display", "28.05%"))), "", "", "", "", 2.0);
        assertEquals(100, Trials.score(t, structured).score());
    }

    @Test
    void failuresScoreZeroWithTheirReason() {
        // scoring is tested on a fixed trial so it does not move with the demo's trials.json
        Trials.Trial t = new Trials.Trial("分析", "试答", List.of(List.of("1.28"), List.of("28.05")));
        assertEquals(new Trials.Score(0, "超时"), Trials.score(t, Trials.Answer.failed("超时", 60)));
        assertEquals(new Trials.Score(0, "实例忙，拒绝了试答"),
                Trials.score(t, new Trials.Answer("x", null, "", "", "TASK_STATE_REJECTED", "", 1)));
        assertEquals(new Trials.Score(0, "没有给出答案"), Trials.score(t, text("  ", 1)));
        assertEquals(new Trials.Score(60, "有答案，10 秒"), Trials.score(Trials.GENERIC, text("我会这样做", 10.0)));
    }

    @Test
    void roundsHalfToEvenLikePython() {
        List<List<String>> eight = List.of(List.of("a"), List.of("b"), List.of("c"), List.of("d"), List.of("e"),
                List.of("f"), List.of("g"), List.of("h"));
        Trials.Trial t = new Trials.Trial("x", "q", eight);
        assertEquals(12, Trials.score(t, text("a", 1)).score()); // 12.5 -> 12, as Python's round()
        Trials.Trial three = new Trials.Trial("x", "q", List.of(List.of("a"), List.of("b"), List.of("c")));
        assertEquals(67, Trials.score(three, text("a b", 1)).score());
        assertEquals("9.5", Trials.seconds(9.50));
        assertEquals("12", Trials.seconds(12.0));
    }
}
