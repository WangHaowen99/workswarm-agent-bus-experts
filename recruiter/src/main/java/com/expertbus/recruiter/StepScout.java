package com.expertbus.recruiter;

import java.io.IOException;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * One step's branch of a step run (contracts §9.4): everything goes through the service's rank endpoint.
 *
 * <p>The service evaluates the three gates and ranks the candidates; the rule's choice stands. The branch
 * agent reads that ranking ({@link #ranking}) and writes the reason ({@link #submit}); if it names someone
 * else, the service keeps the rule's choice and records {@code model_overruled}. Whatever the agent leaves
 * open, {@link #finish} closes with the service's template reason.
 */
final class StepScout {

    private final Run run;
    private final Run.Branch b;
    private final Bus bus;
    private volatile boolean unreachable;

    StepScout(Run run, Run.Branch branch, Bus bus) {
        this.run = run;
        this.b = branch;
        this.bus = bus;
    }

    Run.Branch branch() {
        return b;
    }

    boolean unreachable() {
        return unreachable;
    }

    /** The step as the model sees it: candidates with gates and evidence, the rule's ranking and choice. */
    Map<String, Object> ranking() throws IOException {
        synchronized (run) {
            if ("pending".equals(b.state)) {
                b.state = "scanning";
            }
        }
        Map<String, Object> v = call(Map.of());
        absorb(v);
        run.note(b.branchId, "tool", b.station + "：取到规则排名 " + String.join(" > ", b.order));
        return forModel(v);
    }

    /** The agent's reason (and the expert it would pick); closes the step. */
    Map<String, Object> submit(String choice, String reason) throws IOException {
        String why = reason == null ? "" : reason.strip();
        synchronized (run) {
            if (b.closed) {
                return Json.map("error", "本步骤已经结束，不能再改", "chosen", b.chosenAgent);
            }
        }
        if (why.isEmpty()) {
            return Json.map("error", "reason 不能为空：用一句话写明依据");
        }
        Map<String, Object> v = call(Json.map("choice", choice == null || choice.isBlank() ? null : choice.strip(),
                "reason", Json.cut(why, 120)));
        absorb(v);
        synchronized (run) {
            b.decidedByAgent.add(b.chosenAgent == null ? "-" : b.chosenAgent);
        }
        run.note(b.branchId, "decision", b.station + " → " + (b.chosenAgent == null ? "空缺" : b.chosenAgent)
                + (b.modelOverruled ? "（模型选了别人，按规则）" : "") + "：" + why);
        return Json.map("ok", true, "chosen", b.chosenAgent, "model_overruled", b.modelOverruled,
                "reason", b.chosenReason, "unfilled", b.unfilled);
    }

    /** Closes the step with the service's template reason unless the agent already did. Idempotent. */
    synchronized void finish(String cause) {
        synchronized (run) {
            if (b.closed) {
                return;
            }
        }
        try {
            absorb(call(Json.map("final", true)));
            synchronized (run) {
                if (cause != null && !cause.isEmpty() && b.decidedByAgent.isEmpty()) {
                    b.note = cause;
                    b.decidedByRules.add(b.chosenAgent == null ? "-" : b.chosenAgent);
                }
            }
        } catch (IOException e) {
            unreachable = true;
            synchronized (run) {
                b.closed = true;
                b.state = "empty";
                b.note = "expert-bus 服务不可达：" + e.getMessage();
            }
        }
    }

    private Map<String, Object> call(Map<String, Object> body) throws IOException {
        try {
            return bus.rank(run.selectionId, b.stepKey, body);
        } catch (IOException e) {
            run.note(b.branchId, "error", "rank 失败：" + e.getMessage());
            throw e;
        }
    }

    private void absorb(Map<String, Object> v) {
        Map<String, Object> step = Json.object(v.get("step"));
        synchronized (run) {
            List<String> order = new ArrayList<>();
            for (Object o : Json.list(v.get("order"))) {
                order.add(String.valueOf(o));
            }
            b.order = List.copyOf(order);
            String chosen = Json.str(v.get("chosen"));
            b.chosenAgent = chosen.isEmpty() ? null : chosen;
            b.chosenReason = null;
            for (Object raw : Json.list(step.get("candidates"))) {
                Map<String, Object> c = Json.object(raw);
                if (chosen.equals(c.get("agent_id"))) {
                    b.chosenReason = Json.str(c.get("reason"));
                }
            }
            b.unfilled = Json.str(v.get("unfilled")).isEmpty() ? null : Json.str(v.get("unfilled"));
            b.modelReason = Json.str(step.get("model_reason")).isEmpty() ? null : Json.str(step.get("model_reason"));
            b.modelOverruled = Boolean.TRUE.equals(step.get("model_overruled"));
            if (Boolean.TRUE.equals(v.get("final"))) {
                b.closed = true;
                b.state = b.chosenAgent == null ? "empty" : "done";
            } else if (!b.closed) {
                b.state = "ranked";
            }
        }
    }

    private static Map<String, Object> forModel(Map<String, Object> v) {
        Map<String, Object> step = Json.object(v.get("step"));
        List<Map<String, Object>> cands = new ArrayList<>();
        for (Object raw : Json.list(step.get("candidates"))) {
            Map<String, Object> c = Json.object(raw);
            Map<String, Object> ev = Json.object(c.get("evidence"));
            Map<String, Object> acc = Json.object(ev.get("acceptance"));
            cands.add(Json.map("agent_id", c.get("agent_id"), "display_name", c.get("display_name"),
                    "family", c.get("family"), "version", c.get("version"), "gates", c.get("gates"),
                    "acceptance", acc.isEmpty() ? null : acc.get("score"), "runs", ev.get("runs"),
                    "rank", c.get("rank"), "decision", c.get("decision"), "rule_reason", c.get("reason")));
        }
        return Json.map("step", step.get("key"), "title", step.get("title"), "capability", step.get("capability"),
                "kind", step.get("kind"), "duty", step.get("duty"), "order", v.get("order"),
                "rule_choice", v.get("chosen"), "rule_reason", v.get("rule_reason"), "unfilled", v.get("unfilled"),
                "candidates", cands);
    }
}
