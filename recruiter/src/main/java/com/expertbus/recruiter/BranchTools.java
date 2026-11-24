package com.expertbus.recruiter;

import com.openjiuwen.core.foundation.tool.Tool;
import com.openjiuwen.core.foundation.tool.ToolCard;

import java.io.IOException;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * The tools a branch agent works with, all bound to its station's {@link StationScout}. Names are
 * what the model sees; ids are unique per run and branch because the resource manager is
 * process-global and branches run in parallel. Results are JSON text.
 */
final class BranchTools {

    private BranchTools() {
    }

    @FunctionalInterface
    interface Call {
        Object apply(Map<String, Object> args) throws IOException;
    }

    /** One model-callable tool around a scout operation. */
    static final class ScoutTool extends Tool {
        private final Call call;
        private final Run run;
        private final String branchId;

        ScoutTool(String id, String name, String description, Map<String, Object> schema, Call call, Run run,
                String branchId) {
            super(ToolCard.builder().id(id).name(name).description(description).inputParams(schema).build());
            this.call = call;
            this.run = run;
            this.branchId = branchId;
        }

        @Override
        public Object invoke(Map<String, Object> args, Map<String, Object> kwargs) {
            try {
                return Json.write(call.apply(args == null ? Map.of() : args));
            } catch (IOException | RuntimeException e) {
                run.note(branchId, "error", getCard().getName() + " 失败：" + e.getMessage());
                return Json.write(Map.of("error", getCard().getName() + " 暂时失败：" + e.getClass().getSimpleName()
                        + "，可以重试一次"));
            }
        }

        @Override
        public Iterator<Object> stream(Map<String, Object> args, Map<String, Object> kwargs) {
            return List.<Object>of(invoke(args, kwargs)).iterator();
        }
    }

    static List<ScoutTool> create(StationScout scout, String suffix) {
        Run run = scout.branch().run;
        String bid = scout.branch().branchId;
        String station = scout.branch().station;
        Map<String, Object> agent = prop("string", "候选的 agent_id");
        return List.of(
                new ScoutTool("list_candidates@" + suffix, "list_candidates",
                        "列出本工位（" + station + "）的全部候选专家：在线实例数 online、累计实例数 total、负载 load、"
                                + "席位 seat 与竞争者 rivals、发布方、能力、已有的试答和决定。",
                        schema(Map.of("station", prop("string", "工位名，可省略；只能是本工位")), List.of()),
                        a -> {
                            String s = Json.str(a.get("station")).strip();
                            if (!s.isEmpty() && !s.equals(station)) {
                                return Map.of("error", "本分支只负责工位 " + station + "，不能查 " + s);
                            }
                            return Map.of("station", station, "candidates", scout.scan());
                        }, run, bid),
                new ScoutTool("inspect_card@" + suffix, "inspect_card",
                        "查看一位候选的能力卡片（职责、能完成的任务、发布方）和它在 RDC 上的在线实例（机器、健康状态）。",
                        schema(Map.of("agent_id", agent), List.of("agent_id")),
                        a -> scout.card(Json.str(a.get("agent_id")).strip()), run, bid),
                new ScoutTool("get_load@" + suffix, "get_load",
                        "查看一位候选当前的负载：忙碌实例数、每个在线实例在做什么。",
                        schema(Map.of("agent_id", agent), List.of("agent_id")),
                        a -> scout.load(Json.str(a.get("agent_id")).strip()), run, bid),
                new ScoutTool("trial@" + suffix, "trial",
                        "经 Gateway 让一位在线候选试答本工位的标准试答题（同一席位的竞争者题目相同），"
                                + "返回确定性评分 score（0-100）与说明；约 10 秒。同一候选只试答一次，重复调用返回同一结果。",
                        schema(Map.of("agent_id", agent, "question",
                                prop("string", "可省略；本工位有标准试答题时忽略此参数")), List.of("agent_id")),
                        a -> scout.trial(Json.str(a.get("agent_id")).strip(), Json.str(a.get("question"))), run, bid),
                new ScoutTool("decide@" + suffix, "decide",
                        "对一位候选做最终决定：decision 取 chosen（落座）或 rejected（淘汰），reason 用一句话写明依据。"
                                + "决定不能更改；被拦下时返回 error 和改正提示。",
                        schema(Map.of("agent_id", agent,
                                "decision", Map.of("type", "string", "enum", List.of("chosen", "rejected")),
                                "reason", prop("string", "一句话理由，不超过 40 字")),
                                List.of("agent_id", "decision", "reason")),
                        a -> scout.decide(Json.str(a.get("agent_id")).strip(), Json.str(a.get("decision")).strip(),
                                Json.str(a.get("reason"))), run, bid));
    }

    /** Step mode (contracts §9.4): read the rule's ranking, write the reason. The rule's choice stands. */
    static List<ScoutTool> createForStep(StepScout scout, String suffix) {
        Run run = scout.branch().run;
        String bid = scout.branch().branchId;
        String title = scout.branch().station;
        return List.of(
                new ScoutTool("get_ranking@" + suffix, "get_ranking",
                        "取本步骤（" + title + "）的候选和规则结果：每位候选的三关 gates（granted 已开通、released 已发布、"
                                + "online 在线）、证据（acceptance 验收分、runs 调用记录）、名次 rank 和决定；"
                                + "rule_choice 是规则选中的专家，unfilled 是没人过三关时的原因。",
                        schema(Map.of(), List.of()), a -> scout.ranking(), run, bid),
                new ScoutTool("write_reason@" + suffix, "write_reason",
                        "写本步骤的选人理由并结束本步骤。choice 填你认为该选的 agent_id（规则选中者以外的人不会被采用，"
                                + "只会记为模型意见）；reason 一句话、不超过 40 字，只引用 get_ranking 返回的事实。",
                        schema(Map.of("choice", prop("string", "你认为该选的 agent_id；没人过三关时留空"),
                                "reason", prop("string", "一句话理由，不超过 40 字")), List.of("reason")),
                        a -> scout.submit(Json.str(a.get("choice")), Json.str(a.get("reason"))), run, bid));
    }

    private static Map<String, Object> prop(String type, String description) {
        Map<String, Object> p = new LinkedHashMap<>();
        p.put("type", type);
        p.put("description", description);
        return p;
    }

    private static Map<String, Object> schema(Map<String, Object> properties, List<String> required) {
        Map<String, Object> s = new LinkedHashMap<>();
        s.put("type", "object");
        s.put("properties", new LinkedHashMap<>(properties));
        s.put("required", required);
        return s;
    }
}
