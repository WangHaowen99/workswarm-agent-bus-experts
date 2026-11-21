package com.expertbus.recruiter;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.text.Normalizer;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Pattern;

/**
 * Trial questions and their deterministic scoring; the Java twin of the service's trials.py.
 *
 * <p>trials.json maps a station (or "*") to {"question": str, "expect": [token | [alternatives...]]}.
 * Score = share of expected tokens found in the answer (text + structured result), 0..100.
 */
final class Trials {

    record Trial(String station, String question, List<List<String>> expect) {
    }

    /** One expert answer as collected from the Gateway stream. */
    record Answer(String text, Map<String, Object> result, String instance, String machine, String state,
            String error, double seconds) {

        static Answer failed(String error, double seconds) {
            return new Answer("", null, "", "", "", error, seconds);
        }
    }

    record Score(int score, String note) {
    }

    static final Trial GENERIC = new Trial("*", "试答：用一句话说明你会如何完成本工位的任务，并给出一个关键数字。", List.of());

    private static final Pattern THOUSANDS = Pattern.compile("(?<=\\d),(?=\\d{3})", Pattern.UNICODE_CHARACTER_CLASS);
    private static final Pattern SPACE = Pattern.compile("\\s+", Pattern.UNICODE_CHARACTER_CLASS);

    private Trials() {
    }

    static Map<String, Trial> load(Path path) {
        Map<String, Object> raw = new LinkedHashMap<>();
        if (path != null && Files.isRegularFile(path)) {
            try {
                raw = Json.object(Json.read(Files.readString(path, StandardCharsets.UTF_8)));
            } catch (IOException e) {
                raw = new LinkedHashMap<>();
            }
        }
        Map<String, Trial> out = new LinkedHashMap<>();
        for (Map.Entry<String, Object> e : raw.entrySet()) {
            Map<String, Object> spec = Json.object(e.getValue());
            if (!(spec.get("question") instanceof String q)) {
                continue;
            }
            List<List<String>> expect = new ArrayList<>();
            for (Object item : Json.list(spec.get("expect"))) {
                List<String> alts = new ArrayList<>();
                if (item instanceof List<?> l) {
                    l.forEach(x -> alts.add(String.valueOf(x)));
                } else {
                    alts.add(String.valueOf(item));
                }
                if (!alts.isEmpty()) {
                    expect.add(List.copyOf(alts));
                }
            }
            out.put(e.getKey(), new Trial(e.getKey(), q, List.copyOf(expect)));
        }
        out.putIfAbsent("*", GENERIC);
        return out;
    }

    static Trial forStation(Map<String, Trial> trials, String station) {
        Trial t = trials.get(station);
        return t != null ? t : trials.getOrDefault("*", GENERIC);
    }

    static String normalize(String text) {
        String t = Normalizer.normalize(text, Normalizer.Form.NFKC);
        t = THOUSANDS.matcher(t).replaceAll("");
        return SPACE.matcher(t).replaceAll("").toLowerCase(Locale.ROOT);
    }

    /** Python's {@code f"{x:g}"} for a value already rounded to two decimals. */
    static String seconds(double value) {
        String s = String.format(Locale.ROOT, "%.2f", value);
        if (s.contains(".")) {
            s = s.replaceAll("0+$", "").replaceAll("\\.$", "");
        }
        return s;
    }

    static Score score(Trial trial, Answer ans) {
        if (ans.error() != null && !ans.error().isEmpty()) {
            return new Score(0, ans.error());
        }
        if ("TASK_STATE_REJECTED".equals(ans.state())) {
            return new Score(0, "实例忙，拒绝了试答");
        }
        String body = (ans.text() == null ? "" : ans.text())
                + (ans.result() != null && !ans.result().isEmpty() ? Json.write(ans.result()) : "");
        if (body.isBlank()) {
            return new Score(0, "没有给出答案");
        }
        if (trial.expect().isEmpty()) {
            return new Score(60, "有答案，" + seconds(ans.seconds()) + " 秒");
        }
        String hay = normalize(body);
        List<String> hits = new ArrayList<>();
        List<String> miss = new ArrayList<>();
        for (List<String> alts : trial.expect()) {
            boolean hit = alts.stream().anyMatch(a -> hay.contains(normalize(a)));
            (hit ? hits : miss).add(alts.get(0));
        }
        int s = (int) Math.rint(100.0 * hits.size() / trial.expect().size());
        String note;
        if (miss.isEmpty()) {
            note = "关键数值全部答对（" + String.join("、", hits) + "），" + seconds(ans.seconds()) + " 秒";
        } else if (!hits.isEmpty()) {
            note = "答对 " + String.join("、", hits) + "，缺 " + String.join("、", miss);
        } else {
            note = "没答出 " + String.join("、", miss);
        }
        return new Score(s, note);
    }
}
