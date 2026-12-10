# Gemini2Orca — Antigravity 本地 Verifier ↔ 远程 Orca 联动插件

`gemini2orca` 是一个标准的 Antigravity Plugin，用于把**本地 Antigravity（拥有真实运行环境、数据库与浏览器）**固定为实机验收端（Verifier），与**远程 Orca（VPS / 云端开发代理）**串成标准闭环：

> **脱敏派单走特性分支 → 远程 Orca 编码并跑离线单测 (`[~]`) → 本地拉特性分支实机复测 → 打回重修或放行合入关单 (`[x]`) → 双端脱敏同步**

---

## 核心特性

- **零配置自动继承本机登录态**：
  - **Orca 登录态与环境/仓库**：直接调用本机已登录的 Orca 客户端 CLI（`orca.exe`），通过 `orca environment list --json` 和 `orca repo list --environment <env> --json` 自动识别远程环境名与对应仓库，**无需复制任何 Token**。
  - **Git / GitHub 登录态与分支**：直接复用本机 Git 凭据管理器与 `gh` CLI 系统密钥环登录态，从当前工作区的 `git remote -v` 和当前分支自动推断脱敏镜像仓库（`owner/repo`）与基准分支。
- **业务仓零污染**：规则、技能与桥接脚本全部收敛在插件目录中，同事克隆业务仓库后不需要额外往项目里塞脚本或修改 `.git/info/exclude`。
- **强脱敏与防泄密护栏**：
  - 派单 / 回复 / 放行前强制扫描内网 IP、私钥/令牌赋值、私网 SSH 地址与私有包文件名，命中即阻断（并支持在本地配置追加项目自定义敏感正则）；
  - 双端同步通过独立隔离 worktree 执行，强制拦截 `.env`、`backend/wheels/`、`data/`、`*.whl`、`*.pem`、`*.key` 等敏感路径，防止污染外部镜像历史。

---

## 同事 3 分钟安装与上手

### 1. 安装插件（克隆到 Antigravity 全局插件目录）

Windows（PowerShell）：

```powershell
git clone https://github.com/Halo103109/gemini2orca.git "$env:USERPROFILE\.gemini\config\plugins\gemini2orca"
```

> Antigravity 会自动发现并启用 `gemini2orca`，无需重启，下一轮对话直接生效；后续升级只需在该目录执行 `git pull`。

### 2. 确认本机已有登录态（一次性）

本插件**直接复用**以下本机登录态，只要平时用过对应工具就无需额外配置：

1. **Orca 桌面端**：已登录并配对你的远程环境（可用 `orca_handoff.cmd doctor` 一键验证）。
2. **Git 凭据**：本地项目已配置内部主远端 `origin` 与外部脱敏镜像远端（默认名 `github`，或其他指向 `github.com` 的远端）。
3. **GitHub CLI（可选，用于 Issue 看板联动）**：如希望自动创建/关闭 Issue，运行一次 `gh auth login`；如不想用 Issue，派单时加 `-NoIssue` 即可跳过。

### 3. 一键体检（验证自动探测结果）

在你的项目根目录运行（或直接在 Antigravity 对话里说「帮我检查 gemini2orca 联动环境是否就绪」）：

```powershell
& "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\handoff-orca\scripts\orca_handoff.cmd" doctor
```

体检输出会明确显示自动探测到的：当前 Git 分支、镜像仓库 `owner/repo`、Orca 远程环境名、匹配到的 Orca 远程仓名、以及 `gh` / `orca` 登录状态。

### 4. 可选：多环境 / 自定义参数覆盖

当本机配对了多个 Orca 远程环境、或想固定默认 Agent / 额外脱敏规则时，可创建可选配置文件（二选一，**项目级优先于全局级**）：

- 全局默认：`%USERPROFILE%\.gemini\config\gemini2orca.local.json`
- 项目专属：`<项目根目录>\.git\gemini2orca.local.json`

示例模板：

```json
{
  "orca_env": "my-vps",
  "orca_repo": "name:MyMirrorRepo",
  "github_remote": "github",
  "github_repo": "my-org/MyMirrorRepo",
  "base_branch": "dev-alice",
  "agent": "claude",
  "label": "orca-fix",
  "extra_redact_patterns": [
    "my-internal-domain\\.corp",
    "internal-project-keyword"
  ]
}
```

> 任何未填写的字段都会继续自动探测。

---

## 日常怎么用 Antigravity 指挥联动？

打开你的项目工作区，直接用自然语言跟 Antigravity 说话即可，无需记忆命令：

- **体检**：「检查本机 gemini2orca 联动环境与登录态是否就绪」
- **派单**：「把刚定位到的画布渲染问题脱敏派单给远程 Orca 开发，走特性分支」
- **查进度**：「看看 Orca 那边的任务做到哪一步了」
- **真机验收 & 放行**：「把 Orca 的特性分支拉回本地，在 8009 和 4200 实机复测，通过后放行合入并拉齐双端」

---

## 多人协作防撞车约定

如果多位同事同时接入远程 Orca，**强烈建议每人使用各自独立的开发分支**（如 `dev-alice`、`dev-bob`）或各自独立的脱敏镜像仓库，避免多人同时向同一个镜像分支推送导致覆盖；验收完成后再各自推送内网主仓提 MR 合入主干。
