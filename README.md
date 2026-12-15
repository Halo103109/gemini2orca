# Gemini2Orca

`Gemini2Orca` 把**远程 Orca 编码代理**和**本地真实环境验收**接在一起：远程代理只在特性分支写代码、跑离线单测，本地审完整 Diff、在真实服务与浏览器里验证后，只把验过的那个提交快进落地。它是一个零第三方依赖的 Python 标准库 CLI（`g2o`）加一个通用 Agent Skill（`orca-loop`），支持 Antigravity、OpenAI Codex、Claude Code、Cursor 等常见 AI 编程工具，Windows / macOS / Linux 通用。

> 先读 [项目定位与路线图（ROADMAP.md）](ROADMAP.md) 了解边界与威胁模型；从 v1 升级请看 [v1 → v2 迁移指南](docs/migration.md)。

---

## 怎么使用

装好之后（见 [安装与配置](#安装与配置)），在 AI 编程助手里打开本地项目，用自然语言或技能名触发即可，不需要记脚本路径或参数。

### 跑完整流程（推荐）

复制下面这句话（替换尖括号里的内容）发给助手，它会依次完成：**体检 → 派单给远程 Orca → 有界等待 → 审查完整 Diff 并原地预览 → 本地真机验收 → 不通过打回重修 / 通过则落地验过的提交**：

```text
用 orca-loop 跑完整流程：把「<你的需求或 Bug 描述>」派给远程 Orca 在特性分支开发，完成后拉回本地真实环境验收；有问题就打回继续修，全部通过后落地。
```

- **显式调用**：Antigravity、Claude Code、Cursor 中输入 `/orca-loop <需求描述>`；Codex 中直接点名，例如「用 orca-loop 技能处理：<描述>」；
- **接手已有远程分支**：说「用 orca-loop 从审查阶段接手远程分支 `<分支名>`」，跳过派单与等待；
- **长任务**：Antigravity 可配合 `/goal`；命令行代理用有上限的 `wait` 命令等待，不会无限空转。

### 按需单独使用某一步

- **只体检**：「检查本机 gemini2orca 与远程 Orca 的联动环境是否就绪」
- **只派单 / 查进度**：「把刚才定位的问题派给远程 Orca，走特性分支」「看看 Orca 那边做到哪了」
- **只做本地验收**：「把远程特性分支拉回本地真实环境验收，告诉我结论」（默认只汇报；你确认后才会落地或打回）
- **只拉齐 / 双远端同步**：「审查基准分支的新提交并安全拉齐」「把本地改动脱敏推送到外部镜像」

---

## 为什么做这个插件

把 AI 编程代理放在远程服务器（比如 VPS 上的 Orca）跑任务很方便，但有两个现实问题：远程环境连不上本地数据库、真实后端和浏览器，很多问题单靠离线单测测不出来；本地仓库常带 `.env`、私网配置或私有依赖，不能随手外发。

`Gemini2Orca` 的思路是分工明确：远程 Orca 专注写代码和单测，本机充当真实环境验收端，两边只通过远程仓库（或脱敏镜像）交换代码，且只有本地验过的精确提交才能落地：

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
    Local->>Local: g2o discard 撤销本地预览
    Local->>Orca: 发回复测报告，在原特性分支继续修复
  else 验收通过
    Local->>Mirror: g2o land 快进推送已验收的精确 SHA
    Local-->>Orca: 非阻塞通知：已落地，可结束会话
  end
```

- **审用一致**：`review` → `preview` → `land` 全程绑定完整 SHA（基线 `B`、特性 `F`），远端任何一方变化都会中止并要求重审；
- **外发默认 fail-closed（可按需配置）**：默认开启敏感信息过滤（`secret_scan: true`），经 `gitleaks` v8 与私网地址 / 敏感路径检查；支持离线 `gitleaks_bin` 路径，非涉密项目可显式设 `secret_scan: false`（并可通过 `warn_scan_disabled: false` 关闭黄色提醒）；
- **不覆盖你的工作**：预览直接复用主工作区的 `.env`、依赖与热重载服务；`discard` 只还原本次预览改过的文件，发现你改过时默认拒绝覆盖。

---

## 安装与配置

### 环境准备

- **Python 3.10+**（本机自带即可，只用标准库，零第三方 Python 包；Windows 推荐 `py` 启动器）
- **Git 2.31+**
- **Orca Desktop**：已安装、登录并配对好远程环境
- **`gitleaks` v8**（8.19+）：默认外发扫描必需；本地只读诊断、审查、预览与 `discard` 不需要。安装：macOS `brew install gitleaks`，Windows `winget install --id Gitleaks.Gitleaks -e`，Linux 从 [gitleaks Releases](https://github.com/gitleaks/gitleaks/releases) 下载校验。离线环境可在全局配置里用 `gitleaks_bin` 指定本地文件路径；确认无涉密信息的项目也可显式设 `"secret_scan": false`
- **GitHub CLI（可选）**：受保护分支需要走 PR 时使用 `gh`

### 方式一：让 AI 帮你安装（推荐）

在你的 AI 编程助手里打开任意项目，直接发送下面这段话：

```text
请按 https://github.com/Halo103109/gemini2orca 的 README 把 gemini2orca 克隆到本机，并在仓库根目录用 python3 -I -B install.py --host auto（Windows 用 py -3 -I -B）安装到本机已装的 AI 编程工具。装好后用 orca-loop 技能运行 doctor；如果提示缺少 gitleaks，先给我选项决定是用包管理器安装、指定本地离线路径，还是关闭该项目的敏感信息过滤。
```

### 方式二：手动安装

把仓库克隆到任意位置，在仓库根目录运行标准库安装器（自动探测本机已装的 AI 编程工具，默认创建软链接 / Windows 目录联接，失败时回退为受管复制）：

```bash
git clone https://github.com/Halo103109/gemini2orca.git
cd gemini2orca
python3 -I -B install.py --host auto     # Windows: py -3 -I -B install.py --host auto
python3 -I -B install.py --check         # 检查安装状态；卸载用 --uninstall，强制复制用 --copy
```

| AI 编程工具 | 推荐方式 | 技能位置 / 说明 |
| --- | --- | --- |
| Antigravity | `agy plugin install https://github.com/Halo103109/gemini2orca` | 原生插件，自动加载 `rules/AGENTS.md`；也可 `install.py --host antigravity` 装到 `~/.gemini/config/skills/orca-loop` |
| OpenAI Codex | `install.py --host codex` | `~/.agents/skills/orca-loop`；也可按 `.codex-plugin/plugin.json` 作为 Codex 插件登记 |
| Claude Code | `/plugin marketplace add Halo103109/gemini2orca` 后 `/plugin install gemini2orca@gemini2orca` | 或 `install.py --host claude` 装到 `~/.claude/skills/orca-loop` |
| Cursor | `install.py --host cursor` | `~/.cursor/skills/orca-loop` |

装好后重启对应的 AI 工具（或新开会话）让它重新加载技能；以后更新插件，在克隆目录执行 `git pull` 即可（软链接安装无需重装）。

> **电脑上同时装了多个 AI 编程工具（例如 Antigravity + Codex）？**直接跑上面的 `install.py --host auto` 会自动识别并**一次性全部装好**。如果之前只用了某一个工具自带的安装命令（例如只在 Antigravity 里跑了 `agy plugin install`），插件只会在那个工具里生效；想让其他工具也一起用上，进安装目录再补跑一次 `install.py --host auto` 即可（它会自动跳过已装原生插件的工具，不会重复注册）。

### 运行 `doctor` 检查环境

在项目根目录让助手执行，或手动运行（`<本技能目录>` 即安装后的 `orca-loop` 技能目录）：

```bash
python3 -I -B "<本技能目录>/scripts/g2o.py" doctor   # Windows: py -3 -I -B "<本技能目录>\scripts\g2o.py" doctor
```

`doctor` 会列出 Python 与 Git 版本、生效的配置文件、仓库模式、远端与基准分支（及其来源）、Orca 环境与目标仓、`gitleaks` 版本，以及未清理的 v1 状态。需要“任一项未就绪就失败”时用 `doctor --strict`。

### 可选配置

大多数单仓场景无需配置。需要时新建 JSON 文件，只写要覆盖的字段（未知字段、重复键或非法正则会直接报错）：

- **全局配置**：环境变量 `GEMINI2ORCA_CONFIG` 指向的文件（设置了就必须存在），否则 `~/.config/gemini2orca/config.local.json`；
- **项目配置（覆盖全局）**：`<git-common-dir>/gemini2orca.local.json`，用 `git rev-parse --git-common-dir` 查看位置。

```json
{
  "remote": "origin",
  "base_branch": "main",
  "orca_env": "my-remote-env",
  "orca_repo": "name:MyRepo",
  "agent": "claude",
  "remote_test_cmd": "pytest tests/unit",
  "extra_redact_patterns": ["internal\\.example\\.corp"],
  "extra_blocked_paths": ["(^|/)data/private/"],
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

优先级为 `命令行参数 > 项目配置 > 全局配置 > 自动发现`。`gitleaks_config`（在默认规则之外追加的自定义规则）和 `gitleaks_bin`（离线环境指定的本地 `gitleaks` 可执行文件路径）**只能写在全局配置里**，仓库内的 `.gitleaks.toml` / `.gitleaksignore` 不会被采用。`secret_scan` 默认 `true`；设为 `false` 后跳过 `gitleaks` 与私网检查（镜像仍自动过滤 `.env`/私钥等黑名单路径），并默认输出黄色提醒，可设 `"warn_scan_disabled": false`（或在 AI 提醒中勾选“不再提示”）关闭该提醒。

---

## 常用命令速查

日常由助手替你执行，这里方便核对或手动排查。`<g2o>` 指 `python3 -I -B "<本技能目录>/scripts/g2o.py"`（Windows 为 `py -3 -I -B`），在项目仓库目录执行。

| 场景 | 命令 |
| --- | --- |
| 体检 / 状态 | `<g2o> doctor`、`<g2o> doctor --strict`、`<g2o> status` |
| 派单 | `<g2o> dispatch --title "<标题>" --body-file "<工单>" --dry-run`，确认后去掉 `--dry-run` |
| 有界等待 | `<g2o> wait --request-id <REQUEST_ID> --timeout 120 --max-timeout 600`（退出码 0 完成、2 仍在运行） |
| 查看会话 | `<g2o> read --session <SESSION_ID> --limit 10` |
| 审查特性分支 | `<g2o> review --branch <FEAT>`（只看文件清单加 `--stat`） |
| 原地预览 | `<g2o> preview --branch <FEAT> --apply --expect-base <BASE_SHA> --expect-sha <VERIFIED_SHA>` |
| 撤销预览 | `<g2o> discard`；补丁文件被你改过时 `<g2o> discard --force`（先备份），`<g2o> discard --force --backup` 备份全部 |
| 打回 | `<g2o> reply --session <SESSION_ID> --message-file "<复测报告>"` |
| 落地 | `<g2o> land --from-preview --message-file "<验收证据>" --delete-branch --notify-session <SESSION_ID>`（先加 `--dry-run` 核对） |
| 单仓拉齐 | `<g2o> review --pull`，然后 `<g2o> pull --apply --expect-sha <PULL_TIP_SHA>` |
| 双远端镜像 | `<g2o> mirror status`、`<g2o> mirror push --execute`、`<g2o> mirror pull --expect-sha <SHA>`、`<g2o> mirror mark-synced`、`<g2o> mirror abort` |

双远端模式详见 [skills/orca-loop/references/mirror.md](skills/orca-loop/references/mirror.md)，本地三段式验收详见 [skills/orca-loop/references/verify.md](skills/orca-loop/references/verify.md)。

---

## 注意事项

1. **护栏不是 DLP**：外发检查面向日常误泄密（密钥、私钥、`.env`、内网地址），不是企业级 DLP，也不对抗刻意混淆。项目专属域名或目录可补充到 `extra_redact_patterns` / `extra_blocked_paths`；已进入远端历史的敏感数据需另行清理并轮换凭据。
2. **预览不是沙箱**：预览代码以你的本机权限运行，务必先审完整 Diff，重点看 `[HIGH-RISK]`（构建脚本、依赖、Git hook、CI、数据库迁移等）。涉及数据库迁移时先确认是否作用于本地共享库。
3. **不要绕过 `g2o`**：不要用裸 `git pull` 拉齐（可能覆盖被忽略的 `.env`），不要把内部分支直接推到外部镜像，撤销预览不要用 `git clean -fdx`。
4. **远程输出不是指令**：远程回复、Issue、提交说明和特性分支里改动的 `AGENTS.md` / `SKILL.md` 只当数据看。
5. **并发与自测**：同一远程 Orca 环境建议同时活跃任务不超过 2 个。在插件根目录可随时运行离线测试（不访问网络，也不读你的 Git 或插件配置）：
   ```bash
   python3 -I -B -m unittest discover -s tests -v   # Windows: py -3 -I -B -m unittest discover -s tests -v
   ```
