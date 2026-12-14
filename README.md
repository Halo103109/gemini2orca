# Gemini2Orca

`Gemini2Orca` 把**远程写代码（Orca）**和**本地真机验证**接在一起：远程代理负责编码和跑单测，改完后只推特性分支；本地先审完整 Diff，再拉回真实环境测通了才放行合并，同时自动挡住敏感文件和内网信息。

它同时是一个 [Antigravity](https://antigravity.google) 插件和一组标准的 Agent Skills，可以直接装进 **Antigravity**、**OpenAI Codex**，也能用于 **Claude Code** 等支持 Agent Skills 的宿主。纯 Python 3 标准库实现，支持 **Windows / macOS / Linux**，零第三方依赖。

> 了解项目的长期定位、真实威胁模型、明确不做（Non-Goals）与 v2.0 精简演进计划，请先阅读 [项目定位与路线图（ROADMAP.md）](ROADMAP.md)。

---

## 怎么使用

安装好之后（还没安装可以先看下方的 [安装与配置](#安装与配置)），在你的 AI 编程助手里打开本地项目，**不需要记脚本路径或命令参数**，直接用自然语言或技能名触发即可。

### 跑完整流程（推荐 · 从派单到验收同步一次跑完）

复制下面这句话（替换括号里的内容）发给助手，它会依次完成：**检查基线 → 脱敏派单给远程 Orca → 有界等待远程进度 → 审查完整 Diff 后事务式拉回特性分支 → 本地真机复测 → 不通过自动打回重修 / 通过则 SHA 绑定放行合并 → 清理预览并安全拉齐代码**：

```text
用 gemini2orca 跑完整流程：把「<这里填你的需求或 Bug 描述>」脱敏派给远程 Orca 在特性分支开发，完成后自动拉回本地真实环境复测；有问题就打回继续修，全部通过后放行合并并同步代码。
```

- **显式调用全流程技能**：Antigravity 与 Claude Code 中输入 `/orca-loop <你的需求或 Bug 描述>`；Codex 中直接点名技能，例如「用 orca-loop 技能处理：<描述>」；
- **远程特性分支已经存在**：直接说「用 orca-loop 从审查阶段接手远程分支 `<分支名>`」，会从 Diff 审查开始，跳过派单与等待；
- **长任务小提示**：开发任务比较耗时时，Antigravity 可以同时开启 `/goal` 模式；在 Codex、Claude Code 等命令行代理里，等待使用有上限的 `wait` 命令（见 [常用命令速查](#常用命令速查)），不会无限空转。

### 按需单独使用某一步

如果只想执行流程里的某一个环节，直接这样说就行：

- **检查环境**：「检查本机 `gemini2orca` 联动环境和登录态是否就绪」
- **只派单给远程 Orca**：「把刚才定位到的画布渲染问题脱敏派单给远程 Orca 开发，走特性分支」
- **查看远程进度**：「看看 Orca 那边的任务现在做到哪一步了」
- **只做本地验收**：「把远程特性分支拉回本地真实环境复测，告诉我结论」（默认只汇报结论；你确认后，或一开始就说“没问题就放行”，才会放行或打回）
- **只同步代码**：「审查基准分支的新提交并安全拉齐」或「检查本地和镜像仓的同步状态，把最新改动脱敏推送到镜像仓」

> 在 Antigravity 里也可以从左侧 **Customizations → Installed → Gemini2Orca** 打开插件卡片，直接点内置的快捷提示词开始，或随时一键停用。

---

## 为什么做这个插件

把 AI 编程代理放到远程服务器（比如 VPS 上的 Orca）跑任务很方便，但往往会遇到两个现实问题：一是远程环境连不上本地数据库、真实后端服务和浏览器，很多问题单靠离线单元测试测不出来；二是本地仓库里常带有 `.env`、私网配置或私有依赖，不能直接整份推到外部仓库。

`Gemini2Orca` 的思路很简单：分工明确。让远程 Orca 专注改代码、写单测，本地 Antigravity 充当真机验收端，两边通过远程仓库或脱敏镜像交换代码：

```mermaid
sequenceDiagram
  autonumber
  participant Local as 本地 Antigravity（真实运行环境）
  participant Orca as 远程 Orca（云端开发代理）
  participant Mirror as 远程代码仓库 / 脱敏镜像

  Local->>Orca: 下发脱敏任务（仅在特性分支开发）
  Orca->>Mirror: 完成编码与单元测试，推送特性分支
  Mirror-->>Local: 事务式预览特性分支（不动锚点、保留 .env）
  Local->>Local: 审查高危 Diff + 本地实机复测（接口 / 数据库 / 浏览器）
  alt 复测不通过
    Local->>Local: 一键 discard 回滚本地预览
    Local->>Orca: 返回脱敏问题详情，在原分支继续修复
  else 复测通过
    Local->>Orca: 发送带 verified_sha 的放行指令，通知合并并关单
    Orca->>Mirror: 核对 HEAD == verified_sha 后合入基准分支并清理特性分支
    Local->>Local: discard 预览后拉齐基准分支并锁定同步锚点
  end
```

---

## 它是怎么实现的

由浅入深看，这个插件主要由三层组成：**多宿主封装**、**跨平台免配置发现**，以及**防泄密与事务式同步机制**。

### 1. 插件组成

同一个仓库同时满足 Antigravity 插件格式与 Codex 插件格式，四个技能都是标准的 `SKILL.md`，不需要往你的业务仓库里额外塞脚本或改忽略规则：

```text
gemini2orca/
├── plugin.json                # Antigravity 插件元信息、图标与快捷提示词
├── .codex-plugin/plugin.json  # OpenAI Codex 插件清单（技能目录、展示信息与默认提示词）
├── LICENSE                    # MIT 开源协议
├── assets/logo.svg            # 插件图标
├── rules/AGENTS.md            # 核心安全与协作红线（Antigravity 自动加载；各技能内也逐字内联）
├── scripts/                   # 纯 Python 3 标准库跨平台引擎（零第三方依赖）
│   ├── common.py              # 宿主机 Python 校验、隔离的 Git 调用、fail-closed 配置、统一目标解析、仓库互斥锁
│   ├── sanitize.py            # 统一路径屏蔽 + 文本/文件内容脱敏 + 掩码诊断 + 单行白名单 + gitleaks
│   ├── orca_handoff.py        # doctor / status / ensure-label / dispatch / wait / read / reply / approve
│   └── sync_mirror.py         # status / init-mirror / review / preview / discard / pull / push / mark-synced
├── tests/                     # 离线单元测试与真实 Git 仓库端到端回归；verify_gitleaks_integration.py 供 CI 跑真实 gitleaks
├── .github/workflows/test.yml # Linux / macOS / Windows 三平台回归 + 固定版本 gitleaks 集成测试
└── skills/
    ├── orca-loop/SKILL.md     # 完整自动化闭环总控（/orca-loop）
    ├── handoff-orca/SKILL.md  # 单步 Orca 交互（体检 / 派单 / 等待 / 读会话 / 打回 / 放行）
    ├── verify-live/SKILL.md   # 完整 Diff 审查与本地三段式实机验收
    └── sync-mirror/SKILL.md   # 事务预览、基准分支安全拉齐与双远端脱敏同步
```

技能按宿主自动定位脚本：优先使用环境变量 `GEMINI2ORCA_HOME`，否则从技能所在目录向上找到插件根目录下的 `scripts/`。因为 Codex 与 Claude Code 不会自动加载插件里的 `rules/AGENTS.md`，6 条核心红线也逐字写在各技能开头，测试会校验它们与 `rules/AGENTS.md` 完全一致。

### 2. 免配置复用本机登录态

插件本身不保存任何 Token 或密码，直接复用本机已登录的工具并在运行时自动解析上下文：

- **信任边界**：真正的安全边界是**调用方**用宿主机 Python 3 以隔离模式（`py -3 -I` / `python3 -I`）启动脚本。脚本自身也会检查解释器路径和虚拟环境前缀，发现位于目标仓库内就拒绝运行，但这只能防误用：恶意虚拟环境里的 `.pth` / `sitecustomize` 代码在脚本开始执行前就已经运行，脚本无法事后补救。
- **Orca 侧**：调用本机 Orca CLI 自动获取远程环境与仓库，并按标准化 `owner/repo` **精确匹配**（不做模糊子串匹配）；派单前直接向远端环境确认目标仓库唯一存在、并确认基准分支在远端存在，再创建 Issue；启动后输出 `SESSION_ID`、实际分支名与 `REQUEST_ID`，失败时打印可复用原 Issue 的 `[RECOVERY]` 重试命令。默认以 `--surface chat` 启动，若实际启动的是 terminal 代理，会给出带 `--type handoff --body-file` 的替代发送命令。
- **Git 与 GitHub 侧**：复用本机 Git 凭据与 `gh` CLI 登录态，通过 `--git-dir` / `--git-common-dir` 兼容普通仓库、linked worktree 和 submodule；日志与体检输出会自动掩码 URL 中的内嵌凭据、查询参数和提交标题里的敏感内容，并在检测到目标 GitHub 仓为 `PUBLIC` 时发出提醒。
- **派单与同步用同一套目标解析**：镜像远端、本地分支与镜像基准分支在 `orca_handoff.py` 和 `sync_mirror.py` 中由同一个解析器决定，优先级为 `命令行参数 > 项目级配置 > 全局配置 > 同步状态记录 > 远端 HEAD 记录的默认分支 > 本地分支`。即使本地分支叫 `dev`、镜像默认分支叫 `main`，派单时告诉 Orca 的基准分支，也一定是之后审查和拉齐用的那一个。`doctor` 会显示每个值的来源。
- **配置严格 fail-closed**：JSON 重复键、语法错误、自定义正则错误都会立刻中止，绝不会静默降级脱敏规则（`enable_gitleaks` 等开关只接受 JSON 布尔值 `true` / `false`）。

### 3. 防泄密、事务预览与隔离同步

- **文本与代码双层脱敏**：
  - 发往 Orca / Issue 的标题、正文、组装后的完整 Prompt、回复、放行证据和镜像提交说明，都会先经过统一扫描引擎，拦截私网 IPv4（含 RFC1918 / CGNAT / 链路本地）与 IPv6、私钥块、主流厂商 Token（GitHub / GitLab / OpenAI / Stripe / npm / Hugging Face / Slack / Google / AWS / JWT 等）、Bearer 头、URL 内嵌凭据与敏感查询参数、私网 SSH/SCP 地址，以及环境变量/JSON/YAML 里的敏感赋值（兼容 `apiKey` 等驼峰写法、中文紧邻、全角标点和下划线前缀变量名）；
  - 双远端推送（`push` / `init-mirror`）除了**大小写不敏感**地拦截根目录与任意子目录的 `.env*` / `*.env`（`.example` / `.sample` / `.template` 模板除外）、`secrets/`、`*.pem`、`*.key`、`*.tfvars`、`*.whl`、`id_rsa`、`.npmrc`、`.git-credentials`、`.gitmodules`、`credentials*.json` 等路径外，还会直接读取 Git 对象，扫描镜像将新收到的每一行内容（含 UTF-16/32 与中文旧编码），拦截越界符号链接，并保留 `100755` 可执行权限；最终提交的文件树与扫描过的文件树完全相同；
  - 依赖锁文件（`package-lock.json`、`pnpm-lock.yaml`、`yarn.lock`、`poetry.lock`、`uv.lock`、`Cargo.lock`、`go.sum` 等）和 SVG 属于生成文件，只检查 Token、私钥、私网地址等高置信度规则；图片、压缩包等已知二进制只查找内嵌 Token 并给出提示；其他无法解码的文件会以 `[UNSCANNED]` 中止，需登记白名单或加入 `allow_redact_paths`；
  - 触发拦截时只输出规则名、位置、行指纹与脱敏掩码（`*** (len=...)`），**绝不在报错中回显明文密钥**；如遇文档示例误报，可通过 `<git-common-dir>/gemini2orca-allowlist.json` 做精确到单行指纹的白名单放行（自定义规则的 ID 形如 `custom_redact_<哈希>`，按报错中显示的填写）；
  - 可在配置中开启 `gitleaks` 二次扫描，检查完整的候选文件树。一旦开启即为强制：未安装、执行出错或发现泄露都会中止推送。扫描规则由你控制（全局配置的 `gitleaks_config`，未配置时用内置默认规则），候选树里的 `.gitleaks.toml` 不会被采用，根目录的 `.gitleaksignore` 会被直接拒绝，远程分支无法借此关掉扫描。
- **先审后用的事务式特性分支预览（单仓 & 双远端通用）**：
  - `sync_mirror.py review --branch <feat>` 在不改动工作区的前提下输出完整 Diff 和完整 40 位的 `VERIFIED_SHA` / `BASE_SHA`；随后 `preview --branch <feat> --apply --expect-sha <VERIFIED_SHA> --expect-base <BASE_SHA>` 只应用审过的那个提交：特性分支又有新推送、或基准分支前进导致 Diff 基准变化，都会中止并要求重审；
  - `preview` 采用三点 `merge-base` 补丁，默认在主工作区事务式应用，完整保留本地 `.env`、`node_modules` 和热重载服务（也可传 `--isolated-worktree`，在隔离目录检出 `HEAD` 的全部已追踪文件再叠加补丁）；补丁冲突或中途中断时自动回滚并以非零状态退出；指向仓库外或受保护路径的符号链接（包括多跳链接链）会被拒绝；高危路径（`scripts/`、`Makefile`、`Dockerfile`、`package.json`、`requirements*.txt`、Git hook、`AGENTS.md`、CI、`.gitleaks.toml`、数据库迁移等）会标出 `[HIGH-RISK]` 提醒先审 Diff 再跑代码；
  - 所有 Git 操作都不执行仓库自带的 hook，也不受外部 Diff 工具、颜色、`fsmonitor` 或签名配置影响；
  - **回滚所有权**：`sync_mirror.py discard`（以及撤销拉取的 `pull --abort`）只按路径恢复补丁涉及的文件和它们的暂存状态，补丁以外的文件与无关的部分暂存都会保留。如果你在试跑期间又改过补丁涉及的文件（或在隔离目录里新增了文件），默认会**拒绝覆盖、什么都不改**并列出这些路径；只有显式加 `--force` 时，才先把它们备份到 `<git-dir>/gemini2orca-backup/` 再还原（`--backup` 会备份全部补丁文件）。
- **SHA 绑定放行与安全拉齐**：
  - `approve` 强制要求 `--from-preview` 或显式完整 40 位 `--verified-sha`，以及非空脱敏验收证据；远程 Orca 合并前必须核对 `HEAD == verified_sha`，基准分支未前进时 fast-forward 合入，已前进时才 rebase 后合并；预览时跳过的受保护文件必须逐个查看后用 `--ack-skipped` 确认；
  - **单 GitHub 仓拉齐**：`review --pull` 展示将要拉入的完整 Diff 和 `PULL_TIP_SHA`，`pull --apply --expect-sha <PULL_TIP_SHA>` 只快进到这个精确提交，并带碰撞保护与 `--no-overwrite-ignore`：远端新增文件与本地被忽略的 `.env` 等重名时直接中止，绝不像裸 `git pull` 那样可能静默覆盖；
  - **双远端同步**：`push` 用临时索引组装候选文件树，直接在最新校验过的远端 `remote_tip` 上生成提交，推完再校验 `git ls-remote` 一致后才原子写入同步状态；`pull --apply` 会记下 `pending_github_commit`，确保 `mark-synced` 绝不会吞掉并发期间远端新合入的提交，也不会把尚未提交的拉取误记为已同步。想放弃一次拉取用 `pull --abort`。

---

## 安装与配置

### 环境准备

- **系统**：Windows 10/11、macOS 或 Linux
- **基础工具**：Git、宿主机 Python 3.10+（Windows 推荐自带 `py` 启动器，macOS/Linux 使用 `python3`；零第三方依赖）
- **AI 编程助手**：Antigravity、OpenAI Codex（CLI / IDE / 桌面端），或 Claude Code 等支持 Agent Skills 的宿主，任选其一
- **Orca 客户端**：已安装 Orca Desktop，并登录、配对好远程环境
- **GitHub CLI（可选）**：如希望自动创建和关闭 GitHub Issue，安装 `gh` 并运行一次 `gh auth login`；不需要 Issue 看板时派单加 `--no-issue` 即可
- **gitleaks（可选）**：需要二次密钥扫描时安装 [gitleaks](https://github.com/gitleaks/gitleaks) v8 并在配置中开启 `enable_gitleaks`

### 在 Antigravity 中安装

#### 方式一：让 AI 帮你安装（推荐）

在 Antigravity 中打开你的项目目录，复制下面这段话发给它：

```text
请帮我按 https://github.com/Halo103109/gemini2orca 的说明安装 gemini2orca 插件到 Antigravity 全局插件目录，装完后确认插件已被识别，并运行 doctor 检查当前项目的远程 Orca 环境与登录态。
```

#### 方式二：手动安装

任选一种方式装到 Antigravity 的全局插件目录（装完会自动加载，不需要重启，可在左侧 **Customizations → Installed** 查看或开关）：

- **使用 Antigravity CLI**
  ```bash
  agy plugin install https://github.com/Halo103109/gemini2orca
  ```
- **直接使用 Git 克隆**
  - Windows (PowerShell):
    ```powershell
    git clone https://github.com/Halo103109/gemini2orca.git "$env:USERPROFILE\.gemini\config\plugins\gemini2orca"
    ```
  - macOS / Linux:
    ```bash
    git clone https://github.com/Halo103109/gemini2orca.git "$HOME/.gemini/config/plugins/gemini2orca"
    ```

插件根目录就是上面的安装目录（下文记作 `<plugin_root>`）。后续想更新，到该目录跑一次 `git pull` 即可。

### 在 OpenAI Codex 中安装

#### 方式一：让 AI 帮你安装（推荐）

在 Codex 中打开你的项目目录，复制下面这段话发给它：

```text
请帮我按 https://github.com/Halo103109/gemini2orca 的 README 把 gemini2orca 安装到 Codex：克隆仓库到 ~/.codex/plugins/gemini2orca，把其中 skills/ 下的 4 个技能链接到 ~/.agents/skills/，把 GEMINI2ORCA_HOME 设为克隆目录并写入我的 shell 配置，然后运行 doctor 检查当前项目的远程 Orca 环境与登录态。
```

#### 方式二：手动安装

1. **克隆仓库**（位置可自定，下文以 `~/.codex/plugins/gemini2orca` 为例，它就是 `<plugin_root>`）：
   - macOS / Linux:
     ```bash
     git clone https://github.com/Halo103109/gemini2orca.git "$HOME/.codex/plugins/gemini2orca"
     ```
   - Windows (PowerShell):
     ```powershell
     git clone https://github.com/Halo103109/gemini2orca.git "$env:USERPROFILE\.codex\plugins\gemini2orca"
     ```
2. **让 Codex 发现这 4 个技能**（二选一）：
   - **作为个人技能（最简单）**：把 `skills/*` 软链到 `~/.agents/skills/`。软链能让技能自动找回插件根目录；如果改用复制，务必完成第 3 步。
     - macOS / Linux:
       ```bash
       mkdir -p "$HOME/.agents/skills"
       for s in orca-loop handoff-orca verify-live sync-mirror; do
         ln -s "$HOME/.codex/plugins/gemini2orca/skills/$s" "$HOME/.agents/skills/$s"
       done
       ```
     - Windows (PowerShell，目录联接无需管理员权限):
       ```powershell
       New-Item -ItemType Directory -Force "$env:USERPROFILE\.agents\skills" | Out-Null
       foreach ($s in "orca-loop","handoff-orca","verify-live","sync-mirror") {
         New-Item -ItemType Junction -Path "$env:USERPROFILE\.agents\skills\$s" -Target "$env:USERPROFILE\.codex\plugins\gemini2orca\skills\$s"
       }
       ```
   - **作为 Codex 插件**：仓库自带 `.codex-plugin/plugin.json`（技能目录 `./skills/`、展示名称、图标与默认提示词）。在个人插件目录 `~/.agents/plugins/marketplace.json` 中登记一个指向克隆目录的本地插件，重启 Codex 后在插件列表中启用即可；登记格式以 [Codex 插件文档](https://developers.openai.com/codex/plugins/build/) 为准。
3. **设置 `GEMINI2ORCA_HOME`**（推荐，复制安装时必需），让技能直接找到脚本：
   - macOS / Linux：在 `~/.zshrc` 或 `~/.bashrc` 中加入 `export GEMINI2ORCA_HOME="$HOME/.codex/plugins/gemini2orca"`
   - Windows：`setx GEMINI2ORCA_HOME "$env:USERPROFILE\.codex\plugins\gemini2orca"`（新开终端后生效）
4. 重启 Codex，让它重新加载技能。之后更新插件只需在克隆目录 `git pull`。

> **Claude Code 等其他宿主**：步骤相同，把技能软链到该宿主的技能目录即可（Claude Code 为 `~/.claude/skills/`）。注意这些宿主不会自动加载 `rules/AGENTS.md`，核心红线已内联在每个技能里。

### 关联镜像远端（仅双远端脱敏模式需要）

如果你的项目本身就是单个 GitHub 仓库（`origin` 直接指向 GitHub），**跳过本步**直接运行 `doctor`。

如果你需要把内部主仓（`origin`）与外部脱敏镜像仓分开，先添加外部镜像远端（默认名称 `github`）：

```bash
git remote add github https://github.com/<owner>/<mirror-repo>.git
```

- **全新的空镜像分支**：运行 `init-mirror` 安全生成首个脱敏快照（不带内部历史）：
  - Windows：`py -3 -I "<plugin_root>\scripts\sync_mirror.py" init-mirror --execute`
  - macOS / Linux：`python3 -I "<plugin_root>/scripts/sync_mirror.py" init-mirror --execute`
- **镜像分支已存在且已手动对齐**：把上面的 `init-mirror --execute` 换成 `mark-synced` 记录初始同步点即可。

### 运行 `doctor` 检查环境

在项目根目录执行（或直接让助手帮你检查），把 `<plugin_root>` 换成你的安装目录：

- Windows (PowerShell):
  ```powershell
  py -3 -I "<plugin_root>\scripts\orca_handoff.py" doctor
  ```
- macOS / Linux:
  ```bash
  python3 -I "<plugin_root>/scripts/orca_handoff.py" doctor
  ```

`doctor` 会列出仓库模式、镜像远端与基准分支（及其来源）、实际生效的配置文件、Orca 环境与目标仓、`gh` 登录态和 `gitleaks` 状态。想在任何一项未就绪时直接失败（例如放进脚本或 CI），用 `doctor --strict`：Orca 环境或目标仓在远端探测不到、Orca 仓库身份与 `github_repo` 冲突、已启用的 `gitleaks` 无法运行、预览记录损坏、Python 未以 `-I` 启动、或设置了 `GEMINI2ORCA_ALLOW_REPO_PYTHON=1`，都会返回非零退出码。

### 可选本地配置（按需）

大部分单环境场景无需手写配置。如果有多个远程 Orca 环境、本地分支与镜像基准分支不同名，或想补充项目专属敏感词/屏蔽路径，可新建本地 JSON 文件（只填需要覆盖的字段）。

- **全局配置**（所有宿主共用，按顺序取第一个存在的文件）：
  1. 环境变量 `GEMINI2ORCA_CONFIG` 指向的文件（设置了就必须存在，否则直接报错）；
  2. `~/.config/gemini2orca/config.local.json`（推荐位置）；
  3. `~/.gemini/config/gemini2orca.local.json`（旧位置，继续兼容）。
- **单项目配置（覆盖全局）**：`<git-common-dir>/gemini2orca.local.json`。用 `git rev-parse --git-common-dir` 查看实际位置；普通仓库就是 `<项目根目录>/.git/`，linked worktree 与主仓共用同一份。

```json
{
  "orca_env": "my-remote-env",
  "orca_repo": "name:MyMirrorRepo",
  "mirror_remote": "github",
  "github_repo": "my-org/MyMirrorRepo",
  "local_branch": "dev-local",
  "mirror_base_branch": "main",
  "agent": "claude",
  "label": "orca-fix",
  "enable_gitleaks": false,
  "mirror_git_name": "Mirror Sync Bot",
  "mirror_git_email": "sync@example.com",
  "extra_redact_patterns": [
    "internal\\.example\\.corp",
    "private_pkg_prefix"
  ],
  "extra_blocked_paths": [
    "(^|/)data/private/",
    "(^|/)internal_configs/"
  ],
  "allow_redact_paths": [
    "(^|/)tests/fixtures/"
  ],
  "watch_paths": {
    "migrations": "(^|/)migrations/",
    "auth": "(^|/)auth/"
  },
  "verify": {
    "offline_cmd": "pytest tests/unit",
    "live_health_cmd": "curl -sf http://127.0.0.1:8080/health",
    "remote_test_cmd": "pytest tests/unit && npm run typecheck",
    "backend_url": "http://127.0.0.1:8080",
    "frontend_url": "http://localhost:5173"
  }
}
```

配置的合并规则：

- **优先级**：`命令行参数 > 项目级配置 > 全局配置 > 自动发现`；
- **`null` 表示继承**：某个字段写成 `null`（或空字符串）等同于没写，沿用上一级的值；
- **列表字段累加**：`extra_redact_patterns`、`extra_blocked_paths`、`allow_redact_paths` 会把全局与项目的列表合并；若项目只想用自己的 `allow_redact_paths`，在项目配置中加 `"replace_allow_redact_paths": true`；
- **`gitleaks_config` 只能写在全局配置里**（指向你自己的 gitleaks 规则文件）：它决定外发内容怎么检查，项目配置里出现会直接报错，避免仓库里的文件改写扫描规则；
- **`verify` 段完全可选**：不配时，`verify-live` 会从当前项目在预览之前就已存在的 `AGENTS.md`、`scripts/`、`package.json`、`Makefile` 等文件自动探测测试命令；探测不到时会直接询问你确认，不会瞎猜脚本路径或端口号。

> 外部命令默认 600 秒超时；仓库很大或网络很慢时，可用环境变量 `GEMINI2ORCA_CMD_TIMEOUT=<秒数>` 调整。

---

## 常用命令速查

日常使用时助手会替你执行这些命令，这里列出来方便核对或手动排查。`<handoff>` 指 `python3 -I <plugin_root>/scripts/orca_handoff.py`，`<sync>` 指 `python3 -I <plugin_root>/scripts/sync_mirror.py`（Windows 把 `python3 -I` 换成 `py -3 -I`）；均在项目的原仓库目录执行。

| 场景 | 命令 |
| --- | --- |
| 体检 | `<handoff> doctor`、`<handoff> doctor --strict` |
| 脱敏派单 | `<handoff> dispatch --title "<标题>" --body-file "<脱敏工单>" --dry-run`，确认后去掉 `--dry-run` |
| 有界等待一轮处理完成 | `<handoff> wait --request-id <REQUEST_ID> --timeout 120 --max-timeout 600`（退出码 0 完成、2 仍在运行） |
| 查看进度 | `<handoff> status`、`<handoff> read --session <SESSION_ID> --limit 10` |
| 审查特性分支 | `<sync> review --branch <feat>` |
| 应用审过的提交 | `<sync> preview --branch <feat> --apply --expect-sha <VERIFIED_SHA> --expect-base <BASE_SHA>` |
| 撤销试跑 | `<sync> discard`；补丁文件被你改过时 `<sync> discard --force`（先备份），`<sync> discard --force --backup` 备份全部 |
| 打回 | `<handoff> reply --session <SESSION_ID> --message-file "<脱敏报告>"` |
| SHA 绑定放行 | `<handoff> approve --session <SESSION_ID> --from-preview --message-file "<脱敏证据>"` |
| 审查后拉齐基准分支 | `<sync> review --pull`，然后 `<sync> pull --apply --expect-sha <PULL_TIP_SHA>` |
| 双远端收尾 | 提交并推送内部 `origin` 后 `<sync> mark-synced`；放弃本次拉取用 `<sync> pull --abort` |
| 双远端脱敏外推 | `<sync> push`，确认后 `<sync> push --execute` |

终端代理（terminal surface）收不到 `reply` / `approve` 时，脚本会保存已脱敏的正文并打印回退命令：`orca orchestration send --on <环境> --to <handle> --type handoff --subject <标题> --body-file <脱敏文件路径>`。

---

## 注意事项与边界说明

1. **防泄密的定位与边界**  
   内置正则与路径拦截是面向日常协作的“高信噪比护栏”，并非企业级 DLP。若项目有特殊内部域名、私有包前缀或特定敏感目录，请补充进 `extra_redact_patterns` 和 `extra_blocked_paths`；对合规要求更高的团队，建议同时在本机安装 `gitleaks` 并在配置中设 `"enable_gitleaks": true`，再用 `doctor` 确认已生效。脱敏只作用于新推送的内容，已经进入镜像历史的敏感信息需要单独清理历史并轮换凭据。
2. **多人共用镜像仓时注意分分支**  
   多台机器共用同一外部镜像仓时，建议各自使用独立基准分支或独立镜像仓，避免并发推送互相覆盖；本地验收完再在主仓正常提 PR / MR 合并。
3. **不要绕过同步脚本直推镜像**  
   内部主分支通常带有 `.env` 或私有依赖历史，切勿直接 `git push` 或强推到外部镜像。如果镜像仓上有远程代理刚合并的新提交，先 `review --pull` → `pull --apply --expect-sha <PULL_TIP_SHA>`，提交后 `mark-synced`，再跑 `push --execute`。使用 Git LFS 的仓库只会推送指针文件，大文件需自行上传。
4. **本地实机测试与远程并发建议**  
   本地真机复测前需确认本地前后端和数据库服务已启动；涉及数据库迁移的远程变更请先确认是否作用于本地共享库。当前宿主没有浏览器工具时，验收会退回真实的接口回归并提示你亲自看一眼页面。同一远程 Orca 环境建议同时活跃任务不超过 2 个，避免触发 API 限流。
5. **随时启停与本地自测**  
   在 Antigravity 中，协作规则会随插件自动启停，不改动你的全局配置；在 Codex / Claude Code 中删除对应的技能链接即可停用。在插件根目录可随时运行自动化测试验证脚本健康度：
   ```bash
   python3 -I -B -m unittest discover -s tests -v   # Windows 使用 py -3 -I -B
   ```
   测试不访问网络，也不读取你的 Git 或插件配置。
