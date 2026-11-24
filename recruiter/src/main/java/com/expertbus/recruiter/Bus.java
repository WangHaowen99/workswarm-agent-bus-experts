package com.expertbus.recruiter;

import java.io.IOException;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.function.BiConsumer;

/** What the recruiter reads and calls on the Agent Bus and the expert-bus service; tests substitute a fake. */
interface Bus {

    /** One agent listed by RDC, with its raw AgentCard JSON (may be null). */
    record Agent(String agentId, String rawCard) {
    }

    /** One instance listed by RDC; region is the machine name. */
    record Instance(String instanceId, String region, String health) {

        boolean online() {
            String h = health == null || health.isBlank() ? "ONLINE" : health.toUpperCase(java.util.Locale.ROOT);
            return h.equals("ONLINE") || h.equals("HEALTHY") || h.equals("UP");
        }
    }

    /** RDC GET /v2/agents (all pages). */
    List<Agent> agents() throws IOException;

    /** RDC GET /v2/agents/{id}/instances; empty when unknown. */
    List<Instance> instances(String agentId) throws IOException;

    /** expert-bus service GET /api/experts/{id} (total, load, instances with busy/current); empty when unreachable. */
    Optional<Map<String, Object>> expert(String agentId);

    /** expert-bus service POST /api/activity, best effort: marks an instance busy with the trial. */
    void activity(String instanceId, boolean busy, String sessionId, String taskTitle);

    /**
     * One request through the Gateway (A2A SendStreamingMessage), collected into an answer; never throws.
     *
     * @param onStart called with (instance, machine) when the expert reports its start phase
     */
    Trials.Answer ask(String agentId, String text, Map<String, Object> metadata, Duration timeout,
            BiConsumer<String, String> onStart);

    /**
     * expert-bus service POST /api/selections/{selection}/steps/{key}/rank (contracts §9.4): the step's
     * candidates, three gates, evidence and the rule's ranking; with {choice, reason} or {final: true} it
     * closes the step. The rule decides; a different choice is recorded as model_overruled.
     */
    Map<String, Object> rank(String selectionId, String stepKey, Map<String, Object> body) throws IOException;
}
