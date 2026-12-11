---
name: sync-mirror
description: >-
  Transactional feature-branch preview/discard (works for BOTH single-remote GitHub
  and dual-remote repos) AND dual-remote sanitized Git sync (status / init-mirror /
  preview / discard / pull / push / mark-synced). For full end-to-end automation,
  use orca-loop.
---

# Gemini2Orca：特性分支事务预览与双端脱敏同步（sync-mirror）

本技能提供两组能力：
- **通用（单 GitHub 仓与双远端模式均适用）**：`preview` / `discard` —— 把远程未合并的特性分支事务式拉回本地试跑并干净回滚（保留本地 `.env`、`node_modules` 与热重载服务，也支持 `--isolated-worktree` 隔离目录模式）；
- **仅双远端脱敏模式适用**（内部 `origin` + 外部脱敏镜像远端）：`init-mirror` / `status` / `pull` / `push` / `mark-synced`。

### 跨平台脚本入口（宿主机受信任 Python 3 + `-I`）

- **Windows**：`py -3 -I "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\scripts\sync_mirror.py"`
- **macOS / Linux**：`python3 -I "$HOME/.gemini/config/plugins/gemini2orca/scripts/sync_mirror.py"`

（下文简写为 `<sync>`；在目标项目根目录执行，或加 `--repo-path <目录>`。所有写操作均持有 `.git/gemini2orca.lock` 互斥锁，支持 linked worktree 与 submodule。）

---

## 硬性安全红线

1. **严禁直接将含敏感历史的内部主分支直推或强推到外部镜像**；`init-mirror` 与 `push` 均在全新独立临时 detached worktree 中过滤敏感路径（大小写不敏感，覆盖根目录与任意子目录 `.env*`、`secrets/`、`*.pem`、`*.key`、`id_rsa`、`.npmrc`、`credentials*.json` 等）并扫描新增代码行中的敏感信息后才提交推送。
2. **严禁使用 `git clean -fdx` 清理试跑改动**；统一使用 `<sync> discard`，自动保留 `.env` 与本地忽略文件。
3. **无全局 `--force` 绕过脱敏**：如确有文档示例误报，需在 `<git-common-dir>/gemini2orca-allowlist.json` 中登记精确到 `(rule_id, path, fingerprint, reason)` 的单行白名单，或在本地配置中通过 `allow_redact_paths` 跳过纯测试夹具文件的内容扫描（绝不影响敏感路径拦截）。

---

## 工作流 0：首次初始化脱敏镜像分支（仅双远端新镜像需要）

当外部镜像仓还是空分支、需要从本地 `HEAD` 安全创建首个脱敏快照（不带任何内部历史提交）时：

```text
<sync> init-mirror
<sync> init-mirror --execute
```

脚本会过滤全部屏蔽路径、保留 `100755` 可执行位、拦截越界符号链接、对所有纳入文件执行全量内容脱敏扫描（可选开启 `enable_gitleaks`），推完后校验 `git ls-remote` 一致并写入初始锚点。

---

## 工作流 1：拉取未合并特性分支本地试跑与回滚（单仓/双远端通用）

```text
# 1. 干跑预览文件清单与 [HIGH-RISK] 告警
<sync> preview --branch <orca特性分支名>

# 2. 主工作区事务式试跑（保留 .env 与热重载服务，不动同步锚点）
<sync> preview --branch <orca特性分支名> --apply

# （可选：无状态仓库可用隔离 worktree 模式，完全不碰主工作区）
<sync> preview --branch <orca特性分支名> --apply --isolated-worktree

# 3. 验证结束或打回时，一键干净撤销（绝不碰 .env）
<sync> discard
```

- 补丁冲突时脚本会自动回滚主工作区并以非零状态退出；
- 若远程新增文件与本地未追踪/忽略文件重名，脚本会提前中止保护本地文件。

---

## 工作流 2：双远端基准分支拉齐（pull → commit → mark-synced）

```text
<sync> status
<sync> pull
<sync> pull --apply
```

- 检查变更并跑完本地校验后，提交本地分支并推送内部 `origin`，再锁定同步锚点：
  ```text
  <sync> mark-synced
  ```
- **并发防吞提交机制**：`pull --apply` 会把精确拉取到的远端 SHA 记为 `pending_github_commit`；`mark-synced` 只会把镜像锚点推进到该 SHA，即使期间有其他远端代理又合入了新提交，也不会被误吞。如需手动强行重设锚点，可显式传 `--force-reanchor`。

---

## 工作流 3：双远端脱敏外推（push）

```text
<sync> status
<sync> push
<sync> push --execute --message "sync: <简明脱敏摘要>"
```

- 每次 `push` 均直接从刚校验过的远端 `remote_tip` 创建临时 detached worktree，绝不会夹带本地残留分支提交；
- 干跑阶段即完成路径过滤与新增行内容脱敏扫描；推送后通过 `git ls-remote` 二次核验远端 SHA 一致才原子写入同步状态。
