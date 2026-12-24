package com.aicoder.server.worker;

import java.time.Duration;
import java.time.Instant;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.TimeUnit;

import com.aicoder.server.support.Sleeper;
import org.junit.jupiter.api.Test;

import static org.assertj.core.api.Assertions.assertThat;

/**
 * 结束 Worker 留下的进程：用真实的进程试。
 *
 * <p>这一段在 Windows 加虚拟环境解释器的机器上通常无事可做——那里的 {@code python.exe} 只是启动器，
 * 结束它时解释器和它启动的命令一起结束。但服务不能依赖这一点：没有启动器的解释器（Linux 上的
 * python3，或者直接配置了解释器的路径）被结束时，它启动的命令会成为孤儿。
 */
class ProcessesTest {

    @Test
    void aRememberedProcessThatIsStillAliveIsEnded() throws Exception {
        Process child = Sleeper.start("60", false);
        ProcessHandle handle = child.toHandle();
        Map<Long, Instant> remembered = new HashMap<>(Map.of(handle.pid(), handle.info().startInstant().orElseThrow()));

        assertThat(Processes.killSurvivors(remembered)).isEqualTo(1);
        assertThat(child.waitFor(10, TimeUnit.SECONDS)).isTrue();
        assertThat(ProcessHandle.of(handle.pid())).isEmpty();
    }

    @Test
    void aProcessThatIsAlreadyGoneIsNotCounted() throws Exception {
        Process child = Sleeper.start("60", false);
        long pid = child.pid();
        Instant startedAt = child.toHandle().info().startInstant().orElseThrow();
        child.destroyForcibly();
        child.waitFor();

        assertThat(Processes.killSurvivors(new HashMap<>(Map.of(pid, startedAt)))).isZero();
    }

    @Test
    void aHandleToAProcessThatEndedAfterTheLookupIsHarmless() throws Exception {
        // the window that made a killed worker's task `service_error` (2026-12-23): the process was
        // alive when it was checked for and gone when it was to be ended
        Process child = Sleeper.start("60", false);
        ProcessHandle handle = child.toHandle();
        Instant startedAt = handle.info().startInstant().orElseThrow();
        child.destroyForcibly();
        child.waitFor();

        assertThat(Processes.isSameProcess(handle, startedAt)).isFalse();
        Processes.killTree(handle);   // nothing to end, nothing thrown
        assertThat(ProcessHandle.of(child.pid())).isEmpty();
    }

    @Test
    void aPidThatNowBelongsToSomebodyElseIsLeftAlone() {
        long ownPid = ProcessHandle.current().pid();   // alive, but not the process that was remembered
        Map<Long, Instant> remembered = new HashMap<>();
        remembered.put(ownPid, Instant.now().minus(Duration.ofHours(1)));   // the pid was reused
        remembered.put(-1L, null);                                          // the start time was never known

        assertThat(Processes.killSurvivors(remembered)).isZero();
        assertThat(ProcessHandle.current().isAlive()).isTrue();
    }

    @Test
    void killTreeEndsTheChildrenBeforeTheParentSoNoneIsOrphaned() throws Exception {
        Process parent = Sleeper.start("60", true);
        ProcessHandle handle = parent.toHandle();
        long childPid = -1;
        long deadline = System.nanoTime() + Duration.ofSeconds(20).toNanos();
        while (System.nanoTime() < deadline) {
            List<ProcessHandle> descendants = handle.descendants().toList();
            if (!descendants.isEmpty()) {
                childPid = descendants.get(0).pid();
                break;
            }
            Thread.sleep(50);
        }
        assertThat(childPid).isPositive();

        Processes.killTree(handle);

        assertThat(parent.waitFor(10, TimeUnit.SECONDS)).isTrue();
        // killed, but listed until init has collected it: give it a moment
        long gone = System.nanoTime() + Duration.ofSeconds(10).toNanos();
        while (ProcessHandle.of(childPid).isPresent() && System.nanoTime() < gone) {
            Thread.sleep(20);
        }
        assertThat(ProcessHandle.of(childPid)).isEmpty();
    }
}
