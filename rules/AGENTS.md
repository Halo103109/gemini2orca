# Gemini2Orca 本地 Verifier ↔ 远程 Orca 协作门禁规范

当用户在本地工作区（具备真实运行环境、数据库或浏览器）与远程 Orca 开发代理协同开发、测试或同步仓库时，按任务粒度精准选用本插件技能：
- **完整端到端流程**（检查基线 → 脱敏派单 → 定时盯进度 → 拉特性分支本地真机复测 → 打回/放行合并 → 最终同步）：加载 `orca-loop` 技能（或由 `/orca-loop` 显式触发）；
- **单步协作操作**：按需单独加载 `handoff-orca`（体检/派单/读会话/打回/放行）、`verify-live`（本地三段式实机验收）或 `sync-mirror`（仅双远端脱敏模式需要）。

无论走完整流程还是单步操作，均必须遵守以下 4 步特性分支验收闭环：

1. **派单只走特性分支，严格脱敏**：
   - 使用插件内置脚本 `$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\handoff-orca\scripts\orca_handoff.cmd`（自动复用本机 Orca 客户端、Git 远端与 GitHub CLI 登录态，自动识别双远端脱敏模式或单 GitHub 仓模式）；
   - 发往远端 Issue / Orca 的全部内容必须严格脱敏（严禁出现私网 IP、`.env` 键值、私钥/密文、私网 Git SSH 地址、私有包名或真实业务数据）；多行复测报告与验收证据优先使用 `-BodyFile` / `-MessageFile` 传参；
   - 要求远程 Orca 完成离线单测后**只推送到自己的特性分支**（若项目使用里程碑文档，最高标为 `[~]`），**严禁提前合入基准分支，也严禁提前关闭 Issue**；同一远程环境建议并发不超过 2 个活跃任务。

2. **本地真机试跑（不动同步锚点，安全清理）**：
   - 双远端模式使用 `sync_mirror.cmd pull -Branch <orca特性分支名> -Apply` 拉回本地工作区试跑；单 GitHub 仓模式直接 `git fetch origin <branch>` 试跑；
   - 试跑前记录 `git status --porcelain`，清理试跑改动时**严禁使用 `git clean -fdx`**（防误删 `.env` 或本地资产）；
   - 在本地真实环境依次执行离线单测/静态检查、本地服务探活以及真实浏览器 / 接口复测。

3. **明确打回或放行反馈给 Orca**：
   - **未通过**：安全清理本地试跑改动，绝不放行合入、绝不勾选 `[x]`，用 `orca_handoff.cmd reply -MessageFile` 发脱敏复测报告打回原特性分支修复（连续打回超过 3 轮仍未过则暂停请用户介入）；
   - **全部通过**：用 `orca_handoff.cmd approve -Session <id> -IssueNumber <N> -MessageFile "<脱敏证据文件>"` 通知 Orca 合入远端基准分支、清理远端特性分支并关闭对应 Issue。

4. **最终拉齐**：
   - 待 Orca 确认合入远端基准分支后，安全清理本地试跑工作区；
   - 双远端模式运行 `sync_mirror.cmd pull -Apply` 拉齐镜像基准分支，提交并推送内部 `origin` 后执行 `sync_mirror.cmd mark-synced`（若本地追加了改动则执行 `sync_mirror.cmd push -Execute`）；单 GitHub 仓模式直接 `git pull` 拉齐。
