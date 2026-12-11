# AGENTS.md

## 项目概述

- **项目名称**：`astrbot_plugin_github_star_verify`（AstrBot `aiocqhttp` 插件，当前版本 `v3.0.1`）
- **核心功能**：基于 GitHub Star 状态与 GitHub OAuth 本人身份核验控制 QQ 群成员准入，支持 `@` 验证模式与 Cloudflare Worker OAuth 实名验证 + 禁言解禁模式。
- **技术栈**：Python（AstrBot 插件主体、SQLite 持久化、Pillow/卡片渲染）、JavaScript / Cloudflare Workers（`oauth_worker/`）。

## 构建与开发命令

### Python 插件端
- 运行测试（需在已安装 `pytest` 的环境执行）：
  ```bash
  pytest -q
  ```

### Cloudflare Worker 端（在 `oauth_worker/` 目录下执行）
- 运行 Worker 单元测试：
  ```bash
  npm test
  ```
- 本地调试：
  ```bash
  npm run dev
  ```
- 部署到 Cloudflare Workers：
  ```bash
  npm run deploy
  ```

## 架构概览

- `main.py`：AstrBot 插件主入口，处理入群申请审核、入群禁言/解禁、命令路由（`/github ...`）、定时轮询与超时踢出。
- `github_manager.py`：GitHub API 交互、Star 状态校验、SQLite 数据持久化（`user_bindings`、群组规则、待验证会话与申请记录）。
- `oauth_client.py`：与 `oauth_worker` 通信的客户端逻辑，负责生成 HMAC 签名 OAuth 链接与轮询验证结果。
- `profile_card.py`：1280px 高清 PNG GitHub 主页预览卡片渲染器，用于入群申请播报。
- `_conf_schema.json`：AstrBot WebUI 配置项定义（`verification_mode`、`group_rules`、`oauth_worker_url`、`oauth_secret` 等）。
- `oauth_worker/`：独立的 Cloudflare Worker 服务（`src/` 源码、`test/worker.test.js` 测试、`wrangler.toml.example` 配置模板）。
- `tests/`：插件端测试目录（如 `tests/test_oauth_mode.py`）。

## 开发约定

- **最小权限原则**：OAuth 仅申请 `read:user` 只读权限，绝不替用户修改仓库或自动点 Star。
- **全局 1 对 1 绑定**：`user_bindings` 表通过数据库唯一约束强制保证全局「1 个 QQ ↔ 1 个 GitHub 账号」（大小写不敏感，跨群生效）。
- **多群规则**：优先使用 `group_rules`（`template_list`）区分「Star 验证群（指定仓库）」与「仅身份验证群（无仓库、不要求 Star）」，兼容旧版 `group_repo_map`。
- **持久化恢复**：入群申请、群组规则与待验证 OAuth 会话均写入 SQLite，确保插件重启后可自动恢复轮询与超时处理。

## 测试与验证要求

- 修改插件端 Python 逻辑后，运行 `tests/test_oauth_mode.py` 验证核心流程。
- 修改 `oauth_worker/` 逻辑后，在 `oauth_worker/` 目录运行 `npm test`（`node --test test/worker.test.js`）。

## 提交与发布规则

- **Commit 规范**：采用 Conventional Commits 风格（参考仓库历史：`feat:`、`fix:`、`feat!:`、`chore: release vX.Y.Z`）。
- **版本同步**：发布新版本时同步更新 `metadata.yaml` 中的 `version` 字段。

