# ADR-005：namespace 隔离与 BB 黑盒原型的边界

- 日期：2026-11-17
- 状态：本地实现和无模型契约验证接受；真实服务与生产安全待验收

## 沙箱选择

保留 [ADR-004](<004-m2-local-worker-state.md>) 的门控 worker、单控制器和状态恢复。当前 Docker Engine 20.10.20 无法通过 Inspect Docker 前置；不升级或复用共享服务，也不使用 privileged dind。

本机非特权 bubblewrap 可用，增加显式 `execution.sandbox: bubblewrap`。只绑定只读运行时/源码和当前 attempt，使用独立 user/PID/network 等 namespace；输入和 request 只读。控制器在 namespace 外收集、冻结和评分。失败保持 infra_error，禁止降级成宿主执行。

默认 process 配置指纹保持原值，已有 M2 记录不会因为新增默认选项而无法恢复；切换为 bubblewrap 则改变配置身份。该决策验证有限的挂载和 namespace 边界，不替代 Docker 验收、cgroup 配额或恶意代码安全认证。实测见 [namespace 记录](<../compatibility/linux-namespace.md>)。

## BB 接入选择

按固定源码版本实现独立 HTTP 原型，先用合成 MockTransport 验证；不借用 BB 测试服务、生产凭据或业务数据。commander/concerto 共用客户端和数据契约，避免为不同模式维护两套协议。

核心仍只执行 mock，不将半完成的 BB 启动协议混入 runner。guided 草稿创建和真实执行分开：不自动发起目标讨论或确认；创建 API 无原生幂等键，使用本地持久 intent 保守阻止重复创建，响应未知时必须核对原项目。

状态成功是 BB 自报；外部评分为 null。活动静止不证明远端终止，cleanup 始终保持 unknown；用量是 BB 自报，估价与完整性单列，不宣称严格预算。产物只按 ID/大小/hash 下载，不使用远端宿主路径，不解包或执行归档。

原型目前尚缺公共材料上传、冻结目标映射、完整 start/reconnect、单 Agent 基线和真实实例端到端验收。具体 API 证据及限制见 [BB HTTP 契约](<../compatibility/bb-http.md>)，不把通过 fake 测试描述为 M3 已完成。
