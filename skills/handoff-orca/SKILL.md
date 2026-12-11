---
name: handoff-orca
description: >-
  Single-step remote Orca CLI operations ONLY (单步 Orca 交互：环境体检 doctor /
  单独派单 dispatch / 查状态 status / 读会话 read / 单独打回 reply / SHA 绑定放行 approve).
  Do NOT use this when the user asks for the full end-to-end automated dev/verify/sync
  loop — use orca-loop for that.
---

# Gemini2Orca：单步远程 Orca 派单与交互（handoff-orca）

本技能用于单独执行某一步 Orca 远程交互。如需从派单到实机验收与同步一次跑完，请改用 `orca-loop` 技能。

### 跨平台脚本入口（宿主机受信任 Python 3 + `-I`）

- **Windows**：`py -3 -I "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\scripts\orca_handoff.py"`
- **macOS / Linux**：`python3 -I "$HOME/.gemini/config/plugins/gemini2orca/scripts/orca_handoff.py"`

（下文简写为 `<handoff>`；在目标项目根目录执行，或加 `--repo-path <目录>`。配置解析严格 fail-closed，JSON 或正则语法错误会立即中止。）

---

## 1. 环境与登录态体检（doctor）

```text
<handoff> doctor
<handoff> doctor --json
```

检查受信任宿主机 Python、Git、仓库模式（双远端 / 单 GitHub 仓）、脱敏后的远端 URL、本地分支与镜像基准分支、Orca 客户端与唯一匹配的远端环境/仓库、GitHub CLI 登录态及仓库可见性（PUBLIC 仓库会给出提醒），以及可选 `verify` 配置。

---

## 2. 派单（只走特性分支，内置脱敏门禁）

1. 先整理 4 段脱敏工单（现象与复现步骤、相关文件、验收标准、边界提醒）保存到临时 UTF-8 文件。涉及改库表、改鉴权或大范围重构时先请用户确认。
2. 先干跑过脱敏与 Orca 预检（确认 Orca 与远端仓就绪后再建 Issue，不会产生孤儿 Issue），再正式派单：
   ```text
   <handoff> dispatch --title "<简明标题>" --body-file "<脱敏工单路径>" --dry-run
   <handoff> dispatch --title "<简明标题>" --body-file "<脱敏工单路径>"
   ```
   - 默认以 `--surface chat` 启动，确保后续可用 `reply`/`approve` 交互（若远端回退到 terminal，脚本会在 stderr 告警并给出 terminal handle）；
   - 不需要建 GitHub Issue 或未登录 `gh` 时加 `--no-issue`；只建 Issue 加 `--issue-only`；支持 `--agent` / `--model` / `--effort` / `--mirror-base-branch` / `--retry-launch`。

---

## 3. 查进度与读会话

```text
<handoff> status
<handoff> read --session orca_session_id:<uuid> --limit 10
<handoff> read --session orca_session_id:<uuid> --limit 10 --json
```

> `read` 未返回状态时表示状态未知，不可直接视为已完成。

---

## 4. 打回重修（reply）

复测未通过时，先用 `sync_mirror.py discard` 清理本地试跑改动，再将脱敏复测报告写入临时 UTF-8 文件发送（底层使用 `--id=` 与 `--text=`，支持多行文本与 `---` 开头的内容，超过 30,000 字符会拒绝发送以免撑爆上下文）：

```text
<handoff> reply --session orca_session_id:<uuid> --message-file "<脱敏复测报告路径>"
```

---

## 5. SHA 绑定放行合并（approve）

本地真机复测全部通过后，**必须**绑定已验收的特性分支 commit SHA（防止审批到远程未验证的新推送）并提供非空脱敏验收证据：

```text
# 推荐：直接从当前活动预览事务读取 verified_sha / base_sha
<handoff> approve --session orca_session_id:<uuid> --from-preview --issue <N> --message-file "<脱敏验收证据路径>"

# 或显式传入已验证的 SHA
<handoff> approve --session orca_session_id:<uuid> --verified-sha <commit_sha> --issue <N> --message-file "<脱敏验收证据路径>"
```

远程 Orca 收到指令后会先核对 `git rev-parse HEAD == <verified_sha>`，一致才合并到基准分支、清理远端特性分支并关闭 Issue。
