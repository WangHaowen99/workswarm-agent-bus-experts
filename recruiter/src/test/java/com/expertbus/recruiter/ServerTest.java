package com.expertbus.recruiter;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

class ServerTest {

    private Recruiter recruiter;
    private Server server;
    private final HttpClient http = HttpClient.newBuilder().proxy(HttpClient.Builder.NO_PROXY).build();

    @BeforeEach
    void up() throws Exception {
        recruiter = new Recruiter(Config.forTests(), FakeBus.analysis().add("material", 1, "查询指标")
                .rule("data", "material").rule("fin", "finance-analyst", "fin-insight"), null);
        server = new Server(recruiter);
        server.start("127.0.0.1", 0);
    }

    @AfterEach
    void down() {
        server.stop();
        recruiter.close();
    }

    private HttpResponse<String> call(String method, String path, String body) throws Exception {
        HttpRequest.Builder b = HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + server.port() + path));
        b = body == null ? b.method(method, HttpRequest.BodyPublishers.noBody())
                : b.header("Content-Type", "application/json").method(method, HttpRequest.BodyPublishers.ofString(body));
        return http.send(b.build(), HttpResponse.BodyHandlers.ofString());
    }

    @Test
    void exploreRoundTripMatchesTheServiceRunModel() throws Exception {
        assertEquals(true, Json.object(Json.read(call("GET", "/api/health", null).body())).get("ok"));
        HttpResponse<String> created = call("POST", "/api/explore", "{\"goal\":\"组建年报团队\",\"stations\":[\"查数\",\"分析\"]}");
        assertEquals(200, created.statusCode());
        String id = Json.str(Json.object(Json.read(created.body())).get("run_id"));
        Map<String, Object> run = Map.of();
        for (int i = 0; i < 200; i++) {
            run = Json.object(Json.read(call("GET", "/api/explore/" + id, null).body()));
            if ("done".equals(run.get("state"))) {
                break;
            }
            Thread.sleep(25);
        }
        assertEquals("done", run.get("state"));
        assertEquals(id, run.get("run_id"));
        List<Object> stations = Json.list(run.get("stations"));
        Map<String, Object> analysis = Json.object(stations.get(1));
        assertEquals("分析", analysis.get("station"));
        assertEquals("b2", analysis.get("branch_id"));
        Map<String, Object> cand = Json.object(Json.list(analysis.get("candidates")).get(0));
        for (String key : List.of("agent_id", "display_name", "avatar", "online", "total", "load", "trial", "decision",
                "reason")) {
            assertTrue(cand.containsKey(key), key);
        }
        assertEquals(3, Json.list(run.get("roster")).size());
    }

    @Test
    void aStepRunAsksTheServiceForEachStep() throws Exception {
        assertEquals(true, Json.object(Json.read(call("GET", "/api/health", null).body())).get("steps"));
        HttpResponse<String> created = call("POST", "/api/explore", "{\"goal\":\"年报\",\"selection_id\":\"run-1\","
                + "\"steps\":[{\"key\":\"data\",\"title\":\"查经营指标\",\"capability\":\"report.metrics@1\"},"
                + "{\"key\":\"fin\",\"title\":\"财务分析\",\"capability\":\"analysis.finance@1\",\"depends_on\":[\"data\"]}]}");
        assertEquals(200, created.statusCode());
        String id = Json.str(Json.object(Json.read(created.body())).get("run_id"));
        Map<String, Object> run = Map.of();
        for (int i = 0; i < 200; i++) {
            run = Json.object(Json.read(call("GET", "/api/explore/" + id, null).body()));
            if ("done".equals(run.get("state"))) {
                break;
            }
            Thread.sleep(25);
        }
        assertEquals("done", run.get("state"));
        assertEquals("run-1", run.get("selection_id"));
        Map<String, Object> fin = Json.object(Json.list(run.get("stations")).get(1));
        assertEquals("财务分析", fin.get("station"));
        assertEquals("fin", fin.get("step"));
        assertEquals("finance-analyst", fin.get("chosen"));
        assertEquals(400, call("POST", "/api/explore", "{\"goal\":\"g\",\"steps\":[{\"key\":\"a\",\"capability\":\"x@1\"}]}")
                .statusCode()); // no selection_id
        assertEquals(400, call("POST", "/api/explore", "{\"goal\":\"g\",\"selection_id\":\"run-1\",\"steps\":[{\"key\":\"A\"}]}")
                .statusCode());
    }

    @Test
    void badRequestsAreRejected() throws Exception {
        assertEquals(400, call("POST", "/api/explore", "{\"stations\":[\"查数\"]}").statusCode());
        assertEquals(400, call("POST", "/api/explore", "not json").statusCode());
        assertEquals(404, call("GET", "/api/explore/rec-nope", null).statusCode());
        assertEquals(404, call("GET", "/nothing", null).statusCode());
    }
}
