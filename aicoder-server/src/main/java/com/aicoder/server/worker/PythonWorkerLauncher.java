package com.aicoder.server.worker;

import java.io.IOException;
import java.io.InputStream;
import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;

import com.aicoder.server.config.ServerProperties;
import com.aicoder.server.task.Task;
import com.aicoder.server.workspace.Workspace;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/**
 * 真实的 Worker：{@code python -m aicoder exec --json}，一个任务一个子进程，工作区就是进程的
 * 当前目录。命令行由登记列表和任务拼出来，请求里没有任何一段能进到命令行里。
 *
 * <p>请求正常停止靠停止文件（{@code --stop-file}）：Java 没有可移植的办法给子进程发
 * SIGINT，Windows 上更是没有；而运行时本来就会在安全点查看是否被取消。
 */
@Component
public class PythonWorkerLauncher implements WorkerLauncher {

    private static final Logger log = LoggerFactory.getLogger(PythonWorkerLauncher.class);

    private final ServerProperties properties;
    private final Path python;

    public PythonWorkerLauncher(ServerProperties properties) {
        this.properties = properties;
        this.python = resolvePython(properties);
        log.info("worker command: {} -m aicoder exec --json …", python);
    }

    /** 实际使用的解释器，供测试和文档核对。 */
    public Path python() {
        return python;
    }

    /** Worker 的命令行。 */
    List<String> command(Workspace workspace, Task task, Path stopFile) {
        List<String> argv = new ArrayList<>(List.of(python.toString(), "-m", "aicoder", "exec", "--json"));
        argv.addAll(List.of("--cwd", workspace.path().toString()));
        argv.addAll(List.of("--approve", workspace.approve()));
        argv.addAll(List.of("--stop-file", stopFile.toString()));
        if (workspace.script() != null) {
            argv.addAll(List.of("--script", workspace.script().toString()));
        }
        for (String check : workspace.require()) {
            argv.addAll(List.of("--require", check));
        }
        if (workspace.allowTestChanges()) {
            argv.add("--allow-test-changes");
        }
        workspace.budget().forEach((name, value) -> argv.addAll(List.of("--budget", name + "=" + value)));
        argv.add(task.getGoal());
        return argv;
    }

    @Override
    public WorkerHandle launch(Workspace workspace, Task task, Path stopFile) throws IOException {
        List<String> argv = command(workspace, task, stopFile);

        ProcessBuilder builder = new ProcessBuilder(argv).directory(workspace.path().toFile());
        Map<String, String> environment = builder.environment();
        // 故障点只属于测试：服务自己环境里的不传给 Worker，除非登记列表明确要求。
        environment.remove("AICODER_FAULT");
        environment.put("PYTHONUTF8", "1");
        environment.put("PYTHONIOENCODING", "utf-8");
        environment.put("PYTHONUNBUFFERED", "1");
        Path root = packageRoot(properties);
        if (root != null) {
            prepend(environment, "PYTHONPATH", root.toString());
        }
        // Worker 的 shell 命令里的 python 与 Worker 自己是同一个解释器。配置的是一个名字而不是路径时
        // （PATH 上的 python3），两者本来就同一个，不必也不该往 PATH 前面拼一个空项。
        if (python.getParent() != null) {
            prepend(environment, "PATH", python.getParent().toString());
        }
        environment.putAll(workspace.env());

        log.info("task {} starting worker: {}", task.getId(), String.join(" ", argv));
        Process process = builder.start();
        return new ProcessWorkerHandle(process, stopFile);
    }

    private static void prepend(Map<String, String> environment, String name, String value) {
        String current = environment.get(name);
        environment.put(name, current == null || current.isBlank() ? value : value + File.pathSeparator + current);
    }

    /** 解释器：配置的，或环境变量 {@code AICODER_PYTHON}，或代码根目录旁的 {@code .venv}，或 PATH 上的。 */
    static Path resolvePython(ServerProperties properties) {
        if (!properties.getPython().isBlank()) {
            return Path.of(properties.getPython());
        }
        String fromEnvironment = System.getenv("AICODER_PYTHON");
        if (fromEnvironment != null && !fromEnvironment.isBlank()) {
            return Path.of(fromEnvironment);
        }
        Path root = packageRoot(properties);
        if (root != null) {
            for (String candidate : List.of("Scripts/python.exe", "bin/python", "bin/python3")) {
                Path candidatePath = root.resolve(".venv").resolve(candidate);
                if (Files.isRegularFile(candidatePath)) {
                    return candidatePath;
                }
            }
        }
        return Path.of(System.getProperty("os.name", "").startsWith("Windows") ? "python" : "python3");
    }

    /** {@code aicoder} 包所在的目录：配置的，或当前目录（或其上一级）里含 {@code aicoder/__init__.py} 的那个。 */
    static Path packageRoot(ServerProperties properties) {
        if (!properties.getPackageRoot().isBlank()) {
            return Path.of(properties.getPackageRoot()).toAbsolutePath().normalize();
        }
        Path current = Path.of("").toAbsolutePath();
        if (Files.isRegularFile(current.resolve("aicoder").resolve("__init__.py"))) {
            return current;
        }
        Path parent = current.getParent();
        if (parent != null && Files.isRegularFile(parent.resolve("aicoder").resolve("__init__.py"))) {
            return parent;
        }
        return null;
    }

    /** 真实的子进程。 */
    private static final class ProcessWorkerHandle implements WorkerHandle {
        private final Process process;
        private final ProcessHandle handle;
        private final Path stopFile;

        ProcessWorkerHandle(Process process, Path stopFile) {
            this.process = process;
            this.handle = process.toHandle();
            this.stopFile = stopFile;
        }

        @Override
        public long pid() {
            return handle.pid();
        }

        @Override
        public Optional<Instant> startedAt() {
            return handle.info().startInstant();
        }

        @Override
        public InputStream stdout() {
            return process.getInputStream();
        }

        @Override
        public InputStream stderr() {
            return process.getErrorStream();
        }

        @Override
        public int waitFor() throws InterruptedException {
            return process.waitFor();
        }

        @Override
        public boolean awaitExit(Duration timeout) throws InterruptedException {
            try {
                handle.onExit().get(timeout.toMillis(), TimeUnit.MILLISECONDS);
                return true;
            } catch (TimeoutException | ExecutionException notGone) {
                return false;
            }
        }

        @Override
        public void requestStop() throws IOException {
            Files.createDirectories(stopFile.getParent());
            Files.writeString(stopFile, "stop\n", StandardCharsets.UTF_8);
        }

        @Override
        public void kill() {
            Processes.killTree(handle);
        }

        @Override
        public List<ChildProcess> descendants() {
            return handle.descendants()
                    .map(child -> new ChildProcess(child.pid(), child.info().startInstant().orElse(null))).toList();
        }
    }
}
