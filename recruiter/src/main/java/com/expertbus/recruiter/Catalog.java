package com.expertbus.recruiter;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Expert profiles read out of AgentCards (contracts §1, §2); the Java twin of the service's catalog.py.
 *
 * <p>A card is untrusted input: every field is optional and malformed JSON yields a bare profile.
 * The §1 table is only a fallback for cards without the profile extension or station tags.
 */
final class Catalog {

    static final String PROFILE_EXTENSION = "urn:expert-bus:profile:v1";
    static final List<String> STATIONS = List.of("查数", "分析", "图表", "写作", "核验", "主编");

    /** agent_id → (display name, station, avatar), contracts §1. */
    record Entry(String displayName, String station, String avatar) {
    }

    static final Map<String, Entry> DIRECTORY;
    /** Experts that offer the same task under different publishers (§1): they compete for one seat. */
    static final List<Set<String>> RIVALS = List.of(Set.of("finance-analyst", "fin-insight"), Set.of("chart", "visualizer"));

    static {
        Map<String, Entry> d = new LinkedHashMap<>();
        d.put("material", new Entry("资料专家", "查数", "Team-2"));
        d.put("finance-analyst", new Entry("财务分析专家", "分析", "Team-3"));
        d.put("fin-insight", new Entry("财务洞察专家", "分析", "Team-4"));
        d.put("risk-analyst", new Entry("风险分析专家", "分析", "Team-4"));
        d.put("capital-analyst", new Entry("资本分析专家", "分析", "Team-5"));
        d.put("chart", new Entry("图表专家", "图表", "Team-6"));
        d.put("visualizer", new Entry("可视化专家", "图表", "Team-3"));
        d.put("writer", new Entry("写作专家", "写作", "Team-2"));
        d.put("numeric-checker", new Entry("数值核验员", "核验", "Team-3"));
        d.put("citation-checker", new Entry("引用核验员", "核验", "Team-4"));
        d.put("editor-in-chief", new Entry("主编", "主编", "Team-6"));
        d.put("disclosure-officer", new Entry("披露专家", "披露", "Team-5"));
        DIRECTORY = java.util.Collections.unmodifiableMap(d);
    }

    record Task(String id, String name, String description) {
    }

    record Profile(String agentId, String displayName, String avatar, String category, String publisher,
            String description, List<String> stations, List<Task> tasks, Set<String> skillKeys,
            Set<String> rivalTags) {

        String taskNames() {
            List<String> names = new ArrayList<>();
            for (Task t : tasks) {
                if (!t.name().isEmpty()) {
                    names.add(t.name());
                }
            }
            return String.join("、", names);
        }
    }

    private Catalog() {
    }

    static int order(String agentId) {
        int i = 0;
        for (String id : DIRECTORY.keySet()) {
            if (id.equals(agentId)) {
                return i;
            }
            i++;
        }
        return DIRECTORY.size();
    }

    static final Comparator<String> BY_ORDER = Comparator.comparingInt(Catalog::order).thenComparing(s -> s);

    static Profile parseCard(String agentId, String rawJson) {
        Map<String, Object> card = Json.object(Json.read(rawJson));
        Entry fallback = DIRECTORY.get(agentId);
        Map<String, Object> params = Map.of();
        Map<String, Object> caps = Json.object(card.get("capabilities"));
        for (Object ext : Json.list(caps.get("extensions"))) {
            Map<String, Object> e = Json.object(ext);
            if (PROFILE_EXTENSION.equals(e.get("uri")) && e.get("params") instanceof Map<?, ?>) {
                params = Json.object(e.get("params"));
            }
        }
        List<String> stations = new ArrayList<>();
        List<Task> tasks = new ArrayList<>();
        Set<String> keys = new LinkedHashSet<>();
        Set<String> rivals = new LinkedHashSet<>();
        for (Object raw : Json.list(card.get("skills"))) {
            if (!(raw instanceof Map<?, ?>)) {
                continue;
            }
            Map<String, Object> skill = Json.object(raw);
            String id = Json.str(skill.get("id"));
            String name = Json.str(skill.get("name"));
            tasks.add(new Task(id, name, Json.str(skill.get("description"))));
            boolean tagged = false;
            for (Object t : Json.list(skill.get("tags"))) {
                if (!(t instanceof String tag)) {
                    continue;
                }
                if (tag.startsWith("station:")) {
                    tagged = true;
                    String s = tag.substring(8);
                    if (!s.isEmpty() && !stations.contains(s)) {
                        stations.add(s);
                    }
                } else if (tag.startsWith("rival:") || tag.startsWith("compete:") || tag.startsWith("seat:")) {
                    rivals.add(tag.substring(tag.indexOf(':') + 1));
                }
            }
            if (tagged) {
                if (!id.isEmpty()) {
                    keys.add("id:" + id);
                }
                if (!name.isEmpty()) {
                    keys.add("name:" + name);
                }
            }
        }
        if (stations.isEmpty() && fallback != null) {
            stations.add(fallback.station());
        }
        String display = Json.str(params.get("display_name"));
        String avatar = Json.str(params.get("avatar"));
        return new Profile(agentId,
                !display.isEmpty() ? display : fallback != null ? fallback.displayName() : agentId,
                !avatar.isEmpty() ? avatar : fallback != null ? fallback.avatar() : "",
                Json.str(params.get("category")), Json.str(params.get("publisher")), Json.str(card.get("description")),
                List.copyOf(stations), List.copyOf(tasks), Set.copyOf(keys), Set.copyOf(rivals));
    }

    /** Two candidates of one station compete for a single seat. */
    static boolean compete(Profile a, Profile b) {
        for (String k : a.skillKeys()) {
            if (b.skillKeys().contains(k)) {
                return true;
            }
        }
        if (a.rivalTags().contains(b.agentId()) || b.rivalTags().contains(a.agentId())) {
            return true;
        }
        for (String t : a.rivalTags()) {
            if (b.rivalTags().contains(t)) {
                return true;
            }
        }
        for (Set<String> pair : RIVALS) {
            if (pair.contains(a.agentId()) && pair.contains(b.agentId())) {
                return true;
            }
        }
        return false;
    }

    /** Groups competing profiles (union-find over {@link #compete}); groups ordered by their first member. */
    static <T> List<List<T>> seats(List<T> items, java.util.function.Function<T, Profile> profile,
            java.util.function.Function<T, String> agentId) {
        int n = items.size();
        int[] parent = new int[n];
        for (int i = 0; i < n; i++) {
            parent[i] = i;
        }
        for (int i = 0; i < n; i++) {
            for (int j = i + 1; j < n; j++) {
                if (compete(profile.apply(items.get(i)), profile.apply(items.get(j)))) {
                    parent[find(parent, i)] = find(parent, j);
                }
            }
        }
        Map<Integer, List<T>> groups = new LinkedHashMap<>();
        for (int i = 0; i < n; i++) {
            groups.computeIfAbsent(find(parent, i), k -> new ArrayList<>()).add(items.get(i));
        }
        List<List<T>> out = new ArrayList<>(groups.values());
        out.sort(Comparator.comparing(g -> agentId.apply(g.get(0)), BY_ORDER));
        return out;
    }

    private static int find(int[] parent, int i) {
        while (parent[i] != i) {
            parent[i] = parent[parent[i]];
            i = parent[i];
        }
        return i;
    }
}
