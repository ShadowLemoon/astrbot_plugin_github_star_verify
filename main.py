import asyncio
import base64
import re
import time
from dataclasses import dataclass
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Image, Plain
from astrbot.api.star import Context, Star

from .github_manager import MultiRepoGitHubStarManager
from .oauth_client import OAuthWorkerClient
from .profile_card import render_profile_preview

GITHUB_USERNAME_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9-]*[a-zA-Z0-9])?$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_PROFILE_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?)/?$",
    re.IGNORECASE,
)
MAX_ONEBOT_BAN_DURATION = 2592000  # 30 days (OneBot v11 limit)


def _truncate_reject_reason(reason: str, max_chars: int = 30) -> str:
    """Trim QQ group join-request rejection reason to fit QQ's length limit."""
    text = (reason or "").strip()
    if len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return text[:max_chars]
    return text[: max_chars - 1] + "…"


def _format_bound_mismatch_reason(bound_gh: str, max_chars: int = 30) -> str:
    """Build a concise QQ rejection reason when a bound QQ submits a different GitHub ID."""
    full = f"已绑定 {bound_gh}，请填一致账号"
    if len(full) <= max_chars:
        return full
    return _truncate_reject_reason(f"已绑定 {bound_gh}，请填一致", max_chars)


def _format_bound_missing_reason(bound_gh: str, max_chars: int = 30) -> str:
    """Build a concise QQ rejection reason when a bound QQ omits a valid GitHub ID."""
    full = f"请填已绑定账号 {bound_gh}"
    if len(full) <= max_chars:
        return full
    return _truncate_reject_reason(f"请填已绑定:{bound_gh}", max_chars)


def _format_binding_scope(scope: str) -> str:
    """Format internal SQLite binding scope for user-facing display."""
    if scope.startswith("group:"):
        return f"群 {scope[6:]}（身份验证）"
    return scope


@dataclass(frozen=True)
class GroupPolicy:
    enabled: bool
    require_star: bool
    repo: str
    binding_scope: str
    source: str


class _SafeFormatDict(dict):
    """Preserve unknown placeholders instead of raising KeyError in user templates."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _format_duration_zh(seconds: int) -> str:
    """Format seconds into concise Chinese duration text (e.g. '12 小时', '30 分钟')."""
    total_minutes = max(1, (int(seconds) + 59) // 60)
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"{hours} 小时 {minutes} 分钟"
    if hours:
        return f"{hours} 小时"
    return f"{minutes} 分钟"


@dataclass
class PendingOAuthSession:
    sid: str
    qq_id: str
    group_id: str
    repo: str
    expected_github_id: str
    nickname: str
    platform_id: str
    is_join_verify: bool
    expires_at: int


class GitHubStarVerifyPlugin(Star):
    def __init__(self, context: Context, config: dict[str, Any]):
        super().__init__(context)
        self.context = context

        # Verification mode: "at" (legacy @bot reply) or "oauth" (Cloudflare Worker OAuth)
        mode = str(config.get("verification_mode", "at")).strip().lower()
        self.verification_mode = mode if mode in {"at", "oauth"} else "at"

        # GitHub API configuration
        self.github_token = str(config.get("github_token", "")).strip()
        self.default_repo = str(config.get("github_repo", "")).strip()

        # Structured per-group rules from WebUI template_list ("star_verify" / "identity_only")
        self.group_rules: dict[str, GroupPolicy] = {}
        raw_rules = config.get("group_rules", [])
        if isinstance(raw_rules, list):
            for entry in raw_rules:
                if not isinstance(entry, dict):
                    continue
                gid = str(entry.get("group_id", "")).strip()
                if not gid:
                    continue
                tpl = str(entry.get("__template_key", "")).strip()
                repo = str(entry.get("repo", "")).strip()
                if tpl == "identity_only" or (tpl != "star_verify" and not repo):
                    self.group_rules[gid] = GroupPolicy(
                        enabled=True,
                        require_star=False,
                        repo="",
                        binding_scope=f"group:{gid}",
                        source="群组验证规则",
                    )
                elif repo and GITHUB_REPO_RE.match(repo):
                    self.group_rules[gid] = GroupPolicy(
                        enabled=True,
                        require_star=True,
                        repo=repo,
                        binding_scope=repo,
                        source="群组验证规则",
                    )

        # Legacy group-to-repo mappings (backward compatibility)
        group_repo_config = config.get("group_repo_map", [])
        self.group_repo_map: dict[str, str] = {}
        for mapping in group_repo_config:
            if isinstance(mapping, str) and ":" in mapping:
                parts = mapping.split(":", 1)
                if len(parts) == 2:
                    group_id = parts[0].strip()
                    repo = parts[1].strip()
                    if group_id and repo:
                        self.group_repo_map[group_id] = repo

        # Include star_verify repos in sync map so /github sync covers template_list repos too.
        self._all_sync_repo_map: dict[str, str] = dict(self.group_repo_map)
        for gid, pol in self.group_rules.items():
            if pol.require_star and pol.repo:
                self._all_sync_repo_map[gid] = pol.repo

        self.verification_timeout = max(
            30, int(config.get("verification_timeout", 300))
        )
        self.kick_delay = max(10, int(config.get("kick_delay", 60)))

        # Legacy Star requirement flags (kept for backward compatibility with older configs)
        self.require_star = bool(config.get("require_star", True))
        raw_no_star_groups = config.get("no_star_required_groups", [])
        self.no_star_required_groups: set[str] = {
            str(g).strip() for g in (raw_no_star_groups or []) if str(g).strip()
        }

        # OAuth Worker configuration
        self.oauth_worker_url = (
            str(config.get("oauth_worker_url", "")).strip().rstrip("/")
        )
        self.oauth_secret = str(config.get("oauth_secret", "")).strip()
        self.oauth_poll_interval = max(2, int(config.get("oauth_poll_interval", 5)))
        self.oauth_mute_duration = max(0, int(config.get("oauth_mute_duration", 43200)))
        self.oauth_auto_approve_join_request = bool(
            config.get("oauth_auto_approve_join_request", True)
        )
        self.oauth_auto_reject_invalid_request = bool(
            config.get("oauth_auto_reject_invalid_request", True)
        )
        self.oauth_reject_invalid_reason = str(
            config.get(
                "oauth_reject_invalid_reason",
                "请在入群申请中填写有效的 GitHub 用户名",
            )
        )
        self.oauth_reject_bound_reason = str(
            config.get(
                "oauth_reject_bound_reason",
                "该 GitHub 用户名已被其他 QQ 号绑定",
            )
        )
        self.notify_join_request = bool(config.get("notify_join_request", True))
        self.notify_join_request_screenshot = bool(
            config.get("notify_join_request_screenshot", True)
        )
        self.notify_join_request_cooldown = max(
            0, int(config.get("notify_join_request_cooldown", 300))
        )

        # Message templates
        self.join_prompt = config.get(
            "join_prompt",
            "欢迎 {member_name} 加入本群！\n请在 {timeout} 分钟内 @我 并回复你的GitHub用户名来完成验证。\n格式：@机器人 GitHub用户名\n只有Star过 {repo} 的用户才能留在群里。",
        )
        self.oauth_join_prompt = config.get(
            "oauth_join_prompt",
            "欢迎 {member_name} 加入本群！\n请在 {timeout_text} 内打开下方链接，登录 GitHub 完成验证：{expected_hint}\n{oauth_url}\n只有 Star 过 {repo} 的用户才能留在群里，验证通过后将自动解除禁言。",
        )
        self.oauth_join_prompt_no_star = config.get(
            "oauth_join_prompt_no_star",
            "欢迎 {member_name} 加入本群！\n请在 {timeout_text} 内打开下方链接，登录 GitHub 完成验证：{expected_hint}\n{oauth_url}\n验证通过后将自动解除禁言并绑定 QQ。",
        )
        self.oauth_welcome_message = config.get(
            "oauth_welcome_message",
            "{at_user} GitHub 验证成功（{github_id}），已解除禁言，欢迎加入本群！",
        )
        self.welcome_message = config.get(
            "welcome_message",
            "{at_user} GitHub验证成功！欢迎加入本群！",
        )
        self.failure_message = config.get(
            "failure_message", "{at_user} 验证超时，你将在 {countdown} 秒后被移出群聊。"
        )
        self.kick_message = config.get(
            "kick_message", "{member_name} 因未完成GitHub验证已被移出群聊。"
        )
        self.not_star_message = config.get(
            "not_star_message",
            "{at_user} 验证失败：你没有Star过 {repo} 或GitHub用户名不存在。",
        )
        self.already_bound_message = config.get(
            "already_bound_message",
            "{at_user} 验证失败：该GitHub用户名已被其他QQ号绑定。",
        )
        self.invalid_github_message = config.get(
            "invalid_github_message",
            "{at_user} 验证失败：请提供有效的GitHub用户名。格式：@机器人 GitHub用户名",
        )
        self.config_purge_whitelist: set[str] = {
            str(item).strip()
            for item in (config.get("purge_whitelist") or [])
            if str(item).strip()
        }
        self.purge_timeout = max(60, int(config.get("purge_timeout", 86400)))
        self.purge_notice_message = config.get(
            "purge_notice_message",
            "⚠️ 本群已开启大清洗模式：以下 {count} 位未验证成员需在 {timeout} 内完成 GitHub 身份验证，逾期将被移出群聊。\n{verify_guide}\n{mentions}",
        )
        self.purge_kick_message = config.get(
            "purge_kick_message",
            "{member_name}（{qq_id}）因在大清洗时限内未完成 GitHub 身份验证，已被移出群聊。",
        )

        # State management (at mode)
        self.pending: dict[str, str] = {}  # user_id -> group_id
        self.timeout_tasks: dict[str, asyncio.Task] = {}

        # State management (oauth mode)
        self.oauth_pending: dict[str, PendingOAuthSession] = {}  # sid -> session
        self.oauth_user_sid: dict[tuple[str, str], str] = {}  # (gid, uid) -> sid
        self.oauth_timeout_tasks: dict[str, asyncio.Task] = {}  # sid -> task
        self.oauth_poll_task: asyncio.Task | None = None
        self._purge_tasks: dict[tuple[str, str], asyncio.Task] = {}
        self._homepage_cooldown: dict[str, float] = {}
        self._homepage_sem = asyncio.Semaphore(2)
        self._bg_tasks: set[asyncio.Task] = set()
        self._join_notice_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._shutting_down = False
        self._bot_wait_retries = 3
        self._bot_wait_interval = 15

        # Managers
        self.github_manager: MultiRepoGitHubStarManager | None = None
        self.oauth_client = OAuthWorkerClient(
            worker_url=self.oauth_worker_url,
            oauth_secret=self.oauth_secret,
        )

        # Validate required configuration per mode
        if self.verification_mode == "at" and not self.github_token:
            logger.error(
                "[GitHub Star Verify] 当前为 @验证模式，缺少 GitHub token 配置"
            )
        if self.verification_mode == "oauth" and not self.oauth_client.is_configured():
            logger.error(
                "[GitHub Star Verify] 当前为 OAuth 模式，缺少 oauth_worker_url 或 oauth_secret 配置"
            )

    @staticmethod
    def _safe_format(template: str, **kwargs: Any) -> str:
        return template.format_map(_SafeFormatDict(kwargs))

    def get_repo_for_group(self, group_id: str) -> str | None:
        """Get configured GitHub repo for a group (excluding identity-only groups)."""
        gid = str(group_id)
        rule = self.group_rules.get(gid)
        if rule is not None:
            return rule.repo or None
        repo = self.group_repo_map.get(gid)
        if repo:
            return repo
        if self.default_repo:
            return self.default_repo
        return None

    async def get_group_policy(self, group_id: str | None) -> GroupPolicy:
        """Resolve effective verification policy for a group.

        Priority:
        1. In-group SQLite override (/github enable, /github disable, /github star)
        2. WebUI group_rules (template_list: star_verify / identity_only)
        3. Legacy WebUI config (group_repo_map / no_star_required_groups / github_repo)
        """
        gid = str(group_id or "").strip()
        if not gid:
            if self.default_repo:
                return GroupPolicy(
                    enabled=True,
                    require_star=self.require_star,
                    repo=self.default_repo if self.require_star else "",
                    binding_scope=self.default_repo,
                    source="默认仓库配置",
                )
            return GroupPolicy(
                enabled=False,
                require_star=False,
                repo="",
                binding_scope="",
                source="未配置",
            )

        # 1. Per-group SQLite override
        if self.github_manager is not None:
            db_setting = await self.github_manager.get_group_setting(gid)
            if db_setting is not None:
                if not db_setting["enabled"]:
                    return GroupPolicy(
                        enabled=False,
                        require_star=False,
                        repo="",
                        binding_scope=f"group:{gid}",
                        source="群内命令设置（已关闭）",
                    )
                if not db_setting["require_star"]:
                    return GroupPolicy(
                        enabled=True,
                        require_star=False,
                        repo="",
                        binding_scope=f"group:{gid}",
                        source="群内命令设置",
                    )
                resolved_repo = db_setting["repo"] or self.get_repo_for_group(gid) or ""
                if resolved_repo:
                    return GroupPolicy(
                        enabled=True,
                        require_star=True,
                        repo=resolved_repo,
                        binding_scope=resolved_repo,
                        source="群内命令设置",
                    )
                return GroupPolicy(
                    enabled=True,
                    require_star=False,
                    repo="",
                    binding_scope=f"group:{gid}",
                    source="群内命令设置（未指定仓库）",
                )

        # 2. Structured WebUI group_rules (template_list)
        if gid in self.group_rules:
            return self.group_rules[gid]

        # 3. Legacy WebUI fallback
        if gid in self.no_star_required_groups:
            return GroupPolicy(
                enabled=True,
                require_star=False,
                repo="",
                binding_scope=f"group:{gid}",
                source="兼容配置（免 Star 群列表）",
            )
        legacy_repo = self.group_repo_map.get(gid)
        if legacy_repo:
            if not self.require_star:
                return GroupPolicy(
                    enabled=True,
                    require_star=False,
                    repo="",
                    binding_scope=f"group:{gid}",
                    source="兼容配置（全局不要求 Star）",
                )
            return GroupPolicy(
                enabled=True,
                require_star=True,
                repo=legacy_repo,
                binding_scope=legacy_repo,
                source="兼容配置（group_repo_map）",
            )
        if self.default_repo:
            if not self.require_star:
                return GroupPolicy(
                    enabled=True,
                    require_star=False,
                    repo="",
                    binding_scope=f"group:{gid}",
                    source="兼容配置（全局不要求 Star）",
                )
            return GroupPolicy(
                enabled=True,
                require_star=True,
                repo=self.default_repo,
                binding_scope=self.default_repo,
                source="默认仓库配置",
            )

        return GroupPolicy(
            enabled=False,
            require_star=False,
            repo="",
            binding_scope=f"group:{gid}",
            source="未配置",
        )

    async def is_star_required_for_group(
        self, group_id: str | None
    ) -> tuple[bool, str]:
        """Backward-compatible helper returning (require_star, source)."""
        policy = await self.get_group_policy(group_id)
        return policy.require_star, policy.source

    def _group_key(self, gid: Any) -> str:
        return str(gid)

    def _group_id_int(self, gid: Any) -> int:
        return int(str(gid))

    def _get_bot_client(self, platform_id: str = ""):
        """Resolve an aiocqhttp client across AstrBot v3/v4."""
        if platform_id and hasattr(self.context, "get_platform_inst"):
            inst = self.context.get_platform_inst(platform_id)
            if inst is not None:
                return inst.get_client()

        platform_manager = getattr(self.context, "platform_manager", None)
        if platform_manager is not None:
            for inst in getattr(platform_manager, "platform_insts", []):
                try:
                    if inst.meta().name == "aiocqhttp":
                        return inst.get_client()
                except Exception:
                    continue

        if hasattr(self.context, "get_platform"):
            platform = self.context.get_platform("aiocqhttp")
            if platform is not None:
                return platform.get_client()
        return None

    async def _wait_for_bot_client(self, platform_id: str = "") -> Any | None:
        """Return an aiocqhttp client, retrying briefly during cold startup."""
        bot = self._get_bot_client(platform_id)
        if bot is not None:
            return bot
        for _ in range(self._bot_wait_retries):
            if self._shutting_down:
                return None
            await asyncio.sleep(self._bot_wait_interval)
            bot = self._get_bot_client(platform_id)
            if bot is not None:
                return bot
        return None

    async def initialize(self):
        """AstrBot plugin startup hook."""
        self._shutting_down = False
        if await self._ensure_github_manager():
            await self.github_manager.cleanup_expired_join_requests()
            if self.verification_mode == "oauth" and self.oauth_client.is_configured():
                await self._restore_oauth_sessions()
            if self.verification_mode == "at":
                await self._restore_at_pending()
            await self._restore_purge_targets()

    async def terminate(self):
        """AstrBot plugin shutdown hook."""
        self._shutting_down = True
        tasks: list[asyncio.Task] = []
        if self.oauth_poll_task and not self.oauth_poll_task.done():
            tasks.append(self.oauth_poll_task)
        for mapping in (
            self.timeout_tasks,
            self.oauth_timeout_tasks,
            self._purge_tasks,
        ):
            for task in list(mapping.values()):
                if not task.done():
                    tasks.append(task)
        for task in list(self._bg_tasks):
            if not task.done():
                tasks.append(task)

        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self.oauth_poll_task = None
        self.timeout_tasks.clear()
        self.oauth_timeout_tasks.clear()
        self._purge_tasks.clear()
        self._bg_tasks.clear()
        await self.oauth_client.close()
        if self.github_manager:
            await self.github_manager.close()

    async def _ensure_github_manager(self) -> bool:
        """Ensure the GitHub star database manager is initialized."""
        if self.github_manager is None:
            if self.verification_mode == "at" and not self.github_token:
                logger.error("[GitHub Star Verify] 缺少GitHub token配置")
                return False

            self.github_manager = MultiRepoGitHubStarManager(
                github_token=self.github_token,
                default_repo=self.default_repo,
                group_repo_map=self._all_sync_repo_map,
            )

            await self.github_manager.init_database()

            logger.info(
                f"[GitHub Star Verify] GitHub管理器已初始化（模式: {self.verification_mode}，结构化群规则: {len(self.group_rules)}，兼容映射: {len(self.group_repo_map)}，默认仓库: {self.default_repo or '无'}）"
            )

        return True

    async def _restore_oauth_sessions(self):
        """Restore persisted OAuth sessions after a plugin restart or reload."""
        if not self.github_manager:
            return
        sessions = await self.github_manager.get_all_oauth_sessions()
        if not sessions:
            return

        restored = 0
        for row in sessions:
            session = PendingOAuthSession(
                sid=row["sid"],
                qq_id=str(row["qq_id"]),
                group_id=str(row["group_id"]),
                repo=row["repo"],
                expected_github_id=row.get("expected_github_id") or "",
                nickname=row.get("nickname") or str(row["qq_id"]),
                platform_id=row.get("platform_id") or "",
                is_join_verify=bool(row.get("is_join_verify", 1)),
                expires_at=int(row["expires_at"]),
            )
            key = (session.group_id, session.qq_id)
            prev_sid = self.oauth_user_sid.get(key)
            if prev_sid and prev_sid != session.sid:
                # Keep the newer row when duplicate sessions exist for the same member.
                self.oauth_pending.pop(prev_sid, None)
                prev_task = self.oauth_timeout_tasks.pop(prev_sid, None)
                if prev_task and not prev_task.done():
                    prev_task.cancel()
                await self.github_manager.delete_oauth_session(prev_sid)

            self.oauth_pending[session.sid] = session
            self.oauth_user_sid[key] = session.sid
            self.oauth_timeout_tasks[session.sid] = asyncio.create_task(
                self._oauth_timeout_task(session)
            )
            restored += 1

        if restored:
            logger.info(
                f"[GitHub Star Verify] 已恢复 {restored} 个未完成的 OAuth 验证会话"
            )
            self._ensure_oauth_poll_loop()

    async def _restore_at_pending(self):
        """Restore persisted @-mode pending verifications after a plugin reload."""
        if not self.github_manager:
            return
        rows = await self.github_manager.get_at_pending()
        if not rows:
            return

        restored = 0
        for row in rows:
            gid = str(row["group_id"])
            uid = str(row["qq_id"])
            repo = str(row.get("repo") or "")
            nickname = str(row.get("nickname") or uid)
            platform_id = str(row.get("platform_id") or "")
            expires_at = int(row["expires_at"])

            old_task = self.timeout_tasks.pop(uid, None)
            if old_task and not old_task.done():
                old_task.cancel()

            self.pending[uid] = self._group_key(gid)
            self.timeout_tasks[uid] = asyncio.create_task(
                self._timeout_kick(
                    uid,
                    int(gid),
                    nickname,
                    repo,
                    platform_id,
                    expires_at=expires_at,
                )
            )
            restored += 1

        if restored:
            logger.info(f"[GitHub Star Verify] 已恢复 {restored} 个未完成的 @验证会话")

    async def sync_stargazers(self, repo: str | None = None):
        """Sync GitHub stargazers into SQLite."""
        if not await self._ensure_github_manager():
            return False

        if repo:
            return await self.github_manager.sync_stargazers_for_repo(repo)
        else:
            results = await self.github_manager.sync_all_repos()
            return bool(results) and all(results.values())

    async def sync_all_repos(self):
        """Sync all configured repositories."""
        if not await self._ensure_github_manager():
            return {}

        return await self.github_manager.sync_all_repos()

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def handle_event(self, event: AstrMessageEvent):
        if event.get_platform_name() != "aiocqhttp":
            return

        raw = event.message_obj.raw_message
        if not isinstance(raw, dict):
            return
        post_type = raw.get("post_type")

        if post_type == "request":
            if (
                self.verification_mode == "oauth"
                and raw.get("request_type") == "group"
                and raw.get("sub_type") == "add"
            ):
                await self._process_join_request(event)

        elif post_type == "notice":
            notice_type = raw.get("notice_type")
            if notice_type == "group_increase":
                await self._process_new_member(event)
            elif notice_type == "group_decrease":
                await self._process_member_decrease(event)

        elif post_type == "message" and raw.get("message_type") == "group":
            if self.verification_mode == "at":
                await self._process_verification_message(event)

    async def _is_bot_group_admin(self, bot: Any, gid: str, bot_id: str) -> bool:
        try:
            bot_info = await bot.api.call_action(
                "get_group_member_info", group_id=int(gid), user_id=int(bot_id)
            )
            return bot_info.get("role", "member") in {"admin", "owner"}
        except Exception as e:
            logger.warning(f"[GitHub Star Verify] 获取机器人权限失败: {e}")
            return False

    async def _is_user_in_group(self, bot: Any, gid: str, uid: str) -> bool | None:
        """Check whether uid is currently a member of group gid.

        Returns:
            True if present, False if definitively not in the group, None on transient errors.
        """
        if bot is None or not gid or not uid:
            return None
        try:
            info = await bot.api.call_action(
                "get_group_member_info",
                group_id=int(gid),
                user_id=int(uid),
                no_cache=True,
            )
            if not isinstance(info, dict) or not info:
                return False
            raw_uid = info.get("user_id")
            if raw_uid is not None and (
                str(raw_uid) == "0" or str(raw_uid) != str(uid)
            ):
                return False
            return True
        except Exception as e:
            # OneBot ActionFailed (has retcode) or explicit not-found error means the user left.
            err_lower = str(e).lower()
            if hasattr(e, "retcode") or any(
                kw in err_lower
                for kw in ("not found", "不存在", "不在群", "no such", "failed")
            ):
                return False
            logger.debug(
                f"[GitHub Star Verify] 检查群 {gid} 成员 {uid} 在群状态异常: {e}"
            )
            return None

    async def _cleanup_user_verification_state(self, gid: str, uid: str) -> bool:
        """Clean up all pending verification states (@ mode, OAuth session, join request, purge) for a user."""
        cleaned = False
        if await self._cancel_purge_for_user(str(gid), str(uid)):
            cleaned = True
        if uid in self.pending and (not gid or self.pending.get(uid) == str(gid)):
            self.pending.pop(uid, None)
            old_task = self.timeout_tasks.pop(uid, None)
            if old_task and not old_task.done():
                old_task.cancel()
            cleaned = True
        if self.github_manager:
            if await self.github_manager.delete_at_pending(str(gid), str(uid)):
                cleaned = True

        had_oauth = (str(gid), str(uid)) in self.oauth_user_sid
        db_sids: list[str] = []
        if self.github_manager:
            db_sids = await self.github_manager.delete_oauth_sessions_for_user(
                str(gid), str(uid)
            )
            consumed_req = await self.github_manager.consume_join_request(
                str(gid), str(uid)
            )
            if consumed_req:
                cleaned = True

        if had_oauth or db_sids:
            cleaned = True
            key = (str(gid), str(uid))
            old_sid = self.oauth_user_sid.pop(key, None)
            sids_to_ack = list(db_sids)
            if old_sid:
                self.oauth_pending.pop(old_sid, None)
                old_task = self.oauth_timeout_tasks.pop(old_sid, None)
                if old_task and not old_task.done():
                    old_task.cancel()
                if old_sid not in sids_to_ack:
                    sids_to_ack.append(old_sid)
            if sids_to_ack:
                await self.oauth_client.ack_sessions(sids_to_ack)

        return cleaned

    async def _process_join_request(self, event: AstrMessageEvent):
        """Handle QQ group join requests in OAuth mode (validate GitHub ID & auto-approve)."""
        if not await self._ensure_github_manager():
            return

        raw = event.message_obj.raw_message
        uid = str(raw.get("user_id", ""))
        gid = str(raw.get("group_id", ""))
        flag = str(raw.get("flag", ""))
        comment = str(raw.get("comment") or "")

        if not uid or not gid or not flag:
            return

        policy = await self.get_group_policy(gid)
        if not policy.enabled:
            return
        scope = policy.binding_scope

        bot_id = str(event.get_self_id())
        if not await self._is_bot_group_admin(event.bot, gid, bot_id):
            logger.warning(
                f"[GitHub Star Verify] 机器人在群 {gid} 不是管理员，跳过入群申请审核"
            )
            return

        github_username = self._extract_github_from_join_comment(comment)
        existing_scope_gh = await self.github_manager.is_qq_bound_to_repo(uid, scope)
        global_bound_gh = await self.github_manager.get_github_id_for_qq(uid)

        # Returning member already verified for this exact group/repo.
        if existing_scope_gh and (
            not github_username or github_username.lower() == existing_scope_gh.lower()
        ):
            if self.oauth_auto_approve_join_request:
                await self._handle_add_request(event.bot, flag, approve=True)
                self._schedule_join_request_notice(
                    bot=event.bot,
                    gid=gid,
                    uid=uid,
                    github_username=existing_scope_gh,
                    raw_comment=comment,
                    outcome="approved",
                    result_text=f"已自动同意（QQ 已绑定 {existing_scope_gh}）",
                    include_screenshot=False,
                )
                logger.info(
                    f"[GitHub Star Verify] 自动同意已绑定用户 {uid} ({existing_scope_gh}) 加入群 {gid}"
                )
            return

        if not github_username:
            await self._reject_join_request(
                event.bot,
                flag,
                gid,
                uid,
                reason=_format_bound_missing_reason(global_bound_gh)
                if global_bound_gh
                else self.oauth_reject_invalid_reason,
                notice_reason=f"请在入群申请中填写你已绑定的 GitHub 用户名（{global_bound_gh}）"
                if global_bound_gh
                else self.oauth_reject_invalid_reason,
                pending_notice="待审核（未识别到有效 GitHub 用户名）",
                raw_comment=comment,
                log_msg=f"[GitHub Star Verify] 群 {gid} 用户 {uid} 入群申请未包含有效 GitHub ID（原文: {comment!r}）",
            )
            return

        if policy.repo and self._is_repo_or_owner_name(github_username, policy.repo):
            await self._reject_join_request(
                event.bot,
                flag,
                gid,
                uid,
                reason="请填写你本人的 GitHub 用户名，不要填写仓库名或组织名",
                raw_comment=github_username,
                log_msg=f"[GitHub Star Verify] 拒绝群 {gid} 用户 {uid} 入群申请：填写了仓库名或组织名 ({github_username})",
            )
            return

        if global_bound_gh and github_username.lower() != global_bound_gh.lower():
            await self._reject_join_request(
                event.bot,
                flag,
                gid,
                uid,
                reason=_format_bound_mismatch_reason(global_bound_gh),
                notice_reason=f"该 QQ 已绑定 GitHub 账号 {global_bound_gh}，请填写一致的 GitHub 用户名",
                github_username=github_username,
                raw_comment=comment,
                log_msg=f"[GitHub Star Verify] 拒绝群 {gid} 用户 {uid} 入群申请：QQ 已全局绑定 {global_bound_gh}，与填写的 {github_username} 不一致",
            )
            return

        bound_qq = await self.github_manager.get_qq_for_github_id(github_username)
        if bound_qq and bound_qq != uid:
            await self._reject_join_request(
                event.bot,
                flag,
                gid,
                uid,
                reason=self.oauth_reject_bound_reason,
                github_username=github_username,
                raw_comment=comment,
                log_msg=f"[GitHub Star Verify] 拒绝群 {gid} 用户 {uid} 入群申请：GitHub ID {github_username} 已被 QQ {bound_qq} 绑定",
            )
            return

        if not (global_bound_gh and global_bound_gh.lower() == github_username.lower()):
            check_status, canonical_login = await self._check_github_user_exists(
                github_username
            )
            if check_status == "not_found":
                await self._reject_join_request(
                    event.bot,
                    flag,
                    gid,
                    uid,
                    reason="GitHub 用户不存在，请检查拼写后重新申请",
                    notice_reason=f"GitHub 用户 {github_username} 不存在，请检查拼写",
                    github_username=github_username,
                    raw_comment=comment,
                    log_msg=f"[GitHub Star Verify] 拒绝群 {gid} 用户 {uid} 入群申请：GitHub 用户不存在 ({github_username})",
                )
                return
            if check_status == "not_user":
                await self._reject_join_request(
                    event.bot,
                    flag,
                    gid,
                    uid,
                    reason="请填写个人 GitHub 用户名，勿填组织账号",
                    notice_reason=f"{github_username} 为 GitHub 组织或非个人账号，无法完成 OAuth 登录",
                    github_username=github_username,
                    raw_comment=comment,
                    log_msg=f"[GitHub Star Verify] 拒绝群 {gid} 用户 {uid} 入群申请：{github_username} 不是个人 GitHub 账号",
                )
                return
            if check_status == "exists" and canonical_login:
                github_username = canonical_login

        # Record expected GitHub ID and approve join request; star & identity check happen via OAuth after join.
        await self.github_manager.save_join_request(gid, uid, github_username)
        if self.oauth_auto_approve_join_request:
            await self._handle_add_request(event.bot, flag, approve=True)
            already_verified_identity = bool(
                global_bound_gh and not policy.require_star
            )
            self._schedule_join_request_notice(
                bot=event.bot,
                gid=gid,
                uid=uid,
                github_username=github_username,
                raw_comment=comment,
                outcome="approved",
                result_text="已自动同意（已跨群核验 GitHub 身份，入群免禁言）"
                if already_verified_identity
                else "已自动同意，入群后将进行 OAuth 验证",
                include_screenshot=not already_verified_identity,
            )
            logger.info(
                f"[GitHub Star Verify] 自动同意群 {gid} 用户 {uid} 入群申请，已记录预期 GitHub ID: {github_username}"
            )
        else:
            self._schedule_join_request_notice(
                bot=event.bot,
                gid=gid,
                uid=uid,
                github_username=github_username,
                raw_comment=comment,
                outcome="pending",
                result_text="待管理员审核",
                include_screenshot=True,
            )
            logger.info(
                f"[GitHub Star Verify] 已记录群 {gid} 用户 {uid} 入群申请 GitHub ID: {github_username}（等待手动审批）"
            )

    async def _reject_join_request(
        self,
        bot: Any,
        flag: str,
        gid: str,
        uid: str,
        *,
        reason: str,
        notice_reason: str | None = None,
        pending_notice: str | None = None,
        github_username: str = "",
        raw_comment: str = "",
        log_msg: str = "",
    ):
        display_reason = notice_reason or reason
        if self.oauth_auto_reject_invalid_request:
            await self._handle_add_request(bot, flag, approve=False, reason=reason)
            outcome = "rejected"
            result_text = f"已自动拒绝（{display_reason}）"
        else:
            outcome = "pending"
            result_text = pending_notice or f"待审核（{display_reason}）"
        self._schedule_join_request_notice(
            bot=bot,
            gid=gid,
            uid=uid,
            github_username=github_username,
            raw_comment=raw_comment,
            outcome=outcome,
            result_text=result_text,
            include_screenshot=False,
        )
        if log_msg:
            logger.info(log_msg)

    async def _check_github_user_exists(self, username: str) -> tuple[str, str | None]:
        """Check whether username is an existing personal GitHub account."""
        client = self.github_manager.http_client
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "AstrBot-GitHub-Star-Verify",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"

        try:
            resp = await client.get(
                f"https://api.github.com/users/{username}",
                headers=headers,
                timeout=5.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                login = str(data.get("login") or username)
                account_type = str(data.get("type") or "").lower()
                if account_type and account_type != "user":
                    return "not_user", login
                return "exists", login
            if resp.status_code == 404:
                return "not_found", None
            if resp.status_code in (403, 429):
                # REST API rate-limited; GitHub web HEAD avoids API quota.
                head_resp = await client.head(
                    f"https://github.com/{username}",
                    headers={"User-Agent": "AstrBot-GitHub-Star-Verify"},
                    follow_redirects=True,
                    timeout=5.0,
                )
                if head_resp.status_code == 200:
                    return "exists", username
                if head_resp.status_code == 404:
                    return "not_found", None
        except Exception as e:
            logger.warning(
                f"[GitHub Star Verify] 校验 GitHub 用户 {username} 失败，按未知放行: {e}"
            )
        return "unknown", None

    def _should_send_join_notice(self, gid: str, uid: str, outcome: str) -> bool:
        """Throttle repeated join request notices for the same user to avoid group spam."""
        if not self.notify_join_request:
            return False
        cooldown = self.notify_join_request_cooldown
        if cooldown <= 0:
            return True

        now = time.monotonic()
        if len(self._join_notice_cache) > 200:
            cutoff = now - cooldown
            self._join_notice_cache = {
                k: v for k, v in self._join_notice_cache.items() if v["ts"] >= cutoff
            }

        key = (str(gid), str(uid))
        prev = self._join_notice_cache.get(key)
        if prev and (now - prev["ts"]) < cooldown:
            # Allow one follow-up notice if a previously rejected applicant fixes their submission.
            if (
                prev["outcome"] == "rejected"
                and outcome in {"approved", "pending"}
                and not prev.get("upgraded")
            ):
                self._join_notice_cache[key] = {
                    "ts": now,
                    "outcome": outcome,
                    "upgraded": True,
                }
                return True
            logger.debug(
                f"[GitHub Star Verify] 群 {gid} 用户 {uid} 入群申请通知处于冷却中，跳过刷屏发送"
            )
            return False

        self._join_notice_cache[key] = {
            "ts": now,
            "outcome": outcome,
            "upgraded": False,
        }
        return True

    def _schedule_join_request_notice(
        self,
        *,
        bot: Any,
        gid: str,
        uid: str,
        github_username: str,
        raw_comment: str,
        outcome: str,
        result_text: str,
        include_screenshot: bool,
    ) -> None:
        if not self._should_send_join_notice(gid, uid, outcome):
            return
        task = asyncio.create_task(
            self._send_join_request_notice(
                bot=bot,
                gid=gid,
                uid=uid,
                github_username=github_username,
                raw_comment=raw_comment,
                result_text=result_text,
                include_screenshot=include_screenshot,
            )
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _send_join_request_notice(
        self,
        *,
        bot: Any,
        gid: str,
        uid: str,
        github_username: str,
        raw_comment: str,
        result_text: str,
        include_screenshot: bool,
    ) -> None:
        """Send a group notification (with optional GitHub profile preview image) for a join request."""
        try:
            nickname = ""
            try:
                info = await bot.api.call_action("get_stranger_info", user_id=int(uid))
                if isinstance(info, dict):
                    nickname = str(info.get("nickname") or "").strip()
            except Exception:
                pass

            applicant_display = f"{nickname} ({uid})" if nickname else str(uid)

            image_bytes: bytes | None = None
            profile_info: dict[str, Any] | None = None
            if (
                include_screenshot
                and self.notify_join_request_screenshot
                and github_username
                and self.github_manager is not None
            ):
                image_bytes, profile_info = await render_profile_preview(
                    self,
                    self.github_manager.http_client,
                    github_username,
                    self.github_token,
                )

            lines = [
                "【入群申请】",
                f"申请人：{applicant_display}",
            ]
            if github_username:
                lines.append(
                    f"GitHub：{github_username} (https://github.com/{github_username})"
                )
            elif raw_comment:
                clean_comment = raw_comment.strip().replace("\n", " / ")[:120]
                lines.append(f"填写内容：{clean_comment}")
            lines.append(f"处理结果：{result_text}")

            if profile_info is not None and profile_info.get("exists") is False:
                lines.append(f"⚠️ 提示：GitHub 用户 {github_username} 不存在")

            text_body = "\n".join(lines)
            if image_bytes:
                b64_img = base64.b64encode(image_bytes).decode("ascii")
                message: Any = [
                    {"type": "text", "data": {"text": text_body + "\n"}},
                    {"type": "image", "data": {"file": f"base64://{b64_img}"}},
                ]
            else:
                message = text_body

            await bot.api.call_action(
                "send_group_msg", group_id=int(gid), message=message
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[GitHub Star Verify] 发送入群申请群通知失败: {e}")

    async def _handle_add_request(
        self, bot: Any, flag: str, approve: bool, reason: str = ""
    ) -> bool:
        safe_reason = "" if approve else _truncate_reject_reason(reason, max_chars=30)
        try:
            await bot.api.call_action(
                "set_group_add_request",
                flag=flag,
                sub_type="add",
                approve=approve,
                reason=safe_reason,
            )
            return True
        except Exception as e:
            if not approve and safe_reason:
                logger.warning(
                    f"[GitHub Star Verify] 带理由拒绝入群申请失败 ({e})，回退为无理由拒绝"
                )
                try:
                    await bot.api.call_action(
                        "set_group_add_request",
                        flag=flag,
                        sub_type="add",
                        approve=False,
                        reason="",
                    )
                    return True
                except Exception as retry_err:
                    logger.warning(
                        f"[GitHub Star Verify] 无理由拒绝入群申请仍失败: {retry_err}"
                    )
                    return False
            logger.warning(f"[GitHub Star Verify] 处理入群申请失败: {e}")
            return False

    async def _process_new_member(self, event: AstrMessageEvent):
        """Handle new member joining a group."""
        if not await self._ensure_github_manager():
            return

        raw = event.message_obj.raw_message
        uid = str(raw.get("user_id", ""))
        gid = str(raw.get("group_id", ""))
        bot_id = str(event.get_self_id())

        if not uid or not gid or uid == bot_id:
            return

        if not await self._is_bot_group_admin(event.bot, gid, bot_id):
            logger.warning(
                f"[GitHub Star Verify] 机器人在群 {gid} 不是管理员，无法发送验证消息和执行禁言/踢人操作"
            )
            return

        policy = await self.get_group_policy(gid)
        if not policy.enabled:
            return

        existing_github = await self.github_manager.is_qq_bound_to_repo(
            uid, policy.binding_scope
        )
        if existing_github:
            await self.github_manager.consume_join_request(gid, uid)
            logger.info(
                f"[GitHub Star Verify] 用户 {uid} 已绑定GitHub用户 {existing_github} 到 {_format_binding_scope(policy.binding_scope)}，跳过验证"
            )
            return

        # If QQ already verified identity in another group and this group is identity-only, pass immediately!
        global_bound_gh = await self.github_manager.get_github_id_for_qq(uid)
        if global_bound_gh and not policy.require_star:
            await self.github_manager.consume_join_request(gid, uid)
            logger.info(
                f"[GitHub Star Verify] 用户 {uid} 已全局绑定 {global_bound_gh}，群 {gid} 为仅身份验证，自动通过免禁言"
            )
            return

        nickname = uid
        try:
            user_info = await event.bot.api.call_action(
                "get_group_member_info", group_id=int(gid), user_id=int(uid)
            )
            nickname = user_info.get("card", "") or user_info.get("nickname", uid)
        except Exception as e:
            logger.warning(f"[GitHub Star Verify] 获取用户 {uid} 昵称失败: {e}")

        if self.verification_mode == "oauth":
            await self._start_oauth_join_verification(event, gid, uid, nickname, policy)
        else:
            await self._start_at_join_verification(event, gid, uid, nickname, policy)

    async def _start_at_join_verification(
        self,
        event: AstrMessageEvent,
        gid: str,
        uid: str,
        nickname: str,
        policy: GroupPolicy,
    ):
        """Legacy @bot verification flow."""
        if uid in self.timeout_tasks:
            old_task = self.timeout_tasks.pop(uid, None)
            if old_task and not old_task.done():
                old_task.cancel()

        self.pending[uid] = self._group_key(gid)
        logger.info(
            f"[GitHub Star Verify] 用户 {uid} 加入群 {gid}，启动 @验证流程，目标: {policy.repo or '仅身份验证'}"
        )

        if policy.require_star and policy.repo:
            prompt_message = self._safe_format(
                self.join_prompt,
                member_name=f"[CQ:at,qq={uid}]",
                timeout=max(1, self.verification_timeout // 60),
                repo=policy.repo,
            )
        else:
            prompt_message = (
                f"欢迎 [CQ:at,qq={uid}] 加入本群！\n"
                f"请在 {max(1, self.verification_timeout // 60)} 分钟内 @我 并回复你的GitHub用户名完成绑定。\n"
                "格式：@机器人 GitHub用户名"
            )

        await event.bot.api.call_action(
            "send_group_msg", group_id=int(gid), message=prompt_message
        )

        platform_id = (
            event.get_platform_id() if hasattr(event, "get_platform_id") else ""
        )
        expires_at = int(time.time()) + self.verification_timeout
        await self.github_manager.save_at_pending(
            group_id=self._group_key(gid),
            qq_id=uid,
            repo=policy.binding_scope,
            nickname=nickname,
            platform_id=platform_id,
            expires_at=expires_at,
        )
        task = asyncio.create_task(
            self._timeout_kick(
                uid,
                int(gid),
                nickname,
                policy.binding_scope,
                platform_id,
                expires_at=expires_at,
            )
        )
        self.timeout_tasks[uid] = task

    def _get_oauth_join_timing(self) -> tuple[int, int]:
        """Return (mute_seconds, session_ttl_seconds) aligned for OAuth join verification."""
        if self.oauth_mute_duration > 0:
            duration = min(max(self.oauth_mute_duration, 60), MAX_ONEBOT_BAN_DURATION)
            return duration, duration
        ttl = min(
            max(self.verification_timeout + self.kick_delay, 60),
            MAX_ONEBOT_BAN_DURATION,
        )
        mute_seconds = min(ttl + 60, MAX_ONEBOT_BAN_DURATION)
        return mute_seconds, ttl

    async def _start_oauth_join_verification(
        self,
        event: AstrMessageEvent,
        gid: str,
        uid: str,
        nickname: str,
        policy: GroupPolicy,
    ):
        """OAuth mode flow: mute new member, send signed CF Worker OAuth link, poll & unmute."""
        if not self.oauth_client.is_configured():
            logger.error(
                "[GitHub Star Verify] OAuth 模式未配置 oauth_worker_url 或 oauth_secret，无法验证新成员"
            )
            return

        mute_seconds, session_ttl = self._get_oauth_join_timing()
        try:
            await event.bot.api.call_action(
                "set_group_ban",
                group_id=int(gid),
                user_id=int(uid),
                duration=mute_seconds,
            )
        except Exception as e:
            logger.warning(
                f"[GitHub Star Verify] 对群 {gid} 用户 {uid} 执行入群禁言失败: {e}"
            )

        expected_github = await self.github_manager.consume_join_request(gid, uid) or ""
        # Enforce global 1-to-1: if QQ already bound a GitHub account in another group, require that exact account.
        global_bound_gh = await self.github_manager.get_github_id_for_qq(uid)
        if global_bound_gh:
            expected_github = global_bound_gh
        platform_id = (
            event.get_platform_id() if hasattr(event, "get_platform_id") else ""
        )

        session, oauth_url = await self._create_oauth_session(
            qq_id=uid,
            group_id=gid,
            repo=policy.repo,
            expected_github_id=expected_github,
            nickname=nickname,
            platform_id=platform_id,
            is_join_verify=True,
            require_star=policy.require_star,
            ttl_seconds=session_ttl,
        )

        expected_hint = (
            f"\n请使用入群申请填写的 GitHub 账号 {expected_github} 登录。"
            if expected_github
            else ""
        )
        prompt_template = (
            self.oauth_join_prompt
            if policy.require_star and policy.repo
            else self.oauth_join_prompt_no_star
        )
        prompt_message = self._safe_format(
            prompt_template,
            member_name=f"[CQ:at,qq={uid}]",
            timeout=max(1, session_ttl // 60),
            timeout_text=_format_duration_zh(session_ttl),
            repo=policy.repo,
            oauth_url=oauth_url,
            expected_hint=expected_hint,
            expected_github=expected_github,
        )

        await event.bot.api.call_action(
            "send_group_msg", group_id=int(gid), message=prompt_message
        )

        logger.info(
            f"[GitHub Star Verify] 用户 {uid} 加入群 {gid}，已禁言 {mute_seconds}s 并启动 OAuth 验证（目标: {policy.repo or '仅身份验证'}, 要求Star: {policy.require_star}, 预期ID: {expected_github or '不限'}, sid: {session.sid}）"
        )

    async def _create_oauth_session(
        self,
        *,
        qq_id: str,
        group_id: str,
        repo: str,
        expected_github_id: str,
        nickname: str,
        platform_id: str,
        is_join_verify: bool,
        require_star: bool = True,
        ttl_seconds: int | None = None,
    ) -> tuple[PendingOAuthSession, str]:
        """Create and persist an OAuth verification session and start its timers/poller."""
        # Cancel any existing session for this (group_id, qq_id).
        await self._cancel_oauth_session_for_user(group_id, qq_id)

        sid, sid_bytes = self.oauth_client.generate_sid()
        if ttl_seconds is not None:
            ttl = max(60, int(ttl_seconds))
        elif is_join_verify:
            _, ttl = self._get_oauth_join_timing()
        else:
            ttl = max(self.verification_timeout, 1800)
        expires_at = int(time.time()) + ttl

        session = PendingOAuthSession(
            sid=sid,
            qq_id=str(qq_id),
            group_id=str(group_id),
            repo=repo,
            expected_github_id=expected_github_id or "",
            nickname=nickname or str(qq_id),
            platform_id=platform_id or "",
            is_join_verify=is_join_verify,
            expires_at=expires_at,
        )

        oauth_url = self.oauth_client.build_auth_url(
            sid=sid,
            qq_id=session.qq_id,
            group_id=session.group_id,
            repo=session.repo,
            expected_github=session.expected_github_id,
            expires_at=session.expires_at,
            require_star=require_star,
            sid_bytes=sid_bytes,
        )

        await self.github_manager.save_oauth_session(
            sid=session.sid,
            qq_id=session.qq_id,
            group_id=session.group_id,
            repo=session.repo,
            expected_github_id=session.expected_github_id,
            nickname=session.nickname,
            platform_id=session.platform_id,
            is_join_verify=session.is_join_verify,
            expires_at=session.expires_at,
        )

        self.oauth_pending[sid] = session
        self.oauth_user_sid[(session.group_id, session.qq_id)] = sid
        self.oauth_timeout_tasks[sid] = asyncio.create_task(
            self._oauth_timeout_task(session)
        )
        self._ensure_oauth_poll_loop()
        return session, oauth_url

    async def _cancel_oauth_session_for_user(self, group_id: str, qq_id: str) -> None:
        key = (str(group_id), str(qq_id))
        old_sid = self.oauth_user_sid.pop(key, None)
        sids_to_ack: list[str] = []
        if old_sid:
            self.oauth_pending.pop(old_sid, None)
            old_task = self.oauth_timeout_tasks.pop(old_sid, None)
            if old_task and not old_task.done():
                old_task.cancel()
            sids_to_ack.append(old_sid)

        if self.github_manager:
            db_sids = await self.github_manager.delete_oauth_sessions_for_user(
                group_id, qq_id
            )
            for sid in db_sids:
                if sid not in sids_to_ack:
                    sids_to_ack.append(sid)

        if sids_to_ack:
            await self.oauth_client.ack_sessions(sids_to_ack)

    def _ensure_oauth_poll_loop(self) -> None:
        if self.oauth_poll_task is None or self.oauth_poll_task.done():
            self.oauth_poll_task = asyncio.create_task(self._oauth_poll_loop())

    async def _oauth_poll_loop(self) -> None:
        """Poll Cloudflare Worker in batches while there are pending OAuth sessions."""
        logger.debug("[GitHub Star Verify] 启动 OAuth 状态轮询任务")
        try:
            while self.oauth_pending:
                try:
                    sids = list(self.oauth_pending.keys())
                    results = await self.oauth_client.poll_sessions(sids)
                    for sid, record in results.items():
                        session = self.oauth_pending.get(sid)
                        if session is not None:
                            await self._complete_oauth_verification(session, record)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"[GitHub Star Verify] OAuth 状态轮询循环异常: {e}")
                if not self.oauth_pending:
                    break
                await asyncio.sleep(self.oauth_poll_interval)
        except asyncio.CancelledError:
            logger.debug("[GitHub Star Verify] OAuth 状态轮询任务已取消")

    async def _complete_oauth_verification(
        self, session: PendingOAuthSession, record: dict[str, Any]
    ) -> bool:
        """Process a verified OAuth result from the Cloudflare Worker."""
        if not await self._ensure_github_manager():
            return False

        github_login = str(record.get("github_login") or "").strip()
        rec_qq = str(record.get("qq") or "")
        rec_gid = str(record.get("gid") or "")
        rec_repo = str(record.get("repo") or "")

        # Defensive cross-check against local session record.
        if (
            not github_login
            or rec_qq != session.qq_id
            or rec_gid != session.group_id
            or rec_repo != session.repo
        ):
            logger.warning(
                f"[GitHub Star Verify] OAuth 结果与本地会话不匹配，已忽略 sid={session.sid}"
            )
            await self.oauth_client.ack_sessions([session.sid])
            return False

        if (
            session.expected_github_id
            and github_login.lower() != session.expected_github_id.lower()
        ):
            logger.warning(
                f"[GitHub Star Verify] OAuth 登录账号 {github_login} 与预期 {session.expected_github_id} 不一致，已拒绝 sid={session.sid}"
            )
            await self.oauth_client.ack_sessions([session.sid])
            return False

        bot = self._get_bot_client(session.platform_id)

        # If this was a join verification and the member already left the group, drop the session cleanly.
        if session.is_join_verify and bot is not None:
            in_group = await self._is_user_in_group(
                bot, session.group_id, session.qq_id
            )
            if in_group is False:
                logger.info(
                    f"[GitHub Star Verify] 用户 {session.qq_id} 已不在群 {session.group_id}，忽略过期 OAuth 结果并清理会话"
                )
                await self._cleanup_user_verification_state(
                    session.group_id, session.qq_id
                )
                return False

        ok, reason = await self.github_manager.bind_verified_github_qq_to_repo(
            github_login, session.qq_id, session.repo, verified_via="oauth"
        )
        if not ok:
            # Ack the Worker entry so we don't repeatedly process the same conflict.
            await self.oauth_client.ack_sessions([session.sid])
            if bot is not None:
                try:
                    if reason == "already_bound_github":
                        msg = self._safe_format(
                            self.already_bound_message,
                            at_user=f"[CQ:at,qq={session.qq_id}]",
                            repo=session.repo,
                            github_id=github_login,
                        )
                    elif reason == "already_bound_qq":
                        bound_gh = (
                            await self.github_manager.get_github_id_for_qq(
                                session.qq_id
                            )
                            or ""
                        )
                        msg = f"[CQ:at,qq={session.qq_id}] 你的 QQ 已绑定 GitHub 账号 {bound_gh}，一个 QQ 只能对应一个 GitHub 账号，请使用该账号登录或先使用 /github unbind 解绑。"
                    else:
                        msg = f"[CQ:at,qq={session.qq_id}] 绑定失败，请联系管理员。"
                    await bot.api.call_action(
                        "send_group_msg",
                        group_id=int(session.group_id),
                        message=msg,
                    )
                except Exception as e:
                    logger.warning(f"[GitHub Star Verify] 发送绑定冲突提示失败: {e}")
            return False

        # Clean up session state and cancel timeout kick task.
        self.oauth_pending.pop(session.sid, None)
        if self.oauth_user_sid.get((session.group_id, session.qq_id)) == session.sid:
            self.oauth_user_sid.pop((session.group_id, session.qq_id), None)

        timeout_task = self.oauth_timeout_tasks.pop(session.sid, None)
        if (
            timeout_task
            and timeout_task is not asyncio.current_task()
            and not timeout_task.done()
        ):
            timeout_task.cancel()

        await self.github_manager.delete_oauth_session(session.sid)
        await self.oauth_client.ack_sessions([session.sid])
        await self._cancel_satisfied_purges_for_qq(session.qq_id)

        # Unmute (for join verification) and announce welcome.
        if bot is not None:
            if session.is_join_verify:
                try:
                    await bot.api.call_action(
                        "set_group_ban",
                        group_id=int(session.group_id),
                        user_id=int(session.qq_id),
                        duration=0,
                    )
                except Exception as e:
                    logger.warning(
                        f"[GitHub Star Verify] 解除群 {session.group_id} 用户 {session.qq_id} 禁言失败: {e}"
                    )

            try:
                if session.is_join_verify:
                    welcome_msg = self._safe_format(
                        self.oauth_welcome_message,
                        at_user=f"[CQ:at,qq={session.qq_id}]",
                        repo=session.repo,
                        github_id=github_login,
                    )
                else:
                    welcome_msg = (
                        f"[CQ:at,qq={session.qq_id}] GitHub 验证成功，"
                        f"已绑定账号 {github_login}。"
                    )
                await bot.api.call_action(
                    "send_group_msg",
                    group_id=int(session.group_id),
                    message=welcome_msg,
                )
            except Exception as e:
                logger.warning(f"[GitHub Star Verify] 发送验证成功消息失败: {e}")

        logger.info(
            f"[GitHub Star Verify] OAuth 验证通过: QQ {session.qq_id} <-> GitHub {github_login} (群: {session.group_id}, 仓库: {session.repo})"
        )
        return True

    async def _oauth_timeout_task(self, session: PendingOAuthSession) -> None:
        """Handle timeout (and kick for join verification) of an OAuth session."""
        sid = session.sid
        cancelled = False
        try:
            now = int(time.time())
            if not session.is_join_verify:
                wait_sec = max(0, session.expires_at - now)
                if wait_sec > 0:
                    await asyncio.sleep(wait_sec)
                if sid in self.oauth_pending:
                    # Final check before expiring voluntary session.
                    results = await self.oauth_client.poll_sessions([sid])
                    if sid in results and await self._complete_oauth_verification(
                        session, results[sid]
                    ):
                        return
                    logger.info(
                        f"[GitHub Star Verify] 自助 OAuth 绑定会话已过期: QQ {session.qq_id}, sid={sid}"
                    )
                return

            already_expired = session.expires_at <= now
            if not already_expired:
                remaining_total = session.expires_at - now
                effective_kick_delay = min(
                    self.kick_delay, max(10, remaining_total // 3)
                )
                warn_at = session.expires_at - effective_kick_delay
                wait_before_warn = max(0, warn_at - now)
                if wait_before_warn > 0:
                    await asyncio.sleep(wait_before_warn)

                if sid not in self.oauth_pending:
                    return

                # Final poll right before issuing timeout warning.
                results = await self.oauth_client.poll_sessions([sid])
                if sid in results and await self._complete_oauth_verification(
                    session, results[sid]
                ):
                    return

                if await self._is_user_verified_for_purge(
                    session.group_id, session.qq_id
                ):
                    bot = await self._wait_for_bot_client(session.platform_id)
                    if bot is not None:
                        try:
                            await bot.api.call_action(
                                "set_group_ban",
                                group_id=int(session.group_id),
                                user_id=int(session.qq_id),
                                duration=0,
                            )
                        except Exception:
                            pass
                    return

                bot = await self._wait_for_bot_client(session.platform_id)
                if bot is not None:
                    if (
                        await self._is_user_in_group(
                            bot, session.group_id, session.qq_id
                        )
                        is False
                    ):
                        logger.info(
                            f"[GitHub Star Verify] 用户 {session.qq_id} 已离开群 {session.group_id}，跳过超时警告并清理会话"
                        )
                        return
                    try:
                        remaining_countdown = max(
                            1, session.expires_at - int(time.time())
                        )
                        failure_msg = self._safe_format(
                            self.failure_message,
                            at_user=f"[CQ:at,qq={session.qq_id}]",
                            countdown=remaining_countdown,
                        )
                        await bot.api.call_action(
                            "send_group_msg",
                            group_id=int(session.group_id),
                            message=failure_msg,
                        )
                    except Exception as e:
                        logger.error(f"[GitHub Star Verify] 发送超时警告失败: {e}")

                wait_before_kick = max(0, session.expires_at - int(time.time()))
                if wait_before_kick > 0:
                    await asyncio.sleep(wait_before_kick)

                if sid not in self.oauth_pending:
                    return

            # Last-chance poll before kicking (also catches users who verified during downtime).
            results = await self.oauth_client.poll_sessions([sid])
            if sid in results and await self._complete_oauth_verification(
                session, results[sid]
            ):
                return

            if await self._is_user_verified_for_purge(session.group_id, session.qq_id):
                bot = await self._wait_for_bot_client(session.platform_id)
                if bot is not None:
                    try:
                        await bot.api.call_action(
                            "set_group_ban",
                            group_id=int(session.group_id),
                            user_id=int(session.qq_id),
                            duration=0,
                        )
                    except Exception:
                        pass
                return

            bot = await self._wait_for_bot_client(session.platform_id)
            if bot is not None:
                if (
                    await self._is_user_in_group(bot, session.group_id, session.qq_id)
                    is False
                ):
                    logger.info(
                        f"[GitHub Star Verify] 用户 {session.qq_id} 已离开群 {session.group_id}，跳过超时踢出并清理会话"
                    )
                    return
                try:
                    await bot.api.call_action(
                        "set_group_kick",
                        group_id=int(session.group_id),
                        user_id=int(session.qq_id),
                        reject_add_request=False,
                    )
                    logger.info(
                        f"[GitHub Star Verify] 用户 {session.qq_id} ({session.nickname}) OAuth 验证超时，已从群 {session.group_id} 踢出"
                    )
                    kick_msg = self._safe_format(
                        self.kick_message, member_name=session.nickname
                    )
                    await bot.api.call_action(
                        "send_group_msg",
                        group_id=int(session.group_id),
                        message=kick_msg,
                    )
                except Exception as e:
                    logger.error(
                        f"[GitHub Star Verify] 踢出 OAuth 超时用户 {session.qq_id} 时发生错误: {e}"
                    )
            else:
                logger.warning(
                    f"[GitHub Star Verify] OAuth 会话到期但未找到可用 bot 客户端，跳过踢出 {session.qq_id}"
                )

        except asyncio.CancelledError:
            cancelled = True
            logger.debug(f"[GitHub Star Verify] OAuth 超时任务已取消: sid={sid}")
        finally:
            if self.oauth_timeout_tasks.get(sid) is asyncio.current_task():
                self.oauth_timeout_tasks.pop(sid, None)
            # Keep SQLite session intact when cancelled during plugin reload/shutdown.
            if not cancelled and not self._shutting_down:
                self.oauth_pending.pop(sid, None)
                if self.oauth_user_sid.get((session.group_id, session.qq_id)) == sid:
                    self.oauth_user_sid.pop((session.group_id, session.qq_id), None)
                if self.github_manager:
                    await self.github_manager.delete_oauth_session(sid)

    async def _process_verification_message(self, event: AstrMessageEvent):
        """Process group chat @bot GitHub verification messages (at mode)."""
        uid = str(event.get_sender_id())
        if uid not in self.pending:
            return

        if not await self._ensure_github_manager():
            return

        text = event.message_str.strip()
        raw = event.message_obj.raw_message
        gid = str(raw.get("group_id"))

        policy = await self.get_group_policy(gid)
        if not policy.enabled:
            return
        scope = policy.binding_scope

        bot_id = str(event.get_self_id())
        at_me = any(
            seg.get("type") == "at" and str(seg.get("data", {}).get("qq")) == bot_id
            for seg in raw.get("message", [])
        )

        if not at_me:
            return

        github_username = self._extract_github_username(text)
        if not github_username:
            await event.bot.api.call_action(
                "send_group_msg",
                group_id=int(gid),
                message=self._safe_format(
                    self.invalid_github_message, at_user=f"[CQ:at,qq={uid}]"
                ),
            )
            return

        if policy.require_star and policy.repo:
            is_star = await self.github_manager.is_stargazer(
                github_username, policy.repo
            )
            if not is_star:
                is_star = await self.github_manager.check_user_starred_directly(
                    github_username, policy.repo
                )
                if is_star:
                    await self.github_manager.record_stargazer(
                        github_username, policy.repo
                    )
            if not is_star:
                await event.bot.api.call_action(
                    "send_group_msg",
                    group_id=int(gid),
                    message=self._safe_format(
                        self.not_star_message,
                        at_user=f"[CQ:at,qq={uid}]",
                        repo=policy.repo,
                    ),
                )
                return

        is_bound = await self.github_manager.get_qq_for_github_id(github_username)
        if is_bound and is_bound != uid:
            await event.bot.api.call_action(
                "send_group_msg",
                group_id=int(gid),
                message=self._safe_format(
                    self.already_bound_message, at_user=f"[CQ:at,qq={uid}]"
                ),
            )
            return

        global_bound_gh = await self.github_manager.get_github_id_for_qq(uid)
        if global_bound_gh and global_bound_gh.lower() != github_username.lower():
            await event.bot.api.call_action(
                "send_group_msg",
                group_id=int(gid),
                message=f"[CQ:at,qq={uid}] 验证失败：你的 QQ 已绑定 GitHub 账号 {global_bound_gh}，一个 QQ 只能对应一个 GitHub 账号。",
            )
            return

        if policy.require_star and policy.repo:
            bind_success = await self.github_manager.bind_github_qq_to_repo(
                github_username, uid, policy.repo, verified_via="at"
            )
        else:
            bind_success, _ = await self.github_manager.bind_verified_github_qq_to_repo(
                github_username, uid, policy.repo, verified_via="at"
            )
        if not bind_success:
            await event.bot.api.call_action(
                "send_group_msg", group_id=int(gid), message="绑定失败，请稍后重试。"
            )
            return

        task = self.timeout_tasks.pop(uid, None)
        if task and not task.done():
            task.cancel()

        self.pending.pop(uid, None)
        await self.github_manager.delete_at_pending(gid, uid)
        await self._cancel_satisfied_purges_for_qq(uid)

        welcome_msg = self._safe_format(
            self.welcome_message,
            at_user=f"[CQ:at,qq={uid}]",
            repo=policy.repo,
            github_id=github_username,
        )

        await event.bot.api.call_action(
            "send_group_msg", group_id=int(gid), message=welcome_msg
        )

        logger.info(
            f"[GitHub Star Verify] 用户 {uid} 使用GitHub用户名 {github_username} 验证成功，目标: {_format_binding_scope(scope)}"
        )
        event.stop_event()

    @staticmethod
    def _is_repo_or_owner_name(github_username: str, repo: str) -> bool:
        """Check whether github_username matches the target repo's name or owner/org."""
        if not github_username or not repo or "/" not in repo:
            return False
        owner, repo_name = repo.split("/", 1)
        lowered = github_username.strip().lower()
        return lowered in {owner.strip().lower(), repo_name.strip().lower()}

    @staticmethod
    def _extract_target_qq(event: AstrMessageEvent, target: str = "") -> str:
        """Extract target QQ ID from an @ mention or numeric argument."""
        raw = getattr(event.message_obj, "raw_message", None)
        if isinstance(raw, dict):
            self_id = str(event.get_self_id())
            for seg in raw.get("message", []):
                if seg.get("type") == "at":
                    qq = str(seg.get("data", {}).get("qq", "")).strip()
                    if qq.isdigit() and qq != self_id:
                        return qq
        cleaned = re.sub(r"\[CQ:at,qq=(\d+)\]", r"\1", target or "").strip()
        return cleaned if cleaned.isdigit() else ""

    def _extract_github_username(self, text: str) -> str:
        """Extract and validate a GitHub username from plain text or GitHub profile URL."""
        cleaned = re.sub(r"\[CQ:at,qq=\d+\]", "", text or "").strip()
        if not cleaned:
            return ""

        url_match = GITHUB_PROFILE_URL_RE.match(cleaned)
        if url_match:
            candidate = url_match.group(1)
        else:
            candidate = cleaned.lstrip("@").strip()

        if GITHUB_USERNAME_RE.match(candidate) and len(candidate) <= 39:
            return candidate
        return ""

    def _extract_github_from_join_comment(self, comment: str) -> str:
        """Extract GitHub username from a QQ group join request comment."""
        if not comment:
            return ""
        text = comment.strip()
        # Handle QQ Q&A join request format: "问题：...\n答案：octocat"
        for marker in ("答案：", "答案:"):
            if marker in text:
                text = text.split(marker, 1)[1].strip()
                break
        # Take the first non-empty line if multiline.
        for line in text.splitlines():
            line = line.strip()
            if line:
                return self._extract_github_username(line)
        return ""

    async def _process_member_decrease(self, event: AstrMessageEvent):
        """Clean up pending verification state when a member leaves or is kicked."""
        raw = event.message_obj.raw_message
        uid = str(raw.get("user_id", ""))
        gid = str(raw.get("group_id", ""))
        if not uid or not gid:
            return

        await self._ensure_github_manager()
        cleaned = await self._cleanup_user_verification_state(gid, uid)
        if cleaned:
            logger.info(
                f"[GitHub Star Verify] 待验证用户 {uid} 已离开群 {gid}，已自动清理验证状态与会话"
            )

    async def _timeout_kick(
        self,
        uid: str,
        gid: int,
        nickname: str,
        repo: str,
        platform_id: str = "",
        *,
        expires_at: int | None = None,
    ):
        """Kick a user after timeout in legacy @ mode."""
        cancelled = False
        try:
            wait_sec = (
                max(0, int(expires_at) - int(time.time()))
                if expires_at is not None
                else self.verification_timeout
            )
            if wait_sec > 0:
                await asyncio.sleep(wait_sec)

            if uid not in self.pending:
                return

            if await self._is_user_verified_for_purge(str(gid), uid):
                return

            bot = await self._wait_for_bot_client(platform_id)
            if bot is None:
                logger.error(
                    "[GitHub Star Verify] 未找到 aiocqhttp 客户端，无法执行超时踢人"
                )
                return

            if await self._is_user_in_group(bot, str(gid), uid) is False:
                logger.info(
                    f"[GitHub Star Verify] 用户 {uid} 已离开群 {gid}，跳过 @验证超时踢出"
                )
                return

            try:
                failure_msg = self._safe_format(
                    self.failure_message,
                    at_user=f"[CQ:at,qq={uid}]",
                    countdown=self.kick_delay,
                )
                await bot.api.call_action(
                    "send_group_msg", group_id=gid, message=failure_msg
                )

                await asyncio.sleep(self.kick_delay)

                if uid not in self.pending:
                    return

                if await self._is_user_verified_for_purge(str(gid), uid):
                    return

                if await self._is_user_in_group(bot, str(gid), uid) is False:
                    return

                await bot.api.call_action(
                    "set_group_kick",
                    group_id=gid,
                    user_id=int(uid),
                    reject_add_request=False,
                )
                logger.info(
                    f"[GitHub Star Verify] 用户 {uid} ({nickname}) GitHub验证超时，已从群 {gid} 踢出"
                )

                kick_msg = self._safe_format(self.kick_message, member_name=nickname)
                await bot.api.call_action(
                    "send_group_msg", group_id=gid, message=kick_msg
                )

            except Exception as e:
                logger.error(f"[GitHub Star Verify] 踢出用户 {uid} 时发生错误: {e}")

        except asyncio.CancelledError:
            cancelled = True
            logger.debug(f"[GitHub Star Verify] 用户 {uid} 的 @验证超时任务已取消")
        finally:
            if self.timeout_tasks.get(uid) is asyncio.current_task():
                self.timeout_tasks.pop(uid, None)
            if not cancelled and not self._shutting_down:
                self.pending.pop(uid, None)
                if self.github_manager:
                    await self.github_manager.delete_at_pending(str(gid), uid)

    @staticmethod
    def _parse_duration_seconds(raw: str, default_seconds: int) -> int | None:
        """Parse duration strings like '300', '30m', '24h', '3d' into seconds, or None if invalid."""
        text = str(raw or "").strip().lower()
        if not text:
            return max(60, default_seconds)
        unit = text[-1]
        multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400}
        if unit in multipliers:
            num_part = text[:-1].strip()
            if num_part.isdigit():
                return max(60, int(num_part) * multipliers[unit])
            return None
        if text.isdigit():
            return max(60, int(text))
        return None

    async def _get_effective_purge_whitelist(self, gid: str) -> set[str]:
        """Merge WebUI purge_whitelist with SQLite purge_whitelist for a group."""
        wl = set(self.config_purge_whitelist)
        if self.github_manager:
            db_wl = await self.github_manager.get_purge_whitelist(gid)
            wl.update(db_wl)
        return wl

    async def _is_user_verified_for_purge(self, gid: str, uid: str) -> bool:
        """Check whether uid satisfies the group's verification policy for purge exemption."""
        if not self.github_manager:
            return False
        policy = await self.get_group_policy(gid)
        if policy.require_star and policy.repo:
            return bool(
                await self.github_manager.is_qq_bound_to_repo(uid, policy.binding_scope)
            )
        return bool(await self.github_manager.get_github_id_for_qq(uid))

    async def _cancel_purge_for_user(self, gid: str, uid: str) -> bool:
        """Cancel any pending purge task and remove the user from purge_targets."""
        key = (str(gid), str(uid))
        task = self._purge_tasks.pop(key, None)
        if task and not task.done():
            task.cancel()
        removed = False
        if self.github_manager:
            removed = await self.github_manager.remove_purge_target(str(gid), str(uid))
        return bool(task or removed)

    async def _cancel_purge_for_qq_globally(self, uid: str) -> bool:
        """Cancel pending purge tasks and remove purge_targets for uid across all groups."""
        qq = str(uid)
        cancelled = False
        for key in [k for k in self._purge_tasks if k[1] == qq]:
            task = self._purge_tasks.pop(key, None)
            if task and not task.done():
                task.cancel()
            cancelled = True
        removed = 0
        if self.github_manager:
            removed = await self.github_manager.remove_purge_target_for_qq(qq)
        return bool(cancelled or removed)

    async def _cancel_satisfied_purges_for_qq(self, uid: str) -> None:
        """Cancel pending purge tasks for uid in all groups whose policy is now satisfied."""
        qq = str(uid)
        gids = {k[0] for k in self._purge_tasks if k[1] == qq}
        for g in gids:
            if await self._is_user_verified_for_purge(g, qq):
                await self._cancel_purge_for_user(g, qq)

    async def _restore_purge_targets(self):
        """Restore pending purge targets from SQLite after plugin restart."""
        if not self.github_manager:
            return
        targets = await self.github_manager.get_purge_targets()
        if not targets:
            return
        for row in targets:
            gid = str(row["group_id"])
            uid = str(row["qq_id"])
            nickname = str(row.get("nickname") or uid)
            platform_id = str(row.get("platform_id") or "")
            deadline = int(row["deadline"])
            self._schedule_purge_target(gid, uid, nickname, platform_id, deadline)
        logger.info(f"[GitHub Star Verify] 已恢复 {len(targets)} 条大清洗待验证任务")

    def _schedule_purge_target(
        self,
        gid: str,
        uid: str,
        nickname: str,
        platform_id: str,
        deadline: int,
    ) -> None:
        key = (str(gid), str(uid))
        old_task = self._purge_tasks.pop(key, None)
        if old_task and not old_task.done():
            old_task.cancel()
        task = asyncio.create_task(
            self._purge_timeout_task(
                str(gid), str(uid), nickname, platform_id, deadline
            )
        )
        self._purge_tasks[key] = task

    async def _purge_timeout_task(
        self,
        gid: str,
        uid: str,
        nickname: str,
        platform_id: str,
        deadline: int,
    ) -> None:
        key = (gid, uid)
        try:
            delay = max(0, deadline - int(time.time()))
            if delay > 0:
                await asyncio.sleep(delay)

            if not await self._ensure_github_manager():
                return

            # Re-check whitelist and binding right before kicking.
            wl = await self._get_effective_purge_whitelist(gid)
            if uid in wl:
                await self.github_manager.remove_purge_target(gid, uid)
                return

            if await self._is_user_verified_for_purge(gid, uid):
                await self.github_manager.remove_purge_target(gid, uid)
                return

            bot = self._get_bot_client(platform_id)
            for _ in range(3):
                if bot:
                    break
                await asyncio.sleep(15)
                bot = self._get_bot_client(platform_id)
            if not bot:
                logger.warning(
                    f"[GitHub Star Verify] 大清洗到期但未找到可用 bot 客户端，跳过踢出 {uid} 并清理记录"
                )
                await self.github_manager.remove_purge_target(gid, uid)
                return

            in_group = await self._is_user_in_group(bot, gid, uid)
            if in_group is False:
                await self.github_manager.remove_purge_target(gid, uid)
                return

            try:
                member_resp = await bot.api.call_action(
                    "get_group_member_info",
                    group_id=int(gid),
                    user_id=int(uid),
                    no_cache=True,
                )
                member_info = (
                    member_resp.get("data", member_resp)
                    if isinstance(member_resp, dict)
                    else {}
                )
                if isinstance(member_info, dict) and str(
                    member_info.get("role") or "member"
                ).lower() in {"owner", "admin"}:
                    await self.github_manager.remove_purge_target(gid, uid)
                    return
            except Exception:
                pass

            try:
                await bot.api.call_action(
                    "set_group_kick",
                    group_id=int(gid),
                    user_id=int(uid),
                    reject_add_request=False,
                )
                kick_msg = self._safe_format(
                    self.purge_kick_message, member_name=nickname, qq_id=uid
                )
                await bot.api.call_action(
                    "send_group_msg", group_id=int(gid), message=kick_msg
                )
                logger.info(
                    f"[GitHub Star Verify] 大清洗到期，已将未验证成员 {nickname}({uid}) 移出群 {gid}"
                )
            except Exception as e:
                logger.error(f"[GitHub Star Verify] 大清洗踢出成员 {uid} 失败: {e}")
            finally:
                await self.github_manager.remove_purge_target(gid, uid)
        except asyncio.CancelledError:
            pass
        finally:
            if self._purge_tasks.get(key) is asyncio.current_task():
                self._purge_tasks.pop(key, None)

    async def _requeue_user_into_active_purge(
        self, gid: str, uid: str, bot: Any, platform_id: str
    ) -> bool:
        """Re-add uid into an active purge for gid if they are an unverified non-exempt member."""
        if not self.github_manager or not gid or not uid or not bot:
            return False
        targets = await self.github_manager.get_purge_targets(gid)
        if not targets:
            return False
        wl = await self._get_effective_purge_whitelist(gid)
        if uid in wl or await self._is_user_verified_for_purge(gid, uid):
            return False
        try:
            resp = await bot.api.call_action(
                "get_group_member_info",
                group_id=int(gid),
                user_id=int(uid),
                no_cache=True,
            )
        except Exception:
            return False
        info = resp.get("data", resp) if isinstance(resp, dict) else None
        if not isinstance(info, dict) or not info.get("user_id"):
            return False
        if str(info.get("role") or "member").lower() in {"owner", "admin"}:
            return False

        nickname = str(info.get("card") or info.get("nickname") or uid).strip()
        deadline = max(max(int(t["deadline"]) for t in targets), int(time.time()) + 60)
        await self.github_manager.upsert_purge_targets(
            gid,
            [
                {
                    "qq_id": uid,
                    "nickname": nickname,
                    "platform_id": platform_id,
                    "deadline": deadline,
                }
            ],
        )
        self._schedule_purge_target(gid, uid, nickname, platform_id, deadline)
        return True

    # GitHub command group
    @filter.command_group("github", alias={"gh"})
    def github_commands(self):
        pass

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("whitelist", alias={"wl", "白名单"})
    async def whitelist_command(
        self, event: AstrMessageEvent, action: str = "list", target: str = ""
    ):
        """管理大清洗白名单：/github whitelist <add|remove|list> [@群友|QQ]"""
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化")
            return

        gid = str(event.get_group_id() or "")
        act = str(action or "list").strip().lower()

        if act in {"list", "查看"}:
            db_wl = await self.github_manager.get_purge_whitelist(gid)
            cfg_wl = sorted(self.config_purge_whitelist)
            db_only = sorted(db_wl - self.config_purge_whitelist)
            lines = ["📋 大清洗白名单："]
            lines.append(
                f"• 后台配置白名单 ({len(cfg_wl)})：{', '.join(cfg_wl) if cfg_wl else '无'}"
            )
            lines.append(
                f"• 群内动态白名单 ({len(db_only)})：{', '.join(db_only) if db_only else '无'}"
            )
            lines.append("• 群主与群管理员默认自动豁免")
            yield event.plain_result("\n".join(lines))
            return

        target_qq = self._extract_target_qq(event, target)
        if not target_qq:
            yield event.plain_result(
                "请指定目标 QQ，用法：/github whitelist <add|remove> <@群友 或 QQ号>"
            )
            return

        if act in {"add", "添加"}:
            await self.github_manager.add_purge_whitelist(target_qq, gid)
            if gid:
                await self._cancel_purge_for_user(gid, target_qq)
            else:
                await self._cancel_purge_for_qq_globally(target_qq)
            yield event.plain_result(f"✅ 已将 {target_qq} 加入大清洗白名单。")
            return

        if act in {"remove", "删除"}:
            removed = await self.github_manager.remove_purge_whitelist(target_qq, gid)
            if removed:
                requeued = False
                if gid and event.get_platform_name() == "aiocqhttp":
                    requeued = await self._requeue_user_into_active_purge(
                        gid, target_qq, event.bot, event.get_platform_id()
                    )
                msg = f"✅ 已将 {target_qq} 从动态白名单移除。"
                if requeued:
                    msg += "（当前群大清洗进行中，已重新加入本轮验证倒计时）"
                yield event.plain_result(msg)
            elif gid and target_qq in await self.github_manager.get_purge_whitelist(""):
                yield event.plain_result(
                    f"⚠️ {target_qq} 位于全局动态白名单中，请在私聊中使用本命令移除。"
                )
            elif target_qq in self.config_purge_whitelist:
                yield event.plain_result(
                    f"⚠️ {target_qq} 位于后台配置的 purge_whitelist 中，请在 WebUI 配置页移除。"
                )
            else:
                yield event.plain_result(f"ℹ️ {target_qq} 不在动态白名单中。")
            return

        yield event.plain_result("用法：/github whitelist <add|remove|list> [@群友|QQ]")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("purge", alias={"清洗", "大清洗"})
    async def purge_command(
        self, event: AstrMessageEvent, action: str = "status", duration: str = ""
    ):
        """大清洗模式：/github purge <start [时长]|stop|status>"""
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化")
            return

        gid = str(event.get_group_id() or "")
        if not gid:
            yield event.plain_result("请在目标群聊中使用该命令。")
            return

        act = str(action or "status").strip().lower()

        if act in {"status", "状态"}:
            targets = await self.github_manager.get_purge_targets(gid)
            if not targets:
                yield event.plain_result("ℹ️ 当前本群没有进行中的大清洗任务。")
                return
            now = int(time.time())
            earliest = min(int(t["deadline"]) for t in targets)
            remaining = max(0, earliest - now)
            yield event.plain_result(
                f"🧹 本群大清洗进行中：当前共有 {len(targets)} 位成员待验证，"
                f"最近一批将于 {_format_duration_zh(remaining)} 后到期。"
            )
            return

        if act in {"stop", "停止"}:
            targets = await self.github_manager.get_purge_targets(gid)
            for row in targets:
                key = (gid, str(row["qq_id"]))
                task = self._purge_tasks.pop(key, None)
                if task and not task.done():
                    task.cancel()
            cleared = await self.github_manager.clear_purge_targets(gid)
            yield event.plain_result(
                f"🛑 已停止本群大清洗模式，共取消 {cleared} 位成员的待踢出倒计时。"
            )
            return

        is_preview = act in {"preview", "预览"}
        if not is_preview and act not in {"start", "开始"}:
            yield event.plain_result(
                "用法：/github purge <preview|start [时长，如 24h/30m/3600]|stop|status>"
            )
            return

        if event.get_platform_name() != "aiocqhttp":
            yield event.plain_result("当前平台不支持获取群成员列表。")
            return

        timeout_sec = self.purge_timeout
        if not is_preview:
            parsed_timeout = self._parse_duration_seconds(duration, self.purge_timeout)
            if parsed_timeout is None:
                yield event.plain_result(
                    "❌ 时长格式无效，请使用数字或带单位时长（如 300、30m、24h、3d）。"
                )
                return
            timeout_sec = parsed_timeout
        bot = event.bot
        platform_id = event.get_platform_id()
        bot_id = str(event.get_self_id() or "")

        try:
            resp = await bot.api.call_action("get_group_member_list", group_id=int(gid))
        except Exception as e:
            yield event.plain_result(f"❌ 获取群成员列表失败：{e}")
            return

        members = resp if isinstance(resp, list) else (resp or {}).get("data", [])
        if not isinstance(members, list):
            yield event.plain_result("❌ 群成员列表格式异常，无法启动大清洗。")
            return

        policy = await self.get_group_policy(gid)
        whitelist = await self._get_effective_purge_whitelist(gid)
        bound_qqs = await self.github_manager.get_all_bound_qq_ids(
            policy.repo if (policy.require_star and policy.repo) else None
        )
        deadline = int(time.time()) + timeout_sec
        pending_targets: list[dict[str, Any]] = []

        for m in members:
            if not isinstance(m, dict):
                continue
            uid = str(m.get("user_id") or "").strip()
            if not uid or uid == bot_id:
                continue
            role = str(m.get("role") or "member").lower()
            if role in {"owner", "admin"}:
                continue
            if uid in whitelist or uid in bound_qqs:
                continue
            nickname = str(m.get("card") or m.get("nickname") or uid).strip()
            pending_targets.append(
                {
                    "qq_id": uid,
                    "nickname": nickname,
                    "platform_id": platform_id,
                    "deadline": deadline,
                }
            )

        if is_preview:
            if not pending_targets:
                yield event.plain_result(
                    "✅ 预览完成：本群所有非白名单成员均已完成 GitHub 验证，暂无待清洗成员。"
                )
                return
            preview_lines = [
                f"👀 大清洗预览（未启动）：共 {len(pending_targets)} 位成员待验证"
            ]
            for idx, item in enumerate(pending_targets[:30], start=1):
                preview_lines.append(f"{idx}. {item['nickname']}（{item['qq_id']}）")
            if len(pending_targets) > 30:
                preview_lines.append(f"……其余 {len(pending_targets) - 30} 人已省略")
            yield event.plain_result("\n".join(preview_lines))
            return

        # Clear previous purge tasks for this group so re-starting replaces stale targets.
        for key in [k for k in self._purge_tasks if k[0] == gid]:
            old_task = self._purge_tasks.pop(key, None)
            if old_task and not old_task.done():
                old_task.cancel()
        await self.github_manager.clear_purge_targets(gid)

        if not pending_targets:
            yield event.plain_result(
                "✅ 扫描完成：本群所有非白名单成员均已完成 GitHub 验证，无需清洗。"
            )
            return

        await self.github_manager.upsert_purge_targets(gid, pending_targets)
        for item in pending_targets:
            self._schedule_purge_target(
                gid,
                item["qq_id"],
                item["nickname"],
                platform_id,
                deadline,
            )

        verify_guide = (
            "请发送 /github oauth 获取验证链接完成本人 GitHub 绑定"
            if self.verification_mode == "oauth"
            else "请发送 /github bind <你的GitHub用户名> 完成验证绑定"
        )
        mention_token = "__PURGE_MENTIONS__"
        notice = self._safe_format(
            self.purge_notice_message,
            count=len(pending_targets),
            timeout=_format_duration_zh(timeout_sec),
            verify_guide=verify_guide,
            mentions=mention_token,
        )
        chain: list[Any] = []
        if mention_token in notice:
            before, _, after = notice.partition(mention_token)
            if before:
                chain.append(Plain(before))
            for idx, item in enumerate(pending_targets[:20]):
                if idx > 0:
                    chain.append(Plain(" "))
                chain.append(At(qq=str(item["qq_id"])))
            if len(pending_targets) > 20:
                chain.append(Plain(f" 等共 {len(pending_targets)} 人"))
            if after:
                chain.append(Plain(after))
        else:
            chain.append(Plain(notice))
        yield event.chain_result(chain)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("sync")
    async def sync_command(self, event: AstrMessageEvent, repo: str = ""):
        """同步GitHub Star用户数据"""
        if not self.github_token:
            yield event.plain_result(
                "未配置 github_token，无法从 GitHub API 同步 Star 列表（OAuth 模式无需配置 PAT 即可实时验证）。"
            )
            return

        if repo:
            yield event.plain_result(f"开始同步仓库 {repo} 的Star用户数据...")
            success = await self.sync_stargazers(repo)
            if success:
                stars_count = await self.github_manager.get_stars_count_for_repo(repo)
                bound_count = await self.github_manager.get_bound_count_for_repo(repo)
                yield event.plain_result(
                    f"同步完成！仓库 {repo} 数据库中共有 {stars_count} 个Star用户，其中 {bound_count} 个已绑定QQ号。"
                )
            else:
                yield event.plain_result(f"同步仓库 {repo} 失败，请检查日志。")
            return

        yield event.plain_result("开始同步所有仓库的Star用户数据...")
        success = await self.sync_stargazers()
        if success:
            result_msg = "同步完成！各仓库统计：\n"

            if self.default_repo:
                default_stars = await self.github_manager.get_stars_count_for_repo(
                    self.default_repo
                )
                default_bound = await self.github_manager.get_bound_count_for_repo(
                    self.default_repo
                )
                result_msg += f"📦 {self.default_repo}: {default_stars} Star用户，{default_bound} 已绑定\n"

            unique_repos = set(self.group_repo_map.values())
            for r in unique_repos:
                if r and r != self.default_repo:
                    stars = await self.github_manager.get_stars_count_for_repo(r)
                    bound = await self.github_manager.get_bound_count_for_repo(r)
                    result_msg += f"📦 {r}: {stars} Star用户，{bound} 已绑定\n"

            yield event.plain_result(result_msg.strip())
        else:
            yield event.plain_result("同步失败，请检查日志。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("test-oauth")
    async def test_oauth_command(self, event: AstrMessageEvent):
        """测试 Cloudflare Worker OAuth 服务连通性与配置"""
        ok, detail = await self.oauth_client.ping()
        if not ok:
            yield event.plain_result(f"❌ OAuth Worker 测试失败：{detail}")
            return

        kv_ok = "✅" if detail.get("kv_bound") else "❌ 未绑定 VERIFY_KV"
        gh_ok = (
            "✅"
            if detail.get("github_oauth_configured")
            else "❌ 未配置 GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET"
        )
        yield event.plain_result(
            f"✅ OAuth Worker 连通正常！\n"
            f"🌐 服务地址: {self.oauth_worker_url}\n"
            f"🔐 共享密钥: 校验通过\n"
            f"💾 KV 存储: {kv_ok}\n"
            f"🐙 GitHub OAuth App: {gh_ok}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("pending")
    async def pending_command(self, event: AstrMessageEvent):
        """查看当前等待验证的成员列表（自动清理已退群的残留记录）"""
        await self._ensure_github_manager()
        pruned_count = 0

        # Prune ghost OAuth sessions whose users have already left the group.
        for s in list(self.oauth_pending.values()):
            if not s.is_join_verify:
                continue
            bot = self._get_bot_client(s.platform_id)
            if bot is not None:
                in_group = await self._is_user_in_group(bot, s.group_id, s.qq_id)
                if in_group is False:
                    await self._cleanup_user_verification_state(s.group_id, s.qq_id)
                    pruned_count += 1

        # Prune ghost @-mode entries whose users have already left the group.
        bot_default = self._get_bot_client()
        if bot_default is not None:
            for uid, gid in list(self.pending.items()):
                in_group = await self._is_user_in_group(bot_default, gid, uid)
                if in_group is False:
                    await self._cleanup_user_verification_state(gid, uid)
                    pruned_count += 1

        lines = []
        if self.pending:
            lines.append(f"⏳ [@验证模式] 等待中 ({len(self.pending)}):")
            for uid, gid in self.pending.items():
                lines.append(f"  - QQ {uid} (群 {gid})")

        if self.oauth_pending:
            now = int(time.time())
            lines.append(f"🔐 [OAuth 模式] 等待中 ({len(self.oauth_pending)}):")
            for s in self.oauth_pending.values():
                remain = max(0, s.expires_at - now)
                remain_text = (
                    _format_duration_zh(remain) if remain >= 60 else f"{remain}s"
                )
                kind = "入群禁言" if s.is_join_verify else "自助绑定"
                exp_id = s.expected_github_id or "不限"
                lines.append(
                    f"  - QQ {s.qq_id} (群 {s.group_id}, {kind}, 预期: {exp_id}, 剩余 {remain_text})"
                )

        if pruned_count:
            lines.append(f"🧹 已自动清理 {pruned_count} 条已退群成员的残留待验证记录。")

        if not lines:
            yield event.plain_result("当前没有等待验证的成员。")
            return
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("resend", alias={"reset", "重发", "重置验证"})
    async def resend_oauth_command(self, event: AstrMessageEvent, target: str = ""):
        """为指定群成员重发一条不限预期账号的 OAuth 验证链接"""
        if event.get_platform_name() != "aiocqhttp":
            return
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化。")
            return
        if not self.oauth_client.is_configured():
            yield event.plain_result("尚未配置 OAuth Worker 服务。")
            return

        gid = event.get_group_id()
        if not gid:
            yield event.plain_result("请在目标 QQ 群内使用此命令。")
            return

        target_uid = self._extract_target_qq(event, target)
        if not target_uid:
            yield event.plain_result(
                "请指定目标成员，用法：/github resend <@群友 或 QQ号>"
            )
            return

        # Verify target member is still in the group before reissuing a session.
        in_group = await self._is_user_in_group(event.bot, str(gid), target_uid)
        if in_group is False:
            await self._cleanup_user_verification_state(str(gid), target_uid)
            yield event.plain_result(
                f"QQ {target_uid} 已不在本群，已自动清理其待验证状态，无需重发链接。"
            )
            return

        policy = await self.get_group_policy(gid)
        if not policy.enabled:
            yield event.plain_result(
                "当前群组未启用验证（可用 /github enable [owner/repo] 开启）。"
            )
            return

        _, session_ttl = self._get_oauth_join_timing()
        platform_id = (
            event.get_platform_id() if hasattr(event, "get_platform_id") else ""
        )

        # Clear any stale join request and reissue an unrestricted OAuth join verification session.
        await self.github_manager.consume_join_request(gid, target_uid)
        session, oauth_url = await self._create_oauth_session(
            qq_id=target_uid,
            group_id=str(gid),
            repo=policy.repo,
            expected_github_id="",
            nickname=target_uid,
            platform_id=platform_id,
            is_join_verify=True,
            require_star=policy.require_star,
            ttl_seconds=session_ttl,
        )

        prompt_template = (
            self.oauth_join_prompt
            if policy.require_star and policy.repo
            else self.oauth_join_prompt_no_star
        )
        prompt_message = self._safe_format(
            prompt_template,
            member_name=f"[CQ:at,qq={target_uid}]",
            timeout=max(1, session_ttl // 60),
            timeout_text=_format_duration_zh(session_ttl),
            repo=policy.repo,
            oauth_url=oauth_url,
            expected_hint="",
            expected_github="",
        )
        await event.bot.api.call_action(
            "send_group_msg", group_id=int(gid), message=prompt_message
        )
        logger.info(
            f"[GitHub Star Verify] 管理员为群 {gid} 用户 {target_uid} 重发了不限账号的 OAuth 链接（sid: {session.sid}）"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("bypass", alias={"unban", "放行", "解禁"})
    async def bypass_verify_command(self, event: AstrMessageEvent, target: str = ""):
        """管理员手动放行指定成员：取消待验证状态并解除禁言"""
        if event.get_platform_name() != "aiocqhttp":
            return
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化。")
            return

        gid = event.get_group_id()
        if not gid:
            yield event.plain_result("请在目标 QQ 群内使用此命令。")
            return

        target_uid = self._extract_target_qq(event, target)
        if not target_uid:
            yield event.plain_result(
                "请指定目标成员，用法：/github bypass <@群友 或 QQ号>"
            )
            return

        await self._cleanup_user_verification_state(str(gid), target_uid)

        in_group = await self._is_user_in_group(event.bot, str(gid), target_uid)
        if in_group is False:
            yield event.plain_result(
                f"QQ {target_uid} 已不在本群，已清理其待验证状态。"
            )
            return

        try:
            await event.bot.api.call_action(
                "set_group_ban",
                group_id=int(gid),
                user_id=int(target_uid),
                duration=0,
            )
        except Exception as e:
            logger.warning(f"[GitHub Star Verify] 手动解禁用户 {target_uid} 失败: {e}")

        yield event.plain_result(f"✅ 已取消 QQ {target_uid} 的待验证状态并解除禁言。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("enable", alias={"开启"})
    async def enable_group_command(self, event: AstrMessageEvent, repo: str = ""):
        """为当前群开启验证：不填仓库为仅身份验证，填 owner/repo 为 Star 验证"""
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化。")
            return
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result("请在目标 QQ 群内使用此命令。")
            return

        clean_repo = repo.strip()
        if clean_repo:
            if not GITHUB_REPO_RE.match(clean_repo):
                yield event.plain_result(
                    "仓库格式无效，请使用 owner/repo 格式，例如：/github enable AstrBotDevs/AstrBot"
                )
                return
            await self.github_manager.set_group_setting(
                str(group_id), enabled=True, require_star=True, repo=clean_repo
            )
            yield event.plain_result(
                f"✅ 已为群 {group_id} 开启 Star 验证（目标仓库：{clean_repo}）。"
            )
            return

        await self.github_manager.set_group_setting(
            str(group_id), enabled=True, require_star=False, repo=""
        )
        yield event.plain_result(
            f"✅ 已为群 {group_id} 开启 GitHub 身份验证（不要求 Star，无需目标仓库）。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("disable", alias={"关闭"})
    async def disable_group_command(self, event: AstrMessageEvent):
        """关闭当前群的 GitHub 验证"""
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化。")
            return
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result("请在目标 QQ 群内使用此命令。")
            return

        await self.github_manager.set_group_setting(
            str(group_id), enabled=False, require_star=False, repo=""
        )
        yield event.plain_result(f"✅ 已关闭群 {group_id} 的 GitHub 验证。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("star", alias={"require-star", "star开关", "要求star"})
    async def group_star_setting_command(
        self, event: AstrMessageEvent, action: str = "", repo: str = ""
    ):
        """设置或查看当前群是否强制要求 Star（on [owner/repo] / off / reset）"""
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化。")
            return

        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result("请在目标 QQ 群内使用此命令设置该群的 Star 要求。")
            return

        normalized = action.strip().lower()
        if not normalized or normalized in {"status", "查看", "状态"}:
            policy = await self.get_group_policy(group_id)
            if not policy.enabled:
                state_text = "未启用验证"
            elif policy.require_star:
                state_text = f"开启（必须 Star：{policy.repo}）"
            else:
                state_text = "关闭（仅验证 GitHub 身份，无需仓库）"
            yield event.plain_result(
                f"⭐ 群 {group_id} 验证规则：{state_text}\n📌 生效来源：{policy.source}\n用法：/github star <on [owner/repo]|off|reset>"
            )
            return

        if normalized in {"on", "open", "true", "1", "开", "开启", "必须"}:
            target_repo = repo.strip() or (self.get_repo_for_group(group_id) or "")
            if not target_repo:
                yield event.plain_result(
                    "当前群未配置目标仓库，开启 Star 验证请指定仓库：/github star on <owner/repo>"
                )
                return
            if not GITHUB_REPO_RE.match(target_repo):
                yield event.plain_result(
                    "仓库格式无效，请使用 owner/repo 格式，例如：/github star on AstrBotDevs/AstrBot"
                )
                return
            await self.github_manager.set_group_setting(
                str(group_id), enabled=True, require_star=True, repo=target_repo
            )
            yield event.plain_result(
                f"✅ 已为群 {group_id} 开启 Star 验证（目标仓库：{target_repo}）。"
            )
            return

        if normalized in {"off", "close", "false", "0", "关", "关闭", "不强求", "可选"}:
            await self.github_manager.set_group_setting(
                str(group_id), enabled=True, require_star=False, repo=""
            )
            yield event.plain_result(
                f"✅ 已为群 {group_id} 切换为仅验证 GitHub 身份（不要求 Star，无需目标仓库）。"
            )
            return

        if normalized in {"reset", "default", "重置", "默认"}:
            await self.github_manager.reset_group_setting(str(group_id))
            policy = await self.get_group_policy(group_id)
            if not policy.enabled:
                state_text = "未启用验证"
            elif policy.require_star:
                state_text = f"Star 验证（{policy.repo}）"
            else:
                state_text = "仅验证 GitHub 身份（无仓库）"
            yield event.plain_result(
                f"✅ 已重置群 {group_id} 的群内设置，当前恢复为：{state_text}（来源：{policy.source}）。"
            )
            return

        yield event.plain_result(
            "无效参数。用法：/github star [on [owner/repo]|off|reset]"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("status")
    async def status_command(self, event: AstrMessageEvent):
        """查看插件状态"""
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化。")
            return

        group_id = event.get_group_id()
        policy = await self.get_group_policy(group_id)

        if not policy.enabled:
            group_rule_label = f"未启用（{policy.source}）"
        elif policy.require_star:
            group_rule_label = f"Star 验证 → {policy.repo}（{policy.source}）"
        else:
            group_rule_label = f"仅身份验证，无目标仓库（{policy.source}）"

        mode_label = (
            "OAuth 模式（入群申请 + 禁言 + CF Worker OAuth）"
            if self.verification_mode == "oauth"
            else "@验证模式（入群后 @机器人 回复用户名）"
        )
        oauth_status = (
            self.oauth_worker_url if self.oauth_client.is_configured() else "未配置"
        )

        total_bound = await self.github_manager.get_total_bound_count()
        status_msg = f"""GitHub Star验证插件状态：
⚙️ 验证模式: {mode_label}
🎯 当前群规则: {group_rule_label}
🌐 OAuth Worker: {oauth_status}
📦 默认仓库: {self.default_repo or "未配置"}
🔗 群组规则数: {len(self.group_rules)}（兼容映射: {len(self.group_repo_map)}）
👥 全局已绑定用户: {total_bound} 人
⏳ 等待验证: {len(self.pending) + len(self.oauth_pending)}（@模式: {len(self.pending)} / OAuth: {len(self.oauth_pending)}）"""

        stat_repos: list[str] = []
        if self.default_repo:
            stat_repos.append(self.default_repo)
        for r in self._all_sync_repo_map.values():
            if r and r not in stat_repos:
                stat_repos.append(r)

        if stat_repos:
            status_msg += "\n\n仓库统计:"
            for r in stat_repos:
                bound = await self.github_manager.get_bound_count_for_repo(r)
                status_msg += f"\n📊 {r}: {bound} 已绑定"

        yield event.plain_result(status_msg)

    @github_commands.command("oauth", alias={"verify", "验证"})
    async def oauth_bind_command(
        self, event: AstrMessageEvent, github_username: str = ""
    ):
        """生成个人 GitHub OAuth 验证链接以绑定 QQ 号"""
        if event.get_platform_name() != "aiocqhttp":
            return
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化，请联系管理员。")
            return
        if not self.oauth_client.is_configured():
            yield event.plain_result("管理员尚未配置 OAuth Worker 服务。")
            return

        uid = str(event.get_sender_id())
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result("请在对应的 QQ 群中使用此命令完成绑定。")
            return

        policy = await self.get_group_policy(group_id)
        if not policy.enabled:
            yield event.plain_result("当前群组未启用 GitHub 验证。")
            return
        scope = policy.binding_scope

        existing_github = await self.github_manager.is_qq_bound_to_repo(uid, scope)
        if existing_github:
            yield event.plain_result(
                f"你已经绑定了 GitHub 用户 {existing_github}，如需更换请先使用 /github unbind 解绑。"
            )
            return

        global_bound_gh = await self.github_manager.get_github_id_for_qq(uid)
        expected = ""
        if github_username:
            expected = self._extract_github_username(github_username)
            if not expected:
                yield event.plain_result("请提供有效的 GitHub 用户名（或留空不限制）。")
                return
            if global_bound_gh and expected.lower() != global_bound_gh.lower():
                yield event.plain_result(
                    f"你的 QQ 已绑定 GitHub 账号 {global_bound_gh}，一个 QQ 只能对应一个 GitHub 账号；如需更换请先使用 /github unbind 解绑。"
                )
                return
            bound_qq = await self.github_manager.get_qq_for_github_id(expected)
            if bound_qq and bound_qq != uid:
                yield event.plain_result(f"GitHub 用户 {expected} 已被其他 QQ 号绑定。")
                return
        elif global_bound_gh:
            expected = global_bound_gh

        platform_id = (
            event.get_platform_id() if hasattr(event, "get_platform_id") else ""
        )
        session, oauth_url = await self._create_oauth_session(
            qq_id=uid,
            group_id=str(group_id),
            repo=policy.repo,
            expected_github_id=expected,
            nickname=uid,
            platform_id=platform_id,
            is_join_verify=False,
            require_star=policy.require_star,
        )
        ttl_text = _format_duration_zh(max(60, session.expires_at - int(time.time())))
        yield event.plain_result(
            f"请在 {ttl_text} 内打开下方链接，登录 GitHub 完成绑定：\n{oauth_url}"
        )

    @github_commands.command("bind", alias={"绑定"})
    async def bind_github_command(
        self, event: AstrMessageEvent, github_username: str = ""
    ):
        """绑定GitHub ID"""
        if event.get_platform_name() != "aiocqhttp":
            return

        # In OAuth mode, enforce real OAuth identity verification instead of self-declaration.
        if self.verification_mode == "oauth":
            async for res in self.oauth_bind_command(event, github_username):
                yield res
            return

        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化，请联系管理员。")
            return

        if not github_username:
            yield event.plain_result(
                "请提供GitHub用户名。格式：/github [bind|绑定] <GitHub用户名>"
            )
            return

        uid = str(event.get_sender_id())
        group_id = event.get_group_id()
        policy = await self.get_group_policy(group_id)
        if not policy.enabled:
            yield event.plain_result("当前群组未启用 GitHub 验证。")
            return
        scope = policy.binding_scope

        github_username = self._extract_github_username(github_username)
        if not github_username:
            yield event.plain_result("请提供有效的GitHub用户名。")
            return

        global_bound_gh = await self.github_manager.get_github_id_for_qq(uid)
        if global_bound_gh and global_bound_gh.lower() != github_username.lower():
            yield event.plain_result(
                f"你已经绑定了GitHub用户 {global_bound_gh}，一个QQ只能对应一个GitHub账号，如需更换请使用 /github unbind 先解绑。"
            )
            return

        existing_github = await self.github_manager.is_qq_bound_to_repo(uid, scope)
        if existing_github:
            yield event.plain_result(
                f"你已经绑定了GitHub用户 {existing_github}，如需更换请使用 /github unbind 先解绑。"
            )
            return

        if policy.require_star and policy.repo:
            is_star = await self.github_manager.is_stargazer(
                github_username, policy.repo
            )
            if not is_star:
                yield event.plain_result(
                    f"用户 {github_username} 不在仓库 {policy.repo} 的Star用户数据库中，无法绑定。请先确保已Star该仓库。"
                )
                return

        is_bound = await self.github_manager.get_qq_for_github_id(github_username)
        if is_bound and is_bound != uid:
            yield event.plain_result(f"GitHub用户 {github_username} 已被其他QQ号绑定。")
            return

        if policy.require_star and policy.repo:
            bind_success = await self.github_manager.bind_github_qq_to_repo(
                github_username, uid, policy.repo, verified_via="at"
            )
        else:
            bind_success, _ = await self.github_manager.bind_verified_github_qq_to_repo(
                github_username, uid, policy.repo, verified_via="at"
            )
        if bind_success:
            await self._cancel_satisfied_purges_for_qq(uid)
            yield event.plain_result(
                f"✅ 成功绑定GitHub用户 {github_username}（{_format_binding_scope(scope)}）！"
            )
        else:
            yield event.plain_result("❌ 绑定失败，请稍后重试。")

    @github_commands.command("unbind", alias={"解绑"})
    async def unbind_github_command(self, event: AstrMessageEvent):
        """解绑GitHub ID"""
        if event.get_platform_name() != "aiocqhttp":
            return

        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化，请联系管理员。")
            return

        uid = str(event.get_sender_id())
        unbound_gh = await self.github_manager.unbind_qq_globally(uid)
        if unbound_gh:
            active_targets = await self.github_manager.get_purge_targets()
            active_gids = {str(t["group_id"]) for t in active_targets}
            requeued_gids: list[str] = []
            for active_gid in active_gids:
                if await self._requeue_user_into_active_purge(
                    active_gid, uid, event.bot, event.get_platform_id()
                ):
                    requeued_gids.append(active_gid)
            msg = f"✅ 已解绑 GitHub 用户 {unbound_gh}（全局生效）。"
            if requeued_gids:
                msg += "\n⚠️ 注意：你所在的群正在进行大清洗，已重新将你加入本轮验证倒计时，请及时重新绑定。"
            yield event.plain_result(msg)
        else:
            yield event.plain_result("你当前还没有绑定任何GitHub用户。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("adminbind", alias={"手动绑定", "代绑", "binduser"})
    async def admin_bind_command(
        self, event: AstrMessageEvent, arg1: str = "", arg2: str = ""
    ):
        """管理员手动为指定成员绑定 GitHub ID：/github adminbind <@群友|QQ> <GitHub用户名>"""
        if event.get_platform_name() != "aiocqhttp":
            return

        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化。")
            return

        if arg2:
            target_qq = self._extract_target_qq(event, arg1)
            github_raw = arg2
        else:
            target_qq = self._extract_target_qq(event, "")
            github_raw = arg1

        if not target_qq:
            yield event.plain_result(
                "请指定目标成员，用法：/github adminbind <@群友 或 QQ号> <GitHub用户名>"
            )
            return

        github_username = self._extract_github_username(github_raw)
        if not github_username:
            yield event.plain_result(
                "请提供有效的 GitHub 用户名，用法：/github adminbind <@群友 或 QQ号> <GitHub用户名>"
            )
            return

        group_id = event.get_group_id()
        gid = str(group_id) if group_id else ""
        policy = await self.get_group_policy(group_id)
        repo_for_bind = (
            policy.repo
            if (policy.enabled and policy.require_star and policy.repo)
            else ""
        )

        ok, reason = await self.github_manager.bind_verified_github_qq_to_repo(
            github_username, target_qq, repo_for_bind, verified_via="admin"
        )
        if not ok:
            if reason == "already_bound_github":
                yield event.plain_result(
                    f"❌ GitHub 用户 {github_username} 已被其他 QQ 号绑定。"
                )
            elif reason == "already_bound_qq":
                bound_gh = (
                    await self.github_manager.get_github_id_for_qq(target_qq) or ""
                )
                yield event.plain_result(
                    f"❌ QQ {target_qq} 已绑定 GitHub 用户 {bound_gh}，一个 QQ 只能对应一个 GitHub 账号。"
                )
            else:
                yield event.plain_result("❌ 手动绑定失败，请稍后重试。")
            return

        if gid:
            await self._cleanup_user_verification_state(gid, target_qq)
            try:
                await event.bot.api.call_action(
                    "set_group_ban",
                    group_id=int(gid),
                    user_id=int(target_qq),
                    duration=0,
                )
            except Exception as e:
                logger.warning(
                    f"[GitHub Star Verify] 手动绑定后解禁用户 {target_qq} 失败: {e}"
                )
        await self._cancel_satisfied_purges_for_qq(target_qq)

        scope_label = (
            _format_binding_scope(policy.binding_scope)
            if policy.enabled
            else "全局身份绑定"
        )
        yield event.plain_result(
            f"✅ 已手动将 QQ {target_qq} 绑定到 GitHub 用户 {github_username}（{scope_label}）。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @github_commands.command("check", alias={"查验", "查询", "checkuser"})
    async def check_user_status_command(
        self, event: AstrMessageEvent, target: str = ""
    ):
        """管理员通过 @群友 或 QQ 号查询其验证与绑定状态"""
        if event.get_platform_name() != "aiocqhttp":
            return

        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化。")
            return

        target_qq = self._extract_target_qq(event, target)
        if not target_qq:
            yield event.plain_result(
                "请指定目标成员，用法：/github check <@群友 或 QQ号>"
            )
            return

        group_id = event.get_group_id()
        gid = str(group_id) if group_id else ""
        binding = await self.github_manager.get_binding_info_for_qq(target_qq)
        policy = await self.get_group_policy(group_id)

        lines = [f"🔍 成员 {target_qq} 的验证状态："]
        if binding:
            via_map = {
                "oauth": "GitHub OAuth",
                "at": "@验证",
                "admin": "管理员手动绑定",
                "legacy": "历史绑定",
            }
            via_label = via_map.get(binding["verified_via"], binding["verified_via"])
            lines.append(
                f"👤 已绑定 GitHub: {binding['github_id']}（方式: {via_label}）"
            )
        else:
            lines.append("👤 GitHub 绑定: ❌ 未绑定")

        if gid:
            if policy.enabled:
                current_binding = await self.github_manager.is_qq_bound_to_repo(
                    target_qq, policy.binding_scope
                )
                label = _format_binding_scope(policy.binding_scope)
                if current_binding:
                    lines.append(f"🎯 当前群 ({label}): ✅ 已通过 ({current_binding})")
                else:
                    lines.append(f"🎯 当前群 ({label}): ⚠️ 尚未通过")
            else:
                lines.append(f"🎯 当前群 ({gid}): 未启用验证")

            wl = await self._get_effective_purge_whitelist(gid)
            if target_qq in wl:
                lines.append("🛡️ 大清洗白名单: ✅ 在白名单中")
            if (gid, target_qq) in self._purge_tasks:
                lines.append("🧹 大清洗倒计时: ⏳ 待验证（进行中）")
            if (gid, target_qq) in self.oauth_user_sid or self.pending.get(target_qq) == gid:
                lines.append("⏳ 入群/主动验证: 进行中")

        yield event.plain_result("\n".join(lines))

    @github_commands.command("mystatus", alias={"状态"})
    async def user_status_command(self, event: AstrMessageEvent):
        """查看自己的绑定状态"""
        if event.get_platform_name() != "aiocqhttp":
            return

        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化，请联系管理员。")
            return

        uid = str(event.get_sender_id())
        group_id = event.get_group_id()

        binding = await self.github_manager.get_binding_info_for_qq(uid)
        starred_repos = await self.github_manager.get_qq_bound_repos(uid)
        policy = await self.get_group_policy(group_id)

        if binding:
            via_map = {
                "oauth": "GitHub OAuth",
                "at": "@验证",
                "admin": "管理员手动绑定",
                "legacy": "历史绑定",
            }
            via_label = via_map.get(binding["verified_via"], binding["verified_via"])
            status_msg = (
                "🔗 你的 GitHub 绑定状态:\n"
                f"👤 已绑定账号: {binding['github_id']}（验证方式: {via_label}）\n"
            )
            if starred_repos:
                status_msg += "📦 已验证 Star 仓库:\n"
                for repo in starred_repos:
                    status_msg += f"  • {repo}\n"

            if group_id:
                if policy.enabled:
                    current_binding = await self.github_manager.is_qq_bound_to_repo(
                        uid, policy.binding_scope
                    )
                    label = _format_binding_scope(policy.binding_scope)
                    if current_binding:
                        status_msg += (
                            f"\n🎯 当前群组 ({label})\n✅ 已通过: {current_binding}"
                        )
                    else:
                        status_msg += (
                            f"\n🎯 当前群组 ({label})\n⚠️ 尚未验证目标仓库 Star"
                        )
                else:
                    status_msg += f"\n🎯 当前群组 ({group_id}): 未启用验证"

            yield event.plain_result(status_msg.strip())
        else:
            bind_hint = (
                "使用 /github oauth 获取验证链接进行绑定。"
                if self.verification_mode == "oauth"
                else "使用 /github bind <用户名> 进行绑定。"
            )
            current_label = (
                _format_binding_scope(policy.binding_scope)
                if policy.enabled
                else "当前群未启用验证"
            )
            yield event.plain_result(
                f"❌ 你还没有绑定任何GitHub用户。\n🎯 当前群规则: {current_label}\n{bind_hint}"
            )

    @github_commands.command("myhomepage", alias={"主页", "homepage"})
    async def my_homepage_command(self, event: AstrMessageEvent):
        """生成并发送自己的 GitHub 主页预览卡片（含限流）"""
        if not await self._ensure_github_manager():
            yield event.plain_result("GitHub管理器未初始化，请联系管理员。")
            return

        uid = str(event.get_sender_id())
        github_id = await self.github_manager.get_github_id_for_qq(uid)
        if not github_id:
            yield event.plain_result("❌ 你还没有绑定 GitHub 账号，请先完成绑定。")
            return

        cooldown_sec = 60
        now = time.monotonic()
        last_ts = self._homepage_cooldown.get(uid, 0.0)
        if now - last_ts < cooldown_sec:
            remaining = max(1, int(cooldown_sec - (now - last_ts)))
            yield event.plain_result(f"⏳ 请求过于频繁，请 {remaining} 秒后再试。")
            return

        self._homepage_cooldown[uid] = now
        if len(self._homepage_cooldown) > 500:
            self._homepage_cooldown = {
                k: v for k, v in self._homepage_cooldown.items() if now - v < cooldown_sec
            }

        async with self._homepage_sem:
            image_bytes, _ = await render_profile_preview(
                self,
                self.github_manager.http_client,
                github_id,
                self.github_token,
            )

        if not image_bytes:
            yield event.plain_result("❌ 生成 GitHub 主页预览失败，请稍后重试。")
            return

        yield event.chain_result([Image.fromBytes(image_bytes)])

    @github_commands.command("help", alias={"帮助"})
    async def user_help_command(self, event: AstrMessageEvent):
        """显示帮助信息"""
        help_msg = """GitHub用户命令：
/github [oauth|verify|验证] [用户名] - 通过 GitHub OAuth 验证并绑定当前群
/github [bind|绑定] <用户名> - 绑定GitHub用户名（OAuth模式下自动转为OAuth链接验证）
/github [unbind|解绑] - 全局解绑已绑定的GitHub用户
/github [mystatus|状态] - 查看绑定状态
/github [myhomepage|主页] - 生成自己的 GitHub 主页预览卡片（60秒冷却）
/github [help|帮助] - 显示帮助信息

管理员命令：
/github enable [owner/repo] - 开启本群验证（不填仓库为仅身份验证，填仓库为 Star 验证）
/github disable - 关闭本群验证
/github star [on [owner/repo]|off|reset] - 切换/重置本群 Star 要求
/github resend <@群友|QQ> - 为成员重发不限预期账号的 OAuth 链接（别名：reset / 重发）
/github bypass <@群友|QQ> - 手动放行成员并解除禁言（别名：unban / 放行 / 解禁）
/github adminbind <@群友|QQ> <GitHub用户名> - 管理员手动绑定成员 GitHub ID（别名：手动绑定 / 代绑）
/github sync [仓库] - 同步GitHub Star用户数据（需配置 github_token）
/github status - 查看插件状态
/github check <@群友|QQ> - 查询指定成员的绑定与验证状态（别名：查验 / 查询）
/github pending - 查看当前待验证成员
/github test-oauth - 测试 Cloudflare Worker OAuth 服务连通性
/github purge <preview|start [时长]|stop|status> - 预览/开启/停止/查看大清洗模式（别名：清洗 / 大清洗）
/github whitelist <add|remove|list> [@群友|QQ] - 管理大清洗白名单（别名：wl / 白名单）"""

        yield event.plain_result(help_msg)

    async def __aenter__(self):
        await self._ensure_github_manager()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.terminate()
