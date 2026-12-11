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

## 在同一 CLI 联调原生 BB 和 CrewAI

[双框架练习配置](../experiments/native-practice.example.yaml) 使用 BB 主线 `ff5d9e4` 的二进制和同一版本的 `bb-extension.ts`。构建标签使用 `-ldflags '-X bb/bizlogic/server.BuildVersion=ff5d9e4'`，Pi 环境在该 BB 版本的 `pi-agent` 目录用锁文件安装，CrewAI 使用上文的锁定环境。配置里的文件路径相对于 YAML 所在目录解析。

本地 `bb-local` 适配器为每次尝试启动单独的 BB 服务和回环工具入口，使用 bubblewrap 承载 Concerto worker。BB 和 CrewAI 复用材料读取、故障注入、提交回执和评分，使用同一模型配置。BB 运行通过原生项目完成信号结束，报告同时保存 BB 项目状态、各任务 workspace 和外部评分。到达时限后关闭提交，再请求取消并记录清理用时。

要复跑无付费接口的验收，在仓库根目录设置安装路径后执行以下命令。测试在隔离的回环网络里创建自己的模拟模型端点。

```bash
export TESTBED_BB_MAIN_BINARY=/absolute/path/to/bb
export TESTBED_BB_MAIN_EXTENSION=/absolute/path/to/ff5d9e4/extension/bb-extension.ts
export TESTBED_BB_MAIN_PI_INSTALL=/absolute/path/to/ff5d9e4/pi-agent
export TESTBED_CREWAI_PYTHON="$PWD/.tools/crewai-benchmark/bin/python"
unshare -Urn bash -c 'ip link set lo up && uv run --no-sync pytest -q tests/test_native_benchmark.py'
```

验收覆盖正式套件的六道题，包括并行、交接和两种工具故障；另有双框架对称的控制器重启、超时 worker 回收和模型连接断开测试。重启用例核对原尝试和原截止时间，BB 还核对原项目句柄。模型响应由测试脚本提供，用来验证框架和评测链路。

真实模型试跑使用同一配置的获授权端点和凭据引用，也可以在回环地址使用本地推理服务。固定模型快照、推理参数和每题时限后，将练习配置的 suite 与 grading 分别切到正式套件的 `suite.yaml` 和 `grading.yaml`，并设置 `repeats: 3`。先验证同一端点的在途请求终止，再执行 36 项矩阵。

## 模型用量和阶段观测

原生试跑可在 `model_profile` 下增加 `gateway`。该入口支持 OpenAI 兼容的 Chat Completions，按尝试记录模型、请求、错误、断连以及服务端回传的输入、输出和缓存 token。可配置 `temperature`、`max_output_tokens`、`thinking` 和每次尝试的 `request_limit`。可选的 `reported_token_limit` 根据已回传的输入和输出 token 拒绝继续发起请求。达到阈值前已放行的请求仍可完成，累计值可超过阈值。开启阈值时，已结束请求缺少用量也会阻止继续发起。角色取自可识别的任务提示标签。直接连接仍可使用由框架提供的用量。

在途耗时按执行窗口内的请求区间取并集。若有请求缺少结束记录，报告标为未知，并用已结束区间及已收到上游响应头的区间计算可证实的下界。只留下开始时间的请求没有可计算的时长。

对已经结束的串行实验，可以离线导入现有入口 JSONL。命令按执行时窗或明确的尝试标识归属请求，并记录无法归属的调用。报告保留导入证据、准备时间、首份提交回执、执行和清理耗时。旧日志中仅有 HTTP 200 的验收记录单独列为响应时点。

```bash
uv run agent-eval observe <experiment-dir> --model-audit <gateway-audit.jsonl>
uv run agent-eval report <experiment-dir> --observations <observation-manifest.json>
```

## 核对执行版本

新实验会生成 `provenance.json`，记录实际 BB 二进制、拓展文件、Pi 安装树摘要、依赖锁、Python 包元数据、评测代码、模型配置和任务评分身份。恢复时重新核对已冻结的身份，同名版本的文件被替换会阻止继续派发。凭据值不写入记录。

历史实验可以附上当时单独保留的 `sha256sum` 记录。文件内的相对路径从仓库根目录解析。历史实验缺少同期证据时只展示原配置声明。

```bash
uv run agent-eval provenance <experiment-dir> --build-hashes <historical-checksums>
uv run agent-eval report <experiment-dir> --provenance <provenance-manifest.json>
```

## 配对比较

比较入口使用报告中的 `summary.json`。同一矩阵可省略第二个路径，跨版本对照则传入两份报告。较早报告可用 `report` 原地追加一个带摘要的新版本，已有评分无需重跑。

```bash
uv run agent-eval compare <report/summary.json> --left-system bb --right-system crewai
uv run agent-eval compare <baseline/summary.json> <candidate/summary.json> \
  --left-system bb-fixed --right-system bb-fixed
```

比较按题目、题目版本和重复编号配对，输出 Markdown、JSON 和 CSV。时限、模型配置、任务定义或评分契约不同会标记为不兼容。缺失的原生结项或首份合格时间保持空值，每个指标都列出可比较的对数。生成比较仅使用现存证据。
