package com.expertbus.recruiter;

import com.openjiuwen.agents.reactrails.loopforest.LoopForestSuite;
import com.openjiuwen.agents.reactrails.loopforest.execution.SubAgentExecutor;
import com.openjiuwen.core.foundation.llm.Model;
import com.openjiuwen.core.foundation.llm.modelclients.DefaultModelClientFactories;
import com.openjiuwen.core.foundation.llm.schema.ModelClientConfig;
import com.openjiuwen.core.foundation.llm.schema.ModelRequestConfig;
import com.openjiuwen.core.runner.Runner;
import com.openjiuwen.core.session.AgentSession;
import com.openjiuwen.core.singleagent.agents.ReActAgent;
import com.openjiuwen.core.singleagent.agents.ReActAgentConfig;
import com.openjiuwen.core.singleagent.rail.AgentCallbackContext;
import com.openjiuwen.core.singleagent.rail.AgentRail;
import com.openjiuwen.core.singleagent.schema.AgentCard;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * Loop Forest drives the exploration: the host agent splits the goal into one sub-goal per station
 * and forks them with {@code fork_subtask}; each fork runs a branch agent whose tools
 * ({@link BranchTools}) scan, inspect, trial and decide on that station's candidates. Whatever a
 * branch leaves undecided is finished by the rules before the fork returns to the host.
 */
final class ForestEngine implements Engine {

    private static final Logger LOG = LoggerFactory.getLogger(ForestEngine.class);

    static final String HOST_PROMPT = String.join("\n",
            "你是 Loop Forest 招募官的主代理，为一个任务组建专家团。用户消息给出任务目标和要配齐的工位。",
            "1. 为每个工位各调用一次 fork_subtask，在同一轮里一次发出全部调用；sub_goal 以「工位：<工位名>」开头，"
                    + "再用一两句话写这个工位在本目标下要做什么、挑人看重什么。",
            "2. 你自己不挑人，也不要重复分叉同一个工位。",
            "3. 全部分支返回后，用几行文字汇总每个工位选了谁、一句话原因。");

    static final String BRANCH_PROMPT = String.join("\n",
            "你是招募官的一个分支，只负责一个工位的选人；工具都已绑定到这个工位。",
            "1. 先调用 list_candidates，看每位候选的在线实例数 online、负载 load、席位 seat、竞争者 rivals 和能力。",
            "2. online=0 的候选：decide rejected，理由写离线情况。",
            "3. 同一 seat 有两位以上在线候选时，它们在争同一个席位：对每一位调用 trial（同一轮里一起发出），"
                    + "系统用同一道题试答并确定性评分；得分最高者 chosen，同分时负载低者 chosen，其余 rejected，理由写明双方得分。",
            "4. 独占席位的在线候选：可用 get_load、inspect_card 核实负载和能力，再 chosen，理由写它能承担目标里的哪部分工作；"
                    + "只有与目标明显无关才 rejected，且本工位至少要选中一位在线专家。",
            "5. 每位候选都必须 decide，理由一句话、不超过 40 字，只依据工具返回的事实。decide 返回 error 时按提示改正。",
            "6. 全部决定后，用一句话说明本工位选了谁。");

    static final String FORK_DESCRIPTION = "为一个工位分叉一个选人分支；sub_goal 以「工位：<工位名>」开头，"
            + "再写该工位在本目标下要完成的工作和挑人标准。每个工位只分叉一次。";

    // ---- step mode (contracts §9): the service's rules choose, the agents only write the reasons ----------

    static final String STEP_HOST_PROMPT = String.join("\n",
            "你是 Loop Forest 招募官的主代理。任务已拆成几个步骤，每步需要一项能力；用户消息列出全部步骤。",
            "1. 为每个步骤各调用一次 fork_subtask，在同一轮里一次发出全部调用；sub_goal 以「步骤：<key>」开头，"
                    + "再用一句话写这一步在本目标下要交什么。",
            "2. 选人由平台规则决定，你和分支都不改人选；你不要重复分叉同一个步骤。",
            "3. 全部分支返回后，用几行文字汇总每一步选了谁、一句话原因。");

    static final String STEP_BRANCH_PROMPT = String.join("\n",
            "你是招募官的一个分支，只负责一个步骤；工具都已绑定到这个步骤。",
            "1. 先调用 get_ranking：每位候选的三关（granted 已开通、released 已发布、online 在线）、证据"
                    + "（acceptance 验收分、runs 调用记录）和规则名次；rule_choice 是规则选中的专家。",
            "2. 人选以规则为准，你只写理由：调用一次 write_reason，choice 填你认为该选的 agent_id，"
                    + "reason 一句话、不超过 40 字，只引用 get_ranking 返回的事实（验收分、核验通过率、成功次数、耗时、版本）。",
            "3. 数据类步骤由目录指定的专家族提供、不排名，理由写它由谁指定、哪个版本。",
            "4. unfilled 不为空（没人过三关）时 choice 留空，reason 写缺的是哪一关。",
            "5. 写完理由后，用一句话说明本步骤选了谁。");

    static final String STEP_FORK_DESCRIPTION = "为一个步骤分叉一个写理由的分支；sub_goal 以「步骤：<key>」开头，"
            + "再写这一步要交什么。每个步骤只分叉一次。";

    private final Config cfg;

    ForestEngine(Config cfg) {
        this.cfg = cfg;
        DefaultModelClientFactories.ensureRegistered();
    }

    @Override
    public String name() {
        return "loop-forest/" + cfg.modelName();
    }

    @Override
    public void explore(Run run, Map<Run.Branch, StationScout> scouts) {
        int n = run.branches.size();
        ReActAgent host = agent("recruiter-host-" + run.id, HOST_PROMPT, cfg.hostIterations(), Math.max(3, n));
        host.registerRail(new StopRail(run)).toCompletableFuture().join();
        SubAgentExecutor branches = (userInput, subGoal) -> branch(run, scouts, subGoal);
        try (LoopForestSuite.Installation ignored = LoopForestSuite.builder()
                .forkEnabled(true)
                .executor(branches)
                .forkDescription(FORK_DESCRIPTION)
                .contextBudget(true)
                .governorCapTokens(64_000L)
                .build()
                .install(host)) {
            run.note(null, "host", "主代理拆解目标，按工位分叉");
            Object out = host.invoke(hostInput(run), AgentSession.createAgentSession("rec-" + run.id, Map.of(), null));
            run.summary(output(out));
        }
    }

    @Override
    public void exploreSteps(Run run, Map<Run.Branch, StepScout> scouts) {
        int n = run.branches.size();
        ReActAgent host = agent("recruiter-host-" + run.id, STEP_HOST_PROMPT, cfg.hostIterations(), Math.max(3, n));
        host.registerRail(new StopRail(run)).toCompletableFuture().join();
        SubAgentExecutor branches = (userInput, subGoal) -> stepBranch(run, scouts, subGoal);
        try (LoopForestSuite.Installation ignored = LoopForestSuite.builder()
                .forkEnabled(true)
                .executor(branches)
                .forkDescription(STEP_FORK_DESCRIPTION)
                .contextBudget(true)
                .governorCapTokens(64_000L)
                .build()
                .install(host)) {
            run.note(null, "host", "主代理按步骤分叉");
            Object out = host.invoke(stepHostInput(run), AgentSession.createAgentSession("rec-" + run.id, Map.of(), null));
            run.summary(output(out));
        }
    }

    static String stepHostInput(Run run) {
        StringBuilder text = new StringBuilder("任务目标：" + run.goal + "\n步骤（key：标题，能力）：");
        for (Run.Branch b : run.branches) {
            text.append("\n- ").append(b.stepKey).append("：").append(b.station).append("（").append(b.capability).append("）");
        }
        return text.toString();
    }

    /** One fork of a step run: claim the step, let the branch agent write its reason, then close it by rules. */
    String stepBranch(Run run, Map<Run.Branch, StepScout> scouts, String subGoal) {
        if (run.cancelled() != null) {
            return "已停止：" + run.cancelled();
        }
        Claim claim = claimStep(run, subGoal);
        if (claim.error() != null) {
            run.note(null, "fork", claim.error());
            return claim.error();
        }
        Run.Branch b = claim.branch();
        StepScout scout = scouts.get(b);
        run.note(b.branchId, "fork", "分叉：" + subGoal);
        String suffix = run.id + "-" + b.branchId;
        String input = "步骤：" + b.stepKey + "（" + b.station + "，能力 " + b.capability + "）\n任务目标：" + run.goal
                + "\n主代理给的子目标：" + subGoal;
        String cause = runBranch(run, suffix, STEP_BRANCH_PROMPT, BranchTools.createForStep(scout, suffix), input);
        if (cause == null && run.cancelled() != null) {
            cause = run.cancelled();
        }
        if (cause != null) {
            run.degrade(cause);
        }
        scout.finish(cause != null ? cause : "分支代理没有写理由");
        synchronized (run) {
            return "步骤 " + b.stepKey + "（" + b.state + "）：" + (b.chosenAgent == null ? "空缺，" + b.unfilled
                    : b.chosenAgent + "，" + b.chosenReason);
        }
    }

    /** Maps a fork's sub-goal to an unclaimed step of the run. */
    static Claim claimStep(Run run, String subGoal) {
        String goal = subGoal == null ? "" : subGoal;
        Run.Branch hit = null;
        for (Run.Branch b : run.branches) {
            if (goal.matches("(?s).*步骤[：:]\\s*" + java.util.regex.Pattern.quote(b.stepKey) + "(?![a-z0-9-]).*")) {
                hit = b;
                break;
            }
        }
        if (hit == null) {
            int best = Integer.MAX_VALUE;
            for (Run.Branch b : run.branches) {
                int at = goal.indexOf(b.station);
                if (at >= 0 && at < best) {
                    best = at;
                    hit = b;
                }
            }
        }
        List<String> keys = new ArrayList<>();
        for (Run.Branch b : run.branches) {
            keys.add(b.stepKey);
        }
        if (hit == null) {
            return new Claim(null, "没认出步骤：sub_goal 要以「步骤：<key>」开头，可选：" + String.join("、", keys));
        }
        synchronized (run) {
            if (hit.claimed || hit.closed) {
                return new Claim(null, "步骤 " + hit.stepKey + " 已经有分支在处理，不要重复分叉");
            }
            hit.claimed = true;
        }
        return new Claim(hit, null);
    }

    /** Runs one branch agent with its tools; returns why it failed, or null. */
    private String runBranch(Run run, String suffix, String prompt, List<BranchTools.ScoutTool> tools, String input) {
        ReActAgent agent = agent("recruiter-" + suffix, prompt, cfg.branchIterations(), 4);
        try {
            agent.registerRail(new StopRail(run)).toCompletableFuture().join();
            for (BranchTools.ScoutTool t : tools) {
                agent.getAbilityManager().add(t.getCard());
                var added = Runner.resourceMgr().addTool(t, null);
                if (added.isError()) {
                    throw new IllegalStateException("tool registration failed: " + t.getCard().getId());
                }
            }
            output(agent.invoke(input, AgentSession.createAgentSession("rec-" + suffix, Map.of(), null)));
            return null;
        } catch (RuntimeException e) {
            LOG.warn("branch {} failed: {}", suffix, e.toString());
            return "模型调用失败：" + Json.cut(rootMessage(e), 80);
        } finally {
            for (BranchTools.ScoutTool t : tools) {
                try {
                    agent.getAbilityManager().remove(t.getCard().getName());
                    Runner.resourceMgr().removeTool(t.getCard().getId());
                } catch (RuntimeException ignored) {
                    // best effort; ids are unique per run, so a leftover cannot collide
                }
            }
        }
    }

    static String hostInput(Run run) {
        List<String> names = new ArrayList<>();
        for (Run.Branch b : run.branches) {
            names.add(b.station);
        }
        String text = "任务目标：" + run.goal + "\n要配齐的工位（按顺序）：" + String.join("、", names);
        if (run.seat != null || run.seatHint() != null) {
            String who = run.seat != null ? run.seat.displayName() : run.seatHint();
            text += "\n这是一次替补：" + who + "离线了，只在这个工位里找能顶替它的专家。";
        }
        return text;
    }

    /** One fork: claim the station, run its branch agent with the station's tools, then finish by rules. */
    String branch(Run run, Map<Run.Branch, StationScout> scouts, String subGoal) {
        if (run.cancelled() != null) {
            return "已停止：" + run.cancelled();
        }
        Claim claim = claim(run, subGoal);
        if (claim.error() != null) {
            run.note(null, "fork", claim.error());
            return claim.error();
        }
        Run.Branch b = claim.branch();
        StationScout scout = scouts.get(b);
        run.note(b.branchId, "fork", "分叉：" + subGoal);
        String suffix = run.id + "-" + b.branchId;
        List<BranchTools.ScoutTool> tools = BranchTools.create(scout, suffix);
        String cause = null;
        ReActAgent agent = agent("recruiter-" + suffix, BRANCH_PROMPT, cfg.branchIterations(), 4);
        try {
            agent.registerRail(new StopRail(run)).toCompletableFuture().join();
            for (BranchTools.ScoutTool t : tools) {
                agent.getAbilityManager().add(t.getCard());
                var added = Runner.resourceMgr().addTool(t, null);
                if (added.isError()) {
                    throw new IllegalStateException("tool registration failed: " + t.getCard().getId());
                }
            }
            Object out = agent.invoke(branchInput(run, b, subGoal),
                    AgentSession.createAgentSession("rec-" + suffix, Map.of(), null));
            output(out);
        } catch (RuntimeException e) {
            LOG.warn("branch {} of {} failed: {}", b.branchId, run.id, e.toString());
            cause = "模型调用失败：" + Json.cut(rootMessage(e), 80);
        } finally {
            for (BranchTools.ScoutTool t : tools) {
                try {
                    agent.getAbilityManager().remove(t.getCard().getName());
                    Runner.resourceMgr().removeTool(t.getCard().getId());
                } catch (RuntimeException ignored) {
                    // best effort; ids are unique per run, so a leftover cannot collide
                }
            }
        }
        if (cause == null && run.cancelled() != null) {
            cause = run.cancelled();
        }
        if (cause != null) {
            run.degrade(cause);
        }
        scout.finish(cause != null ? cause : "分支代理没有决定完");
        return scout.summary();
    }

    static String branchInput(Run run, Run.Branch b, String subGoal) {
        String text = "工位：" + b.station + "\n任务目标：" + run.goal + "\n主代理给的子目标：" + subGoal;
        if (run.seat != null) {
            text += "\n这是一次替补：" + run.seat.displayName() + "（" + run.seat.agentId()
                    + "）离线了，候选只限能顶替它的专家；选中者的理由要写明顶替。";
        }
        return text;
    }

    record Claim(Run.Branch branch, String error) {
    }

    /** Maps a fork's sub-goal to an unclaimed station of the run. */
    static Claim claim(Run run, String subGoal) {
        String goal = subGoal == null ? "" : subGoal;
        Run.Branch hit = null;
        for (Run.Branch b : run.branches) {
            if (goal.contains("工位：" + b.station) || goal.contains("工位:" + b.station)
                    || goal.contains("工位: " + b.station)) {
                hit = b;
                break;
            }
        }
        if (hit == null) {
            int best = Integer.MAX_VALUE;
            for (Run.Branch b : run.branches) {
                int at = goal.indexOf(b.station);
                if (at >= 0 && at < best) {
                    best = at;
                    hit = b;
                }
            }
        }
        List<String> names = new ArrayList<>();
        for (Run.Branch b : run.branches) {
            names.add(b.station);
        }
        if (hit == null) {
            return new Claim(null, "没认出工位：sub_goal 要以「工位：<工位名>」开头，可选：" + String.join("、", names));
        }
        synchronized (run) {
            if (hit.claimed || hit.closed) {
                return new Claim(null, "工位 " + hit.station + " 已经有分支在处理，不要重复分叉");
            }
            hit.claimed = true;
        }
        return new Claim(hit, null);
    }

    private static String output(Object out) {
        if (out instanceof Map<?, ?> m) {
            if ("error".equals(String.valueOf(m.get("result_type")))) {
                throw new IllegalStateException(String.valueOf(m.get("output")));
            }
            Object o = m.get("output");
            return o == null ? "" : String.valueOf(o);
        }
        return out == null ? "" : String.valueOf(out);
    }

    static String rootMessage(Throwable e) {
        Throwable t = e;
        while (t.getCause() != null && t.getCause() != t) {
            t = t.getCause();
        }
        String m = t.getMessage();
        return m == null || m.isBlank() ? t.getClass().getSimpleName() : m;
    }

    private ReActAgent agent(String name, String prompt, int maxIterations, int parallel) {
        ReActAgent agent = new ReActAgent(AgentCard.builder().name(name).build());
        ReActAgentConfig config = ReActAgentConfig.builder().build();
        config.configureMaxIterations(maxIterations);
        config.configureContextEngine(200, 60, false);
        config.configurePromptTemplate(List.of(Map.of("role", "system", "content", prompt)));
        config.setMaxParallelToolCalls(parallel);
        agent.configure(config);
        ModelClientConfig client = ModelClientConfig.builder()
                .clientId(name + "-" + System.nanoTime())
                .clientProvider("OpenAI")
                .apiKey(cfg.modelApiKey())
                .apiBase(cfg.modelBaseUrl())
                .verifySsl(true)
                .timeout(cfg.modelTimeoutSeconds())
                .maxRetries(1) // header wait is pinned to >= 300 s by agent-core; the run deadline bounds it
                .build();
        ModelRequestConfig request = ModelRequestConfig.builder()
                .modelName(cfg.modelName())
                .temperature(0.1)
                .topP(0.9)
                .maxTokens(2000)
                .build();
        if (!cfg.modelThinking()) {
            request.setExtraField("enable_thinking", false);
        }
        agent.setLlm(new Model(client, request));
        return agent;
    }

    /** Stops an agent before its next model call once the run is cancelled (timeout). */
    static final class StopRail extends AgentRail {
        private final Run run;

        StopRail(Run run) {
            this.run = run;
            setPriority(90);
        }

        @Override
        public void beforeModelCall(AgentCallbackContext ctx) {
            String why = run.cancelled();
            if (why != null) {
                ctx.requestForceFinish(Map.of("output", "已停止：" + why, "cancelled", true));
            }
        }
    }
}
