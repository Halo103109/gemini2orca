# Gemini2Orca

> **连接本地 Antigravity 与远程 Orca 的协同开发与实机验收插件**

`Gemini2Orca` 是一个 [Antigravity](https://antigravity.google) 插件，用于衔接本地真实运行环境（Antigravity）与远程云端开发代理（Orca）：由远程代理负责编码和单元测试，在本地真实环境验证通过后再放行合并，同时隔离敏感文件与内网信息。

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

### 解决什么问题

在“远程云端编码 + 本地真实环境联调”的混合研发模式中，常见三类痛点：

1. **验证缺位**：远程代理无法访问本地数据库、内网依赖或真实前端页面，仅靠离线单测容易出现“假完成”。
2. **泄密风险**：直接将内部仓库同步至外部开发镜像或向远程代理粘贴日志，容易意外泄露 `.env`、私网 IP、密钥或内部二进制包。
3. **接入繁琐**：每个项目重复维护同步脚本、派单提示词与人工记忆规则，跨项目复用和维护成本高。

`Gemini2Orca` 将 **派单协作（`handoff-orca`）**、**实机验收流水线（`verify-live`）** 与 **双端脱敏同步（`sync-mirror`）** 打包为一个零侵入插件，通过**特性分支验收门禁**强制确保每项改动经本地真机复测通过后方可合入主分支。

---

## 技术实现

### 1. 标准插件结构（零侵入业务仓库）

插件遵循 Antigravity 原生插件规范，所有规则、技能与执行脚本均自包含在插件目录内，无需向业务仓库注入忽略脚本或修改全局 `GEMINI.md`：

```text
gemini2orca/
├── plugin.json                     # 插件清单、图标与快捷提示词声明
├── assets/logo.svg                 # 插件矢量图标
├── rules/AGENTS.md                 # 常驻协作门禁规则（随插件启停自动生效）
└── skills/
    ├── handoff-orca/               # 远程派单、进度查询、打回与放行闭环
    │   ├── SKILL.md
    │   └── scripts/orca_handoff.{ps1,cmd}
    ├── verify-live/                # 本地三段式实机验收流水线（离线门禁 → 探活 → 真机复测）
    │   └── SKILL.md
    └── sync-mirror/                # 内部主仓 ↔ 脱敏镜像仓双向增量同步与特性分支试跑
        ├── SKILL.md
        └── scripts/sync_mirror.{ps1,cmd}
```

### 2. 零配置上下文与登录态继承

插件不存储、不要求复制任何明文 Token 或账号密码，运行期直接复用本机已就绪的工具链认证会话，并自动探测仓库上下文：

- **Orca 客户端继承**：定位本机 Orca CLI（`orca.exe`），调用 `orca environment list --json` 选取已配对的远程环境（单环境自动选定，多环境按最近活跃排序），再调用 `orca repo list --environment <env> --json`，结合镜像仓库 Slug（`owner/repo`）自动匹配远端目标仓。
- **Git / GitHub 继承**：直接复用本机 Git Credential Manager 与 `gh` CLI 系统密钥环（keyring）；自动解析当前工作区的 `HEAD` 分支与 `git remote -v` 中指向镜像远端的仓库标识。
- **配置优先级**：支持按需覆写，优先级为 `CLI 参数 > 项目级配置 > 全局级配置 > 自动发现`。

### 3. 双层脱敏与隔离同步机制

- **文本级脱敏门禁（`Assert-SanitizedText`）**：在 `dispatch`、`reply`、`approve` 发出前强制扫描标题与正文，一旦命中 RFC1918 私网 IP（`10.*` / `172.16-31.*` / `192.168.*`）、私钥块（`BEGIN ... PRIVATE KEY`）、敏感环境变量赋值、私网 Git SSH 地址、`.whl` 包名或用户自定义正则，立即以非零退出码阻断发送。
- **路径级隔离同步（Isolated Worktree + Anchor）**：
  - 双向同步通过 `.git/github-sync-state.json` 记录本地与镜像双端锚点；
  - 推送时在临时隔离 `git worktree` 中仅同步通过白名单过滤的增量文件，提交前对整棵镜像树执行全量路径二次断言，强制阻断 `.env`、`.env.*`（`.env.example` 除外）、`backend/wheels/`、`data/`、`*.whl`、`*.pem`、`*.key` 等敏感路径；
  - 拉取未合入的远程特性分支（`pull -Branch <branch> -Apply`）采用 3-way 增量补丁试跑，且**绝不移动同步锚点**，验收失败可无痛回滚。

---

## 安装与配置

### 前置条件

- **操作系统**：Windows 10 / 11（内置 Windows PowerShell 5.1+）
- **基础工具**：Git（已配置本机凭据）、Python 3（优先复用目标仓库 `.venv`）
- **Orca 客户端**：已安装 Orca Desktop 并完成至少一个远程环境的登录与配对
- **GitHub CLI（可选）**：如需自动联动 GitHub Issues 看板，安装 `gh` 并执行一次 `gh auth login`；如不需要 Issue 看板，派单时传入 `-NoIssue` 即可跳过

### 1. 安装插件

任选其一安装到 Antigravity 全局插件目录（安装后自动加载，无需重启，可在 **Customizations → Installed** 页面查看与启停）：

- **方式 A：通过 Antigravity CLI 安装**
  ```bash
  agy plugin install https://github.com/Halo103109/gemini2orca
  ```
- **方式 B：通过 Git 直接克隆**
  ```powershell
  git clone https://github.com/Halo103109/gemini2orca.git "$env:USERPROFILE\.gemini\config\plugins\gemini2orca"
  ```

> 后续升级只需在插件目录执行 `git pull`。

### 2. 准备目标业务仓库

确保目标本地仓库已完成以下基础配置：

1. 存在内部主远端（通常为 `origin`）与外部脱敏镜像远端（默认名称 `github`，或任意指向 `github.com` 的 remote）：
   ```powershell
   git remote add github https://github.com/<owner>/<mirror-repo>.git
   ```
2. 首次建立双端基线对齐后，在目标仓库根目录执行一次锚点初始化：
   ```powershell
   & "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\sync-mirror\scripts\sync_mirror.cmd" mark-synced
   ```

### 3. 运行一键体检（验证登录态与自动发现）

在目标业务仓库根目录执行（或在 Antigravity 对话中直接触发体检提示词）：

```powershell
& "$env:USERPROFILE\.gemini\config\plugins\gemini2orca\skills\handoff-orca\scripts\orca_handoff.cmd" doctor
```

体检会输出自动发现的仓库路径、当前基准分支、镜像远端与仓库 Slug、Orca CLI 可用性、远程环境与匹配仓库以及 `gh` 登录状态。

### 4. 可选配置覆写

当本机配对了多个远程 Orca 环境、需要固定默认 Agent/标签，或希望为特定项目追加自定义敏感词规则时，可按需创建 JSON 配置文件（所有字段均为可选，未填写项继续走自动发现）：

- **全局默认**：`%USERPROFILE%\.gemini\config\gemini2orca.local.json`
- **项目级覆写（优先于全局）**：`<项目根目录>\.git\gemini2orca.local.json`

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
  ]
}
```

### 5. 在 Antigravity 中使用

启用插件后，在目标业务工作区中直接用自然语言发出指令即可自动调用对应技能：

- **环境检查**：「检查本机 `gemini2orca` 联动环境与登录态是否就绪」
- **脱敏派单**：「将刚才定位到的渲染问题脱敏派单给远程 Orca 开发，走特性分支」
- **进度跟踪**：「查看当前远程 Orca 任务的执行状态与最新回复」
- **实机复测与放行**：「拉取远程特性分支到本地真实环境复测，通过后放行合入并完成双端同步」

---

## 注意事项

1. **多终端并发分支隔离**  
   当多名开发者或多台终端同时对接同一外部镜像仓库时，建议各自使用独立的开发基准分支（如 `dev-<name>`）或独立的镜像仓库，避免并发执行 `sync_mirror push` 产生远端覆盖冲突；本地验收完毕后再通过内部主仓 MR/PR 合入主干。
2. **严禁绕过脱敏同步直接强推**  
   切勿将包含 `.env`、内部依赖包或私有历史的内部主分支直接 `git push` 或 `--force` 推送至外部镜像远端。当镜像远端存在未拉取提交时，请始终先执行 `sync_mirror pull` 对齐，再执行 `push`。
3. **补充项目专属敏感词正则**  
   内置脱敏门禁覆盖通用私网 IP、私钥、常见环境变量与 `.whl` 包名；对于企业内部域名、专有项目代号或内部组件前缀，强烈建议在本地配置文件的 `extra_redact_patterns` 中显式补充正则。
4. **本地实机验收服务依赖**  
   `verify-live` 仅负责编排与核验，执行前需确保目标项目的本地后端、前端、数据库等真实服务已就绪；如涉及数据库表结构变更，需遵循项目自身的数据库变更审批红线。
5. **平台兼容性**  
   当前版本内置执行脚本基于 Windows PowerShell 5.1+（`.ps1` / `.cmd`）实现，兼容默认执行策略受限的 Windows 环境；macOS / Linux 用户可参考脚本内的 `orca` / `git` / `gh` 调用协议自行封装 Shell 入口。
6. **插件启停与规则作用域**  
   `rules/AGENTS.md` 随插件启用状态自动挂载与卸载，不会修改用户的全局配置文件。在不需要远程 Orca 联动的场景下，可在 Antigravity **Customizations → Installed** 页面随时一键停用。
