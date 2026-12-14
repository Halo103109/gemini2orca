# 双远端脱敏镜像参考（mirror）

本手册仅适用于需要隔离**内部主仓（`origin`）**与**外部脱敏镜像远端**的项目；单 GitHub 仓无需使用 `mirror` 子命令。

## 核心红线

- **严禁直接 `git push` 或强推内部分支到外部镜像**：内部历史常含 `.env`、私网配置或敏感提交，所有对外同步必须通过 `<g2o> mirror` 执行。
- **所有外发写操作强制 fail-closed**：缺少 `gitleaks` v8 或任一扫描命中均会中止，无降级关闭开关；仓库内自带的 `.gitleaks.toml` 与 `.gitleaksignore` 不会被采用。

## 标准同步闭环

1. **查看同步状态**：
   ```text
   <g2o> mirror status
   ```
2. **脱敏推送本地基准到外部镜像**（先干跑检查，确认后加 `--execute`）：
   ```text
   <g2o> mirror push
   <g2o> mirror push --execute
   ```
   - 外部镜像分支尚不存在时，首次 `mirror push --execute` 自动基于过滤后的 `HEAD` 创建**无父提交的初始提交**，不携带任何内部历史；
   - 后续推送在已记录的远端锚点上追加连续脱敏提交；若外部镜像领先于本地锚点，推送会被拒绝，须先完成下方拉回闭环。
3. **拉回远程已落地改动到内部主仓**（先审 Diff，再绑定 SHA 应用）：
   ```text
   <g2o> review --pull
   <g2o> mirror pull --expect-sha <SHA>
   ```
   - `mirror pull` 将外部镜像增量补丁暂存到本地分支（跳过受保护路径）；检查 `git diff --cached --stat` 并跑完本地校验后，提交本地分支并推送内部 `origin`；
   - 随后锁定同步锚点（只推进到本次拉取的精确 `<SHA>`，不吞掉并发新提交）：
     ```text
     <g2o> mirror mark-synced
     ```
   - 如需放弃尚未提交的本次拉取，执行 `<g2o> mirror abort`（本地改动过补丁文件时默认拒绝覆盖，确认后加 `--force` 先备份再还原）。

## 扫描边界（`gitleaks` v8 + 内置路径/内网护栏）

- **外发文本**：派单、打回与镜像提交说明通过 `gitleaks stdin` 扫描，并叠加私网 IP / CGNAT / 链路本地 / 内网地址检查。
- **镜像文件树**：`mirror push` 先执行 Python 敏感路径黑名单过滤（`.env*`、`*.pem`、`*.key`、`*.tfvars`、`secrets/`、`credentials*.json` 等），再以**保留原始文件名**的方式调用 `gitleaks dir` 扫描整棵候选树，并叠加私网地址检查。
- **规则边界**：SVG 与依赖锁文件沿用 `gitleaks` 上游默认规则策略；如需收紧规则或配置白名单，请仅在**全局配置**（`~/.config/gemini2orca/config.local.json`）中通过 `gitleaks_config` 指定受控规则文件。
