package com.expertbus.recruiter;

import org.junit.jupiter.api.Test;

import java.util.List;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

class CatalogTest {

    @Test
    void readsProfileExtensionStationsAndTasks() {
        String card = new FakeBus().add("finance-analyst", 1, "盈利能力分析", "收入结构分析").cards.get("finance-analyst");
        Catalog.Profile p = Catalog.parseCard("finance-analyst", card);
        assertEquals("财务分析专家", p.displayName());
        assertEquals("Team-3", p.avatar());
        assertEquals("测试团队", p.publisher());
        assertEquals(List.of("分析"), p.stations());
        assertEquals("盈利能力分析、收入结构分析", p.taskNames());
    }

    @Test
    void malformedCardsFallBackToTheDirectory() {
        Catalog.Profile p = Catalog.parseCard("chart", "{not json");
        assertEquals("图表专家", p.displayName());
        assertEquals(List.of("图表"), p.stations());
        Catalog.Profile unknown = Catalog.parseCard("stranger", null);
        assertEquals("stranger", unknown.displayName());
        assertTrue(unknown.stations().isEmpty());
    }

    @Test
    void rivalsCompeteForOneSeat() {
        FakeBus bus = FakeBus.analysis();
        Catalog.Profile fa = Catalog.parseCard("finance-analyst", bus.cards.get("finance-analyst"));
        Catalog.Profile fi = Catalog.parseCard("fin-insight", bus.cards.get("fin-insight"));
        Catalog.Profile ra = Catalog.parseCard("risk-analyst", bus.cards.get("risk-analyst"));
        assertTrue(Catalog.compete(fa, fi));
        assertFalse(Catalog.compete(fa, ra));
        String sharedSkill = "{\"skills\":[{\"id\":\"x\",\"name\":\"同一任务\",\"tags\":[\"station:分析\"]}]}";
        assertTrue(Catalog.compete(Catalog.parseCard("a", sharedSkill), Catalog.parseCard("b", sharedSkill)));
        String tagged = "{\"skills\":[{\"id\":\"y\",\"name\":\"n\",\"tags\":[\"station:分析\",\"rival:risk-analyst\"]}]}";
        assertTrue(Catalog.compete(Catalog.parseCard("c", tagged), ra));
        List<List<Catalog.Profile>> seats = Catalog.seats(List.of(fa, fi, ra), p -> p, Catalog.Profile::agentId);
        assertEquals(2, seats.size());
        assertEquals(List.of(fa, fi), seats.get(0));
    }
}
