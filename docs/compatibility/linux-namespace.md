# Linux namespace 沙箱验证

日期：2026-11-17。**bubblewrap 专用 namespace 路径已实现并实测；Inspect Docker 后端仍未通过环境验收，两者分开记账。**

## 环境与选择

当前 WSL 的 Docker Engine/CLI 均为 20.10.20，仍低于锁定 Inspect 要求的 Engine >=24.0.6。没有升级 daemon、切换共享服务、拉取 dind 或以 privileged 模式绕过检查。

本机已有 `/usr/bin/bwrap` 0.11.1，非特权 user/network/PID namespace 能创建。因此实现 [独立 launcher](<../../src/agent_testbed/sandbox.py>)，复用原有门控 worker、SQLite、Inspect 与评分流程，而不新增调度器或常驻服务。此路径需要 Linux/WSL 和可用的用户 namespace；失败直接记录 infra_error，不回退成宿主进程执行。

## 启用

默认 [mock 配置](<../../experiments/smoke-mock.yaml>) 保留原先的受信任 process 模式，旧 M2 配置指纹保持兼容。启用 namespace 使用 [独立配置](<../../experiments/smoke-bwrap.yaml>)：

```bash
uv run agent-eval validate experiments/smoke-bwrap.yaml
uv run agent-eval run experiments/smoke-bwrap.yaml
```

唯一新增执行选项：

```yaml
execution:
  sandbox: bubblewrap
```

模型 profile 仍为空，真实模型请求和预算仍为零。改成 bubblewrap 会改变配置指纹，不能在恢复同一实验时静默切换隔离策略。

## 暴露给 worker 的边界

- 新建 user、PID、network、IPC、UTS 等 namespace，删除 capabilities，使用私有 `/proc`、`/dev`、`/tmp` 和空 `/etc`、`/run`。
- 只读绑定必要的系统执行/运行库目录、项目虚拟环境、Python runtime 和当前包源码；不绑定仓库根、宿主 home、配置、评分目录、SQLite 或 Docker socket。
- 仅当前 attempt 可写；公共输入与 request 文件额外只读覆盖。其他实验和 sibling attempt 不进入挂载视图。
- 环境清空后只设置显式白名单，不继承模型/操作员密钥、SSH agent、环境代理或宿主 PYTHONPATH。
- 使用实际 Python 可执行文件和显式 runtime 路径，兼容本机虚拟环境指向仓库外解释器的符号链接；不会为了运行而挂载整个宿主目录。
- 控制器仍在沙箱外评分和存储状态。worker 完成后 namespace 消失，当前 attempt 的交付仍在宿主目录，由控制器冻结、验 hash 并评分。

## 真实验证项目

[namespace 测试](<../../tests/test_bubblewrap.py>) 中的隔离用例必须显式开启，避免没有 namespace 的 CI 将环境错误当作通过：

```bash
TESTBED_BWRAP_PROBE=1 uv run pytest -q tests/test_bubblewrap.py
TESTBED_BWRAP_PROBE=1 uv run pytest -q
```

实测覆盖：

1. 沙箱内读取不到独立存放的合成隐藏答案 canary、宿主 PID、密码文件和 Docker socket。
2. 当前 attempt 的 symlink 指向宿主 canary 时不可读；未将真实业务数据放入探针。
3. 输入、request 和源码挂载不可写；输出可以写入并在 namespace 销毁后读取。
4. network/PID namespace 身份与宿主不同；沙箱内外网连接失败；父环境的凭据 canary 未进入 worker。
5. 两题 × 两 mock 经真实 Inspect 执行，结果为 2 passed / 2 failed，真实模型请求为 0，资源清理 confirmed。
6. 取消持久化后 worker 退出，控制器确认记录的进程组无活跃成员；不操作其他服务。
7. bwrap 不存在或启动失败时不执行宿主 mock，保留 infra_error 和清理状态。

调试中首次启动因虚拟环境的解释器 symlink 指向未挂载位置而失败，暴露了门控管道 BrokenPipe；已修复 runtime 映射和失败记录路径，并添加启动失败回归测试。失败实验不删除或并入成功结果。

## 本轮验证结果

- `TESTBED_BWRAP_PROBE=1 .venv/bin/pytest -q`：**98 passed，1 skipped**；唯一 skip 是 Docker。
- Ruff 格式/检查与 mypy 通过；HTTP 契约单独回归 **39 passed**。
- `uv build` 后在独立环境安装非 editable wheel，以 bubblewrap 运行四样本：2 passed / 2 failed，模型请求 0，全部清理 confirmed；重复 resume 未增加执行或改变结果。
- BB 源码证据的 16 个文件哈希与固定 commit 逐项一致；BB 工作区保持干净，没有调用真实 API。

## 尚未宣称的能力

本轮证明了所列挂载、凭据、网络、PID 与生命周期边界，不是对恶意程序、内核漏洞或全部 syscall 的安全认证。未实现 cgroup 内存/CPU/PID/磁盘配额，也未完成通用不可信 Agent 执行、互联网工具白名单或提供方模型代理隔离。

当前仍只允许受信任 mock；引入真实保密评分或不可信 Agent 前要补足配额、攻击面和专用环境审查。Docker 的销毁前导出、镜像 digest 和远程资源清理仍未验证；不把这次 namespace 成功记成 Docker 探针通过。
