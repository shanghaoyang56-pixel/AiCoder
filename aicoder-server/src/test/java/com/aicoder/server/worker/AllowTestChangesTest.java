package com.aicoder.server.worker;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;

import com.aicoder.server.config.ServerProperties;
import com.aicoder.server.task.Task;
import com.aicoder.server.workspace.WorkspaceRegistry;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/** 登记列表里的 {@code allow_test_changes} 就是 Worker 的 {@code --allow-test-changes}。 */
class AllowTestChangesTest {

    @TempDir
    Path directory;

    private List<String> command(String field) throws Exception {
        Path file = directory.resolve("workspaces.json");
        Files.writeString(file, "{\"workspaces\": [{\"name\": \"a\", \"path\": \".\"" + field + "}]}");
        ServerProperties properties = new ServerProperties();
        properties.setRegistry(file.toString());
        properties.setPython("python3");
        Task task = new Task();
        task.setId("t_1");
        task.setGoal("goal");
        return new PythonWorkerLauncher(properties).command(
                new WorkspaceRegistry(properties, new ObjectMapper()).get("a"), task, directory.resolve("stop"));
    }

    @Test
    void onlyARegistryThatSaysSoAllowsIt() throws Exception {
        assertThat(command("")).doesNotContain("--allow-test-changes");
        assertThat(command(", \"allow_test_changes\": false")).doesNotContain("--allow-test-changes");
        assertThat(command(", \"allow_test_changes\": true")).contains("--allow-test-changes").endsWith("goal");
    }

    @Test
    void anythingButTrueOrFalseStopsTheService() {
        assertThatThrownBy(() -> command(", \"allow_test_changes\": \"yes\""))
                .isInstanceOf(IllegalStateException.class).hasMessageContaining("allow_test_changes must be true or false");
    }
}
