# 🤖 QQ群GitHub Star验证插件

<div align="center">

*基于GitHub Star的QQ群验证插件，支持多群组配置不同仓库、@验证模式与 Cloudflare Worker OAuth 本人身份核验模式*

[功能简介](#功能简介) •
[验证模式说明](#验证模式说明) •
[OAuth 模式快速部署](#oauth-模式快速部署) •
[WebUI 配置](#webui-配置) •
[使用说明](#使用说明) •
[常见问题](#常见问题)

</div>

---

## 功能简介

这是一个专为 AstrBot（`aiocqhttp`）设计的 GitHub Star 验证插件，通过验证新成员是否 Star 过指定的 GitHub 仓库来控制群成员准入。

### 核心功能
- 🔐 **双验证模式** - 支持原有的 `@机器人 用户名` 模式，以及全新的 **GitHub OAuth 本人身份验证模式**
- ☁️ **无公网 IP 友好** - OAuth 服务端内置于 `oauth_worker/`，一键部署到 Cloudflare Workers，采用无状态紧凑签名链接（`/a/<token>`，零 KV 写入与零网络开销），插件端主动轮询
- 🔇 **入群自动审核 + 禁言解禁** - OAuth 模式下自动校验入群申请的 GitHub ID 并放行，入群立即禁言，OAuth 确认本人（及 Star 状态）后自动解禁并绑定 QQ
- 🖼️ **入群申请播报与高清主页卡片** - 收到入群申请时在群内播报申请人信息并附带 1280px 高清 PNG GitHub 主页预览卡片（含注册时长/新号提示、语言分布与近期仓库），支持防刷屏冷却
- 🛡️ **最小权限原则** - OAuth 仅申请 `read:user` 只读权限，绝不替用户修改仓库或自动点 Star；若未 Star 则提供仓库直达链接与一键复查按钮
- 🏢 **灵活的多群规则** - 通过 AstrBot `template_list` 按群配置「Star 验证群（指定仓库）」或「仅身份验证群（无仓库、不要求 Star）」，也支持群内管理员命令动态开关
- 🔗 **全局唯一 1 对 1 绑定** - 独立 `user_bindings` 表由数据库唯一约束强制保证全局「1 个 QQ ↔ 1 个 GitHub 账号」（大小写不敏感，跨群生效），自动无损迁移旧版绑定数据
- 💾 **持久化恢复** - 入群申请记录、群组规则与待验证 OAuth 会话写入 SQLite，插件重启后自动恢复轮询与超时处理

---

## 验证模式说明

### 模式 1：`at`（原有模式，默认）
1. 新成员入群，机器人发送提示 `join_prompt`。
2. 成员在超时时间内 `@机器人 GitHub用户名`。
3. 机器人校验是否 Star 目标仓库且未被他人绑定，通过则绑定 QQ 并欢迎，超时则踢出。

### 模式 2：`oauth`（新增 OAuth 验证模式）
1. 群设置为「需要验证问题（如：请填写你的 GitHub 用户名）」。
2. **入群申请阶段**：机器人自动提取申请中的 GitHub ID（支持 `答案：xxx`、纯用户名或 `https://github.com/xxx`）：
   - 合法且未被其他 QQ 绑定：记录预期 GitHub ID 并自动同意入群。
   - 格式无效或已被他人绑定：自动拒绝并附理由（可在配置中关闭自动拒绝改由人工处理）。
3. **入群禁言 + OAuth 链接**：新成员进群后立即禁言，机器人在群内 `@新成员` 发送专属 HMAC 签名 OAuth 链接。
4. **OAuth 确认本人与 Star**：
   - 用户在浏览器打开链接并用 GitHub 登录授权（仅 `read:user` 只读权限）。
   - 若有入群申请记录，Worker 会严格核对登录账号必须与申请填写的 GitHub ID 一致（被邀请入群等无申请记录的场景，允许使用任意已 Star 且未绑定的本人账号）。
   - 若尚未 Star，页面会提示并给出仓库直达链接，用户手动点亮 Star 后点击「我已点亮 Star，重新检查」即可通过。
5. **自动解禁与绑定**：插件轮询到通过结果后，自动解除禁言、绑定 `GitHub ID <-> QQ` 并发送欢迎消息；超时未验证则自动移出群聊。

---

## OAuth 模式快速部署

插件端无需公网 IP，只需将仓库内的 `oauth_worker/` 部署到 Cloudflare Workers（免费套餐即可）：

1. **创建 GitHub OAuth App**：前往 [GitHub OAuth Apps](https://github.com/settings/developers)，回调地址填 `https://你的Worker域名/callback`，获取 `Client ID` 和 `Client Secret`。
2. **部署 Cloudflare Worker**：详细步骤见 [oauth_worker/README.md](oauth_worker/README.md)：
   ```bash
   cd oauth_worker
   cp wrangler.toml.example wrangler.toml
   npx wrangler kv namespace create VERIFY_KV
   # 将生成的 KV namespace id 填入 wrangler.toml
   npx wrangler secret put GITHUB_CLIENT_ID
   npx wrangler secret put GITHUB_CLIENT_SECRET
   npx wrangler secret put OAUTH_SECRET
   npx wrangler deploy
   ```
3. **配置插件**：在 AstrBot WebUI 中将 `verification_mode` 设为 `oauth`，填写 `oauth_worker_url` 和与 Worker 一致的 `oauth_secret`，保存并重载插件。
4. **测试连通性**：管理员在群内发送 `/github test-oauth`，确认连通、密钥、KV 与 OAuth App 均为 ✅。

---

## WebUI 配置

| 字段（键） | 类型 | 说明 | 默认值 |
|---|---:|---|---|
| `verification_mode` | string | 验证模式：`at`（@模式）或 `oauth`（OAuth 模式） | `at` |
| `group_rules` | template_list | **推荐**：按群添加规则，可选「Star 验证群（群号 + 仓库）」或「仅身份验证群（仅群号，不要求 Star、无仓库）」 | `[]` |
| `github_token` | string | GitHub PAT（`@` 模式与 `/github sync` 必需，`oauth` 模式可选） | `""` |
| `github_repo` | string | 默认仓库（留空则仅对已配置群生效） | `""` |
| `group_repo_map` | list | 兼容旧版的群号仓库映射，每行 `群号:owner/repo` | `[]` |
| `oauth_worker_url` | string | Cloudflare Worker 服务根地址（OAuth 模式必需） | `""` |
| `oauth_secret` | string | 与 Worker `OAUTH_SECRET` 一致的共享密钥（OAuth 模式必需） | `""` |
| `oauth_poll_interval` | int | 有待验证成员时的轮询间隔（秒，最小 2） | `5` |
| `oauth_mute_duration` | int | 入群初始禁言时长（秒，`43200` 为 12 小时；`0` 为自动 `timeout + kick_delay + 60`） | `43200` |
| `oauth_auto_approve_join_request` | bool | OAuth 模式自动同意合规入群申请 | `true` |
| `oauth_auto_reject_invalid_request` | bool | OAuth 模式自动拒绝无效或已绑定的入群申请 | `true` |
| `oauth_reject_invalid_reason` | string | 无效 GitHub ID 的自动拒绝理由 | `请在入群申请中填写有效的 GitHub 用户名` |
| `oauth_reject_bound_reason` | string | GitHub ID 已被绑定时的自动拒绝理由 | `该 GitHub 用户名已被其他 QQ 号绑定` |
| `notify_join_request` | bool | 有人申请入群时在群内播报申请人与处理结果 | `true` |
| `notify_join_request_screenshot` | bool | 入群申请播报附带申请人 GitHub 主页预览图 | `true` |
| `notify_join_request_cooldown` | int | 同一用户重复申请的播报冷却时间（秒，防刷屏） | `300` |
| `verification_timeout` | int | 验证超时时间（秒） | `300` |
| `kick_delay` | int | 超时警告后等待踢出延迟（秒） | `60` |
| `join_prompt` / `oauth_join_prompt` | string | `@` 模式 / `oauth` 模式入群提示模板 | 见配置页 |
| `welcome_message` 等 | string | 欢迎/超时/踢出/冲突提示模板（支持 `{at_user}`, `{repo}`, `{github_id}` 等） | 见配置页 |

---

## 使用说明

### 常用命令
```text
# 普通成员
/github oauth [用户名]   # 获取个人 GitHub OAuth 绑定链接（别名：verify / 验证）
/github bind <用户名>    # 绑定 GitHub 账号（OAuth 模式下自动转为 OAuth 链接验证）
/github unbind           # 全局解绑已绑定的 GitHub 账号
/github mystatus         # 查看自己的绑定状态
/github help             # 显示帮助

# 管理员
/github enable [owner/repo]  # 开启本群验证（不填仓库=仅身份验证，填仓库=Star 验证）
/github disable              # 关闭本群验证
/github star [on [repo]|off|reset]  # 切换/重置本群 Star 要求（别名：require-star / star开关）
/github resend <@群友|QQ>    # 为填错 ID 或链接过期的成员重发不限账号的 OAuth 链接（别名：reset / 重发）
/github bypass <@群友|QQ>    # 手动放行成员、取消待验证并解除禁言（别名：unban / 放行 / 解禁）
/github test-oauth       # 测试 Cloudflare Worker 连通性、密钥与绑定状态
/github pending          # 查看当前等待验证的成员列表
/github status           # 查看插件状态与仓库统计
/github sync [仓库]      # 同步 Star 用户数据（需配置 github_token）
```

## 常见问题
- **OAuth 模式需要配置 `github_token` 吗？** 不需要，OAuth 模式使用用户授权后的只读令牌实时校验 Star；只有需要使用 `/github sync` 全量同步本地缓存时才需要 `github_token`。
- **为什么用户进群没有被禁言或没有自动审批？** 请确保机器人在目标群中是管理员或群主，且已配置 `github_repo` 或该群的 `group_repo_map`。
- **OAuth 回调提示校验失败或过期？** 请确保在同一浏览器中打开并完成授权，且不要超出 `verification_timeout` 时间限制。
- **插件重启后正在禁言的新人怎么办？** OAuth 会话已持久化在 SQLite，重启后会自动恢复轮询与超时处理，用户完成验证后仍会自动解禁。
