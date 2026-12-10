---
name: sync-mirror
description: >-
  Use whenever syncing, pulling, previewing a remote Orca feature branch, or
  pushing sanitized code between an internal primary Git remote (origin) and a
  sanitized mirror remote (e.g. github) used by remote Orca agents. Prevents
  leaking .env, internal wheels, and secret directories.
---

# Gemini2Orca：双端仓库脱敏双向同步（sync-mirror）

本技能由 `gemini2orca` 插件提供。配套脚本位于本技能同级目录的 `scripts\sync_mirror.cmd`（包装 `scripts\sync_mirror.ps1`）。

> **零配置自动识别**：在目标业务仓库目录中执行（或传 `-RepoPath <项目目录>`），脚本会自动读取当前 Git 分支、镜像远端（优先 `github` 或指向 `github.com` 的远端）、已有同步锚点（`.git/github-sync-state.json`）以及项目 `.venv` 中的 Python，直接复用本机 Git 凭据登录态。

---

## 硬性安全红线（严禁违反）

1. **禁止直接将含敏感历史的内部主分支直推到外部镜像远端**，也禁止强推覆盖远端历史；所有外推均通过脚本的隔离临时 worktree 过滤敏感路径后提交推送。
2. **禁止删除或覆盖**本地 `.env`、`backend/wheels/`、`data/`、`*.whl`、`*.pem`、`*.key` 等受保护文件。
3. **禁止在未获用户确认前自动 `git commit` 或推送至正式远端**（除非用户已明确授权完整闭环）。

---

## 工作流 A0：拉取 Orca 未合入的特性分支到本地试跑（不动同步锚点）

在本地 Verifier 复测远程 Orca 尚未合入基准分支的改动时使用：

```powershell
# 1. 干跑预览差异、迁移与路由变更
& "<本技能目录>\scripts\sync_mirror.cmd" pull -Branch <orca特性分支名>

# 2. 将差异应用到本地工作区试跑（不动 .git/github-sync-state.json 锚点）
& "<本技能目录>\scripts\sync_mirror.cmd" pull -Branch <orca特性分支名> -Apply
```

- 复测未通过：清理本地试跑改动，用 `handoff-orca` 打回 Orca 在原特性分支继续修；
- 复测全部通过：用 `handoff-orca` 的 `approve` 放行合入并关单，待 Orca 确认合入后清理试跑改动，再走下方 **工作流 A** 正式拉齐。

---

## 工作流 A：从脱敏镜像基准分支拉取回本地

```powershell
# 1. 查看双端状态与拉取预览
& "<本技能目录>\scripts\sync_mirror.cmd" status
& "<本技能目录>\scripts\sync_mirror.cmd" pull

# 2. 增量应用到本地当前分支
& "<本技能目录>\scripts\sync_mirror.cmd" pull -Apply
```

- 如有 3-way 冲突，解决冲突并跑通本地自检；
- 如改动涉及 Alembic 迁移、Prompt 清单哈希或接口路由鉴权，务必跑项目离线门禁复核；
- 提交本地分支并推送内部 `origin` 后，锁定最新同步锚点：
  ```powershell
  & "<本技能目录>\scripts\sync_mirror.cmd" mark-synced
  ```

---

## 工作流 B：将本地分支脱敏推送至镜像远端

```powershell
# 1. 先检查状态并干跑预览（确认无未拉取远端提交，且敏感路径均标为 [BLOCKED]）
& "<本技能目录>\scripts\sync_mirror.cmd" status
& "<本技能目录>\scripts\sync_mirror.cmd" push

# 2. 正式执行隔离 worktree 脱敏同步并推送
& "<本技能目录>\scripts\sync_mirror.cmd" push -Execute -Message "sync: <简明摘要>"
```

- 推送完成后，远程 Orca 环境即可直接 `git pull` 获取最新脱敏基线。
