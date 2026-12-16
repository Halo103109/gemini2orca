# 从旧版（v1 / `gemini2orca`）迁移到 `orca-loop` v2.2 指南

`orca-loop`（原名 `gemini2orca`）在 v2 将原本拆分的双脚本与四技能收口为**单一自包含技能 `skills/orca-loop/` + 统一 CLI `orca_loop.py`**，全面交由 `gitleaks` v8 负责外发密钥扫描，并改为本地 `orca-loop land` 直接快进落地已验收提交。

## 1. CLI 命令对照

| v1.1.0 命令 | `orca-loop` 命令（`<orca-loop>` = `<skill_dir>/scripts/orca_loop.py`） | 说明 |
| --- | --- | --- |
| `orca_handoff.py doctor / status / dispatch / wait / read / reply` | `<orca-loop> doctor / status / dispatch / wait / read / reply` | 合并至单一入口，新增 `--json` |
| `orca_handoff.py approve --from-preview ...` | `<orca-loop> land --from-preview --message-file <F> [--delete-branch] [--notify-session <ID>]` | 本地直接快进推送已验收 SHA；受保护分支提示 `gh pr create` |
| `sync_mirror.py review / preview / discard / pull` | `<orca-loop> review / preview / discard / pull` | 单仓通用流程保持一致，绑定完整 SHA |
| `sync_mirror.py init-mirror [--execute]` | `<orca-loop> mirror push [--execute]` | 首次推送自动创建无父提交，不再单独分命令 |
| `sync_mirror.py status / push / pull / mark-synced / pull --abort` | `<orca-loop> mirror status / push / pull --expect-sha <SHA> / mark-synced / abort [--force]` | 双远端命令统一归入 `mirror` 子命令组 |

**已移除选项**：`ensure-label`、`--isolated-worktree`（改用手工 `git worktree add --detach "<dir>" <SHA>`）、`--ack-skipped`、`--no-expect-sha`。

## 2. 技能合并与跨工具安装

- `handoff-orca`、`verify-live`、`sync-mirror` 与 `orca-loop` 已合并为唯一的 `skills/orca-loop/`（内含 `scripts/` 与按需加载的 `references/`）。
- 升级后在仓库根目录运行标准库安装器注册到本机已装的 AI 编程工具（默认创建软链 / Windows 目录联接，失败自动回退受管复制）：
  ```bash
  python3 -I -B install.py --host auto   # Windows: py -3 -I -B install.py --host auto
  python3 -I -B install.py --check       # 校验安装状态；卸载用 --uninstall，强制复制用 --copy
  ```
- 若安装器提示技能目录中残留旧版 `handoff-orca`、`verify-live`、`sync-mirror`，请按提示手工移除以免重复触发。

## 3. 配置与扫描迁移

- **`gitleaks` v8 默认外发必选（可按需配置）**：`dispatch`、`reply`、`land`（通知）、`mirror push` 默认要求本机已安装 `gitleaks` v8（离线环境可在全局配置指定 `gitleaks_bin`，确认无涉密信息的项目可显式设 `"secret_scan": false`）；本地只读与清理命令（`doctor`、`review`、`preview`、`discard`、`pull`）不依赖 `gitleaks`。
- **配置文件路径**：全局配置依次读取 `ORCA_LOOP_CONFIG` → `~/.config/orca-loop/config.local.json`；项目配置为 `<git-common-dir>/orca-loop.local.json`（从 `gemini2orca` 升级时直接迁移重命名即可；双远端镜像状态文件 `g2o-mirror.json` 更名为 `orca-loop-mirror.json`）。
- **清理已废弃配置项**：移除 `enable_gitleaks`、`allow_redact_paths`、`replace_allow_redact_paths`、旧版键名别名以及 `<git-common-dir>/gemini2orca-allowlist.json`。自定义扫描规则或误报放行统一通过全局配置中的 `gitleaks_config` 管理。

## 4. 在途 v1 状态保护与回滚

- **先结清再升级**：升级前如存在尚未撤销的 v1 预览或未确认的双远端拉取，请先用 v1.1.0 执行 `sync_mirror.py discard`、或完成 `mark-synced` / `pull --abort`；v2.0.0 写命令检测到未清理的 v1 在途状态会主动中止以保护现场。
- **回滚方式**：如需退回 v1.1.0，在插件克隆目录执行 `git checkout v1.1.0`，并恢复旧版技能链接即可。
