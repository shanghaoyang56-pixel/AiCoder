package com.aicoder.server.workspace;

import java.nio.file.Path;
import java.util.List;
import java.util.Map;

/**
 * 登记列表里的一个工作区：一个可信的本地样例目录，和在这里运行时固定的选项。
 * 请求只能用 {@link #name()} 指向它；其余都不是请求能改的。
 *
 * @param name    登记名，小写字母、数字和连字符
 * @param path    绝对路径，一个存在的目录
 * @param script  脚本模型的脚本文件；没有就调用真实模型（需要密钥）
 * @param approve {@code --approve} 的档位：ask / edit / yolo
 * @param require 任务必须通过的检查（{@code --require}）
 * @param allowTestChanges 任务可以改动原有的测试（{@code --allow-test-changes}）
 * @param budget  预算（{@code --budget NAME=VALUE}）
 * @param env     额外传给 Worker 的环境变量
 */
public record Workspace(String name, Path path, Path script, String approve, List<String> require,
                        boolean allowTestChanges, Map<String, String> budget, Map<String, String> env) {
}
