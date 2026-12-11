# Gemini2Orca

`Gemini2Orca` 是一个 [Antigravity](https://antigravity.google) 插件，用来把**远程写代码（Orca）**和**本地真机验证（Antigravity）**接在一起——远程代理负责编码和跑单测，改完后只推特性分支，拉回本地真实环境测通了再合并，同时自动挡住敏感文件和内网信息。

---

## 怎么使用

安装好插件后（还没安装可以先看下方的 [安装与配置](#安装与配置)），在 Antigravity 里打开你的本地项目，**不需要记脚本路径或命令参数**，直接用自然语言或斜杠命令触发即可。

### 跑完整流程（推荐 · 从派单到验收同步一次跑完）

直接复制下面这句话（替换括号里的内容）发给 Antigravity，它会自动完成：**检查基线 → 脱敏派单给远程 Orca → 定时盯进度 → 拉回特性分支本地真机复测 → 不通过自动打回重修 / 通过则放行合并 → 双端同步**：

```text
用 gemini2orca 跑完整流程：把「<这里填你的需求或 Bug 描述>」脱敏派给远程 Orca 在特性分支开发，完成后自动拉回本地真实环境复测；有问题就打回继续修，全部通过后放行合并并同步双端代码。
```

- **也可以用斜杠命令直接触发**：在对话框输入 `/orca-loop <你的需求或 Bug 描述>` 即可显式调用全流程技能；
- **长任务小提示**：如果开发任务比较耗时，建议同时开启 Antigravity 的 `/goal` 模式，避免远程等待过程中提前结束对话。

### 按需单独使用某一步

如果只想执行流程里的某一个环节，直接这样说就行：

- **检查环境**：「检查本机 `gemini2orca` 联动环境和登录态是否就绪」
- **只派单给远程 Orca**：「把刚才定位到的画布渲染问题脱敏派单给远程 Orca 开发，走特性分支」
- **查看远程进度**：「看看 Orca 那边的任务现在做到哪一步了」
- **只拉回本地复测并放行**：「把远程特性分支拉回本地真实环境复测，没问题就放行合并，并同步双端代码」
- **只同步双端仓库**：「检查本地和镜像仓的同步状态，把最新改动脱敏推送到镜像仓」

> 也可以在 Antigravity 左侧 **Customizations → Installed → Gemini2Orca** 打开插件卡片，直接点内置的快捷提示词开始，或随时一键停用。

---

## 为什么做这个插件

把 AI 编程代理放到远程服务器（比如 VPS 上的 Orca）跑任务很方便，但往往会遇到两个现实问题：一是远程环境连不上本地数据库、真实后端服务和浏览器，很多问题单靠离线单元测试测不出来；二是本地仓库里常带有 `.env`、私网配置或私有依赖，不能直接整份推到外部仓库。

`Gemini2Orca` 的思路很简单：分工明确。让远程 Orca 专注改代码、写单测，本地 Antigravity 充当真机验收端，两边通过一个脱敏的远程镜像仓库交换代码：

```mermaid
sequenceDiagram
  autonumber
  participant Local as 本地 Antigravity（真实运行环境）
  participant Orca as 远程 Orca（云端开发代理）
  participant Mirror as 远程代码仓库（脱敏镜像）

  Local->>Orca: 下发脱敏任务（仅在特性分支开发）
  Orca->>Mirror: 完成编码与单元测试，推送特性分支
  Mirror-->>Local: 拉取特性分支改动到本地试跑
  Local->>Local: 本地实机复测（接口 / 数据库 / 浏览器）
  alt 复测不通过
    Local->>Orca: 返回脱敏问题详情，在原分支继续修复
  else 复测通过
    Local->>Orca: 确认放行，通知合并分支并关闭任务单
    Orca->>Mirror: 合并至目标分支并清理特性分支
    Mirror-->>Local: 拉取最新代码，完成本地与远端同步
  end
```

---

## 它是怎么实现的

由浅入深看，这个插件主要由三层组成：**插件封装**、**自动发现本机环境**，以及**防泄密与同步机制**。

### 1. 插件组成

`Gemini2Orca` 按照 Antigravity 原生插件格式组织，直接装在全局插件目录里，不需要往你的代码仓库里额外放脚本或改忽略规则：

```text
gemini2orca/
├── plugin.json                     # 插件元信息、图标与快捷提示词
├── assets/logo.svg                 # 插件图标
├── rules/AGENTS.md                 # 协作约束（启用插件自动生效，停用即撤销）
└── skills/
    ├── orca-loop/                  # 完整自动化闭环总控（可用 /orca-loop 一键触发）
    │   └── SKILL.md
    ├── handoff-orca/               # 给远程 Orca 派单、查进度、打回或放行
    │   ├── SKILL.md
    │   └── scripts/orca_handoff.{ps1,cmd}
    ├── verify-live/                # 本地验收流程（单测 → 服务探活 → 页面/接口实测）
    │   └── SKILL.md
    └── sync-mirror/                # 本地仓库与外部脱敏镜像的双向增量同步
        ├── SKILL.md
        └── scripts/sync_mirror.{ps1,cmd}
```

### 2. 免配置复用本机登录态

插件本身不保存任何 Token 或密码，而是直接调用本机已经登录好的工具，并在运行时自动拼出上下文：

- **Orca 侧**：通过本机已登录的 Orca CLI（`orca.exe`）执行 `orca environment list --json` 获取远程环境（只有一个环境时直接选用，多个环境默认选最近用过的），再通过 `orca repo list --environment <env> --json` 匹配对应的远程仓库。
- **Git 与 GitHub 侧**：直接沿用本机的 Git 凭据管理器和 `gh` CLI 登录态；根据当前目录的 `HEAD` 和 `git remote -v` 自动解析出当前分支以及镜像仓库地址（`owner/repo`）。
- **按需覆盖**：如果本机配了多个远程环境，或者想固定某些参数，可以通过本地 JSON 文件覆盖，优先级为：`命令行参数 > 项目级配置 > 全局配置 > 自动发现`。

### 3. 防泄密与隔离同步

为了避免把敏感信息带到远程环境或外部镜像，脚本在**文本**和**文件**两个层面分别做了保护：

- **发消息前扫文本**：执行 `dispatch`、`reply`、`approve`（均支持 `-BodyFile` / `-MessageFile` 传长文本，避免终端转义）时，会先用正则扫描标题和正文。只要出现私网 IP（`10.*` / `172.16-31.*` / `192.168.*`）、私钥块（`BEGIN ... PRIVATE KEY`）、常见密钥赋值（如 `DATABASE_URL=`、`API_KEY=`）、私网 SSH 地址、`.whl` 包名或自定义关键词，就直接中断发送。
- **推代码时隔离目录（双远端模式）**：
  - 如果项目本身只有一个 GitHub 远端（单仓模式），直接用标准 `git fetch` / `git pull` 即可，无需额外镜像同步；
  - 如果是“内部主仓 + 外部脱敏镜像”双远端模式，同步记录保存在 `.git/github-sync-state.json` 里；往镜像仓推送时会临时拉起独立 `git worktree`，只同步过滤后的增量文件，提交前再用同一套规则把整个镜像树复查一遍，默认拦截 `.env`、`.env.*`（`.env.example` 除外）、`backend/wheels/`、`data/secrets/`、`secrets/`、`*.whl`、`*.pem`、`*.key`，也支持通过 `extra_blocked_paths` 追加项目专属屏蔽路径；
  - 本地试跑远程未合并的特性分支（`pull -Branch <branch> -Apply`）时，只应用 3-way 增量补丁，**不会改动同步记录**，测完不通过可以安全还原。

---

## 安装与配置

### 环境准备

- **系统**：Windows 10 / 11（使用系统自带 PowerShell 5.1+）
- **基础工具**：Git（已能正常拉推代码）、Python 3（会自动优先使用目标项目里的 `.venv`）
- **Orca 客户端**：已安装 Orca Desktop，并登录、配对好远程环境
- **GitHub CLI（可选）**：如果希望自动创建和关闭 GitHub Issue，安装 `gh` 并运行一次 `gh auth login`；如果不需要 Issue 看板，派单时加上 `-NoIssue` 即可

### 方式一：让 AI 帮你安装（推荐）

在 Antigravity 中打开你的项目目录，直接复制下面这段话发给它即可：

```text
请帮我按 https://github.com/Halo103109/gemini2orca 的说明安装 gemini2orca 插件到 Antigravity 全局插件目录，装完后确认插件已被识别，并运行 doctor 检查当前项目的远程 Orca 环境与登录态。
```

### 方式二：手动安装

#### 1. 安装插件

任选一种方式装到 Antigravity 的全局插件目录（装完会自动加载，不需要重启，可在左侧 **Customizations → Installed** 页面查看或开关）：

- **使用 Antigravity CLI**
  ```bash
  agy plugin install https://github.com/Halo103109/gemini2orca
  ```
- **直接使用 Git 克隆**
  ```powershell
  git clone https://github.com/Halo103109/gemini2orca.git "$env:USERPROFILE\.gemini\config\plugins\gemini2orca"
  ```

> 后续想更新插件，直接到该目录跑一次 `git pull` 就行。

#### 2. 关联镜像远端（仅双远端脱敏模式需要）

如果你的项目本身就是单个 GitHub 仓库（`origin` 直接指向 GitHub），**跳过本步**直接跑第 3 步 `doctor` 即可。

如果你需要把内部主仓（`origin`）与外部脱敏镜像仓分开，配好外部镜像远端（默认叫 `github`，也可以是其他指向 `github.com` 的远端名）：

```powershell
git remote add github https://github.com/<owner>/<mirror-repo>.git
```

初次把本地和镜像代码对齐后，在项目根目录跑一次 `mark-synced`，记下初始同步点：

```powershell
& "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\sync-mirror\scripts\sync_mirror.cmd" mark-synced
```

#### 3. 运行 `doctor` 检查环境

在项目根目录执行下面这条命令（或者直接在 Antigravity 里让它帮你检查）：

```powershell
& "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\handoff-orca\scripts\orca_handoff.cmd" doctor
```

它会列出自动识别到的仓库路径、当前分支、镜像地址、Orca 远程环境与目标仓，以及 `gh` 登录状态，方便一眼确认是否全部就绪。

#### 4. 可选本地配置（按需）

大部分单环境场景不需要手动写配置。如果本机连了多个远程 Orca 环境、想换默认代理，或者想加项目自己的敏感词正则，可以建一个本地 JSON 文件（只填需要改的字段即可）：

- **全局配置**：`%USERPROFILE%\.gemini\config\gemini2orca.local.json`
- **单项目配置（会覆盖全局）**：`<项目根目录>\.git\gemini2orca.local.json`

```json
{
  "orca_env": "my-remote-env",
  "orca_repo": "name:MyMirrorRepo",
  "github_remote": "github",
  "github_repo": "my-org/MyMirrorRepo",
  "base_branch": "dev-feature",
  "github_branch": "dev-feature",
  "mirror_branch": "gh-dev-feature",
  "agent": "claude",
  "label": "orca-fix",
  "extra_redact_patterns": [
    "internal\\.example\\.corp",
    "private_pkg_prefix"
  ],
  "extra_blocked_paths": [
    "^data/private/",
    "^internal_configs/"
  ],
  "verify": {
    "offline_cmd": ".\\scripts\\verify.cmd -Quick",
    "live_health_cmd": ".\\scripts\\verify_live.cmd",
    "remote_test_cmd": "pytest tests/unit && npm run typecheck",
    "backend_url": "http://127.0.0.1:8080",
    "frontend_url": "http://localhost:5173"
  }
}
```

> `verify` 段完全可选：如果不配，`verify-live` 会先从项目的 `AGENTS.md`、`scripts/`、`package.json`、`Makefile` 等文件自动探测测试命令；探测不到时会直接向你询问确认，不会瞎猜脚本路径或端口号。

---

## 注意事项

1. **多人共用镜像仓时注意分分支**  
   如果有多台机器同时对接同一个外部镜像仓，建议各自切独立分支（比如 `dev-xxx`）或各自用独立镜像仓，避免往同一个分支同时推送造成覆盖；本地验收完再从主仓正常提 PR / MR 合并。
2. **不要绕过同步脚本直推镜像**  
   本地主分支里往往带有 `.env` 或私有依赖的历史记录，不要直接 `git push` 或强推到外部镜像。如果镜像仓上有远程代理刚合并的新提交，先跑 `pull` 再跑 `push`。
3. **按项目补充敏感词与屏蔽路径**  
   默认规则只拦常见的私网 IP、私钥、环境变量、`.env*`、`secrets/`、`*.whl` 等通用敏感项。如果你的项目有特殊的内部域名、私有包前缀或特定敏感目录，建议分别补进配置里的 `extra_redact_patterns` 和 `extra_blocked_paths`。
4. **本地实机测试与远程并发建议**  
   插件负责串起测试和验收步骤，实际跑真机复测前需要先确认本地的后端、前端和数据库服务已经启动；同一远程 Orca 环境建议同时活跃任务不超过 2 个，避免并发触发 API 限流。
5. **当前平台支持**  
   现阶段内置脚本基于 Windows PowerShell 5.1+（`.ps1` / `.cmd`）编写，适合 Windows 下的默认终端环境；macOS / Linux 可以按相同命令逻辑封装成 Shell 脚本使用。
6. **随时启停**  
   协作规则会跟着插件自动开启或关闭，不会改动你的全局配置。平时不需要联动 Orca 时，在 Antigravity 左侧 **Customizations → Installed** 页面关掉即可。
