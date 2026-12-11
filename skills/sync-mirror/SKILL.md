---
name: sync-mirror
description: >-
  Dual-remote sanitized Git sync & feature-branch preview ONLY (双端脱敏同步：
  查看同步状态 status / 拉取特性分支试跑 pull -Branch / 增量拉齐 pull / 脱敏推送 push /
  锁定同步锚点 mark-synced). Only needed for dual-remote repos (internal origin +
  external mirror). For full end-to-end dev/verify/sync automation, use orca-loop.
---

# Gemini2Orca：双端仓库脱敏双向同步（sync-mirror）

本技能用于管理**内部主远端（`origin`）↔ 外部脱敏镜像远端（如 `github`）**之间的安全增量同步，以及未合并特性分支的本地试跑。

> **单 GitHub 仓模式提示**：如果当前项目本身只有一个指向 GitHub 的 `origin` 远端（不存在独立内部仓），不需要使用本脚本，直接运行标准 `git fetch` / `git pull` / `git push` 即可。

### 标准脚本入口

默认全局安装路径（若装在项目 `.agents/plugins/gemini2orca/`，请替换为对应目录；执行前切换到目标项目根目录，或传 `-RepoPath <项目目录>`）：

```powershell
$Sync = "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\sync-mirror\scripts\sync_mirror.cmd"
```

> 脚本自动读取当前 Git 分支、镜像远端、已有同步锚点（`.git/github-sync-state.json`）与项目 `.venv` 中的 Python，并自动合并 `~/.gemini/config/gemini2orca.local.json` 与 `<项目>/.git/gemini2orca.local.json` 中的 `extra_blocked_paths`。

---

## 硬性安全红线（严禁违反）

1. **禁止直接将含敏感历史的内部主分支直推或强推到外部镜像远端**；所有外推均通过脚本的独立临时 `git worktree` 过滤敏感路径并经全树路径复查后再提交推送。
2. **禁止删除或覆盖**本地受保护文件（`.env*`、`backend/wheels/`、`data/secrets/`、`secrets/`、`*.whl`、`*.pem`、`*.key` 及 `extra_blocked_paths` 中的路径）。
3. **禁止在未获用户确认前自动 `git commit` 或推送至正式远端**（除非用户已明确授权完整闭环）。

---

## 工作流 A0：拉取 Orca 未合入的特性分支到本地试跑（不动同步锚点）

1. 先记录 `git status --porcelain` 确认工作区干净，再预览并应用增量补丁：
   ```powershell
   & $Sync pull -Branch <orca特性分支名>
   & $Sync pull -Branch <orca特性分支名> -Apply
   ```
2. 验收结束后按安全方式清理试跑改动（`git checkout -- .` + 仅删除试跑新增的未追踪文件，**严禁 `git clean -fdx`**）：
   - **未通过**：用 `handoff-orca` 的 `reply -MessageFile` 打回原特性分支继续修；
   - **全部通过**：用 `handoff-orca` 的 `approve` 放行合并，待 Orca 确认合入后再走下方 **工作流 A** 正式拉齐。

---

## 工作流 A：从脱敏镜像基准分支拉取回本地

```powershell
& $Sync status
& $Sync pull
& $Sync pull -Apply
```

- 如有 3-way 冲突，解决冲突并跑通项目离线检查与单测（涉及数据库迁移、Prompt 清单或接口鉴权变更时重点复核）；
- 提交本地分支并推送内部 `origin` 后，锁定最新同步锚点：
  ```powershell
  & $Sync mark-synced
  ```
- 若切换了新的开发分支、遇到锚点分支不一致提示，按提示切回原分支或显式重设新分支锚点：
  ```powershell
  & $Sync mark-synced -GitlabBranch <新分支> -GithubBranch <新分支>
  ```

---

## 工作流 B：将本地分支脱敏推送至镜像远端

```powershell
& $Sync status
& $Sync push
& $Sync push -Execute -Message "sync: <简明摘要>"
```

- 推送前若远端镜像存在未拉取提交，脚本会强制阻止覆盖，请先完成 **工作流 A** 再推送；
- 干跑预览确认敏感路径均标为 `[BLOCKED]` 后再加 `-Execute` 执行。
