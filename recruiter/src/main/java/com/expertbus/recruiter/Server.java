package com.expertbus.recruiter;

import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Executors;

/**
 * HTTP front of the recruiter (contracts §0, §4 /explore):
 *
 * <pre>
 * GET  /api/health                → {ok, explorer, engine, running, queued}
 * POST /api/explore               {goal, stations?, seat?, exclude?} → {run_id, state}
 * GET  /api/explore/{run_id}      → run model of the service's GET /explore/{id} (+ queue_position, trace, ...)
 * GET  /api/explore               → recent runs
 * </pre>
 */
public final class Server {

    private static final Logger LOG = LoggerFactory.getLogger(Server.class);
    private static final int MAX_BODY = 64 * 1024;

    private final Recruiter recruiter;
    private HttpServer http;

    Server(Recruiter recruiter) {
        this.recruiter = recruiter;
    }

    public static void main(String[] args) throws IOException {
        Config cfg = Config.fromEnv(System.getenv());
        Engine engine = cfg.modelEnabled() ? new ForestEngine(cfg) : null;
        Recruiter recruiter = new Recruiter(cfg, new HttpBus(cfg), engine);
        Server server = new Server(recruiter);
        server.start(cfg.bindHost(), cfg.port());
        LOG.info("recruiter on {}:{} engine={} trials={} {}", cfg.bindHost(), server.port(), recruiter.engineName(),
                recruiter.trials().keySet(), cfg);
    }

    void start(String host, int port) throws IOException {
        http = HttpServer.create(new InetSocketAddress(host, port), 64);
        http.createContext("/", this::handle);
        http.setExecutor(Executors.newCachedThreadPool(r -> {
            Thread t = new Thread(r, "http");
            t.setDaemon(true);
            return t;
        }));
        http.start();
    }

    int port() {
        return http.getAddress().getPort();
    }

    void stop() {
        if (http != null) {
            http.stop(0);
        }
    }

    private void handle(HttpExchange ex) throws IOException {
        try {
            String path = ex.getRequestURI().getPath().replaceAll("/+$", "");
            String method = ex.getRequestMethod();
            if ("GET".equals(method) && ("/api/health".equals(path) || "/health".equals(path))) {
                send(ex, 200, recruiter.health());
            } else if ("POST".equals(method) && "/api/explore".equals(path)) {
                explore(ex);
            } else if ("GET".equals(method) && "/api/explore".equals(path)) {
                send(ex, 200, Map.of("runs", recruiter.list()));
            } else if ("GET".equals(method) && path.startsWith("/api/explore/")) {
                String id = path.substring("/api/explore/".length());
                var view = recruiter.view(id);
                if (view.isPresent()) {
                    send(ex, 200, view.get());
                } else {
                    send(ex, 404, Map.of("error", "unknown run " + Json.cut(id, 40)));
                }
            } else {
                send(ex, 404, Map.of("error", "not found"));
            }
        } catch (RuntimeException e) {
            LOG.warn("request failed: {}", e.toString());
            try {
                send(ex, 500, Map.of("error", e.getClass().getSimpleName()));
            } catch (IOException | RuntimeException ignored) {
                // the exchange may already be committed
            }
        } finally {
            ex.close();
        }
    }

    private void explore(HttpExchange ex) throws IOException {
        byte[] raw;
        try (InputStream in = ex.getRequestBody()) {
            raw = in.readNBytes(MAX_BODY + 1);
        }
        if (raw.length > MAX_BODY) {
            send(ex, 413, Map.of("error", "body too large"));
            return;
        }
        Map<String, Object> body = Json.object(Json.read(new String(raw, StandardCharsets.UTF_8)));
        String goal = Json.str(body.get("goal")).strip();
        if (goal.isEmpty()) {
            send(ex, 400, Map.of("error", "goal is required"));
            return;
        }
        Run run = recruiter.submit(Json.cut(goal, 2000), strings(body.get("stations")), Json.str(body.get("seat")),
                strings(body.get("exclude")));
        send(ex, 200, Json.map("run_id", run.id, "state", run.state()));
    }

    private static List<String> strings(Object raw) {
        List<String> out = new ArrayList<>();
        for (Object o : Json.list(raw)) {
            if (o instanceof String s && !s.isBlank()) {
                out.add(Json.head(s.strip(), 40));
            }
        }
        return out;
    }

    private static void send(HttpExchange ex, int status, Object body) throws IOException {
        byte[] bytes = Json.write(body).getBytes(StandardCharsets.UTF_8);
        ex.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
        ex.sendResponseHeaders(status, bytes.length);
        try (OutputStream out = ex.getResponseBody()) {
            out.write(bytes);
        }
    }
}
