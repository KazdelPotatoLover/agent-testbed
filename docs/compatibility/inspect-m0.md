# Inspect M0 兼容性记录

日期：2026-11-17（M2 namespace 与 M3 契约更新）。**结论：本地可靠性与可选 bubblewrap 隔离已实测，BB 黑盒 HTTP 原型通过无模型契约测试；Docker 后端和真实 BB/模型仍未验收。**

## 固定环境

| 项目 | 本轮实际值 |
|---|---|
| Python | 3.12.16；使用已有解释器建立项目 `.venv`，未改全局 Python |
| Inspect AI | 0.3.290，直接依赖精确固定 |
| uv | 0.13.8，项目内工具，下载文件核对 PyPI SHA-256 |
| OpenAI SDK（仅 Bridge 测试） | 3.51.0，开发依赖；没有使用真实 API key |
| Pytest | 9.2.0 |
| 宿主 Docker Engine | 20.10.20 |
| Compose | 2.40.3+ds1-0ubuntu1 |
| 依赖固化 | [pyproject.toml](<../../pyproject.toml>) + [uv.lock](<../../uv.lock>) |

PyPI 的 Inspect 元数据声明 Python >=3.11、MIT License；项目只承诺当前测试的 Python 3.12。应用继续使用仓库现有 Apache-2.0 许可。依赖的完整法律审核和 SBOM 发布尚未实施，不将 Inspect 的 MIT 许可等同于所有数据/依赖均可任意使用。

官方索引：`https://pypi.org/pypi/inspect-ai/0.3.290/json`，`https://inspect.aisi.org.uk/`。版本判断来自实际安装和探针，不仅依据在线文档。

## 六项 spike 的真实结果

| 探针 | 状态 | 实际证据与边界 |
|---|---|---|
| SP01 基础执行 | 通过（M1 范围） | 两题 × 两系统形成四个 Inspect 单样本日志；solver 不调用 generate；`model_usage={}` |
| SP02 沙箱文件/快照 | namespace 路径通过；Docker 阻塞 | bubblewrap 内执行 Inspect 后交付可在 namespace 销毁后冻结，canary/凭据/网络/PID/只读挂载验证通过。Docker Engine 20.10.20 仍低于要求，未绕过原检查；两者不合并计为 Docker 通过 |
| SP03 停止语义 | 本地范围通过 | Inspect async solver 的时间限制、cleanup 回调，以及控制器 deadline、取消、TERM/KILL、同进程组子进程回收和 PID 复用拒绝已测；不覆盖脱离 session 的恶意进程、容器或远程服务 |
| SP04 Bridge | 通过同进程 Chat Completions 子集 | OpenAI SDK 的三次连续对话被转发给本地 `mockllm`，日志记录三条 model event，TCP 禁用；不代表所有 SDK、并发角色、Responses 或远程 BB 调用完整性已验证 |
| SP05 离线评分 | 通过（本地） | Inspect 原生日志经 `inspect_ai.score` 重评分产生新日志，原日志哈希不变；业务快照也可独立反复评分，无 Agent 重跑 |
| SP06 中断/恢复证据 | 本地范围通过 | SQLite 事务、schema 迁移、门控启动、孤儿 worker 接管、结果发布后恢复、暂停解除和重复 resume 已测；不恢复任意 Agent 内存推理，不接管远程系统 |

测试实现见 [本地 Inspect 探针](<../../tests/test_inspect_compatibility.py>)、[Bridge 探针](<../../tests/test_inspect_bridge.py>)、[Docker 探针](<../../tests/test_inspect_docker.py>)、[中断探针](<../../tests/test_interruption.py>)。

## 核对出的接口细节

1. `Task(dataset=[Sample(...)], solver=...)` 可以配 `get_model("mockllm/model")` 执行，不调用模型也能生成真实 `.eval` 日志。
2. `eval(..., score=False, epochs=1, max_samples=1, retry_on_error=0)` 满足 M1 单 attempt/单样本与延迟评分；关闭通知、控制服务及实时日志，避免启动不需要的服务。
3. `inspect_ai.score` 是日志重评分入口；`inspect_ai.scorer.score` 是不同用途的接口，不能混用。
4. Inspect Bridge 要求 OpenAI SDK 至少 3.4.0；初次使用 2.54.0 的探针失败，修正开发依赖后锁定 3.51.0。
5. MockLLM 的 `custom_outputs` 要求 `ModelOutput`，不是字符串；不给 usage 时会尝试 tiktoken 计数，冷缓存可能下载 tokenizer。Bridge 测试显式提供模拟 `ModelUsage`，避免下载；这六个模拟 token 不记入 M1 的真实模型账本。
6. 三次互不相关的单消息请求不等价于一段连续对话，Bridge 的主输出可能保留首段；探针改为明确传递完整对话历史并核对全部事件。不能仅靠最终一条输出证明多 Agent 调用归属。
7. 私有答案没有写入执行 Sample.target，Inspect 日志 target 为空；业务 grader 通过独立可信配置加载合成答案。

## 实际验证命令

```bash
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/mypy src/agent_testbed
.venv/bin/pytest -q
.venv/bin/agent-eval validate experiments/smoke-mock.yaml
.venv/bin/agent-eval run experiments/smoke-mock.yaml
TESTBED_DOCKER_PROBE=1 .venv/bin/pytest -q tests/test_inspect_docker.py
```

前一轮 M2 本地回归为 **54 passed，1 skipped**。本轮实现 namespace 路径及 BB 契约后，实际执行 `TESTBED_BWRAP_PROBE=1 .venv/bin/pytest -q`：**98 passed，1 skipped**（Docker）。静态检查通过；真实 BB、付费模型、Git 提交推送和远端 CI 均未执行。详细证据见 [Linux namespace](<linux-namespace.md>)、[BB HTTP](<bb-http.md>)。

2026-11-16 单独启用 Docker 探针得到 **1 failed**，原因为上述环境不兼容；本轮未重跑该失败路径，也未升级、绕过或操作已有容器。

2026-11-16 已完成 M1 的 sdist/wheel 构建与独立安装验证。2026-11-17 在本轮代码上重新执行 `uv build`，在独立虚拟环境安装非 editable wheel 后运行四样本演示：**2 passed / 2 failed，4 个资源清理 confirmed，真实模型请求为 0**；随后 resume 不新增 attempt、不覆盖结果、不新增相同自动评分。

归档内容复核排除 `.tools`、`.venv`、运行 output 和 Git 元数据。构建工具仍提示项目内 cache 可能打包，该目录在构建配置中显式排除，并核对实际归档成员。

## 采用范围与后续门槛

允许继续的范围：受信任确定性 mock、公共文件、独立评分、本地报告及单机状态控制。M2 恢复同一 attempt，并只继续尚未派发的 run；不会自动重排队失败样本。实现和边界见 [ADR-004](<../architecture-decisions/004-m2-local-worker-state.md>)。

进入通用不可信 Agent 前，仍需专用环境、资源配额和攻击面审查。bubblewrap 已完成指定 canary、挂载和网络边界的本地验证，Docker 则仍需兼容环境重跑 SP02。进入真实 BB/付费实验前要补齐输入上传/目标确认、全调用归属、准入预算和远程终止证据；当前 BB 原型不能提供这些保证。

**没有把失败/未测标成通过，也没有为完成 M0 而改动共享基础设施。**
