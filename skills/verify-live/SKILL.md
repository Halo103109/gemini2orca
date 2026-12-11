---
name: verify-live
description: >-
  Local real-environment verification ONLY (本地真机验收 / 实机复测 / 浏览器与接口回归).
  Use when running the 3-stage local verification pipeline (offline tests -> live service
  health -> real browser/API verification) against a pulled feature branch or local change,
  before deciding whether to approve or reject. For full dispatch-to-sync automation, use orca-loop.
---

# Gemini2Orca：本地实机三段式验收流水线（verify-live）

本技能把本地 Antigravity 固定为**真实环境验收端（Verifier）**，确保每一个从远程 Orca 交回的改动都在真实服务、真实数据库与真实浏览器中验收通过后，才允许放行合入。

### 配套脚本入口（按需调用）

```powershell
$Handoff = "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\handoff-orca\scripts\orca_handoff.cmd"
$Sync    = "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\sync-mirror\scripts\sync_mirror.cmd"
```

---

## 1. 验收前准备

1. **拉取待验特性分支**（先记录当前 `git status --porcelain` 快照，确保工作区干净）：
   - **双远端脱敏模式**：`& $Sync pull -Branch <orca特性分支名> -Apply`（不动同步锚点）；
   - **单 GitHub 仓模式**：`git fetch origin <orca特性分支名>` 后应用增量补丁或检出临时分支试跑。
2. **对齐验收标准**：若项目使用 `docs/milestones/<版本>.md` 或 Issue 清单管理目标，先读取对应条目的客观验收条件。

---

## 2. 三段式实机验收流水线

### 阶段 A：静态与离线单测门禁
- 若项目提供统一离线门禁脚本（如 `.\scripts\verify.cmd`），优先运行快速门禁 + 改动模块定向单测（改动面大时跑全量）；
- 若无统一脚本，按项目技术栈执行类型检查/编译与对应测试套件（如 `pytest`、`npm test`、`go test`、`mvn test`）。
- 任一失败即判定未通过，无需继续进入真机阶段。

### 阶段 B：本地服务存活与基础探针
- 若项目提供实机探活脚本（如 `.\scripts\verify_live.cmd`），优先运行并核验全部检查通过；
- 否则直接核验本地后端健康接口、前端开发服务器以及数据库迁移状态（如 Alembic / Prisma / Flyway 是否在最新 head）均就绪；
- 若本地服务未启动，明确告知用户或按授权启动后再验，绝不假装通过。

### 阶段 C：聚焦目标的真机实测
- **UI / 页面 / 交互类目标**：
  - 使用 Antigravity 内置浏览器打开本地前端对应路由，按验收标准执行真实点击、切换、抽屉操作或视口 Resize；
  - 核验硬指标：**0 `pageerror`**、**0 `console.error`**、**0 异常 HTTP 4xx/5xx**、无布局挤压或裁切；
  - **体验注意**：验证后端上传/导入逻辑时，优先直接调本地后端 API 脚本测试，避免不必要地触发浏览器本地文件上传授权弹窗。
- **纯后端接口 / 规则 / 导入类目标**：
  - 直接向本地真实服务发请求验证业务逻辑、鉴权、隔离与数据库持久化，测试完毕清理临时数据。

---

## 3. 验收判定与安全清理

- **安全清理红线**：清理本地试跑改动时**严禁执行 `git clean -fdx`**（会误删 `.env` 或本地未追踪资产）；应先 `git checkout -- .`，再仅删除试跑补丁新增的未追踪文件。
- **全部通过**：
  1. 用 `& $Handoff approve -Session <id> -IssueNumber <N> -MessageFile "<脱敏验收证据路径>"` 放行合并与关单；
  2. 待 Orca 确认合入基准分支后，安全清理试跑工作区，双端模式走 `& $Sync pull -Apply` → 提交推 `origin` → `mark-synced`（单 GitHub 仓直接 `git pull`）。
- **发现问题**：
  1. 绝不放行合入、绝不勾选 `[x]`；
  2. 安全清理本地试跑改动，将严格脱敏的复测报告写入临时文件；
  3. 用 `& $Handoff reply -Session <id> -MessageFile "<脱敏复测报告路径>"` 打回同一 Orca 会话继续在原特性分支修复。
