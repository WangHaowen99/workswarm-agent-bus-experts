package com.expertbus.recruiter;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;

/**
 * Settings from the environment. Bus credentials come from caller.json (contracts §0), the model
 * key from MODEL_API_KEY; neither is ever logged or written anywhere.
 *
 * <p>Inside a container 127.0.0.1 is the container itself, so RECRUITER_BUS_HOST (e.g.
 * host.docker.internal) replaces the loopback host of every bus and service URL. Keycloak pins
 * the token issuer (KC_HOSTNAME), so tokens fetched through that alias still carry 127.0.0.1.
 */
record Config(
        String bindHost,
        int port,
        String rdcUrl,
        String registryToken,
        String tenant,
        String gatewayUrl,
        String tokenUrl,
        String clientId,
        String clientSecret,
        String subject,
        String serviceUrl,
        String modelBaseUrl,
        String modelApiKey,
        String modelName,
        boolean modelThinking,
        double modelTimeoutSeconds,
        Path trialsPath,
        int runTimeoutSeconds,
        int trialTimeoutSeconds,
        int hostIterations,
        int branchIterations,
        double pace) {

    boolean modelEnabled() {
        return !modelBaseUrl.isBlank() && !modelApiKey.isBlank() && !modelName.isBlank();
    }

    static Config fromEnv(Map<String, String> env) throws IOException {
        Path callerPath = Path.of(env.getOrDefault("RECRUITER_CALLER", "../.local/bus/caller.json"));
        Map<String, Object> caller = Files.isRegularFile(callerPath)
                ? Json.object(Json.read(Files.readString(callerPath, StandardCharsets.UTF_8))) : Map.of();
        String alias = env.getOrDefault("RECRUITER_BUS_HOST", "").trim();
        return new Config(
                env.getOrDefault("RECRUITER_BIND", "127.0.0.1"),
                Integer.parseInt(env.getOrDefault("RECRUITER_PORT", "18310")),
                url(env, "RDC_URL", Json.str(caller.get("rdc_url")), alias),
                Json.str(caller.get("registry_token")),
                Json.str(caller.get("tenant")).isEmpty() ? "expert-bus" : Json.str(caller.get("tenant")),
                url(env, "GATEWAY_URL", Json.str(caller.get("gateway_url")), alias),
                url(env, "TOKEN_URL", Json.str(caller.get("token_url")), alias),
                Json.str(caller.get("client_id")),
                Json.str(caller.get("client_secret")),
                Json.str(caller.get("subject")),
                url(env, "EXPERT_BUS_SERVICE", "http://127.0.0.1:18300", alias),
                env.getOrDefault("MODEL_BASE_URL", "").trim().replaceAll("/+$", ""),
                env.getOrDefault("MODEL_API_KEY", "").trim(),
                env.getOrDefault("MODEL_NAME", "").trim(),
                Boolean.parseBoolean(env.getOrDefault("RECRUITER_MODEL_THINKING", "false")),
                Double.parseDouble(env.getOrDefault("RECRUITER_MODEL_TIMEOUT_S", "60")),
                Path.of(env.getOrDefault("RECRUITER_TRIALS", "../service/trials.json")),
                Integer.parseInt(env.getOrDefault("RECRUITER_RUN_TIMEOUT_S", "240")),
                Integer.parseInt(env.getOrDefault("RECRUITER_TRIAL_TIMEOUT_S", "60")),
                Integer.parseInt(env.getOrDefault("RECRUITER_HOST_ITERATIONS", "6")),
                Integer.parseInt(env.getOrDefault("RECRUITER_BRANCH_ITERATIONS", "14")),
                Double.parseDouble(env.getOrDefault("RECRUITER_PACE", "1.0")));
    }

    private static String url(Map<String, String> env, String key, String fallback, String alias) {
        String v = env.getOrDefault(key, "").trim();
        if (v.isEmpty()) {
            v = fallback;
        }
        if (!alias.isEmpty()) {
            v = v.replace("://127.0.0.1:", "://" + alias + ":").replace("://localhost:", "://" + alias + ":");
        }
        return v.replaceAll("/+$", "");
    }

    /** Test settings: no model, no pacing. */
    static Config forTests() {
        return new Config("127.0.0.1", 0, "", "", "expert-bus", "", "", "", "", "", "", "", "", "", false, 30,
                Path.of("does-not-exist.json"), 30, 10, 6, 14, 0);
    }

    Config withRunTimeout(int seconds) {
        return new Config(bindHost, port, rdcUrl, registryToken, tenant, gatewayUrl, tokenUrl, clientId, clientSecret,
                subject, serviceUrl, modelBaseUrl, modelApiKey, modelName, modelThinking, modelTimeoutSeconds,
                trialsPath, seconds, trialTimeoutSeconds, hostIterations, branchIterations, pace);
    }

    @Override
    public String toString() {
        return "Config[rdc=" + rdcUrl + ", gateway=" + gatewayUrl + ", service=" + serviceUrl + ", model=" + modelName
                + ", thinking=" + modelThinking + ", runTimeout=" + runTimeoutSeconds + "s]";
    }
}
