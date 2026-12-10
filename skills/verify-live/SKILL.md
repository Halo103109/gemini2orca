---
name: verify-live
description: >-
  Local real-environment Verifier workflow for verifying milestone goals [Gx.y],
  re-testing fixes pulled back from remote Orca feature branches on live local
  backend/frontend/DB/browser services, and deciding whether to approve [x] or
  reject with sanitized feedback.
---

# Gemini2Orca：本地实机 Verifier 三段式验收流水线（verify-live）

本技能由 `gemini2orca` 插件提供，把本地 Antigravity 固定为**真实环境验收端（Verifier）**，确保每一个从远程 Orca 交回的 `[~]` 改动都在真实服务、真实数据库与真实浏览器中验收通过后，才允许放行合入并勾选 `[x]`。

---

## 1. 验收前准备

1. 若待验收改动来自远程 Orca 未合入的特性分支，先调用 `sync-mirror` 拉回本地工作区试跑（**不动同步锚点**）：
   ```powershell
   & "<sync-mirror技能目录>\scripts\sync_mirror.cmd" pull -Branch <orca特性分支名> -Apply
   ```
2. 若任务关联了项目 `docs/milestones/<版本>.md` 中的 `[Gx.y]`，先读取其客观验收标准。

---

## 2. 三段式实机验收流水线

### 阶段 A：静态与离线单测门禁
- 运行项目离线门禁脚本（如 `.\scripts\verify.cmd -Quick` + 本次改动模块定向单测；改动面大时跑全量 `.\scripts\verify.cmd`）。
- 任一失败即判定未通过，无需继续进入真机阶段。

### 阶段 B：本地服务存活与基础探针
- 运行项目实机探活脚本（如 `.\scripts\verify_live.cmd`），核验本地后端、前端与数据库迁移版本（如 Alembic `current == head`）全部就绪。
- 若本地服务未启动，明确告知用户或按授权拉起后再验，绝不假装通过。

### 阶段 C：聚焦目标的真机实测
- **UI / 页面 / 画布类目标**：
  - 调用 Antigravity 内置浏览器打开本地前端对应路由，按验收标准执行真实点击、切换、抽屉交互或视口 Resize；
  - 核验硬指标：**0 `pageerror`**、**0 `console.error`**、**0 异常 HTTP 4xx/5xx**、无布局挤压裁切、画布全节点可见；
  - **体验注意**：测试上传/导入类后端接口时，优先用本地 API 脚本实测，避免无必要地触发浏览器本地文件上传授权弹窗。
- **纯后端接口 / 规则 / 导入类目标**：
  - 直接向本地后端发真实请求验证业务行为、鉴权与项目隔离，测毕清理临时测试数据。

---

## 3. 验收判定与联动收尾

- **全部通过**：
  1. 用 `handoff-orca` 回发放行指令（由 Orca 勾选 `[x]`、合入基准分支、清理远端特性分支并关单）：
     ```powershell
     & "<handoff-orca技能目录>\scripts\orca_handoff.cmd" approve -Session orca_session_id:<uuid> -IssueNumber <N> -Message "<脱敏验收证据>"
     ```
  2. 待 Orca 确认合入后，清理本地试跑工作区，运行 `sync_mirror.cmd pull -Apply` 拉齐基准分支，提交并推送内部 `origin`，再执行 `sync_mirror.cmd mark-synced`（或有额外本地文档更新时执行 `push -Execute`）。
- **发现问题**：
  1. 绝不勾选 `[x]`、绝不放行合入；
  2. 清理本地试跑改动，整理严格脱敏的复测报告（现象、路由、状态码、DOM/控制台报错、涉及代码路径）；
  3. 用 `handoff-orca` 的 `reply` 发回同一 Orca 会话继续在特性分支修复。
