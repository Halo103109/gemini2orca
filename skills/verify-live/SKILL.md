---
name: verify-live
description: >-
  Local real-environment verification ONLY (本地真机验收 / Diff 审查 / 实机复测 /
  浏览器与接口回归). Use when running diff review and the 3-stage local verification
  pipeline (offline tests -> live service health -> real browser/API verification)
  against a previewed feature branch or local change, before deciding whether to
  approve or reject. For full dispatch-to-sync automation, use orca-loop.
---

# Gemini2Orca：本地实机三段式验收流水线（verify-live）

本技能把本地 Antigravity 固定为**真实环境验收端（Verifier）**，确保每一个从远程 Orca 交回的改动都经过 Diff 审查、离线单测和本地真机实测后，才允许放行合入。

### 跨平台脚本入口（宿主机受信任 Python 3 + `-I`）

- **Windows**：`py -3 -I "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\scripts\{orca_handoff,sync_mirror}.py"`
- **macOS / Linux**：`python3 -I "$HOME/.gemini/config/plugins/gemini2orca/scripts/{orca_handoff,sync_mirror}.py"`

下文简写为 `<handoff>` 与 `<sync>`。

---

## 1. 事务式拉取预览与强制 Diff 审查（运行代码前必做）

1. **拉取未合并特性分支到本地预览**（单 GitHub 仓与双远端模式通用；默认在主工作区事务式应用以保留 `.env`、`node_modules` 与热重载服务，无状态仓库也可加 `--isolated-worktree`）：
   ```text
   <sync> preview --branch <orca特性分支名>
   <sync> preview --branch <orca特性分支名> --apply
   ```
   预览成功后记录 `VERIFIED_SHA` 与 `BASE_SHA`（同步锚点完全不动）。
2. **强制安全闸门：先审 Diff，再跑代码**：
   - 执行 `git diff --stat` 查看全部变更范围；
   - 重点人工/代理审查脚本标出 `[HIGH-RISK]` 的路径（`scripts/`、`Makefile`、`Dockerfile`、`package.json`、`pyproject.toml`、`Cargo.toml`、`go.mod`、`.github/workflows/`、数据库迁移文件等），确认没有可疑命令、非预期依赖安装或权限放宽后再执行本地测试。
3. **数据库与有状态副作用提醒**：
   - 若变更包含数据库迁移（如 `alembic/versions/`、`migrations/`、`prisma/migrations/`）或破坏性数据脚本，**执行前先告知用户并确认**是否允许作用于本地共享库或应先切换隔离测试库。

---

## 2. 三段式实机验收流水线

### 测试命令与服务地址探测顺序（绝不硬套其他项目路径）

1. **优先读取显式配置**：读取 `<git-common-dir>/gemini2orca.local.json`（或全局 `~/.gemini/config/gemini2orca.local.json`）中的 `verify` 字段（`offline_cmd`、`live_health_cmd`、`backend_url`、`frontend_url`）；
2. **其次从当前项目探测**：检查当前项目根目录的 `AGENTS.md`、`README.md`、`scripts/`、`package.json`、`Makefile`、`pyproject.toml`、`go.mod`、`pom.xml` 等；
3. **探测不到时直接询问用户**：停下来一次性向用户确认要跑哪条测试命令、本地服务地址是什么、是否需要浏览器实测；拿到答案后可询问是否顺手记入项目本地 `.git/gemini2orca.local.json` 的 `verify` 字段供后续复用。

### 阶段 A：静态检查与离线单测
- 执行确定好的离线测试/静态检查命令（改动面大时跑全量）；任一失败即判定未通过，无需进入真机阶段。

### 阶段 B：本地服务存活与基础探针
- 执行探活脚本或请求本地前后端健康接口，核验服务与依赖就绪；服务未启动时明确告知用户或按授权启动后再验，绝不假装通过。

### 阶段 C：聚焦目标的真机实测
- **UI / 页面 / 交互目标**：使用 Antigravity 内置浏览器打开本地前端路由，按验收标准执行真实交互，核验 **0 `pageerror`、0 `console.error`、0 异常 HTTP 4xx/5xx**、无布局裁切；验证后端上传/导入逻辑时优先直接调本地后端 API 脚本，避免反复触发浏览器文件上传授权弹窗。
- **纯后端接口 / 规则 / 导入目标**：直接向本地真实服务发请求验证业务逻辑、鉴权、隔离与持久化，测试完毕清理临时测试数据。

---

## 3. 验收判定与安全清理

- **清理红线**：清理本地试跑改动一律使用 `<sync> discard`（自动还原暂存区、已追踪文件并仅删除试跑新增的未追踪文件与空目录，绝不碰 `.env`），**严禁执行 `git clean -fdx`**。
- **全部通过**：
  1. 先用 `<handoff> approve --session <id> --from-preview --issue <N> --message-file "<脱敏验收证据路径>"` 发送 SHA 绑定放行指令；
  2. 待 Orca 确认合并后，先执行 `<sync> discard`，再拉齐主分支（双远端走 `<sync> pull --apply` → 提交推 `origin` → `<sync> mark-synced`；单仓直接 `git pull`）。
- **发现问题**：
  1. 绝不放行合入；
  2. 执行 `<sync> discard` 干净回滚本地试跑改动；
  3. 用 `<handoff> reply --session <id> --message-file "<脱敏复测报告路径>"` 打回同一 Orca 会话在原特性分支继续修复。
