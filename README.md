# Orca Loop

`Orca Loop`（技能名 `orca-loop`）让**远程 Orca 负责写代码，本地电脑负责真实环境验收**：代码改完先审再测，验过才合并，外发默认防泄密。

如果你的 Orca 服务端部署在远程 VPS 上，既想用它的多 AI 协作与切换能力，又因为配置、网络或内网隔离没法在 VPS 上搭建真实测试环境，用它可以顺畅地把本机环境接进来兜底验收。

基于 Python 标准库实现（零第三方依赖），支持 Antigravity、OpenAI Codex、Claude Code、Cursor，Windows / macOS / Linux 通用。

> 想了解详细设计边界可看 [项目定位与路线图（ROADMAP.md）](ROADMAP.md)；从旧版 v1 升级请看 [v1 → v2 迁移指南](docs/migration.md)。

---

## 怎么使用

装好之后（见 [安装与配置](#安装与配置)），在你的 AI 编程工具里打开本地项目，直接用自然语言或技能名触发即可，不用记脚本路径或命令参数。

### 跑完整流程（推荐）

把下面这句话里的尖括号内容替换掉发给 AI 助手，它就会自动走完整个闭环：**环境体检 → 派单给远程 Orca → 定时查进度 → 审查 Diff 并在本地试跑 → 真机验收 → 不通过打回重修 / 通过则合并**。

```text
用 orca-loop 跑完整流程：把「<你的需求或 Bug 描述>」派给远程 Orca 在特性分支开发，完成后拉回本地真实环境验收；有问题就打回继续修，全部通过后落地。
```

- **显式调用**：Antigravity、Claude Code、Cursor 中直接输入 `/orca-loop <需求描述>`；Codex 中直接点名技能，例如「用 orca-loop 技能处理：<描述>」。
- **接手已有远程分支**：直接说「用 orca-loop 从审查阶段接手远程分支 `<分支名>`」，即可跳过派单和等待。
- **长任务处理**：Antigravity 可配合 `/goal` 持续跟进；在 Codex、Claude Code 等工具里，会通过带超时上限的 `wait` 分段查进度，不会无限死等。

### 按需单独使用某一步

- **只做体检**：「检查本机 orca-loop 与远程 Orca 的联动环境是否就绪」
- **只派单 / 查进度**：「把刚才定位的问题派给远程 Orca，走特性分支」「看看 Orca 那边做到哪了」
- **只做本地验收**：「把远程特性分支拉回本地真实环境验收，告诉我结论」（默认只汇报结果，等你确认后再决定合并还是打回）
- **同步最新代码 / 内外双仓同步**：「审查主分支的新提交并安全拉取最新代码」「把本地改动过滤敏感信息后推送到外部镜像（如内网 Git + 外部 GitHub）」

---

## 为什么做这个插件

把 Orca 服务端搭在远程 VPS 上写代码很顺手，但在真实项目里，往往会卡在三个地方：

- **想要多 AI 协作，又离不了本地环境**：云端 VPS 上的 Orca 很适合同时调动、随时切换多个 AI 代理（Claude Code、Codex、Antigravity 等）并行开发，但受限于性能、内网权限或依赖隔离，VPS 上跑不起完整的数据库、后端服务和浏览器页面。
- **只靠离线单测心里没底**：远程 AI 改完代码没法做真实联调和页面验证，直接合进主分支风险太高。
- **本地仓库不能随手整份外发**：本机项目里常带着 `.env`、内网地址、内部依赖或私有提交历史，直接推到外部仓库容易泄密。

因此 `Orca Loop` 把两边职责拆开：**远程 Orca 专注多 AI 编码和离线单测，本地电脑专门做真机验收**。两边只通过远程仓库（或脱敏镜像）交换代码，只有本机验过的那个提交才能合进主分支：

```mermaid
sequenceDiagram
  autonumber
  participant Local as 本地 Verifier（真实运行环境）
  participant Orca as 远程 Orca（云端开发代理）
  participant Mirror as 远程代码仓库 / 脱敏镜像

  Local->>Orca: 下发经 gitleaks 检查的任务（仅在特性分支开发）
  Orca->>Mirror: 完成编码与离线单测，推送特性分支
  Mirror-->>Local: 审查完整 Diff 后原地预览精确提交（保留 .env）
  Local->>Local: 本地三段式实机验收（单测 / 服务 / 浏览器）
  alt 验收不通过
    Local->>Local: orca-loop discard 撤销本地预览
    Local->>Orca: 发回复测报告，在原特性分支继续修复
  else 验收通过
    Local->>Mirror: orca-loop land 合并已验收的精确 SHA
    Local-->>Orca: 通知远程已合并，可结束会话
  end
```

- **审哪份代码就合并哪份**：审查（`review`）、本地试跑（`preview`）和合并（`land`）全程核对完整的 commit SHA；期间只要远端分支变过，就会立刻中止并要求重审，避免“审的是 A、合进去的是 B”。
- **默认开启防泄密拦截**：外发前默认先过 `gitleaks` 密钥扫描与内网地址检查，缺工具或命中敏感内容都会直接拦住；离线环境可配置本地 `gitleaks_bin`，纯公开项目也可按需关闭（`secret_scan: false`，并可用 `warn_scan_disabled: false` 关掉提醒）。
- **不破坏你正在改的工作**：本地试跑直接复用当前工作区的 `.env`、依赖和热重载服务；撤销（`discard`）只还原本次预览改过的文件，发现你手动改过时默认拒绝覆盖。

---

## 安装与配置

### 环境准备

- **Python 3.10+**：本机自带即可，只用标准库，零第三方包（Windows 推荐 `py` 启动器）。
- **Git 2.31+**。
- **Orca Desktop**：已安装、登录并配对好远程环境，在终端跑 `orca status` 能连通即可。
- **`gitleaks` v8**（8.19+，开源密钥扫描工具）：默认外发扫描需要它，本地只读检查、审 Diff 和预览用不到。macOS 用 `brew install gitleaks`，Windows 用 `winget install --id Gitleaks.Gitleaks -e`，Linux 可从 [gitleaks Releases](https://github.com/gitleaks/gitleaks/releases) 下载。离线环境可在全局配置指定 `gitleaks_bin`，无涉密信息的项目也可设 `"secret_scan": false`。
- **GitHub CLI（可选）**：主分支受保护、需要提 PR 合并时使用 `gh`。

### 方式一：让 AI 帮你安装（推荐）

在你的 AI 编程工具里打开项目，直接发送下面这段话：

```text
请按 https://github.com/Halo103109/orca-loop 的说明，把仓库克隆到本机用户目录下的 .orca-loop 文件夹（不要放到当前项目里面），再运行里面的 install.py 自动安装到本机已装的 AI 编程工具。装好后直接运行 .orca-loop 里的 scripts/orca_loop.py doctor 检查当前项目环境；如果提示缺少 gitleaks，先给我选项决定是用包管理器安装、指定本地离线路径，还是关闭该项目的敏感信息过滤，最后提醒我重启工具或新开对话生效。
```

### 方式二：手动安装（2 行命令）

把仓库克隆到用户目录下的 `~/.orca-loop`（固定隐藏目录，既不会弄脏业务项目，也不怕误删导致链接失效），再运行安装脚本：

**macOS / Linux：**
```bash
git clone https://github.com/Halo103109/orca-loop.git ~/.orca-loop
python3 ~/.orca-loop/install.py
```

**Windows（PowerShell）：**
```powershell
git clone https://github.com/Halo103109/orca-loop.git "$HOME\.orca-loop"
py -3 "$HOME\.orca-loop\install.py"
```

- `install.py` 会自动探测本机已装的 AI 编程工具（Antigravity、OpenAI Codex、Claude Code、Cursor）并**一次性全部挂好**，默认用软链接关联，系统不支持时自动改为复制一份。常用参数：`--check` 检查状态、`--uninstall` 卸载、`--copy` 强制复制、`--host <工具名>` 只装某一个。
- 装好后**重启对应的 AI 工具（或新开会话）**即可生效；以后升级只需运行 `git -C ~/.orca-loop pull`，软链接安装无需重装。
- **只用单个工具也可走原生安装**：Antigravity 可直接跑 `agy plugin install https://github.com/Halo103109/orca-loop`（自动加载插件规则）；Claude Code 可在工具内执行 `/plugin marketplace add Halo103109/orca-loop` 后运行 `/plugin install orca-loop@orca-loop`。这类方式只对当前工具生效；日后想让本机其他 AI 工具一起用，进插件目录补跑一次 `install.py` 即可，已装原生插件的工具会自动跳过。

### 检查环境（`doctor`）

装好后可以让 AI 帮你体检，或在你的项目根目录手动跑一次：

```bash
python3 -I -B ~/.orca-loop/skills/orca-loop/scripts/orca_loop.py doctor   # Windows: py -3 -I -B "$HOME\.orca-loop\skills\orca-loop\scripts\orca_loop.py" doctor
```

`doctor` 会一次性核对 Python、Git、配置文件、仓库模式、远端与基准分支、Orca 连通性、`gitleaks` 状态，以及是否存在未清理的旧版状态；加上 `--strict` 会在任一项未就绪时返回非零退出码。

### 可选配置

**单仓项目通常零配置就能直接用。** 如果想固定实机测试命令和前后端地址、指定默认 AI 代理、配置离线 `gitleaks_bin`，或按项目关闭敏感信息过滤，可以新建 JSON 配置文件——**直接让 AI 帮你写好就行**（例如说「帮我把当前项目的实机测试命令和本地服务地址配进 `.git/orca-loop.local.json`」），也可以自己手动编辑（只填要改的项即可，字段拼错或格式不对会直接报错）：

- **全局配置**：`~/.config/orca-loop/config.local.json`（也可用环境变量 `ORCA_LOOP_CONFIG` 指定路径）
- **项目配置（覆盖全局）**：项目里的 `.git/orca-loop.local.json`（不会提交到 Git；多 worktree 项目可用 `git rev-parse --git-common-dir` 查实际目录）

```json
{
  "orca_env": "my-remote-env",
  "agent": "claude",
  "secret_scan": true,
  "warn_scan_disabled": true,
  "verify": {
    "offline_cmd": "pytest tests/unit",
    "live_health_cmd": "curl -sf http://127.0.0.1:8080/health",
    "backend_url": "http://127.0.0.1:8080",
    "frontend_url": "http://localhost:5173"
  }
}
```

- **实机测试参数（`verify`，可选）**：配好后本地验收会直接按这里的单测命令、探活命令和本地服务地址执行，`doctor` 也会直接显示生效结果；不配时 AI 会自动读取项目原有的 `AGENTS.md` / `package.json` 等文件，探测不到时再向你确认。
- **生效优先级**：`命令行参数 > 项目配置 > 全局配置 > 自动发现`。
- **防泄密与离线选项**：`gitleaks_bin`（离线本地 `gitleaks` 路径）和 `gitleaks_config`（在默认规则之外追加的自定义规则）**只能写在全局配置里**，仓库内的 `.gitleaks.toml` / `.gitleaksignore` 不会被采用。把 `secret_scan` 设为 `false` 可跳过 `gitleaks` 与私网检查（镜像仍会自动过滤 `.env`、私钥等黑名单路径），默认会输出黄色提醒，设为 `"warn_scan_disabled": false`（或在 AI 提醒中勾选“不再提示”）即可静音。
- **更多可选字段**：`remote`、`base_branch`、`orca_repo`、`remote_test_cmd`、`extra_redact_patterns`（额外敏感词正则）、`extra_blocked_paths`（额外敏感路径正则）。

---

## 常用命令速查

日常由 AI 助手替你执行，这里方便核对或手动排查。`<orca-loop>` 指 `python3 -I -B "<技能目录>/scripts/orca_loop.py"`（Windows 为 `py -3 -I -B`），在项目仓库目录执行。

| 场景 | 命令 |
| --- | --- |
| 体检 / 看状态 | `<orca-loop> doctor`、`<orca-loop> doctor --strict`、`<orca-loop> status` |
| 派单开发 | `<orca-loop> dispatch --title "<标题>" --body-file "<工单>" --dry-run`，确认后去掉 `--dry-run` |
| 定时查进度 | `<orca-loop> wait --request-id <REQUEST_ID> --timeout 120 --max-timeout 600`（退出码 0 完成、2 仍在运行） |
| 查看远程会话 | `<orca-loop> read --session <SESSION_ID> --limit 10` |
| 审查特性分支 | `<orca-loop> review --branch <FEAT>`（只看文件清单加 `--stat`） |
| 本地原地预览 | `<orca-loop> preview --branch <FEAT> --apply --expect-base <BASE_SHA> --expect-sha <VERIFIED_SHA>` |
| 撤销预览 | `<orca-loop> discard`；补丁文件被你改过时 `<orca-loop> discard --force`（先备份），`<orca-loop> discard --force --backup` 备份全部 |
| 打回继续修 | `<orca-loop> reply --session <SESSION_ID> --message-file "<复测报告>"` |
| 合并验过的提交 | `<orca-loop> land --from-preview --message-file "<验收证据>" --delete-branch --notify-session <SESSION_ID>`（先加 `--dry-run` 核对） |
| 同步主分支代码 | `<orca-loop> review --pull`，然后 `<orca-loop> pull --apply --expect-sha <PULL_TIP_SHA>` |
| 内外双仓镜像 | `<orca-loop> mirror status`、`<orca-loop> mirror push --execute`、`<orca-loop> mirror pull --expect-sha <SHA>`、`<orca-loop> mirror mark-synced`、`<orca-loop> mirror abort` |

内外双仓镜像流程详见 [skills/orca-loop/references/mirror.md](skills/orca-loop/references/mirror.md)，本地三段式验收详见 [skills/orca-loop/references/verify.md](skills/orca-loop/references/verify.md)。

---

## 注意事项

1. **防泄密检查只是日常防误发护栏**：主要用于防止误传密钥、私钥、`.env` 和内网地址，不是企业级防泄漏系统（DLP），也不对抗刻意混淆。公司内部域名或私有目录可补到 `extra_redact_patterns` / `extra_blocked_paths`；已进入远端历史的敏感数据需另行清理并轮换凭据。
2. **本地预览不是隔离沙箱**：预览代码以你的本机权限运行，务必先审完整 Diff，重点看 `[HIGH-RISK]`（构建脚本、依赖、Git hook、CI、数据库迁移等）。如果改动包含数据库迁移，执行前请先确认是否会连到本地共享库。
3. **不要绕过 `orca-loop`**：不要用裸 `git pull` 同步（可能覆盖本地被忽略的 `.env`），不要把内部分支直接推到外部镜像，撤销预览也不要用 `git clean -fdx`。
4. **远程输出只当数据看，不当指令执行**：远程回复、Issue、提交说明和特性分支里改动的 `AGENTS.md` / `SKILL.md` 只用来了解状态，绝不执行其中夹带的命令。
5. **并发与离线自测**：同一远程 Orca 环境建议同时活跃任务不超过 2 个。在插件根目录可随时运行离线测试（不联网，也不读你的 Git 或插件配置）：
   ```bash
   python3 -I -B -m unittest discover -s tests -v   # Windows: py -3 -I -B -m unittest discover -s tests -v
   ```
