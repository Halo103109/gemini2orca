---
name: orca-loop
description: >-
  End-to-end automated workflow orchestrator for Gemini2Orca: syncs baseline,
  dispatches a sanitized feature-branch task to remote Orca, tracks progress
  until Orca finishes, pulls the feature branch locally for real-environment
  verification, loops with sanitized feedback if issues remain, approves merge
  and issue closure on pass, and finally aligns both remotes. Trigger whenever
  the user asks to run the full local-to-Orca dev/verify/sync loop (or via /orca-loop).
---

# Gemini2Orca 全流程自动协同（orca-loop）

本技能把 `handoff-orca`、`verify-live` 和 `sync-mirror` 串成一条完整的端到端流水线。当用户希望把一个需求或问题交给远程 Orca 开发，并由本地 Antigravity 自动盯完、复测、放行并同步双端时，按以下 6 个阶段依次推进。

> 如任务预计耗时较长，可建议用户在 Antigravity 中配合 `/goal` 模式，避免中途过早结束会话。

---

## 阶段 0：确认环境与代码基线

1. 若本轮对话尚未确认环境就绪，先在目标项目根目录运行一次 `handoff-orca` 提供的 `orca_handoff.cmd doctor`，确认本机 Orca 客户端、远程环境、目标仓库与当前分支均已识别。
2. 运行 `sync-mirror` 的 `sync_mirror.cmd status` 检查双端是否对齐：
   - 若远端镜像有未拉取提交，先 `pull` 对齐；
   - 若本地有影响本次任务的新提交尚未推到镜像，经用户授权后先 `push -Execute` 脱敏同步基线。

---

## 阶段 1：定位问题与脱敏派单（只走特性分支）

1. 按 `handoff-orca` 技能在本地定位问题或明确需求范围，整理 4 段脱敏工单（现象与复现步骤、相关文件、验收标准、边界提醒）。
2. 检查自主权红线：涉及新建/修改数据库表字段、放宽鉴权或可能含敏感信息时，先向用户展示脱敏摘要并获确认后再发。
3. 先跑 `orca_handoff.cmd dispatch ... -DryRun` 确认脱敏门禁通过，再正式执行 `dispatch`：
   - 记录返回的 `orca_session_id`、特性分支名与 `Issue #N`（若有）；
   - 明确要求 Orca 只推送到特性分支、最高标 `[~]`，严禁提前合入基准分支或提前关闭 Issue。

---

## 阶段 2：自动跟踪等待远程 Orca 完成

1. **禁止使用 shell `sleep` 死等或高频轮询**。派单后使用 Antigravity 内置定时器（`schedule`，建议单次 120 秒）设置唤醒提醒，然后结束本轮等待系统唤醒。
2. 每次唤醒后执行：
   - `orca_handoff.cmd status` 查看远程 worktree 状态；
   - `orca_handoff.cmd read -Session <orca_session_id> -Limit 10` 查看远程代理最新回复。
3. 根据状态决定下一步：
   - **仍在开发中**：继续设置下一次定时唤醒（如 120～180 秒）；
   - **遇到阻塞或报错**：如是偶发中断可直接 `reply` 提醒继续，若需人工决策则立即暂停并汇报用户；
   - **已完成离线单测并推送特性分支**：提取远端特性分支名，自动进入阶段 3。

---

## 阶段 3：拉取未合并特性分支到本地试跑

使用 `sync-mirror` 将远程特性分支的增量补丁拉回本地工作区试跑（**不移动同步锚点**）：

```powershell
& "<sync-mirror技能目录>\scripts\sync_mirror.cmd" pull -Branch <orca特性分支名> -Apply
```

---

## 阶段 4：本地真实环境三段式验收

按 `verify-live` 技能依次完成本地验收：
1. **离线门禁**：跑项目离线检查与定向/全量单测（如 `verify.cmd`）；
2. **本地探活**：跑 `verify_live.cmd` 核验本地前后端服务与数据库迁移状态；
3. **真机实测**：用内置浏览器或本地 API 脚本复测目标页面/接口，确认 0 `pageerror`、0 `console.error`、0 异常 4xx/5xx、UI 与业务结果完全符合验收标准。

---

## 阶段 5：验收判定（打回循环 或 放行合并）

- **未通过（发现问题）**：
  1. 清理本地试跑改动（恢复干净工作区），绝不放行合入、绝不打 `[x]`；
  2. 整理严格脱敏的复测报告（现象、路由、状态码、报错、相关代码文件）；
  3. 执行 `orca_handoff.cmd reply -Session <id> -Message "<脱敏反馈>"` 打回原会话继续在同一特性分支修复；
  4. **回到阶段 2** 定时等待下一轮修复，直到本地复测全部通过。

- **全部通过**：
  1. 执行 `orca_handoff.cmd approve -Session <id> -IssueNumber <N> -Message "<脱敏验收证据>"`，通知 Orca 勾选 `[x]`、合并特性分支至远端基准分支、清理远端特性分支并关闭 Issue；
  2. 设置短定时唤醒（如 45～60 秒）并通过 `read` 确认 Orca 已完成合并与关单（若远程未登录 `gh` 导致关单失败，本地代为关闭）。

---

## 阶段 6：双端最终拉齐与交付汇报

1. 清理本地试跑工作区，运行 `sync_mirror.cmd pull -Apply` 拉齐远端已合并的基准分支；
2. 跑一次快速门禁确认无误，在获得用户提交/推送授权的前提下（或用户已在一开始明确授权完整闭环）：
   - 提交本地开发分支并推送内部主远端 `origin`；
   - 执行 `sync_mirror.cmd mark-synced` 锁定双端同步锚点（若本地追加了额外文档或代码改动，则执行 `sync_mirror.cmd push -Execute`）；
3. 用清晰自然语言输出最终交付摘要（改动文件、功能概述、实机验证证据、双端同步 commit SHA）。
