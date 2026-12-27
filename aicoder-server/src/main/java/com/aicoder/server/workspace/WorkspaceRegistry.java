package com.aicoder.server.workspace;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;

import com.aicoder.server.config.ServerProperties;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/**
 * 登记列表：名称 -> 可信的本地样例目录。启动时整份读完并核对，有一处不对服务就不启动。
 * 请求里只写名称——名称里带路径分隔符、{@code ..} 或盘符的，一律当作未登记。
 */
@Component
public class WorkspaceRegistry {

    private static final Logger log = LoggerFactory.getLogger(WorkspaceRegistry.class);
    private static final Pattern NAME = Pattern.compile("[a-z0-9][a-z0-9-]{0,63}");
    private static final Set<String> TIERS = Set.of("ask", "edit", "yolo");
    private static final Set<String> BUDGETS = Set.of("max_model_calls", "max_tool_calls", "max_repairs", "max_seconds",
            "max_stall_repeats");

    private final Map<String, Workspace> byName;

    public WorkspaceRegistry(ServerProperties properties, ObjectMapper json) throws IOException {
        Path file = Path.of(properties.getRegistry()).toAbsolutePath().normalize();
        if (!Files.isRegularFile(file)) {
            throw new IllegalStateException("workspace registry not found: " + file);
        }
        List<String> problems = new ArrayList<>();
        Map<String, Workspace> workspaces = new LinkedHashMap<>();
        for (JsonNode entry : json.readTree(file.toFile()).path("workspaces")) {
            Workspace workspace = read(entry, file.getParent(), problems);
            if (workspace != null && workspaces.put(workspace.name(), workspace) != null) {
                problems.add("workspace '" + workspace.name() + "' is listed twice");
            }
        }
        if (!problems.isEmpty()) {
            throw new IllegalStateException("workspace registry " + file + " is not usable:\n  "
                    + String.join("\n  ", problems));
        }
        this.byName = Map.copyOf(workspaces);
        log.info("workspace registry: {} loaded from {}", byName.keySet(), file);
    }

    private static Workspace read(JsonNode entry, Path base, List<String> problems) {
        String name = entry.path("name").asText("");
        String label = name.isBlank() ? "(unnamed)" : "'" + name + "'";
        boolean ok = true;
        if (!NAME.matcher(name).matches()) {
            problems.add("workspace " + label + ": the name must match [a-z0-9][a-z0-9-]{0,63}");
            ok = false;
        }
        String rawPath = entry.path("path").asText("");
        Path path = rawPath.isBlank() ? null : resolve(rawPath, base);
        if (path == null || !Files.isDirectory(path)) {
            problems.add("workspace " + label + ": path is not an existing directory: " + path);
            ok = false;
        }
        String rawScript = entry.path("script").asText("");
        Path script = rawScript.isBlank() ? null : resolve(rawScript, base);
        if (script != null && !Files.isRegularFile(script)) {
            problems.add("workspace " + label + ": script is not a file: " + script);
            ok = false;
        }
        String approve = entry.path("approve").asText("edit");
        if (!TIERS.contains(approve)) {
            problems.add("workspace " + label + ": approve must be one of ask, edit, yolo (got '" + approve + "')");
            ok = false;
        }
        List<String> require = new ArrayList<>();
        for (JsonNode check : entry.path("require")) {
            require.add(check.asText());
        }
        JsonNode allowTestChanges = entry.path("allow_test_changes");
        if (!allowTestChanges.isMissingNode() && !allowTestChanges.isBoolean()) {
            problems.add("workspace " + label + ": allow_test_changes must be true or false (got " + allowTestChanges + ")");
            ok = false;
        }
        Map<String, String> budget = new LinkedHashMap<>();
        for (Iterator<String> names = entry.path("budget").fieldNames(); names.hasNext(); ) {
            String key = names.next();
            if (!BUDGETS.contains(key)) {
                problems.add("workspace " + label + ": unknown budget '" + key + "'");
                ok = false;
            }
            budget.put(key, entry.path("budget").path(key).asText());
        }
        Map<String, String> env = new LinkedHashMap<>();
        entry.path("env").fields().forEachRemaining(field -> env.put(field.getKey(), field.getValue().asText()));
        return ok ? new Workspace(name, path, script, approve, List.copyOf(require), allowTestChanges.asBoolean(false),
                Map.copyOf(budget), Map.copyOf(env)) : null;
    }

    /** 登记文件里的相对路径按文件所在目录解释。 */
    private static Path resolve(String value, Path base) {
        Path path = Path.of(value);
        return path.isAbsolute() ? path.normalize() : base.resolve(path).toAbsolutePath().normalize();
    }

    /** 未登记的名称返回 null——包括看起来像路径的那些。 */
    public Workspace get(String name) {
        return name == null ? null : byName.get(name);
    }

    public Collection<Workspace> all() {
        return byName.values();
    }
}
