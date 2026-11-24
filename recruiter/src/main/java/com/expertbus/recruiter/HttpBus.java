package com.expertbus.recruiter;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
import java.util.function.BiConsumer;

/** {@link Bus} over HTTP: RDC (registry token), Keycloak + Gateway (caller client), expert-bus service. */
final class HttpBus implements Bus {

    private static final ScheduledExecutorService TIMERS = Executors.newSingleThreadScheduledExecutor(r -> {
        Thread t = new Thread(r, "bus-timer");
        t.setDaemon(true);
        return t;
    });

    private final Config cfg;
    // Local bus traffic never goes through a proxy (contracts §0).
    private final HttpClient http = HttpClient.newBuilder().proxy(HttpClient.Builder.NO_PROXY)
            .connectTimeout(Duration.ofSeconds(5)).version(HttpClient.Version.HTTP_1_1).build();
    private String token = "";
    private long tokenExpiresMillis;

    HttpBus(Config cfg) {
        this.cfg = cfg;
    }

    // ---- RDC --------------------------------------------------------------------------------

    @Override
    public List<Agent> agents() throws IOException {
        List<Agent> out = new ArrayList<>();
        String continuation = null;
        for (int page = 0; page < 50; page++) {
            String url = cfg.rdcUrl() + "/v2/agents?limit=100"
                    + (continuation == null ? "" : "&continuationToken=" + URLEncoder.encode(continuation, StandardCharsets.UTF_8));
            Map<String, Object> body = Json.object(Json.read(getRdc(url)));
            for (Object raw : Json.list(body.get("agents"))) {
                Map<String, Object> a = Json.object(raw);
                String id = Json.str(a.get("agentId"));
                if (!id.isEmpty()) {
                    String card = Json.str(Json.object(a.get("card")).get("rawJson"));
                    out.add(new Agent(id, card.isEmpty() ? null : card));
                }
            }
            continuation = Json.str(body.get("continuationToken"));
            if (continuation.isEmpty()) {
                break;
            }
        }
        return out;
    }

    @Override
    public List<Instance> instances(String agentId) throws IOException {
        HttpResponse<String> r = send(HttpRequest.newBuilder(URI.create(cfg.rdcUrl() + "/v2/agents/"
                + URLEncoder.encode(agentId, StandardCharsets.UTF_8) + "/instances")).timeout(Duration.ofSeconds(5))
                .header("Authorization", "Bearer " + cfg.registryToken()).header("X-Tenant-ID", cfg.tenant()).GET().build());
        if (r.statusCode() == 404) {
            return List.of();
        }
        if (r.statusCode() / 100 != 2) {
            throw new IOException("RDC instances HTTP " + r.statusCode());
        }
        List<Instance> out = new ArrayList<>();
        for (Object raw : Json.list(Json.object(Json.read(r.body())).get("instances"))) {
            Map<String, Object> i = Json.object(raw);
            String id = Json.str(i.get("instanceId"));
            if (!id.isEmpty()) {
                out.add(new Instance(id, Json.str(i.get("region")), Json.str(i.get("health"))));
            }
        }
        return out;
    }

    private String getRdc(String url) throws IOException {
        HttpResponse<String> r = send(HttpRequest.newBuilder(URI.create(url)).timeout(Duration.ofSeconds(5))
                .header("Authorization", "Bearer " + cfg.registryToken()).header("X-Tenant-ID", cfg.tenant()).GET().build());
        if (r.statusCode() / 100 != 2) {
            throw new IOException("RDC HTTP " + r.statusCode());
        }
        return r.body();
    }

    // ---- expert-bus service ------------------------------------------------------------------

    @Override
    public Optional<Map<String, Object>> expert(String agentId) {
        if (cfg.serviceUrl().isEmpty()) {
            return Optional.empty();
        }
        try {
            HttpResponse<String> r = send(HttpRequest.newBuilder(URI.create(cfg.serviceUrl() + "/api/experts/"
                    + URLEncoder.encode(agentId, StandardCharsets.UTF_8))).timeout(Duration.ofSeconds(3)).GET().build());
            if (r.statusCode() != 200) {
                return Optional.empty();
            }
            Object body = Json.read(r.body());
            return body instanceof Map<?, ?> ? Optional.of(Json.object(body)) : Optional.empty();
        } catch (IOException e) {
            return Optional.empty();
        }
    }

    @Override
    public void activity(String instanceId, boolean busy, String sessionId, String taskTitle) {
        if (cfg.serviceUrl().isEmpty() || instanceId == null || instanceId.isEmpty()) {
            return;
        }
        String body = Json.write(Json.map("instance_id", instanceId, "busy", busy, "session_id", sessionId,
                "task_title", taskTitle));
        HttpRequest req = HttpRequest.newBuilder(URI.create(cfg.serviceUrl() + "/api/activity"))
                .timeout(Duration.ofSeconds(3)).header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(body)).build();
        http.sendAsync(req, HttpResponse.BodyHandlers.discarding());
    }

    @Override
    public Map<String, Object> rank(String selectionId, String stepKey, Map<String, Object> body) throws IOException {
        if (cfg.serviceUrl().isEmpty()) {
            throw new IOException("expert-bus service not configured");
        }
        HttpRequest req = HttpRequest.newBuilder(URI.create(cfg.serviceUrl() + "/api/selections/"
                        + URLEncoder.encode(selectionId, StandardCharsets.UTF_8) + "/steps/"
                        + URLEncoder.encode(stepKey, StandardCharsets.UTF_8) + "/rank"))
                .timeout(Duration.ofSeconds(60)).header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(Json.write(body == null ? Map.of() : body))).build();
        HttpResponse<String> r = send(req);
        if (r.statusCode() / 100 != 2) {
            throw new IOException("rank HTTP " + r.statusCode());
        }
        Object parsed = Json.read(r.body());
        if (!(parsed instanceof Map<?, ?>)) {
            throw new IOException("rank: not a JSON object");
        }
        return Json.object(parsed);
    }

    // ---- Gateway -----------------------------------------------------------------------------

    private synchronized String token() throws IOException {
        if (!token.isEmpty() && System.currentTimeMillis() < tokenExpiresMillis - 30_000) {
            return token;
        }
        String form = "grant_type=client_credentials&client_id=" + URLEncoder.encode(cfg.clientId(), StandardCharsets.UTF_8)
                + "&client_secret=" + URLEncoder.encode(cfg.clientSecret(), StandardCharsets.UTF_8);
        HttpResponse<String> r = send(HttpRequest.newBuilder(URI.create(cfg.tokenUrl())).timeout(Duration.ofSeconds(10))
                .header("Content-Type", "application/x-www-form-urlencoded")
                .POST(HttpRequest.BodyPublishers.ofString(form)).build());
        if (r.statusCode() != 200) {
            throw new IOException("token HTTP " + r.statusCode());
        }
        Map<String, Object> body = Json.object(Json.read(r.body()));
        token = Json.str(body.get("access_token"));
        if (token.isEmpty()) {
            throw new IOException("token response without access_token");
        }
        tokenExpiresMillis = System.currentTimeMillis() + (long) (Json.number(body.get("expires_in"), 300) * 1000);
        return token;
    }

    @Override
    public Trials.Answer ask(String agentId, String text, Map<String, Object> metadata, Duration timeout,
            BiConsumer<String, String> onStart) {
        long started = System.nanoTime();
        String bearer;
        try {
            bearer = token();
        } catch (IOException | RuntimeException e) {
            return Trials.Answer.failed("取令牌失败：" + e.getClass().getSimpleName(), elapsed(started));
        }
        Map<String, Object> message = Json.map("messageId", UUID.randomUUID().toString(), "role", "ROLE_USER",
                "parts", List.of(Map.of("text", text)), "metadata", metadata == null || metadata.isEmpty() ? null : metadata);
        String body = Json.write(Json.map("jsonrpc", "2.0", "id", UUID.randomUUID().toString(),
                "method", "SendStreamingMessage", "params", Map.of("message", message)));
        HttpRequest req = HttpRequest.newBuilder(URI.create(cfg.gatewayUrl() + "/a2a/agents/"
                        + URLEncoder.encode(agentId, StandardCharsets.UTF_8)))
                .timeout(Duration.ofSeconds(10).compareTo(timeout) < 0 ? timeout : Duration.ofSeconds(10))
                .header("Authorization", "Bearer " + bearer).header("X-User-ID", cfg.subject())
                .header("Accept", "text/event-stream").header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(body)).build();
        Collector c = new Collector(onStart);
        long deadline = started + timeout.toNanos();
        HttpResponse<InputStream> resp;
        try {
            resp = http.send(req, HttpResponse.BodyHandlers.ofInputStream());
        } catch (IOException e) {
            return c.done("" + e.getClass().getSimpleName(), elapsed(started));
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return c.done("中断", elapsed(started));
        }
        InputStream in = resp.body();
        ScheduledFuture<?> closer = TIMERS.schedule(() -> closeQuietly(in), Math.max(1, deadline - System.nanoTime()),
                TimeUnit.NANOSECONDS);
        String error = "";
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8))) {
            if (resp.statusCode() != 200) {
                char[] buf = new char[512];
                int n = reader.read(buf);
                return c.done("HTTP " + resp.statusCode() + " " + Json.head(n > 0 ? new String(buf, 0, n) : "", 120),
                        elapsed(started));
            }
            String line;
            while ((line = reader.readLine()) != null) {
                if (System.nanoTime() > deadline) {
                    error = "超时";
                    break;
                }
                if (!line.startsWith("data:")) {
                    continue;
                }
                Map<String, Object> frame = Json.object(Json.read(line.substring(5).trim()));
                if (frame.containsKey("error")) {
                    Object err = frame.get("error");
                    error = Json.head(err instanceof Map<?, ?> m ? String.valueOf(m.get("message")) : String.valueOf(err), 160);
                    break;
                }
                c.absorb(Json.object(frame.get("result")));
            }
        } catch (IOException e) {
            error = System.nanoTime() >= deadline ? "超时" : e.getClass().getSimpleName();
        } finally {
            closer.cancel(false);
        }
        return c.done(error, elapsed(started));
    }

    private static double elapsed(long startedNanos) {
        return Math.round((System.nanoTime() - startedNanos) / 1e7) / 100.0;
    }

    private static void closeQuietly(InputStream in) {
        try {
            in.close();
        } catch (IOException ignored) {
            // the reader sees the closed stream and reports the timeout
        }
    }

    private HttpResponse<String> send(HttpRequest req) throws IOException {
        try {
            return http.send(req, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8));
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IOException("interrupted", e);
        }
    }

    /** Accumulates stream frames of the expert-bus stream profile (contracts §3). */
    static final class Collector {
        private final BiConsumer<String, String> onStart;
        private final StringBuilder deltas = new StringBuilder();
        private String text = "";
        private Map<String, Object> result;
        private String instance = "";
        private String machine = "";
        private String state = "";

        Collector(BiConsumer<String, String> onStart) {
            this.onStart = onStart;
        }

        void absorb(Map<String, Object> result) {
            Map<String, Object> update = Json.object(result.get("statusUpdate"));
            Map<String, Object> status = Json.object(update.get("status"));
            if (status.isEmpty()) {
                status = Json.object(Json.object(result.get("task")).get("status"));
            }
            if (!Json.str(status.get("state")).isEmpty()) {
                state = Json.str(status.get("state"));
            }
            for (Object raw : Json.list(Json.object(status.get("message")).get("parts"))) {
                Map<String, Object> data = Json.object(Json.object(raw).get("data"));
                String kind = Json.str(data.get("type"));
                if ("phase".equals(kind) && "start".equals(data.get("name"))) {
                    instance = Json.str(data.get("instance"));
                    machine = Json.str(data.get("machine"));
                    if (onStart != null && !instance.isEmpty()) {
                        onStart.accept(instance, machine);
                    }
                } else if ("text".equals(kind)) {
                    deltas.append(data.get("delta") == null ? "" : String.valueOf(data.get("delta")));
                }
            }
            Map<String, Object> art = Json.object(Json.object(result.get("artifactUpdate")).get("artifact"));
            if ("answer".equals(art.get("name"))) {
                for (Object raw : Json.list(art.get("parts"))) {
                    Map<String, Object> part = Json.object(raw);
                    if (part.get("text") instanceof String t) {
                        text = t;
                    } else if (part.get("data") instanceof Map<?, ?> d && "result".equals(d.get("type"))) {
                        this.result = Json.object(d);
                    }
                }
            }
        }

        Trials.Answer done(String error, double seconds) {
            String body = text.isEmpty() ? deltas.toString() : text;
            return new Trials.Answer(body, result, instance, machine, state, error, seconds);
        }
    }
}
