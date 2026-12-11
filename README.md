# Gemini2Orca

`Gemini2Orca` 是一个 [Antigravity](https://antigravity.google) 插件，用来把**远程写代码（Orca）**和**本地真机验证（Antigravity）**接在一起——远程代理负责编码和跑单测，改完后只推特性分支，拉回本地真实环境审查并测通了再合并，同时自动挡住敏感文件和内网信息。纯 Python 3 标准库实现，支持 **Windows / macOS / Linux**，零第三方依赖。

---

## 怎么使用

安装好插件后（还没安装可以先看下方的 [安装与配置](#安装与配置)），在 Antigravity 里打开你的本地项目，**不需要记脚本路径或命令参数**，直接用自然语言或斜杠命令触发即可。

### 跑完整流程（推荐 · 从派单到验收同步一次跑完）

直接复制下面这句话（替换括号里的内容）发给 Antigravity，它会自动完成：**检查基线 → 脱敏派单给远程 Orca → 有界定时盯进度 → 事务式拉回特性分支并审查 Diff → 本地真机复测 → 不通过自动打回重修 / 通过则 SHA 绑定放行合并 → 清理预览并同步代码**：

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
- **只拉回本地复测并放行**：「把远程特性分支拉回本地真实环境复测，没问题就放行合并，并拉齐代码」
- **只同步双端仓库**：「检查本地和镜像仓的同步状态，把最新改动脱敏推送到镜像仓」

> 也可以在 Antigravity 左侧 **Customizations → Installed → Gemini2Orca** 打开插件卡片，直接点内置的快捷提示词开始，或随时一键停用。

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

由浅入深看，这个插件主要由三层组成：**插件封装**、**跨平台免配置发现**，以及**防泄密与事务式同步机制**。

### 1. 插件组成

`Gemini2Orca` 按照 Antigravity 原生插件格式组织，装在全局插件目录里，不需要往你的业务仓库里额外塞脚本或改忽略规则：

```text
gemini2orca/
├── plugin.json               # 插件元信息、图标与快捷提示词
├── LICENSE                   # MIT 开源协议
├── assets/logo.svg           # 插件图标
├── rules/AGENTS.md           # 核心安全与协作红线（启用生效，停用即撤销）
├── scripts/                  # 纯 Python 3 标准库跨平台引擎（零第三方依赖）
│   ├── common.py             # 宿主机 Python 校验、隔离的 Git 调用、fail-closed 配置、仓库互斥锁
│   ├── sanitize.py           # 统一路径屏蔽 + 文本/文件内容脱敏 + 掩码诊断 + 单行白名单 + gitleaks
│   ├── orca_handoff.py       # doctor / status / ensure-label / dispatch / read / reply / approve
│   └── sync_mirror.py        # status / init-mirror / review / preview / discard / pull / push / mark-synced
├── tests/                    # 自动化单元测试与真实 Git 仓库端到端对抗性回归测试
├── .github/workflows/test.yml # Linux / macOS / Windows 三平台自动化回归 CI
└── skills/
    ├── orca-loop/SKILL.md    # 完整自动化闭环总控（可用 /orca-loop 一键触发）
    ├── handoff-orca/SKILL.md # 单步 Orca 交互
    ├── verify-live/SKILL.md  # Diff 审查与本地三段式实机验收
    └── sync-mirror/SKILL.md  # 事务预览与双远端脱敏同步
```

### 2. 免配置复用本机登录态

插件本身不保存任何 Token 或密码，直接复用本机已登录的工具并在运行时自动解析上下文：

- **信任边界**：真正的安全边界是**调用方**用宿主机 Python 3 以隔离模式（`py -3 -I` / `python3 -I`）启动脚本。脚本自身也会检查解释器路径和虚拟环境前缀，发现位于目标仓库内就拒绝运行，但这只能防误用：恶意虚拟环境里的 `.pth` / `sitecustomize` 代码在脚本开始执行前就已经运行，脚本无法事后补救。
- **Orca 侧**：调用本机 Orca CLI 自动获取远程环境与仓库，并按标准化 `owner/repo` **精确匹配**（不做模糊子串匹配）；派单前直接向远端环境确认目标仓库唯一存在，再创建 Issue；启动后输出 `SESSION_ID` 与实际分支名，失败时打印可复用原 Issue 的 `[RECOVERY]` 重试命令。默认以 `--surface chat` 启动，若实际启动的是 terminal 代理会给出替代的消息发送方式。
- **Git 与 GitHub 侧**：复用本机 Git 凭据与 `gh` CLI 登录态，通过 `--git-dir` / `--git-common-dir` 兼容普通仓库、linked worktree 和 submodule；日志与体检输出会自动掩码 URL 中的内嵌凭据、查询参数和提交标题里的敏感内容，并在检测到目标 GitHub 仓为 `PUBLIC` 时发出提醒。
- **按需覆盖**：可通过本地 JSON 文件覆盖任意参数，优先级为：`命令行参数 > 项目级配置 > 全局配置 > 自动发现`。配置解析严格 fail-closed，JSON 或自定义正则有语法错误会立刻中止，绝不会静默降级脱敏规则（`enable_gitleaks` 只接受 JSON 布尔值 `true` / `false`）。

### 3. 防泄密、事务预览与隔离同步

- **文本与代码双层脱敏**：
  - 发往 Orca / Issue 的标题、正文、组装后的完整 Prompt、回复、放行证据和镜像提交说明，都会先经过统一扫描引擎，拦截私网 IPv4（含 RFC1918 / CGNAT / 链路本地）与 IPv6、私钥块、主流厂商 Token（GitHub / GitLab / OpenAI / Stripe / npm / Hugging Face / Slack / Google / AWS / JWT 等）、Bearer 头、URL 内嵌凭据、私网 SSH/SCP 地址，以及环境变量/JSON/YAML 里的敏感赋值（兼容 `apiKey` 等驼峰写法、中文紧邻、全角标点和下划线前缀变量名）；
  - 双远端推送（`push` / `init-mirror`）除了**大小写不敏感**地拦截根目录与任意子目录的 `.env*` / `*.env`（`.example` / `.sample` / `.template` 模板除外）、`secrets/`、`*.pem`、`*.key`、`*.tfvars`、`*.whl`、`id_rsa`、`.npmrc`、`.git-credentials`、`.gitmodules`、`credentials*.json` 等路径外，还会直接读取 Git 对象，扫描镜像将新收到的每一行内容（含 UTF-16/32 与中文旧编码），拦截越界符号链接，并保留 `100755` 可执行权限；最终提交的文件树与扫描过的文件树完全相同；
  - SVG 和依赖锁文件只检查 Token、私钥、私网地址等高置信度规则；图片、压缩包等已知二进制只查找内嵌 Token 并给出提示；其他无法解码的文件会以 `[UNSCANNED]` 中止，需登记白名单或加入 `allow_redact_paths`；
  - 触发拦截时只输出规则名、位置、行指纹与脱敏掩码（`*** (len=...)`），**绝不在报错中回显明文密钥**；如遇文档示例误报，可通过 `<git-common-dir>/gemini2orca-allowlist.json` 做精确到单行指纹的白名单放行（自定义规则的 ID 形如 `custom_redact_<哈希>`，按报错中显示的填写）；
  - 可在配置中开启 `gitleaks` 二次扫描，检查完整的候选文件树。一旦开启即为强制：未安装、执行出错或发现泄露都会中止推送。
- **事务式特性分支预览（单仓 & 双远端通用）**：
  - `sync_mirror.py review --branch <feat>` 在不改动工作区的前提下输出完整 Diff，审查后用 `preview --branch <feat> --apply --expect-sha <SHA>` 只应用审过的那个提交；
  - `preview` 采用三点 `merge-base` 补丁，默认在主工作区事务式应用，完整保留本地 `.env`、`node_modules` 和热重载服务（无状态项目也可传 `--isolated-worktree` 放进隔离 worktree）；补丁冲突或中途中断时自动回滚并以非零状态退出，指向仓库外或受保护路径的符号链接会被拒绝；高危路径（`scripts/`、`Makefile`、`Dockerfile`、`package.json`、`requirements*.txt`、Git hook、`AGENTS.md`、CI、数据库迁移等）会标出 `[HIGH-RISK]` 提醒先审 Diff 再跑代码；
  - 所有 Git 操作都不执行仓库自带的 hook，也不受外部 Diff 工具、颜色或签名配置影响；
  - 结束或打回时执行 `sync_mirror.py discard` 一键撤销预览补丁涉及的文件，你在试跑期间自己新建或修改的内容会保留并列出，绝不误删 `.env`。
- **SHA 绑定放行与并发安全同步**：
  - `approve` 强制要求 `--from-preview` 或显式 `--verified-sha` 以及非空脱敏验收证据，要求远程 Orca 合并前核对 `HEAD == verified_sha`，避免误合入未经验证的新提交；预览时跳过的受保护文件必须逐个查看后用 `--ack-skipped` 确认；
  - 双远端 `push` 用临时索引组装候选文件树，直接在最新校验过的远端 `remote_tip` 上生成提交，推完再校验 `git ls-remote` 一致后才原子写入同步状态；`pull --apply` 会记下 `pending_github_commit`，确保 `mark-synced` 绝不会吞掉并发期间远端新合入的提交，也不会把尚未提交的拉取误记为已同步。想放弃一次拉取用 `pull --abort`。

---

## 安装与配置

### 环境准备

- **系统**：Windows 10/11、macOS 或 Linux
- **基础工具**：Git、宿主机 Python 3.10+（Windows 推荐自带 `py` 启动器，macOS/Linux 使用 `python3`；零第三方依赖）
- **Orca 客户端**：已安装 Orca Desktop，并登录、配对好远程环境
- **GitHub CLI（可选）**：如希望自动创建和关闭 GitHub Issue，安装 `gh` 并运行一次 `gh auth login`；不需要 Issue 看板时派单加 `--no-issue` 即可

### 方式一：让 AI 帮你安装（推荐）

在 Antigravity 中打开你的项目目录，直接复制下面这段话发给它即可：

```text
请帮我按 https://github.com/Halo103109/gemini2orca 的说明安装 gemini2orca 插件到 Antigravity 全局插件目录，装完后确认插件已被识别，并运行 doctor 检查当前项目的远程 Orca 环境与登录态。
```

### 方式二：手动安装

#### 1. 安装插件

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

> 后续想更新插件，直接到插件目录跑一次 `git pull` 即可。

#### 2. 关联镜像远端（仅双远端脱敏模式需要）

如果你的项目本身就是单个 GitHub 仓库（`origin` 直接指向 GitHub），**跳过本步**直接跑第 3 步 `doctor` 即可。

如果你需要把内部主仓（`origin`）与外部脱敏镜像仓分开，先添加外部镜像远端（默认名称 `github`）：

```bash
git remote add github https://github.com/<owner>/<mirror-repo>.git
```

- **全新的空镜像分支**：运行 `init-mirror` 安全生成首个脱敏快照（不带内部历史）：
  - Windows：`py -3 -I "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\scripts\sync_mirror.py" init-mirror --execute`
  - macOS / Linux：`python3 -I "$HOME/.gemini/config/plugins/gemini2orca/scripts/sync_mirror.py" init-mirror --execute`
- **镜像分支已存在且已手动对齐**：把上面的 `init-mirror --execute` 换成 `mark-synced` 记录初始同步点即可。

#### 3. 运行 `doctor` 检查环境

在项目根目录执行（或直接让 Antigravity 帮你检查）：

- Windows (PowerShell):
  ```powershell
  py -3 -I "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\scripts\orca_handoff.py" doctor
  ```
- macOS / Linux:
  ```bash
  python3 -I "$HOME/.gemini/config/plugins/gemini2orca/scripts/orca_handoff.py" doctor
  ```

#### 4. 可选本地配置（按需）

大部分单环境场景无需手写配置。如果有多个远程 Orca 环境、本地分支与镜像基准分支不同名，或想补充项目专属敏感词/屏蔽路径，可新建本地 JSON 文件（只填需要覆盖的字段）：

- **全局配置**：`~/.gemini/config/gemini2orca.local.json`
- **单项目配置（覆盖全局）**：`<项目根目录>/.git/gemini2orca.local.json`（即 `<git-common-dir>/gemini2orca.local.json`，可用 `git rev-parse --git-common-dir` 查看实际位置）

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

> 外部命令默认 600 秒超时；仓库很大或网络很慢时，可用环境变量 `GEMINI2ORCA_CMD_TIMEOUT=<秒数>` 调整。

> `verify` 段完全可选：不配时，`verify-live` 会从当前项目的 `AGENTS.md`、`scripts/`、`package.json`、`Makefile` 等文件自动探测测试命令；探测不到时会直接询问你确认，不会瞎猜脚本路径或端口号。

---

## 注意事项与边界说明

1. **防泄密的定位与边界**  
   内置正则与路径拦截是面向日常协作的“高信噪比护栏”，并非企业级 DLP。若项目有特殊内部域名、私有包前缀或特定敏感目录，请补充进 `extra_redact_patterns` 和 `extra_blocked_paths`；对合规要求更高的团队，建议同时在本机安装 `gitleaks` 并在配置中设 `"enable_gitleaks": true`，再用 `doctor` 确认已生效。脱敏只作用于新推送的内容，已经进入镜像历史的敏感信息需要单独清理历史并轮换凭据。
2. **多人共用镜像仓时注意分分支**  
   多台机器共用同一外部镜像仓时，建议各自使用独立基准分支或独立镜像仓，避免并发推送互相覆盖；本地验收完再在主仓正常提 PR / MR 合并。
3. **不要绕过同步脚本直推镜像**  
   内部主分支通常带有 `.env` 或私有依赖历史，切勿直接 `git push` 或强推到外部镜像。如果镜像仓上有远程代理刚合并的新提交，先跑 `pull --apply`，提交后 `mark-synced`，再跑 `push --execute`。使用 Git LFS 的仓库只会推送指针文件，大文件需自行上传。
4. **本地实机测试与远程并发建议**  
   本地真机复测前需确认本地前后端和数据库服务已启动；涉及数据库迁移的远程变更请先确认是否作用于本地共享库。同一远程 Orca 环境建议同时活跃任务不超过 2 个，避免触发 API 限流。
5. **随时启停与本地自测**  
   协作规则会随插件自动启停，不改动你的全局配置。在插件根目录可随时运行自动化测试验证脚本健康度：
   ```bash
   python3 -I -B -m unittest discover -s tests -v   # Windows 使用 py -3 -I -B
   ```
   测试不访问网络，也不读取你的 Git 或插件配置。
