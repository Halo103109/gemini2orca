---
name: handoff-orca
description: >-
  Use whenever dispatching sanitized bug fixes or feature tasks from a local
  Antigravity Verifier workspace to a remote Orca agent (worktree + optional
  GitHub Issue), checking remote Orca progress, sending re-test feedback, or
  sending verification approval to merge a feature branch and close an issue.
---

# Gemini2Orca：本地真机 Verifier ↔ 远程 Orca 派单与反馈闭环

本技能由 `gemini2orca` 插件提供。配套脚本位于本技能同级目录的 `scripts\orca_handoff.cmd`（包装 `scripts\orca_handoff.ps1`）。

> **脚本调用方式**：执行前先切换到目标业务仓库目录（或传 `-RepoPath <项目目录>`），再调用本技能目录下的 `scripts\orca_handoff.cmd`。
> 脚本会**自动继承本机登录态与上下文**：
> - 自动复用本机已登录的 Orca 客户端 CLI（`orca.exe`），自动探测已配对的远程环境与匹配仓库；
> - 自动复用本机 Git 与 `gh` CLI 系统密钥环登录态，从当前仓库的 `git remote -v` 和当前分支推断镜像仓与基准分支；
> - 如需覆盖默认值，可在 `~/.gemini/config/gemini2orca.local.json` 或 `<项目>/.git/gemini2orca.local.json` 中配置。

---

## 0. 首次使用 / 排查环境（一键体检）

```powershell
& "<本技能目录>\scripts\orca_handoff.cmd" doctor
```

体检会一次性输出当前仓库、自动识别的分支与镜像仓、Orca 客户端登录态、自动匹配的远程 Orca 环境与仓库名，以及 `gh` CLI 登录状态。

---

## 1. 派单前脱敏红线与自主权边界

1. **强制脱敏（绝不绕过）**：
   - 发往远端 Issue 与 Orca 的全部内容**禁止**包含：内网 IP（`172.16-31.*`、`10.*`、`192.168.*`）、`.env` 键值、私钥或加密密文、账号密码、私网 Git SSH 地址、私有包文件名或真实业务数据；
   - 只写代码路径、脱敏后的现象与复现步骤、DOM/接口结构化表现、预期行为与单元测试验收条件。
2. **何时直接派单 vs 何时先向用户确认**：
   - **可直接派单**：本地测出明确的前端交互/画布/样式缺陷、纯逻辑 Bug 或单测问题，脱敏清晰且不涉及改库表/放宽鉴权/大重构；
   - **必须先展示脱敏摘要并等用户确认后再发**：上下文可能沾到内部敏感信息、涉及新建表或改字段、修改安全鉴权、方案变更或批量拉起多个并发远程代理。

---

## 2. 标准 4 步协作闭环

### 步骤 A：本地定位与撰写脱敏工单
在本地真实环境定位问题后，将脱敏工单写成 4 段：
1. **现象与复现步骤**（页面路由/操作路径 + 实测 vs 预期）；
2. **疑似相关文件**（结合项目 `AGENTS.md` 地图精确指出前后端文件）；
3. **验收标准**（需要补齐的单测 + 本地复测重点）；
4. **边界提醒**（如禁止私自改表、禁止提前合入基准分支或提前关闭 Issue）。

### 步骤 B：确认代码基线并派单（只走特性分支）
1. 先用 `sync-mirror` 检查本地与镜像基准分支是否已同步；若有影响修复的本地提交未同步，先完成脱敏推送。
2. 派单前建议先做一次干跑验证脱敏通过：
   ```powershell
   & "<本技能目录>\scripts\orca_handoff.cmd" dispatch -Title "<简明标题>" -BodyFile "<脱敏工单路径>" -DryRun
   ```
3. 正式派单（创建 Issue 并在远程 Orca 拉起隔离特性分支 worktree）：
   ```powershell
   & "<本技能目录>\scripts\orca_handoff.cmd" dispatch -Title "<简明标题>" -BodyFile "<脱敏工单路径>"
   ```
   - 若本机未登录 `gh` CLI，可加 `-NoIssue` 直接派给 Orca worktree（跳过建 Issue）；
   - 若只想先建 Issue 看板不立即拉起代理，可加 `-IssueOnly`。

### 步骤 C：查看远程进度与会话
- 查看远程 worktree 与待处理 Issue：
  ```powershell
  & "<本技能目录>\scripts\orca_handoff.cmd" status
  ```
- 读取指定远程代理会话最新回复：
  ```powershell
  & "<本技能目录>\scripts\orca_handoff.cmd" read -Session orca_session_id:<uuid> -Limit 10
  ```

### 步骤 D：特性分支验收门禁（真机复测 → 打回或放行 → 双端拉齐）
1. Orca 完成离线单测并推送到自己的特性分支后，先通过 `sync-mirror` 拉回本地工作区试跑（**不动同步锚点**）：
   ```powershell
   & "<sync-mirror技能目录>\scripts\sync_mirror.cmd" pull -Branch <orca特性分支名> -Apply
   ```
2. 按 `verify-live` 技能在本地真实环境跑离线门禁与真机复测：
   - **未通过**：清理本地试跑改动，绝不放行合入、绝不打 `[x]`，发送脱敏复测反馈打回同一 Orca 会话继续修：
     ```powershell
     & "<本技能目录>\scripts\orca_handoff.cmd" reply -Session orca_session_id:<uuid> -Message "<脱敏复测反馈>"
     ```
   - **全部通过**：回发验收通过指令，由 Orca 勾选 `[x]`、将特性分支合入远端基准分支、清理远端特性分支并关闭对应 Issue：
     ```powershell
     & "<本技能目录>\scripts\orca_handoff.cmd" approve -Session orca_session_id:<uuid> -IssueNumber <N> -Message "<脱敏验收证据>"
     ```
3. 待 Orca 确认合入后，本地清理试跑工作区，运行 `sync_mirror.cmd pull -Apply` 拉齐基准分支，提交并推送内部主仓，最后执行 `sync_mirror.cmd mark-synced`（若本地追加了额外改动则走 `push -Execute`）。
