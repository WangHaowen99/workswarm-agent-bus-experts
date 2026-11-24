package com.expertbus.recruiter;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.time.Duration;
import java.util.ArrayList;
import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.LinkedBlockingDeque;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.ThreadFactory;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Runs explorations one at a time in FIFO order: Loop Forest's tools are process-global, so a
 * process hosts one installation at a time. A queued run reports {@code state: queued}.
 *
 * <p>No run is left hanging: the model gets a soft deadline (agents stop before their next model
 * call) and a hard one (the engine thread is abandoned); then every branch the agents did not
 * close is finished by the built-in rules, and the run ends {@code done}. It ends {@code failed}
 * only when RDC could not be read for any station, so the service's own explorer can take over.
 *
 * <p>Step runs (contracts §9) work the same way, except that the service owns the rules: each
 * branch asks the service for its step's ranking and only writes the reason; every step the
 * agents leave open is closed with the service's template reason. Such a run fails only when the
 * service could not be reached for any step.
 */
final class Recruiter implements AutoCloseable {

    private static final Logger LOG = LoggerFactory.getLogger(Recruiter.class);
    private static final long KEEP_MILLIS = 3_600_000L;
    private static final int KEEP_RUNS = 200;
    private static final int HARD_GRACE_S = 45;

    private final Config cfg;
    private final Bus bus;
    private final Engine engine;
    private final Map<String, Trials.Trial> trials;
    private final LinkedBlockingDeque<Run> queue = new LinkedBlockingDeque<>();
    private final Map<String, Run> runs = new LinkedHashMap<>();
    private final ExecutorService pool = Executors.newCachedThreadPool(daemon("scout"));
    private final ExecutorService engines = Executors.newCachedThreadPool(daemon("engine"));
    private final ScheduledExecutorService timers = Executors.newSingleThreadScheduledExecutor(daemon("deadline"));
    private final Thread worker;
    private volatile Run current;
    private volatile boolean stopped;

    Recruiter(Config cfg, Bus bus, Engine engine) {
        this.cfg = cfg;
        this.bus = bus;
        this.engine = engine;
        this.trials = Trials.load(cfg.trialsPath());
        this.worker = daemon("recruiter").newThread(this::loop);
        this.worker.start();
    }

    String engineName() {
        return engine == null ? "rules" : engine.name();
    }

    Map<String, Trials.Trial> trials() {
        return trials;
    }

    /**
     * Queues a run.
     *
     * @param seat agent id (or display name) of an offline member to replace, or null
     * @param exclude agents that must not be candidates (the rest of the team, when replacing)
     */
    Run submit(String goal, List<String> stations, String seat, Collection<String> exclude) {
        List<String> picked = new ArrayList<>();
        for (String s : stations == null || stations.isEmpty() ? Catalog.STATIONS : stations) {
            if (s != null && !s.isBlank() && !picked.contains(s.strip())) {
                picked.add(s.strip());
            }
        }
        if (picked.isEmpty()) {
            picked.addAll(Catalog.STATIONS);
        }
        String hint = seat != null && !seat.isBlank() ? seat.strip() : null;
        if (hint == null && picked.size() == 1 && goal.startsWith("替补") && goal.length() > 2) {
            hint = goal.substring(2).strip(); // the service's seat re-exploration sends goal "替补<display name>"
        }
        Run run = new Run("rec-" + UUID.randomUUID().toString().replace("-", "").substring(0, 10), goal, picked, null,
                hint, exclude == null ? java.util.Set.of() : new LinkedHashSet<>(exclude));
        synchronized (runs) {
            prune();
            runs.put(run.id, run);
        }
        queue.addLast(run);
        LOG.info("run {} queued: {} stations, {} ahead", run.id, picked.size(), queuePosition(run));
        return run;
    }

    /** Queues a step run for the service's selection {@code selectionId} (its run id). */
    Run submitSteps(String goal, String selectionId, List<Run.Step> steps) {
        Run run = new Run("rec-" + UUID.randomUUID().toString().replace("-", "").substring(0, 10), goal, selectionId,
                steps);
        synchronized (runs) {
            prune();
            runs.put(run.id, run);
        }
        queue.addLast(run);
        LOG.info("step run {} queued for {}: {} steps, {} ahead", run.id, selectionId, steps.size(), queuePosition(run));
        return run;
    }

    Optional<Map<String, Object>> view(String runId) {
        Run run;
        synchronized (runs) {
            run = runs.get(runId);
        }
        return run == null ? Optional.empty() : Optional.of(run.view(queuePosition(run)));
    }

    List<Map<String, Object>> list() {
        List<Map<String, Object>> out = new ArrayList<>();
        synchronized (runs) {
            for (Run r : runs.values()) {
                out.add(Json.map("run_id", r.id, "state", r.state(), "goal", Json.cut(r.goal, 60)));
            }
        }
        return out;
    }

    /** 1-based position among queued runs (0 when not queued). */
    int queuePosition(Run run) {
        int i = 1;
        for (Run r : queue) {
            if (r == run) {
                return i;
            }
            i++;
        }
        return 0;
    }

    Map<String, Object> health() {
        Run now = current;
        return Json.map("ok", true, "explorer", Run.EXPLORER, "engine", engineName(), "running",
                now == null ? null : now.id, "queued", queue.size(), "steps", true);
    }

    private void loop() {
        while (!stopped) {
            Run run;
            try {
                run = queue.takeFirst();
            } catch (InterruptedException e) {
                return;
            }
            current = run;
            try {
                execute(run);
            } catch (Throwable t) { // a run must always end, whatever broke
                LOG.error("run {} crashed", run.id, t);
                run.finish("failed", "招募官内部错误：" + t.getClass().getSimpleName());
            } finally {
                current = null;
            }
        }
    }

    void execute(Run run) {
        if (run.stepMode()) {
            executeSteps(run);
            return;
        }
        long t0 = System.currentTimeMillis();
        run.start();
        Map<Run.Branch, StationScout> scouts = new LinkedHashMap<>();
        Duration trialTimeout = Duration.ofSeconds(cfg.trialTimeoutSeconds());
        for (Run.Branch b : run.branches) {
            scouts.put(b, new StationScout(run, b, bus, trials, trialTimeout, pool, cfg.pace()));
        }
        String cause = null;
        if (engine == null) {
            cause = "未配置模型";
        } else {
            cause = drive(run, scouts);
        }
        if (cause != null) {
            run.degrade(cause);
        }
        String rest = cause != null ? cause : "主代理没有分叉这个工位";
        List<CompletableFuture<Void>> finishing = new ArrayList<>();
        for (StationScout s : scouts.values()) {
            finishing.add(CompletableFuture.runAsync(() -> s.finish(rest), pool));
        }
        try {
            CompletableFuture.allOf(finishing.toArray(CompletableFuture[]::new))
                    .get(cfg.trialTimeoutSeconds() * 2L + 60, TimeUnit.SECONDS);
        } catch (TimeoutException | ExecutionException e) {
            LOG.warn("run {}: rules did not finish every station: {}", run.id, e.toString());
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        forceClose(run);
        boolean blind = scouts.values().stream().allMatch(StationScout::scanFailed);
        run.finish(blind ? "failed" : "done", blind ? "RDC 不可达" : "");
        LOG.info("run {} {} in {} ms{}", run.id, run.state(), System.currentTimeMillis() - t0,
                run.degraded().isEmpty() ? "" : " (rules: " + run.degraded() + ")");
    }

    void executeSteps(Run run) {
        long t0 = System.currentTimeMillis();
        run.start();
        Map<Run.Branch, StepScout> scouts = new LinkedHashMap<>();
        for (Run.Branch b : run.branches) {
            scouts.put(b, new StepScout(run, b, bus));
        }
        String cause = engine == null ? "未配置模型" : drive(run, () -> engine.exploreSteps(run, scouts));
        if (cause != null) {
            run.degrade(cause);
        }
        String rest = cause != null ? cause : "主代理没有分叉这个步骤";
        List<CompletableFuture<Void>> finishing = new ArrayList<>();
        for (StepScout s : scouts.values()) {
            finishing.add(CompletableFuture.runAsync(() -> s.finish(rest), pool));
        }
        try {
            CompletableFuture.allOf(finishing.toArray(CompletableFuture[]::new)).get(120, TimeUnit.SECONDS);
        } catch (TimeoutException | ExecutionException e) {
            LOG.warn("run {}: not every step was closed: {}", run.id, e.toString());
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        synchronized (run) {
            for (Run.Branch b : run.branches) {
                if (!b.closed) {
                    b.closed = true;
                    b.state = b.chosenAgent == null ? "empty" : "done";
                    b.note = "没有在时限内结束";
                }
            }
        }
        boolean blind = scouts.values().stream().allMatch(StepScout::unreachable);
        run.finish(blind ? "failed" : "done", blind ? "expert-bus 服务不可达" : "");
        LOG.info("step run {} {} in {} ms{}", run.id, run.state(), System.currentTimeMillis() - t0,
                run.degraded().isEmpty() ? "" : " (rules: " + run.degraded() + ")");
    }

    /** The engine's part of a run, stoppable by the deadlines. */
    @FunctionalInterface
    interface EngineCall {
        void run() throws Exception;
    }

    private String drive(Run run, Map<Run.Branch, StationScout> scouts) {
        return drive(run, () -> engine.explore(run, scouts));
    }

    /** Runs the engine under the deadlines; returns why the rules must step in, or null. */
    private String drive(Run run, EngineCall call) {
        int soft = cfg.runTimeoutSeconds();
        Future<?> f = engines.submit(() -> {
            call.run();
            return null;
        });
        ScheduledFuture<?> deadline = timers.schedule(() -> run.cancel("超过 " + soft + " 秒"), soft, TimeUnit.SECONDS);
        try {
            f.get(soft + HARD_GRACE_S, TimeUnit.SECONDS);
            return run.cancelled();
        } catch (TimeoutException e) {
            run.cancel("超过 " + soft + " 秒");
            f.cancel(true);
            return "模型超时";
        } catch (ExecutionException e) {
            Throwable c = e.getCause() == null ? e : e.getCause();
            LOG.warn("run {}: engine failed: {}", run.id, c.toString());
            return "模型调用失败：" + Json.cut(ForestEngine.rootMessage(c), 80);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return "中断";
        } finally {
            deadline.cancel(false);
        }
    }

    /** Last resort: a branch whose rules hang is closed with what it has. */
    private static void forceClose(Run run) {
        synchronized (run) {
            for (Run.Branch b : run.branches) {
                if (!b.closed) {
                    b.closed = true;
                    b.state = b.chosen().isEmpty() ? "empty" : "done";
                    b.note = "规则补全超时";
                    for (Run.Cand c : b.candidates) {
                        if ("pending".equals(c.decision)) {
                            c.decision = "rejected";
                            c.reason = "没有在时限内完成评估" + StationScout.RULES_MARK;
                        }
                    }
                }
            }
        }
    }

    private void prune() {
        long cutoff = System.currentTimeMillis() - KEEP_MILLIS;
        runs.values().removeIf(r -> r.isFinished() && r.finishedAtMillis() < cutoff);
        while (runs.size() >= KEEP_RUNS) {
            String oldest = null;
            for (Run r : runs.values()) {
                if (r.isFinished()) {
                    oldest = r.id;
                    break;
                }
            }
            if (oldest == null) {
                break;
            }
            runs.remove(oldest);
        }
    }

    @Override
    public void close() {
        stopped = true;
        worker.interrupt();
        pool.shutdownNow();
        engines.shutdownNow();
        timers.shutdownNow();
    }

    private static ThreadFactory daemon(String prefix) {
        AtomicInteger n = new AtomicInteger();
        return r -> {
            Thread t = new Thread(r, prefix + "-" + n.incrementAndGet());
            t.setDaemon(true);
            return t;
        };
    }
}
