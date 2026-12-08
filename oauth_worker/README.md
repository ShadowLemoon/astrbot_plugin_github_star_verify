# GitHub Star Verify OAuth Worker (Cloudflare Workers)

配合 `astrbot_plugin_github_star_verify` 的 **OAuth 模式**使用，让无公网 IP 的 AstrBot 插件也能通过 GitHub OAuth 确认入群成员是本人并已 Star 目标仓库。

## 特性
- **零公网 IP 依赖**：插件只需主动轮询本 Worker 的 `/api/poll` 接口
- **最小权限（只读）**：仅申请 `read:user`，只核验本人身份与 Star 状态，绝不替用户修改仓库或自动点 Star
- **无缝未 Star 引导**：若用户尚未 Star，页面会给出仓库直达链接，用户点完 Star 后可一键「重新检查」而无需重复走 OAuth
- **防冒用**：校验 OAuth 登录的 GitHub 账号与入群申请填写的 GitHub ID 一致（被邀请入群无申请记录时，允许任意已 Star 且未绑定的本人账号）
- **零运行时依赖**：纯标准 Web Crypto + Cloudflare Workers KV，免费套餐即可稳定运行

## 快速部署步骤

### 1. 创建 GitHub OAuth App
1. 打开 [GitHub Developer Settings > OAuth Apps](https://github.com/settings/developers) -> **New OAuth App**
2. 填写信息：
   - **Application name**：任意名称（如 `QQ 群 GitHub Star 验证`）
   - **Homepage URL**：你的 Worker 域名，例如 `https://astrbot-github-star-verify-oauth.你的子域名.workers.dev`
   - **Authorization callback URL**：`https://你的Worker域名/callback`
3. 创建后记录 **Client ID** 并点击 **Generate a new client secret** 记录 **Client Secret**。

### 2. 部署到 Cloudflare Workers

```bash
cd oauth_worker
cp wrangler.toml.example wrangler.toml

# 1) 登录 Cloudflare（首次）
npx wrangler login

# 2) 创建 KV 命名空间，并将返回的 id 填入 wrangler.toml 的 id 字段
npx wrangler kv namespace create VERIFY_KV

# 3) 配置 3 个密钥（OAUTH_SECRET 请自行生成一串随机长字符串，需与插件配置一致）
npx wrangler secret put GITHUB_CLIENT_ID
npx wrangler secret put GITHUB_CLIENT_SECRET
npx wrangler secret put OAUTH_SECRET

# 4) 部署上线
npx wrangler deploy
```

> 也可以直接在 Cloudflare 控制台手动创建 Worker 并粘贴 `src/index.js` 内容，然后在 Worker 设置中绑定名为 `VERIFY_KV` 的 KV Namespace，并添加上述 3 个 Secret 环境变量。

### 3. 在 AstrBot 插件中填写配置
1. 将 **验证模式 (`verification_mode`)** 切换为 `oauth`
2. 填写 **OAuth Worker 地址 (`oauth_worker_url`)**：例如 `https://astrbot-github-star-verify-oauth.你的子域名.workers.dev`
3. 填写 **OAuth 共享密钥 (`oauth_secret`)**：与 Worker 中的 `OAUTH_SECRET` 保持完全一致
4. 重载插件后，在群里发送 `/github test-oauth` 即可测试连通性与配置是否正确。
