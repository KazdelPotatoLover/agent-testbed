# 多 Agent 框架基准使用说明

## 复跑离线矩阵

安装锁定依赖后，在仓库根目录执行。

```bash
uv sync --locked --group dev
uv run agent-eval run experiments/smoke-benchmark.yaml
uv run agent-eval dry-run experiments/benchmark-offline.yaml
uv run agent-eval run experiments/benchmark-offline.yaml
```

第一条运行命令执行同一道恢复题的本地进程和模拟 BB HTTP 路径。完整实验执行六题、两个模拟系统、每题三次。两条路径共用读取、故障注入、提交和独立评分，模型请求为零。报告中的 `offline-benchmark` 表示执行链路验证。

CLI 返回报告及实验目录。报告的 Markdown 和 JSON 各自包含分场景统计和逐次证据。选择实验目录中的产物快照重新评分，不需要再次执行框架。

```bash
uv run agent-eval status output/exp-...
uv run agent-eval score output/exp-... --grading tests/fixtures/grading/framework-benchmark/grading.yaml
uv run agent-eval report output/exp-...
```

离线回归覆盖工具故障按尝试触发一次、正确产物仍按超时计为未通过、BB 确认响应丢失后恢复原运行，以及每道题的错误产物评分。

## 验证原生 CrewAI

独立环境的依赖清单固定了 CrewAI 及其依赖版本。安装和执行一次回环测试。

```bash
uv venv --python 3.12 .tools/crewai-benchmark
uv pip sync --python .tools/crewai-benchmark/bin/python integrations/crewai/requirements.txt
TESTBED_CREWAI_PYTHON="$PWD/.tools/crewai-benchmark/bin/python" \
  uv run --no-sync pytest -q tests/test_crewai_integration.py
```

该用例使用本机模拟的 OpenAI 兼容端点，经过原生 CrewAI 任务执行、工具调用、故障重试、交付和独立评分。报告保留框架自报的成功请求及 token，并标记数据覆盖情况。要使用获准的真实端点，以 [练习配置](../experiments/crewai-practice.example.yaml) 为模板，分别配置模型 ID、端点和凭据引用，再通过 `agent-eval run --allow-model` 执行。模型当前按观测记账。

## 验证固定版本 BB

用 BB 的 `c477e906aabe5e24bac32ebd9f1918e83aca8881` 源码构建 `bb`，构建参数采用 `-ldflags '-X bb/bizlogic/server.BuildVersion=c477e90'`。在 Linux 隔离网络中运行无模型探针。

```bash
unshare -Urn bash -c 'ip link set lo up && TESTBED_BB_BINARY="$1" uv run --no-sync pytest -q tests/test_bb_integration.py' bb-probe /absolute/path/to/bb
```

探针使用临时数据目录、进程自己的短期凭据、回环地址以及 `concerto` 模式。它验证真实 BB 服务的版本、草稿创建、目标确认、同一确认的恢复和取消请求。探针关闭外部基础设施与价格同步，只观察控制接口。正式实验还需要专用 BB worker 环境、双方共同的模型和任务工具，以及跨 worker 与模型端点的停止证据。
