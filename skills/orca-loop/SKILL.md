---
name: orca-loop
description: >-
  Full end-to-end automated workflow orchestrator (跑完整流程 / 全自动闭环 / /orca-loop).
  Use ONLY when the user wants the complete loop from start to finish: inspect baseline,
  dispatch a sanitized feature-branch task to remote Orca, monitor with bounded scheduled
  checks, preview & diff-review the feature branch locally, run real-environment verification,
  loop with sanitized feedback on failure, send SHA-bound approval on pass, discard preview,
  and align remotes. For single-step actions, use handoff-orca, verify-live, or sync-mirror.
---

# Gemini2Orca 全流程自动协同（orca-loop）

本技能把 `handoff-orca`、`verify-live` 和 `sync-mirror` 串成完整的端到端闭环。任务预计耗时较长时，建议提示用户配合 Antigravity 的 `/goal` 模式。

### 跨平台脚本入口（必须使用宿主机受信任 Python 3 + `-I`）

默认全局插件目录（如安装在项目 `.agents/plugins/gemini2orca/` 请替换前缀）：

- **Windows (PowerShell)**：
  ```powershell
  $Plugin = "$env:USERPROFILE\.gemini\config\plugins\gemini2orca"
  # 调用方式：py -3 -I "$Plugin\scripts\orca_handoff.py" <子命令> ...
  # 调用方式：py -3 -I "$Plugin\scripts\sync_mirror.py" <子命令> ...
  ```
- **macOS / Linux (Bash/Zsh)**：
  ```bash
  PLUGIN="$HOME/.gemini/config/plugins/gemini2orca"
  # 调用方式：python3 -I "$PLUGIN/scripts/orca_handoff.py" <子命令> ...
  # 调用方式：python3 -I "$PLUGIN/scripts/sync_mirror.py" <子命令> ...
  ```

下文示例统一简写为 `<handoff>` 与 `<sync>`。

---

## 阶段 0：确认环境、仓库模式与代码基线

1. 在目标项目根目录执行体检：
   ```text
   <handoff> doctor
   ```
   确认：受信任宿主机 Python、Orca Runtime、远程环境与唯一匹配的目标仓、Repo Mode（`dual_remote` 或 `single_github`）、以及 GitHub 仓库可见性（若是 `PUBLIC` 务必额外注意脱敏）。
2. 检查并发与代码基线：
   - 运行 `<handoff> status`，同一远程环境建议同时活跃任务 **不超过 2 个**；
   - 双远端模式下运行 `<sync> status`：
     - 若镜像分支尚未初始化，按需先运行 `<sync> init-mirror --execute`（或对齐后 `mark-synced`）；
     - 若远端镜像有未拉取提交，先 `<sync> pull --apply` 对齐；
     - 若本地有依赖提交未推镜像，经用户授权后先 `<sync> push --execute`。

---

## 阶段 1：定位问题与脱敏派单（只走特性分支）

1. 在本地明确问题或需求范围，整理 4 段脱敏工单（现象与复现步骤、相关文件、验收标准、边界提醒），写入临时 UTF-8 文件（避免命令行转义问题）。
2. **自主权边界**：涉及新建/修改数据库表字段、放宽安全鉴权、大范围重构或可能含敏感上下文时，**先向用户展示脱敏摘要并获确认后再派单**。
3. 先干跑过脱敏门禁，再正式派单（默认 `--surface chat`，如 Orca 回退为 terminal 会给出明确告警）：
   ```text
   <handoff> dispatch --title "<简明标题>" --body-file "<脱敏工单路径>" --dry-run
   <handoff> dispatch --title "<简明标题>" --body-file "<脱敏工单路径>"
   ```
   - 记录返回的 `orca_session_id`、特性分支名与 `Issue #N`（若有）；
   - 不需要建 GitHub Issue 或未登录 `gh` 时加 `--no-issue`。

---

## 阶段 2：有界定时跟踪远程 Orca（防空转）

1. **严禁使用 shell `sleep` 阻塞或高频死循环轮询**。派单后调用 Antigravity 内置 `schedule`（单次 120 秒）设置唤醒，然后结束本轮等待系统唤醒。
2. 每次唤醒后检查：
   ```text
   <handoff> status
   <handoff> read --session <orca_session_id> --limit 10
   ```
   > 注意：`read` 输出无状态时表示状态未知，**绝不能当作已完成**；必须确认远程代理明确汇报已完成离线单测并推送特性分支。
3. **防空转与总超时保护**：
   - 仍在正常推进：设下一次 `schedule`（120～180 秒）；
   - **连续 5 次唤醒无新进展** 或 **单任务累计等待超过 60 分钟** 或陷入报错死循环：使用 `manage_task` 取消任何残留定时任务，立即向用户汇报状态与日志由人工决定；
   - 偶发网络/API 中断：可用 `reply` 发简短指令恢复继续；
   - 确认已推送特性分支：记录特性分支名，进入阶段 3。

---

## 阶段 3：事务式拉取特性分支与强制 Diff 审查

无论**双远端模式**还是**单 GitHub 仓模式**，统一使用事务式 `preview`（默认保留本地 `.env`、`node_modules` 与热重载服务，且不移动同步锚点；若不依赖本地有状态环境也可加 `--isolated-worktree`）：

```text
<sync> preview --branch <orca特性分支名>
<sync> preview --branch <orca特性分支名> --apply
```

- 记录脚本输出的 `VERIFIED_SHA` 与 `BASE_SHA`（已自动保存在 `<git-dir>/gemini2orca-preview.json`）；
- **强制安全闸门（运行任何远程代码/测试前必做）**：检查 `git diff --stat` 与关键变更内容，尤其是脚本标注 `[HIGH-RISK]` 的路径（`scripts/`、`Makefile`、`Dockerfile`、`package.json`、`pyproject.toml`、`.github/workflows/`、数据库迁移等）；确认无恶意命令、无非预期依赖/权限修改后，再进入阶段 4。

---

## 阶段 4：本地真实环境三段式验收

严格按 `verify-live` 技能执行本地三段式验收（测试命令优先级：显式 `verify` 配置 → 项目文件自动探测 → 探测不到直接询问用户确认）：
1. **静态检查与离线单测**；
2. **本地服务探活**（若变更含数据库迁移，先向用户提示并确认是否执行迁移或使用隔离测试库）；
3. **聚焦目标的真机实测**（浏览器 / 接口回归：0 `pageerror`、0 `console.error`、0 异常 HTTP 4xx/5xx）。

---

## 阶段 5：验收判定（打回循环 或 SHA 绑定放行）

### 分流 A：未通过（发现问题）
1. 绝不放行合入；先安全撤销本地试跑改动：
   ```text
   <sync> discard
   ```
   （自动还原暂存区、已追踪文件并仅清理试跑新增的未追踪文件与空目录，绝不碰 `.env`，**严禁执行 `git clean -fdx`**。）
2. 将严格脱敏的复测报告写入临时 UTF-8 文件，打回原会话在原特性分支继续修复：
   ```text
   <handoff> reply --session <orca_session_id> --message-file "<脱敏复测报告路径>"
   ```
3. **打回上限保护**：连续打回 **3 轮** 仍未通过时，停止自动循环，向用户汇报失败原因由人工决策；否则回到阶段 2。

### 分流 B：全部通过（SHA 绑定放行）
1. 将脱敏验收证据写入临时 UTF-8 文件，使用 `--from-preview` 绑定精确 `VERIFIED_SHA` 发送放行指令（放行后再清理预览，确保 `--from-preview` 能读到精确 SHA）：
   ```text
   <handoff> approve --session <orca_session_id> --from-preview --issue <N> --message-file "<脱敏验收证据路径>"
   ```
   （如未关联 Issue 可省略 `--issue <N>`。）
2. 设置短定时唤醒（45～60 秒）并通过 `read` 确认 Orca 已核对 SHA、合入远端基准分支、清理远端特性分支并关闭 Issue（若远程未登录 `gh` 未能关单，本地用 `gh issue close` 补关）。

---

## 阶段 6：清理预览、拉齐分支与交付汇报（顺序不可颠倒）

1. **先撤销本地试跑事务**（确保工作区恢复干净且未污染后续拉取）：
   ```text
   <sync> discard
   ```
2. **再拉齐已合并的基准分支**：
   - **双远端脱敏模式**：
     ```text
     <sync> pull --apply
     ```
     跑快速离线检查确认无误 → 在用户授权提交/推送的前提下提交本地分支并推送内部 `origin` → 执行 `<sync> mark-synced`（仅把镜像锚点推进到本次拉取的 `pending_github_commit`，不会吞掉并发新提交；若本地追加了额外改动则再执行 `<sync> push --execute`）。
   - **单 GitHub 仓模式**：直接执行 `git pull origin <基准分支>` 拉齐。
3. 确认已取消所有残留的 `schedule` 定时任务，用清晰自然语言输出最终 4 点交付摘要（改动文件清单、功能与逻辑概述、单测与真机验证证据、最终同步 commit SHA）。
