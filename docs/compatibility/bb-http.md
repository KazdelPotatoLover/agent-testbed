# BB HTTP 接入契约与兼容性

> 固定版本 `c477e90` 已在隔离回环网络通过真实服务进程的草稿确认和取消探针。以下记录描述早期纯模拟契约。完整 BB worker、共同工具和远端停止仍待验收。见 [框架基准使用说明](../benchmark-quickstart.md)。

日期：2026-11-17。状态：**源码核对与无模型 HTTP 契约层完成；未访问真实 BB，未完成 M3 的真实系统评测。**

## 基线与证据

本轮只读检查本地 BB commit `c477e906aabe5e24bac32ebd9f1918e83aca8881`，没有修改、提交、启动或部署 BB。固定版本和 16 个相关源码文件的 SHA-256 见 [证据清单](<bb-source-evidence.json>)。此基线取代早期计划中仅作历史参考的 `bb7058f`，不代表远端当前部署版本。

所有测试输入由源码公开字段手写成合成 fixture；没有复制真实项目、业务材料、日志或凭据。测试使用 `httpx.MockTransport`，不监听端口、不联系 BB、也不生成真实模型请求。源码兼容性与真实服务验收分开记录。

## 接入边界

实现为 [HTTP 客户端与适配器](<../../src/agent_testbed/bb.py>) 及 [独立数据契约](<../../src/agent_testbed/bb_contracts.py>)。保留现有 mock 运行流程，不把 BB 原型接入默认 `agent-eval run`；原型当前支持：

- `attach_existing`：绑定明确的 run、board 和协调模式，核对服务报告版本与 commander 是否启用。
- `create_draft`：仅创建 guided 草稿，保存创建意图与结果句柄；不初始化讨论、不确认目标、不启动评测。
- `poll`：区分草稿、执行、等待人工、暂停、自报成功、失败、取消请求及可观测静止。
- `cancel`：使用当前生命周期版本提交取消；冲突或丢失响应不盲目重试。
- `usage`、`calls`：归一化 BB 自报汇总，分页保留原调用记录。
- `artifacts`、`collect`：分页、大小限制、SHA-256 校验和采集前后核对；保留部分产物和原始归档。
- `cleanup`：只观察，不删除项目、不操作远程主机或全局资源；始终保持远端完整终止确认不可得。

`create_draft` 不是无副作用操作：源码的项目创建会调用 `tryInfraStart`，可能启动部署侧配套环境。本轮只在 MockTransport 中测试它；不能因 guided 草稿尚未执行目标就宣称真实服务不会产生资源开销。

## 源码到接口映射

以下为固定 commit 的相对路径及核对点，配合证据清单复核：

| 行为 | 路径 | 源码依据 |
|---|---|---|
| 版本 | `GET /api/version` | `bizlogic/server/server.go:170`，`data.version` |
| 创建 guided 项目 | `POST /api/boards` | `bizlogic/server/front.go:114`；`name/guided/original/coordination_mode`，返回 `data.id` |
| 草稿创建/环境副作用 | 内部初始化 | `bizlogic/boards/registry.go:732`、`:745` |
| 项目路由 | `/b/<board>/api/...` | `bizlogic/server/front.go:181`，前缀转发 |
| 状态读取/取消 | `GET/POST /project/status` | `bizlogic/board/project_lifecycle_handlers.go:37`，POST 带 `version/status/reason`，409 表示版本冲突 |
| 生命周期 | 返回 `status/version` | `bizlogic/board/project_lifecycle.go:13`、`:33`；`succeeded` 由 BB 内部门禁派生 |
| 模式 | `GET /coordination` | `bizlogic/runtime/coordination.go:89`，`mode/commander_session` |
| 活动 | `GET /activity` | `bizlogic/runtime/activity.go:83`，`running/queued/active_agents/commander_status` |
| commander 状态 | 内部只读快照 | `bizlogic/gateway/commander.go:400`，`idle/not_started/working/waiting/offline/unknown` 等 |
| 用量汇总 | `GET /usage` | `bizlogic/runtime/project_usage.go:128`、`bizlogic/board/project_usage.go:28` |
| 逐调用 | `GET /usage/calls?limit=200&offset=...` | `bizlogic/runtime/handlers.go:78`、`bizlogic/board/project_usage.go:400` |
| 用量分量 | `tokens/input/output/cache_read/cache_write` | `bizlogic/usage/meter.go:20`，普通输入与两种缓存互斥 |
| 产物及下载 | `GET /artifacts`、`/artifacts/:id/download` | `bizlogic/runtime/artifact_handlers.go:36`、`:114`；分页带 `X-Total-Count` |
| 产物身份 | `id/kind/size/sha256` | `bizlogic/artifact/artifact.go:31` |
| 响应封装 | `err/msg/data` | `fxpkg/restful/response.go:3`；成功是 `err:null,msg:"OK"` |

## 幂等、取消与不确定状态

BB 创建 API 没有已验证的原生幂等键。适配器在 POST 前原子发布本地 intent，绑定 origin、run、模式及公共任务；成功后追加 handle。重复调用仅复用已确认 handle；有 intent 而无 handle 时阻止重新 POST。即使是超时或创建成功但响应丢失，也要人工对照远端项目后处理，不能以名称搜索的猜测代替可靠归属。

取消先 GET 状态，再 POST 当前 version；HTTP 409 不重新读取后强行覆盖。响应成功只代表请求被接受。BB 的运行清理是异步的，且活动 API 不能完整证明聊天、准备、远程服务或在途模型请求已经停止。

因此当前能力声明为：

```text
integration_level = black_box
budget_enforcement = observed
native_start_idempotency = false
termination_confirmation = false
model_admission_control = false
live_service_verified = false
```

即使 `running=queued=active_agents=0` 且 commander 为可观测空闲，也只标 `observed_quiescent`，`cleanup_status` 仍为 unknown。自报 succeeded 但仍有活动时，执行状态继续显示 running；取消但仍活动时显示 cancel_requested。不会把这些数据放入受控预算排行榜。

## 用量与产物口径

```text
input_tokens_total = input + cache_read + cache_write
total_tokens = input_tokens_total + output
```

缓存读量是输入的子集，不能再加到总输入上；不额外累加 reasoning。缺字段、记录不完整、backfilling/collecting、存在缺失调用或金额未知时保留缺口。`complete` 只表示 BB 这份自报满足其已知字段与一致性条件，不证明所有真实请求都经过统一网关。

金额保留 `estimated_cost_micros` 与 `currency`，不当作提供方实扣；不混用 BB 的 USD 原始 `cost` 和 CNY 微元估价。

产物不使用远端 `shared_path/rel_path` 构造宿主路径，只用经过校验的 artifact ID。默认单文件 20 MiB、总计 100 MiB；核对字节数和哈希。snapshot 归档只保存 `.tar.gz`，不解包、不执行，避免路径穿越。采集前后检查项目版本、活动和产物清单；不一致则保留诊断文件但不发布稳定 manifest。

即使检查一致，仍标记为观察前后一致，不能冒充服务端原子快照。采集结果中的 `external_score` 为 null，评分与远端自报分离。

## 认证和错误

客户端固定 base URL、board 前缀及 Bearer 凭据；HTTPS 用于远端，明文 HTTP 仅允许 loopback。关闭环境代理继承、重定向和隐式重试，超时或 401/403/409/429/5xx 不切端点或模型。凭据使用 `SecretStr`，不放入 handle、intent、任务或结果。错误只含操作类型和状态码，不回显服务端正文、认证头或 transport 异常原文。

## 本地测试

```bash
uv run pytest -q tests/test_bb_contracts.py tests/test_bb_failures.py
```

覆盖两种模式、版本不匹配、等待人工映射、自报成功与执行状态分离、取消冲突、响应丢失、创建意图恢复、分页、记录缺口、归档不解包、哈希错误、采集期间变化、响应大小和凭据错误脱敏。测试通过不等于真实 BB 已接入。

进入真实联调前还需要：专用测试实例及明确版本、操作员凭据、公共资料上传与冻结目标映射、受控模型入口、允许的工具、费用/token 上限和真正的远端终止证据。当前 CLI 仍拒绝真实模型和 BB 系统配置。
