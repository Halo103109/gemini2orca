# Gemini2Orca 本地 Verifier ↔ 远程 Orca 协作门禁规范

当用户在本地工作区（具备真实运行环境、数据库或浏览器）与远程 Orca 开发代理协同开发、测试或同步双端仓库时，按场景加载本插件提供的技能：
- **完整端到端流程**（派单 → 定时盯进度 → 拉特性分支本地真机复测 → 打回/放行合并 → 双端同步）：加载 `orca-loop` 技能（用户也可通过 `/orca-loop` 显式触发）；
- **单步协作操作**：按需加载 `handoff-orca`、`verify-live` 或 `sync-mirror`。

无论走完整流程还是单步操作，均必须严格遵守以下 4 步特性分支验收闭环：

1. **派单只走特性分支，严格脱敏**：
   - 派单前先调用本插件 `handoff-orca` 脚本（支持自动读取本机 Orca 客户端、Git 远端与 GitHub CLI 登录态，无需硬编码个人仓库或环境名）；
   - 发往远端 Issue / Orca 的所有描述、复测报告必须完全脱敏（严禁出现内网 IP、`.env` 键值、密钥/密文、内网仓库 URL、内部私有包名或真实业务库数据）；
   - 要求远程 Orca 开发完并跑通离线单测后，**只推送到自己的特性分支**，里程碑目标最高标为 `[~]`，**严禁提前合入目标主开发分支，也严禁提前关闭 Issue**。

2. **本地真机试跑（不动同步锚点）**：
   - 使用 `sync-mirror` 脚本的 `pull -Branch <orca特性分支名> -Apply` 将 Orca 未合入的特性分支拉回本地工作区；
   - 在本地真实环境执行项目离线门禁（如 `verify.cmd`）、实机探活（如 `verify_live.cmd`）以及真实浏览器 / 接口复测。

3. **明确打回或放行反馈给 Orca**：
   - **未通过**：清理本地试跑改动，绝不放行合入、绝不打 `[x]`，用 `orca_handoff.cmd reply` 发脱敏复测报告打回 Orca 在同一特性分支继续修复；
   - **全部通过**：用 `orca_handoff.cmd approve -Session <id> -IssueNumber <N> -Message "<脱敏证据>"` 通知 Orca 勾选 `[x]`、将特性分支合入远端基准分支、清理远端特性分支并关闭对应 Issue。

4. **双端最终拉齐**：
   - 待 Orca 确认合入远端基准分支后，本地清理试跑工作区，运行 `sync_mirror.cmd pull -Apply` 拉齐镜像基准分支；
   - 本地提交并推送内部主仓库后，执行 `sync_mirror.cmd mark-synced`（若本地追加了文档或代码改动，则执行 `sync_mirror.cmd push -Execute` 脱敏推送）。
