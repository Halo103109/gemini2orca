---
name: handoff-orca
description: >-
  Single-step remote Orca CLI operations ONLY (单步 Orca 交互：环境体检 doctor /
  单独派单 dispatch / 查状态 status / 读会话 read / 单独打回 reply / 单独放行 approve).
  Do NOT use this when the user asks for the full end-to-end automated dev/verify/sync
  loop — use orca-loop for that.
---

# Gemini2Orca：单步远程 Orca 派单与交互（handoff-orca）

本技能用于单独执行某一步 Orca 远程交互（体检、派单、查进度、读回复、打回或放行）。如需从派单到实机验收同步一次跑完，请改用 `orca-loop` 技能。

### 标准脚本入口

默认全局安装路径（若装在项目 `.agents/plugins/gemini2orca/`，请替换为对应目录；执行前切换到目标项目根目录，或传 `-RepoPath <项目目录>`）：

```powershell
$Handoff = "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\handoff-orca\scripts\orca_handoff.cmd"
```

> 脚本自动复用本机 Orca Desktop CLI（`orca.exe`）、Git 凭据与 `gh` CLI 密钥环登录态，自动识别仓库模式（双远端 / 单 GitHub 仓）、当前分支、镜像仓库 Slug、远程 Orca 环境与匹配目标仓。如需覆盖参数，可在 `~/.gemini/config/gemini2orca.local.json` 或 `<项目>/.git/gemini2orca.local.json` 中配置。

---

## 0. 环境与登录态体检（doctor）

```powershell
& $Handoff doctor
```

一键输出仓库路径、双远端/单仓模式、当前分支、镜像地址、本机 Orca 客户端可用性、自动匹配的远程环境与目标仓，以及 `gh` 登录状态。

---

## 1. 脱敏红线与自主权边界

1. **强制脱敏（绝不绕过）**：
   - 发往远端 Issue 与 Orca 的全部内容**禁止**包含：私网 IP（`10.*`、`172.16-31.*`、`192.168.*`）、`.env` 键值、私钥或加密密文、账号密码、私网 Git SSH 地址、私有 `.whl` 包名或真实业务数据；
   - 只写代码路径、脱敏后的现象与复现步骤、DOM/接口结构化表现、预期行为与单元测试验收条件。
2. **何时直接派单 vs 何时先向用户确认**：
   - **可直接派单**：本地测出明确的交互/样式/纯逻辑缺陷或单测问题，脱敏清晰且不改库表/不放宽鉴权；
   - **必须先展示脱敏摘要并等用户确认后再发**：可能含敏感上下文、涉及新建/修改数据库表字段、调整安全鉴权、方案变更或同时并发拉起多个远程任务（同一远程环境建议并发不超过 2 个）。

---

## 2. 常用单步命令

### 派单（只走特性分支）
先整理 4 段脱敏工单（现象与复现步骤、相关文件、验收标准、边界提醒）保存到临时 UTF-8 文件，干跑过脱敏门禁后再派单：

```powershell
& $Handoff dispatch -Title "<简明标题>" -BodyFile "<脱敏工单路径>" -DryRun
& $Handoff dispatch -Title "<简明标题>" -BodyFile "<脱敏工单路径>"
```
- 本机未登录 `gh` CLI 或不需建 Issue：加 `-NoIssue`；
- 只建 Issue 暂不启动远程代理：加 `-IssueOnly`。

### 查进度与读回复
```powershell
& $Handoff status
& $Handoff read -Session orca_session_id:<uuid> -Limit 10
```

### 打回重修（支持长文本 `-MessageFile`）
复测不通过时，绝不放行合并；简短反馈可用 `-Message`，多行/带代码块的复测报告优先用 `-MessageFile` 避免 Windows 终端转义问题：

```powershell
& $Handoff reply -Session orca_session_id:<uuid> -Message "<简短脱敏反馈>"
& $Handoff reply -Session orca_session_id:<uuid> -MessageFile "<脱敏复测报告路径>"
```

### 放行合并与关单（支持 `-MessageFile`）
本地实机验收全部通过后，回发放行指令让 Orca 合并特性分支至基准分支、清理远端特性分支并关闭 Issue：

```powershell
& $Handoff approve -Session orca_session_id:<uuid> -IssueNumber <N> -Message "<简短脱敏验收证据>"
& $Handoff approve -Session orca_session_id:<uuid> -IssueNumber <N> -MessageFile "<脱敏验收证据路径>"
```
