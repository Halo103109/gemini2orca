---
name: orca-loop
description: >-
  Full end-to-end automated workflow orchestrator (跑完整流程 / 全自动闭环 / /orca-loop).
  Use ONLY when the user wants the complete loop from start to finish: sync baseline,
  dispatch a sanitized feature-branch task to remote Orca, wait with scheduled checks,
  pull the feature branch locally for real-environment verification, loop with sanitized
  feedback on failure, approve merge on pass, and align remotes. For single-step actions
  (doctor, status, dispatch-only, verify-only, sync-only), use handoff-orca, verify-live,
  or sync-mirror instead.
---

# Gemini2Orca 全流程自动协同（orca-loop）

本技能把 `handoff-orca`、`verify-live` 和 `sync-mirror` 串成完整的端到端闭环。适合用户希望把需求或 Bug 交给远程 Orca 开发，并由本地 Antigravity 自动盯完、本地实机复测、打回或放行合并并完成同步的场景。

> 如任务预计耗时较长，建议提示用户配合 Antigravity 的 `/goal` 模式，避免中途过早结束。

### 标准脚本入口

默认全局插件安装路径（若安装在项目 `.agents/plugins/gemini2orca/`，请将前半段替换为对应目录）：

```powershell
$Handoff = "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\handoff-orca\scripts\orca_handoff.cmd"
$Sync    = "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\sync-mirror\scripts\sync_mirror.cmd"
```

---

## 阶段 0：确认环境、仓库模式与代码基线

1. 在目标项目根目录运行体检：
   ```powershell
   & $Handoff doctor
   ```
   核对输出中的 **Repo Mode**：
   - **双远端脱敏模式**（`origin` 内部仓 + `github` 脱敏镜像仓）：后续试跑与最终同步使用 `$Sync`；
   - **单 GitHub 仓模式**（`origin` 本身即 GitHub 仓）：无需使用 `$Sync`，直接用标准 `git fetch origin <branch>` / `git pull` 即可。
2. 检查并发与代码基线：
   - 同一远程 Orca 环境建议**同时活跃任务不超过 2 个**，避免并发触发 API 限流；
   - 双远端模式下先跑 `& $Sync status`：若远端镜像有未拉取提交先 `pull` 对齐；若本地有依赖提交未推镜像，经用户授权后先 `push -Execute`。

---

## 阶段 1：定位问题与脱敏派单（只走特性分支）

1. 在本地定位问题或明确需求范围，整理 4 段脱敏工单（现象与复现步骤、相关文件、验收标准、边界提醒），写入临时 UTF-8 文件（如 `.git/orca-task.md` 或系统临时目录）。
2. 检查自主权红线：涉及新建/修改数据库表字段、放宽安全鉴权、大范围重构或可能含敏感信息时，**先向用户展示脱敏摘要并获确认后再派单**。
3. 先跑干跑校验脱敏通过，再正式派单：
   ```powershell
   & $Handoff dispatch -Title "<简明标题>" -BodyFile "<脱敏工单路径>" -DryRun
   & $Handoff dispatch -Title "<简明标题>" -BodyFile "<脱敏工单路径>"
   ```
   - 记录返回的 `orca_session_id`、特性分支名与 `Issue #N`（若有）；
   - 本机未登录 `gh` CLI 时可加 `-NoIssue` 跳过建 Issue。

---

## 阶段 2：定时跟踪等待远程 Orca 完成（防空转）

1. **严禁使用 shell `sleep` 阻塞或高频死循环轮询**。派单后调用 Antigravity 内置定时器（`schedule`，单次 120 秒）设置唤醒，然后结束本轮等待系统唤醒。
2. 每次唤醒后检查：
   ```powershell
   & $Handoff status
   & $Handoff read -Session <orca_session_id> -Limit 10
   ```
3. 根据状态流转：
   - **仍在正常推进**：继续设下一次 `schedule`（120～180 秒）；
   - **防空转上限**：如果**连续 5 次唤醒**会话均无任何新输出或陷入死循环/报错，停止继续定时，立刻向用户汇报当前状态与日志由人工决定；
   - **偶发中断（如 API 抖动）**：可用 `reply` 发送简短恢复指令继续；
   - **已完成离线单测并推送特性分支**：提取远端特性分支名，自动进入阶段 3。

---

## 阶段 3：拉取未合并特性分支到本地试跑

1. **试跑前先记录工作区快照**（`git status --porcelain`），确认工作区干净，记住已有未追踪文件（如本地 `.env` 或临时草稿），确保后续清理绝不误删。
2. 按仓库模式拉取特性分支到本地试跑：
   - **双远端脱敏模式**（不移动同步锚点）：
     ```powershell
     & $Sync pull -Branch <orca特性分支名> -Apply
     ```
   - **单 GitHub 仓模式**：执行 `git fetch origin <orca特性分支名>`，用 `git diff --binary HEAD..FETCH_HEAD | git apply --3way` 试跑，或直接检出临时分支试跑。

---

## 阶段 4：本地真实环境三段式验收

按 `verify-live` 技能执行本地验收（**先读 `gemini2orca.local.json` 的 `verify` 配置 → 再从项目 `AGENTS.md` / `scripts/` / `package.json` / `Makefile` 等自动探测 → 探测不到时直接询问用户确认命令与本地服务地址，绝不瞎猜**）：
1. **静态与离线单测**：执行确定好的离线门禁或对应模块单元测试；
2. **本地服务探活**：执行探活脚本或核验本地前后端与数据库服务已就绪；
3. **真机实测**：用内置浏览器或本地 API 脚本复测目标页面/接口，确认 0 `pageerror`、0 `console.error`、0 异常 HTTP 4xx/5xx，且结果完全符合验收标准。

---

## 阶段 5：验收判定（打回循环 或 放行合并）

### 安全清理试跑改动的红线
- **严禁执行 `git clean -fdx`**（会误删 `.env`、本地配置、虚拟环境或依赖缓存）！
- 正确清理方式：先 `git checkout -- .` 还原已追踪文件，再**仅删除**阶段 3 试跑补丁新增出来的那几个未追踪文件（对照阶段 3 试跑前的 `git status --porcelain` 快照）。

### 分流判定
- **未通过（发现问题）**：
  1. 按上方红线安全清理本地试跑改动，绝不放行合入、绝不勾选里程碑 `[x]`；
  2. 将严格脱敏的复测报告（现象、路由、状态码、报错、相关代码路径）写入临时 UTF-8 文件，用 `-MessageFile` 打回原会话（避免多行文本被终端转义破坏）：
     ```powershell
     & $Handoff reply -Session <orca_session_id> -MessageFile "<脱敏复测报告路径>"
     ```
  3. **打回上限保护**：若同一任务**连续打回 3 轮**仍未通过，暂停自动循环，把失败原因整理给用户决定是否调整方案或本地接手修复；否则**回到阶段 2** 继续定时跟踪。

- **全部通过**：
  1. 将脱敏验收证据写入临时文件（或简短文本），发送放行指令：
     ```powershell
     & $Handoff approve -Session <orca_session_id> -IssueNumber <N> -MessageFile "<脱敏验收证据路径>"
     ```
  2. 设置短定时唤醒（45～60 秒）并通过 `read` 确认 Orca 已合并至远端基准分支、清理远端特性分支并关闭 Issue（若远程未登录 `gh` 未能关单，本地用 `gh issue close` 补关）。

---

## 阶段 6：双端最终拉齐与交付汇报

1. 按上方红线安全清理本地试跑工作区；
2. 同步最新主开发分支：
   - **双远端脱敏模式**：运行 `& $Sync pull -Apply` 拉齐远端已合并的基准分支 → 跑快速离线检查确认无误 → 在用户授权提交/推送的前提下提交本地分支并推送内部 `origin` → 执行 `& $Sync mark-synced`（若本地追加了额外改动则执行 `& $Sync push -Execute`）；
   - **单 GitHub 仓模式**：直接执行 `git pull origin <基准分支>` 拉齐即可。
3. 用清晰自然语言输出最终 4 点交付摘要（改动文件清单、功能与逻辑概述、单测与真机验证证据、最终同步 commit SHA）。
