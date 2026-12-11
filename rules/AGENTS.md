# Gemini2Orca 本地 Verifier ↔ 远程 Orca 协作门禁规范

当本地工作区（具备真实运行环境、数据库或浏览器）与远程 Orca 开发代理协同工作时，按任务粒度精准选用技能：
- **完整端到端闭环**（体检 → 脱敏派单 → 定时盯进度 → 事务预览与 Diff 审查 → 本地实机复测 → 打回或 SHA 绑定放行 → 清理与拉齐）：使用 `orca-loop`（或 `/orca-loop`）；
- **单步操作**：按需单独使用 `handoff-orca`（体检/派单/读会话/打回/放行）、`verify-live`（Diff 审查与三段式实机验收）或 `sync-mirror`（特性分支 `preview`/`discard` 与双远端脱敏同步）。

## 不可违反的核心安全与流程红线

1. **必须使用宿主机受信任的 Python 3 执行内置脚本**：Windows 用 `py -3 -I <plugin>/scripts/<name>.py`，macOS/Linux 用 `python3 -I <plugin>/scripts/<name>.py`；严禁使用目标仓库内的 `.venv` Python 运行桥接脚本。
2. **只走特性分支且严格脱敏**：派单前必须过脚本脱敏校验，严禁泄露私网 IP、密钥/Token、私钥、`.env`、私网 SSH 地址或真实业务数据；要求远程 Orca 仅推送特性分支，严禁提前合并基准分支或提前关闭 Issue（同一环境建议并发 ≤ 2）。
3. **运行远程代码前必做 Diff 审查，预览清理必走 `discard`**：无论单仓还是双远端模式，统一使用 `sync_mirror.py preview --branch <feat> --apply` 拉取试跑并在运行任何测试前审查变更 Diff（重点审查构建脚本、依赖配置、CI、数据库迁移等高危路径）；清理一律走 `sync_mirror.py discard`，**严禁执行 `git clean -fdx`**。
4. **放行必须绑定已验收 SHA 与实测证据**：未通过绝不放行（最多连续打回 3 轮，超限交由用户决定）；通过时必须使用 `orca_handoff.py approve --from-preview`（或显式 `--verified-sha`）并附非空脱敏验收证据。
5. **先清理预览、再拉齐主分支**：待 Orca 合并后，先 `sync_mirror.py discard`，再双远端 `pull --apply` → 提交推内部 `origin` → `mark-synced`（单仓直接 `git pull`）；严禁将含敏感历史的内部主分支直推或强推到外部镜像。
