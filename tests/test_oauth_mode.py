from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import subprocess
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def _install_astrbot_stubs() -> None:
    """Provide lightweight astrbot.api stubs so plugin tests run standalone."""
    if "astrbot.api" in sys.modules:
        return

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    api_mod.logger = logging.getLogger("astrbot_test")

    class _FilterStub:
        class EventMessageType:
            GROUP_MESSAGE = "group"

        class PermissionType:
            ADMIN = "admin"

        @staticmethod
        def event_message_type(*_args, **_kwargs):
            return lambda fn: fn

        @staticmethod
        def permission_type(*_args, **_kwargs):
            return lambda fn: fn

        @staticmethod
        def command_group(*_args, **_kwargs):
            def _decorator(fn):
                fn.command = lambda *_a, **_k: lambda sub: sub
                return fn

            return _decorator

    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.filter = _FilterStub
    event_mod.AstrMessageEvent = object

    class _StarStub:
        def __init__(self, context):
            self.context = context

    class _StarToolsStub:
        @staticmethod
        def get_data_dir(name: str = "github_star_verify") -> Path:
            return PLUGIN_DIR / ".test_data" / name

    star_mod = types.ModuleType("astrbot.api.star")
    star_mod.Context = object
    star_mod.Star = _StarStub
    star_mod.StarTools = _StarToolsStub

    mc_mod = types.ModuleType("astrbot.api.message_components")
    mc_mod.At = type("At", (), {})
    mc_mod.Image = type("Image", (), {})
    mc_mod.Plain = type("Plain", (), {})

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.api.message_components"] = mc_mod


def _load_plugin_modules():
    _install_astrbot_stubs()
    pkg_name = "github_star_verify_pkg"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(PLUGIN_DIR)]
        sys.modules[pkg_name] = pkg

    loaded = {}
    for mod_short in ("oauth_client", "github_manager", "profile_card", "main"):
        full_name = f"{pkg_name}.{mod_short}"
        if full_name not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                full_name, PLUGIN_DIR / f"{mod_short}.py"
            )
            mod = importlib.util.module_from_spec(spec)
            sys.modules[full_name] = mod
            spec.loader.exec_module(mod)
        loaded[mod_short] = sys.modules[full_name]
    return (
        loaded["oauth_client"],
        loaded["github_manager"],
        loaded["profile_card"],
        loaded["main"],
    )


oauth_client_mod, github_manager_mod, profile_card_mod, main_mod = (
    _load_plugin_modules()
)
MultiRepoGitHubStarManager = github_manager_mod.MultiRepoGitHubStarManager
GitHubStarVerifyPlugin = main_mod.GitHubStarVerifyPlugin
create_oauth_token = oauth_client_mod.create_oauth_token
verify_oauth_token = oauth_client_mod.verify_oauth_token


class FakeActionFailed(Exception):
    def __init__(self, message: str, retcode: int = 1200):
        super().__init__(message)
        self.retcode = retcode


class FakeBotAPI:
    def __init__(self, bot_role: str = "admin"):
        self.bot_role = bot_role
        self.calls: list[tuple[str, dict]] = []
        self.absent_users: set[str] = set()

    async def call_action(self, action: str, **kwargs):
        self.calls.append((action, kwargs))
        if action == "get_group_member_info":
            uid = str(kwargs.get("user_id", ""))
            if uid in self.absent_users:
                raise FakeActionFailed("member not found")
            return {
                "user_id": int(uid) if uid.isdigit() else 0,
                "role": self.bot_role,
                "nickname": f"user_{uid}",
            }
        return {}


class FakeEvent:
    def __init__(
        self,
        raw_message: dict,
        bot_api: FakeBotAPI,
        sender_id: str = "10001",
        message_str: str = "",
    ):
        self.message_obj = SimpleNamespace(raw_message=raw_message)
        self.bot = SimpleNamespace(api=bot_api)
        self._sender_id = sender_id
        self.message_str = message_str
        self._stopped = False

    def get_platform_name(self) -> str:
        return "aiocqhttp"

    def get_platform_id(self) -> str:
        return "default_aiocqhttp"

    def get_self_id(self) -> str:
        return "99999"

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_group_id(self) -> str:
        return str(self.message_obj.raw_message.get("group_id", ""))

    def stop_event(self):
        self._stopped = True


def make_plugin(
    tmp_path: Path, bot_api: FakeBotAPI, mode: str = "oauth"
) -> GitHubStarVerifyPlugin:
    platform = SimpleNamespace(
        get_client=lambda: SimpleNamespace(api=bot_api),
        meta=lambda: SimpleNamespace(name="aiocqhttp", id="default_aiocqhttp"),
    )
    context = SimpleNamespace(
        get_platform_inst=lambda pid: platform if pid == "default_aiocqhttp" else None,
        get_platform=lambda name: platform if name == "aiocqhttp" else None,
        platform_manager=SimpleNamespace(platform_insts=[platform]),
    )
    config = {
        "verification_mode": mode,
        "github_token": "" if mode == "oauth" else "ghp_dummy",
        "github_repo": "AstrBotDevs/AstrBot",
        "oauth_worker_url": "https://verify.example.com",
        "oauth_secret": "shared-secret-key",
        "oauth_poll_interval": 2,
        "verification_timeout": 300,
        "kick_delay": 60,
        "notify_join_request": False,
    }
    plugin = GitHubStarVerifyPlugin(context, config)
    plugin.github_manager = MultiRepoGitHubStarManager(
        github_token=plugin.github_token,
        default_repo=plugin.default_repo,
        group_repo_map=plugin.group_repo_map,
        db_path=tmp_path / "test_stars.db",
    )
    # Keep existing unit tests offline and deterministic; dedicated test exercises real HTTP check.
    plugin._check_github_user_exists = AsyncMock(side_effect=lambda u: ("exists", u))
    return plugin


def test_oauth_token_sign_verify_and_worker_interop():
    payload = {
        "sid": "abc-123",
        "qq": "123456",
        "gid": "987654",
        "repo": "AstrBotDevs/AstrBot",
        "expected": "OctoCat",
        "exp": 2000000000,
    }
    secret = "shared-secret-interop-key"
    token = create_oauth_token(payload, secret)
    assert verify_oauth_token(token, secret) == payload
    assert verify_oauth_token(token + "a", secret) is None
    assert verify_oauth_token(token, "wrong") is None

    # Verify byte-for-byte HMAC interoperability with the Cloudflare Worker JS code (both legacy v1 and compact v2!).
    worker_index = (PLUGIN_DIR / "oauth_worker" / "src" / "index.js").as_uri()
    js_script = (
        f"import {{ verifyToken }} from {json.dumps(worker_index)};"
        f"const res = await verifyToken({json.dumps(token)}, {json.dumps(secret)});"
        "console.log(JSON.stringify(res));"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js_script],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout.strip()) == payload

    # Compact binary v2 token interoperability & length check.
    sid, sid_bytes = oauth_client_mod.OAuthWorkerClient.generate_sid()
    compact = oauth_client_mod.create_compact_oauth_token(
        sid_bytes=sid_bytes,
        qq_id="2329362324",
        group_id="861603314",
        repo="",
        expected_github="OctoCat",
        expires_at=2000000000,
        require_star=False,
        secret=secret,
    )
    assert compact is not None
    assert len(compact) <= 70  # Dramatic reduction from ~260+ chars!
    expected_v2 = {
        "sid": sid,
        "qq": "2329362324",
        "gid": "861603314",
        "repo": "",
        "expected": "OctoCat",
        "req_star": False,
        "exp": 2000000000,
    }
    assert verify_oauth_token(compact, secret) == expected_v2
    assert (
        verify_oauth_token(
            compact[:-3] + ("A" if compact[-3] != "A" else "B") + compact[-2:], secret
        )
        is None
    )

    js_script_v2 = (
        f"import {{ verifyToken }} from {json.dumps(worker_index)};"
        f"const res = await verifyToken({json.dumps(compact)}, {json.dumps(secret)});"
        "console.log(JSON.stringify(res));"
    )
    proc_v2 = subprocess.run(
        ["node", "--input-type=module", "-e", js_script_v2],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc_v2.stdout.strip()) == expected_v2


def test_extract_github_from_join_comment(tmp_path: Path):
    plugin = make_plugin(tmp_path, FakeBotAPI())
    assert (
        plugin._extract_github_from_join_comment(
            "问题：你的GitHub用户名？\n答案：Octo-Cat1"
        )
        == "Octo-Cat1"
    )
    assert (
        plugin._extract_github_from_join_comment("答案: https://github.com/octocat/")
        == "octocat"
    )
    assert plugin._extract_github_from_join_comment("@octocat") == "octocat"
    assert plugin._extract_github_from_join_comment("octocat") == "octocat"
    assert (
        plugin._extract_github_from_join_comment("问题：填GitHub\n答案：你好世界") == ""
    )
    assert (
        plugin._extract_github_from_join_comment("https://github.com/owner/repo") == ""
    )


@pytest.mark.asyncio
async def test_oauth_join_request_mute_poll_unmute_and_bind(tmp_path: Path):
    bot_api = FakeBotAPI()
    plugin = make_plugin(tmp_path, bot_api, mode="oauth")
    await plugin.github_manager.init_database()

    plugin.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    # 1. Invalid join request is auto-rejected.
    bad_req = FakeEvent(
        {
            "post_type": "request",
            "request_type": "group",
            "sub_type": "add",
            "group_id": 123456,
            "user_id": 20001,
            "flag": "flag-bad",
            "comment": "问题：填GitHub\n答案：我不知道",
        },
        bot_api,
    )
    await plugin.handle_event(bad_req)
    assert (
        "set_group_add_request",
        {
            "flag": "flag-bad",
            "sub_type": "add",
            "approve": False,
            "reason": plugin.oauth_reject_invalid_reason,
        },
    ) in bot_api.calls

    # 2. Valid join request is recorded and auto-approved.
    good_req = FakeEvent(
        {
            "post_type": "request",
            "request_type": "group",
            "sub_type": "add",
            "group_id": 123456,
            "user_id": 20002,
            "flag": "flag-good",
            "comment": "问题：填GitHub\n答案：octocat",
        },
        bot_api,
    )
    await plugin.handle_event(good_req)
    assert (
        "set_group_add_request",
        {"flag": "flag-good", "sub_type": "add", "approve": True, "reason": ""},
    ) in bot_api.calls

    # 3. Member joins -> muted immediately + OAuth link sent with expected=octocat.
    join_evt = FakeEvent(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "group_id": 123456,
            "user_id": 20002,
        },
        bot_api,
    )
    await plugin.handle_event(join_evt)

    ban_calls = [
        c for c in bot_api.calls if c[0] == "set_group_ban" and c[1]["user_id"] == 20002
    ]
    assert len(ban_calls) == 1
    assert ban_calls[0][1]["duration"] == 43200  # 12 hours default

    msg_calls = [c for c in bot_api.calls if c[0] == "send_group_msg"]
    assert len(msg_calls) == 1
    prompt_msg = msg_calls[0][1]["message"]
    assert "https://verify.example.com/a/" in prompt_msg
    assert "octocat" in prompt_msg
    assert "12 小时" in prompt_msg

    url_line = next(
        line
        for line in prompt_msg.splitlines()
        if line.startswith("https://verify.example.com/a/")
    )
    token = url_line.rsplit("/a/", 1)[1]
    assert len(token) <= 100
    decoded = verify_oauth_token(token, "shared-secret-key")
    assert decoded is not None
    assert decoded["expected"] == "octocat"
    assert decoded["qq"] == "20002"
    # Token expiration should align with the 12-hour mute duration.
    assert decoded["exp"] >= 43000
    sid = decoded["sid"]
    assert sid in plugin.oauth_pending

    # 4. Simulate Worker returning verified result -> plugin binds, unmutes, welcomes, acks.
    session = plugin.oauth_pending[sid]
    ok = await plugin._complete_oauth_verification(
        session,
        {
            "status": "verified",
            "sid": sid,
            "qq": "20002",
            "gid": "123456",
            "repo": "AstrBotDevs/AstrBot",
            "github_login": "OctoCat",
            "github_id": "42",
        },
    )
    assert ok is True
    assert sid not in plugin.oauth_pending

    unmute_calls = [
        c for c in bot_api.calls if c[0] == "set_group_ban" and c[1]["duration"] == 0
    ]
    assert len(unmute_calls) == 1
    assert unmute_calls[0][1]["user_id"] == 20002

    assert (
        await plugin.github_manager.is_qq_bound_to_repo("20002", "AstrBotDevs/AstrBot")
        == "OctoCat"
    )
    assert (
        await plugin.github_manager.is_github_id_bound_to_repo(
            "octocat", "AstrBotDevs/AstrBot"
        )
        == "20002"
    )
    plugin.oauth_client.ack_sessions.assert_called_with([sid])

    # 5. Another QQ trying to apply with already-bound GitHub ID (different case) is rejected.
    dup_req = FakeEvent(
        {
            "post_type": "request",
            "request_type": "group",
            "sub_type": "add",
            "group_id": 123456,
            "user_id": 20003,
            "flag": "flag-dup",
            "comment": "OCTOCAT",
        },
        bot_api,
    )
    await plugin.handle_event(dup_req)
    assert (
        "set_group_add_request",
        {
            "flag": "flag-dup",
            "sub_type": "add",
            "approve": False,
            "reason": plugin.oauth_reject_bound_reason,
        },
    ) in bot_api.calls

    await plugin.terminate()


@pytest.mark.asyncio
async def test_invited_user_without_join_request_has_empty_expected(tmp_path: Path):
    bot_api = FakeBotAPI()
    plugin = make_plugin(tmp_path, bot_api, mode="oauth")
    await plugin.github_manager.init_database()
    plugin.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    join_evt = FakeEvent(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "group_id": 123456,
            "user_id": 30001,
        },
        bot_api,
    )
    await plugin.handle_event(join_evt)
    assert len(plugin.oauth_pending) == 1
    session = next(iter(plugin.oauth_pending.values()))
    assert session.expected_github_id == ""

    active = await plugin.github_manager.get_active_oauth_sessions()
    assert len(active) == 1
    assert active[0]["sid"] == session.sid

    await plugin.terminate()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_oauth_conflict_already_bound_keeps_user_muted(tmp_path: Path):
    bot_api = FakeBotAPI()
    plugin = make_plugin(tmp_path, bot_api, mode="oauth")
    await plugin.github_manager.init_database()
    plugin.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    # Pre-bind OctoCat to QQ 11111.
    ok, _ = await plugin.github_manager.bind_verified_github_qq_to_repo(
        "OctoCat", "11111", "AstrBotDevs/AstrBot"
    )
    assert ok is True

    # Invited user 30002 joins without join request and tries to verify with octocat.
    join_evt = FakeEvent(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "group_id": 123456,
            "user_id": 30002,
        },
        bot_api,
    )
    await plugin.handle_event(join_evt)
    session = next(iter(plugin.oauth_pending.values()))

    verified = await plugin._complete_oauth_verification(
        session,
        {
            "status": "verified",
            "sid": session.sid,
            "qq": "30002",
            "gid": "123456",
            "repo": "AstrBotDevs/AstrBot",
            "github_login": "octocat",
            "github_id": "42",
        },
    )
    assert verified is False
    # Must NOT unmute 30002!
    unmute_calls = [
        c for c in bot_api.calls if c[0] == "set_group_ban" and c[1]["duration"] == 0
    ]
    assert unmute_calls == []
    assert session.sid in plugin.oauth_pending
    plugin.oauth_client.ack_sessions.assert_called_with([session.sid])

    await plugin.terminate()


@pytest.mark.asyncio
async def test_per_group_require_star_setting_and_oauth_token(tmp_path: Path):
    bot_api = FakeBotAPI()
    plugin = make_plugin(tmp_path, bot_api, mode="oauth")
    plugin.no_star_required_groups = {"777777"}
    await plugin.github_manager.init_database()
    plugin.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    # Default group requires Star; group in WebUI no_star_required_groups does not.
    assert await plugin.is_star_required_for_group("123456") == (True, "默认仓库配置")
    assert await plugin.is_star_required_for_group("777777") == (
        False,
        "兼容配置（免 Star 群列表）",
    )

    # In-group SQLite override takes precedence over both WebUI list and global default.
    await plugin.github_manager.set_group_require_star("123456", False)
    assert await plugin.is_star_required_for_group("123456") == (False, "群内命令设置")

    # Member joins group 123456 -> receives no-star prompt and token with req_star=False and repo="".
    join_evt = FakeEvent(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "group_id": 123456,
            "user_id": 40001,
        },
        bot_api,
    )
    await plugin.handle_event(join_evt)

    msg_calls = [c for c in bot_api.calls if c[0] == "send_group_msg"]
    assert len(msg_calls) == 1
    prompt_msg = msg_calls[0][1]["message"]
    assert "Star" not in prompt_msg
    url_line = next(
        line
        for line in prompt_msg.splitlines()
        if line.startswith("https://verify.example.com/a/")
    )
    token = url_line.rsplit("/a/", 1)[1]
    decoded = verify_oauth_token(token, "shared-secret-key")
    assert decoded is not None
    assert decoded["req_star"] is False
    assert decoded["repo"] == ""

    # Reset restores global default.
    await plugin.github_manager.reset_group_require_star("123456")
    assert await plugin.is_star_required_for_group("123456") == (True, "默认仓库配置")

    await plugin.terminate()


@pytest.mark.asyncio
async def test_reject_repo_or_owner_name_in_join_request_and_admin_resend_bypass(
    tmp_path: Path,
):
    bot_api = FakeBotAPI()
    plugin = make_plugin(tmp_path, bot_api, mode="oauth")
    await plugin.github_manager.init_database()
    plugin.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    # Submitting repo name ("AstrBot") or org name ("AstrBotDevs") is auto-rejected.
    for idx, wrong_answer in enumerate(["AstrBot", "astrbotdevs"], start=1):
        req = FakeEvent(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "add",
                "group_id": 123456,
                "user_id": 50000 + idx,
                "flag": f"flag-repo-{idx}",
                "comment": f"问题：填GitHub\n答案：{wrong_answer}",
            },
            bot_api,
        )
        await plugin.handle_event(req)
        assert (
            "set_group_add_request",
            {
                "flag": f"flag-repo-{idx}",
                "sub_type": "add",
                "approve": False,
                "reason": "请填写你本人的 GitHub 用户名，不要填写仓库名或组织名",
            },
        ) in bot_api.calls

    # Simulate a member stuck with a wrong expected_github_id, then admin calls resend & bypass.
    await plugin.github_manager.save_join_request("123456", "50010", "wrongid")
    join_evt = FakeEvent(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "group_id": 123456,
            "user_id": 50010,
        },
        bot_api,
    )
    await plugin.handle_event(join_evt)
    old_sid = plugin.oauth_user_sid[("123456", "50010")]
    assert plugin.oauth_pending[old_sid].expected_github_id == "wrongid"

    # Admin runs /github resend 50010 -> replaces session with expected_github_id == "".
    admin_evt = FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 123456,
            "message": [],
        },
        bot_api,
        sender_id="88888",
    )
    admin_evt.plain_result = lambda s: s
    async for _ in plugin.resend_oauth_command(admin_evt, "50010"):
        pass

    new_sid = plugin.oauth_user_sid[("123456", "50010")]
    assert new_sid != old_sid
    assert old_sid not in plugin.oauth_pending
    assert plugin.oauth_pending[new_sid].expected_github_id == ""

    # Admin runs /github bypass 50010 -> clears pending session and unmutes.
    replies = [r async for r in plugin.bypass_verify_command(admin_evt, "50010")]
    assert any("50010" in r for r in replies)
    assert ("123456", "50010") not in plugin.oauth_user_sid
    assert any(
        c[0] == "set_group_ban" and c[1]["user_id"] == 50010 and c[1]["duration"] == 0
        for c in bot_api.calls
    )

    await plugin.terminate()


@pytest.mark.asyncio
async def test_join_request_group_notice_screenshot_and_anti_spam(
    tmp_path: Path, monkeypatch
):
    bot_api = FakeBotAPI()
    plugin = make_plugin(tmp_path, bot_api, mode="oauth")
    plugin.notify_join_request = True
    plugin.notify_join_request_screenshot = True
    plugin.notify_join_request_cooldown = 300
    await plugin.github_manager.init_database()
    plugin.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    fake_preview = AsyncMock(
        return_value=(b"\xff\xd8\xff\xe0fake-jpeg", {"exists": True})
    )
    monkeypatch.setattr(main_mod, "render_profile_preview", fake_preview)

    # 1. First invalid join request -> 1 text-only group notice.
    bad_req1 = FakeEvent(
        {
            "post_type": "request",
            "request_type": "group",
            "sub_type": "add",
            "group_id": 123456,
            "user_id": 60001,
            "flag": "f1",
            "comment": "问题：填GitHub\n答案：AstrBot",
        },
        bot_api,
    )
    await plugin.handle_event(bad_req1)
    await asyncio.gather(*list(plugin._bg_tasks))

    group_msgs = [c[1]["message"] for c in bot_api.calls if c[0] == "send_group_msg"]
    assert len(group_msgs) == 1
    assert isinstance(group_msgs[0], str)
    assert "【入群申请】" in group_msgs[0]
    assert "60001" in group_msgs[0]
    assert fake_preview.call_count == 0

    # 2. Repeated invalid join requests from the same user within cooldown -> suppressed!
    for idx in range(3):
        bad_req_repeat = FakeEvent(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "add",
                "group_id": 123456,
                "user_id": 60001,
                "flag": f"f-dup-{idx}",
                "comment": "你好",
            },
            bot_api,
        )
        await plugin.handle_event(bad_req_repeat)
    await asyncio.gather(*list(plugin._bg_tasks))

    group_msgs = [c[1]["message"] for c in bot_api.calls if c[0] == "send_group_msg"]
    assert len(group_msgs) == 1  # No spam!

    # 3. Same user fixes their submission to a valid GitHub ID -> 1 upgrade notice WITH screenshot!
    good_req = FakeEvent(
        {
            "post_type": "request",
            "request_type": "group",
            "sub_type": "add",
            "group_id": 123456,
            "user_id": 60001,
            "flag": "f-good",
            "comment": "问题：填GitHub\n答案：octocat",
        },
        bot_api,
    )
    await plugin.handle_event(good_req)
    await asyncio.gather(*list(plugin._bg_tasks))

    group_msgs = [c[1]["message"] for c in bot_api.calls if c[0] == "send_group_msg"]
    assert len(group_msgs) == 2
    assert isinstance(group_msgs[1], list)
    assert group_msgs[1][0]["type"] == "text"
    assert "octocat" in group_msgs[1][0]["data"]["text"]
    assert group_msgs[1][1]["type"] == "image"
    assert group_msgs[1][1]["data"]["file"].startswith("base64://")
    assert fake_preview.call_count == 1

    # 4. Another repeated valid request within cooldown -> suppressed (no spam)!
    good_req2 = FakeEvent(
        {
            "post_type": "request",
            "request_type": "group",
            "sub_type": "add",
            "group_id": 123456,
            "user_id": 60001,
            "flag": "f-good-2",
            "comment": "octocat",
        },
        bot_api,
    )
    await plugin.handle_event(good_req2)
    await asyncio.gather(*list(plugin._bg_tasks))

    group_msgs = [c[1]["message"] for c in bot_api.calls if c[0] == "send_group_msg"]
    assert len(group_msgs) == 2  # Still no spam!

    await plugin.terminate()


def test_trim_excess_margin_crops_bottom_and_right_whitespace():
    from io import BytesIO

    from PIL import Image, ImageDraw

    # Simulate a 1280x720 viewport with a 740x340 card at (16, 16) and large blank bottom/right area.
    canvas = Image.new("RGB", (1280, 720), (246, 248, 250))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([16, 16, 755, 355], fill=(255, 255, 255), outline=(208, 215, 222))
    draw.rectangle([16, 16, 755, 56], fill=(36, 41, 47))
    buf = BytesIO()
    canvas.save(buf, format="JPEG", quality=85)

    trimmed_bytes = profile_card_mod._trim_excess_margin(buf.getvalue(), padding=16)
    with Image.open(BytesIO(trimmed_bytes)) as trimmed:
        w, h = trimmed.size
        assert 760 <= w <= 785
        assert 360 <= h <= 385


@pytest.mark.asyncio
async def test_left_group_member_handled_by_decrease_resend_pending_and_callback(
    tmp_path: Path,
):
    bot_api = FakeBotAPI()
    plugin = make_plugin(tmp_path, bot_api, mode="oauth")
    await plugin.github_manager.init_database()
    plugin.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    # 1. User 70001 joins, then leaves via group_decrease -> cleaned from memory & SQLite.
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": 123456,
                "user_id": 70001,
            },
            bot_api,
        )
    )
    assert ("123456", "70001") in plugin.oauth_user_sid
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "notice",
                "notice_type": "group_decrease",
                "group_id": 123456,
                "user_id": 70001,
            },
            bot_api,
        )
    )
    assert ("123456", "70001") not in plugin.oauth_user_sid
    assert await plugin.github_manager.get_active_oauth_sessions() == []

    # 2. User 70002 joins and leaves WITHOUT group_decrease (missed event), then admin runs /github resend.
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": 123456,
                "user_id": 70002,
            },
            bot_api,
        )
    )
    bot_api.absent_users.add("70002")

    admin_evt = FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 123456,
            "message": [],
        },
        bot_api,
        sender_id="88888",
    )
    admin_evt.plain_result = lambda s: s
    send_count_before = sum(1 for c in bot_api.calls if c[0] == "send_group_msg")
    replies = [r async for r in plugin.resend_oauth_command(admin_evt, "70002")]
    assert any("已不在本群" in r for r in replies)
    assert ("123456", "70002") not in plugin.oauth_user_sid
    assert (
        sum(1 for c in bot_api.calls if c[0] == "send_group_msg") == send_count_before
    )

    # 3. User 70003 joins and leaves silently -> /github pending auto-prunes ghost session.
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": 123456,
                "user_id": 70003,
            },
            bot_api,
        )
    )
    bot_api.absent_users.add("70003")
    pending_replies = [r async for r in plugin.pending_command(admin_evt)]
    assert any("已自动清理 1 条" in r for r in pending_replies)
    assert ("123456", "70003") not in plugin.oauth_user_sid

    # 4. User 70004 joins, leaves silently, then completes OAuth late -> ignored, not bound.
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": 123456,
                "user_id": 70004,
            },
            bot_api,
        )
    )
    sid4 = plugin.oauth_user_sid[("123456", "70004")]
    session4 = plugin.oauth_pending[sid4]
    bot_api.absent_users.add("70004")
    ok = await plugin._complete_oauth_verification(
        session4,
        {
            "status": "verified",
            "sid": sid4,
            "qq": "70004",
            "gid": "123456",
            "repo": "AstrBotDevs/AstrBot",
            "github_login": "ghostuser",
            "github_id": "999",
        },
    )
    assert ok is False
    assert ("123456", "70004") not in plugin.oauth_user_sid
    assert (
        await plugin.github_manager.is_qq_bound_to_repo("70004", "AstrBotDevs/AstrBot")
        is None
    )

    await plugin.terminate()


@pytest.mark.asyncio
async def test_template_list_group_rules_and_no_repo_identity_flow(tmp_path: Path):
    bot_api = FakeBotAPI()
    platform = SimpleNamespace(
        get_client=lambda: SimpleNamespace(api=bot_api),
        meta=lambda: SimpleNamespace(name="aiocqhttp", id="default_aiocqhttp"),
    )
    context = SimpleNamespace(
        get_platform_inst=lambda pid: platform if pid == "default_aiocqhttp" else None,
        get_platform=lambda name: platform if name == "aiocqhttp" else None,
        platform_manager=SimpleNamespace(platform_insts=[platform]),
    )
    config = {
        "verification_mode": "oauth",
        "github_repo": "",
        "group_rules": [
            {"__template_key": "identity_only", "group_id": "888001"},
            {
                "__template_key": "star_verify",
                "group_id": "888002",
                "repo": "AstrBotDevs/AstrBot",
            },
        ],
        "oauth_worker_url": "https://verify.example.com",
        "oauth_secret": "shared-secret-key",
        "notify_join_request": False,
    }
    plugin = GitHubStarVerifyPlugin(context, config)
    plugin.github_manager = MultiRepoGitHubStarManager(
        github_token="",
        default_repo="",
        group_repo_map=plugin._all_sync_repo_map,
        db_path=tmp_path / "rules.db",
    )
    await plugin.github_manager.init_database()
    plugin.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    # Unconfigured group is disabled when github_repo is empty.
    unconfigured = await plugin.get_group_policy("999999")
    assert unconfigured.enabled is False

    # Star verify group policy.
    star_pol = await plugin.get_group_policy("888002")
    assert star_pol.enabled is True
    assert star_pol.require_star is True
    assert star_pol.repo == "AstrBotDevs/AstrBot"

    # Identity-only group policy has empty repo and group-scoped binding key.
    id_pol = await plugin.get_group_policy("888001")
    assert id_pol.enabled is True
    assert id_pol.require_star is False
    assert id_pol.repo == ""
    assert id_pol.binding_scope == "group:888001"

    # Join & verify in identity-only group -> sends compact /a/<token> URL, binds under group:888001 and unmutes!
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": 888001,
                "user_id": 81001,
            },
            bot_api,
        )
    )
    join_msgs = [c[1]["message"] for c in bot_api.calls if c[0] == "send_group_msg"]
    assert any("https://verify.example.com/a/" in str(m) for m in join_msgs)
    sid = plugin.oauth_user_sid[("888001", "81001")]
    session = plugin.oauth_pending[sid]
    assert session.repo == ""
    ok = await plugin._complete_oauth_verification(
        session,
        {
            "status": "verified",
            "sid": sid,
            "qq": "81001",
            "gid": "888001",
            "repo": "",
            "github_login": "NoRepoUser",
            "github_id": "505",
        },
    )
    assert ok is True
    assert (
        await plugin.github_manager.is_qq_bound_to_repo("81001", "group:888001")
        == "NoRepoUser"
    )

    # Admin /github enable & /github disable on unconfigured group 999999.
    admin_evt = FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 999999,
            "message": [],
        },
        bot_api,
        sender_id="88888",
    )
    admin_evt.plain_result = lambda s: s
    en_replies = [r async for r in plugin.enable_group_command(admin_evt, "")]
    assert any("身份验证" in r for r in en_replies)
    assert (await plugin.get_group_policy("999999")).enabled is True
    assert (await plugin.get_group_policy("999999")).repo == ""

    dis_replies = [r async for r in plugin.disable_group_command(admin_evt)]
    assert any("已关闭" in r for r in dis_replies)
    assert (await plugin.get_group_policy("999999")).enabled is False

    await plugin.terminate()


@pytest.mark.asyncio
async def test_global_one_to_one_qq_github_across_groups(tmp_path: Path):
    bot_api = FakeBotAPI()
    platform = SimpleNamespace(
        get_client=lambda: SimpleNamespace(api=bot_api),
        meta=lambda: SimpleNamespace(name="aiocqhttp", id="default_aiocqhttp"),
    )
    context = SimpleNamespace(
        get_platform_inst=lambda pid: platform if pid == "default_aiocqhttp" else None,
        get_platform=lambda name: platform if name == "aiocqhttp" else None,
        platform_manager=SimpleNamespace(platform_insts=[platform]),
    )
    config = {
        "verification_mode": "oauth",
        "github_repo": "",
        "group_rules": [
            {"__template_key": "star_verify", "group_id": "1001", "repo": "org/repoA"},
            {"__template_key": "star_verify", "group_id": "1002", "repo": "org/repoB"},
            {"__template_key": "identity_only", "group_id": "1003"},
        ],
        "oauth_worker_url": "https://verify.example.com",
        "oauth_secret": "shared-secret-key",
        "notify_join_request": False,
    }
    plugin = GitHubStarVerifyPlugin(context, config)
    plugin.github_manager = MultiRepoGitHubStarManager(
        github_token="",
        default_repo="",
        group_repo_map=plugin._all_sync_repo_map,
        db_path=tmp_path / "global_1to1.db",
    )
    await plugin.github_manager.init_database()
    plugin.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    # QQ 90001 binds Alice in Group A (org/repoA).
    ok, _ = await plugin.github_manager.bind_verified_github_qq_to_repo(
        "Alice", "90001", "org/repoA"
    )
    assert ok is True

    # 1. QQ 90001 applies to Group B (org/repoB) with a DIFFERENT GitHub ID "Bob" -> AUTO-REJECT!
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "add",
                "group_id": 1002,
                "user_id": 90001,
                "flag": "flag-mismatch-b",
                "comment": "Bob",
            },
            bot_api,
        )
    )
    assert any(
        c[0] == "set_group_add_request"
        and c[1]["flag"] == "flag-mismatch-b"
        and c[1]["approve"] is False
        and "Alice" in c[1]["reason"]
        for c in bot_api.calls
    )

    # 2. Another QQ 90002 tries to apply to Group B with "alice" (bound to 90001 in Group A) -> AUTO-REJECT!
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "add",
                "group_id": 1002,
                "user_id": 90002,
                "flag": "flag-stolen-gh",
                "comment": "alice",
            },
            bot_api,
        )
    )
    assert any(
        c[0] == "set_group_add_request"
        and c[1]["flag"] == "flag-stolen-gh"
        and c[1]["approve"] is False
        for c in bot_api.calls
    )

    # 3. QQ 90001 applies to Group B with matching "alice" -> AUTO-APPROVE!
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "add",
                "group_id": 1002,
                "user_id": 90001,
                "flag": "flag-match-b",
                "comment": "alice",
            },
            bot_api,
        )
    )
    assert any(
        c[0] == "set_group_add_request"
        and c[1]["flag"] == "flag-match-b"
        and c[1]["approve"] is True
        for c in bot_api.calls
    )

    # 4. QQ 90001 joins identity-only Group C (1003) -> already verified globally, passes without mute!
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": 1003,
                "user_id": 90001,
            },
            bot_api,
        )
    )
    assert not any(
        c[0] == "set_group_ban" and c[1]["group_id"] == 1003 for c in bot_api.calls
    )
    assert (
        await plugin.github_manager.is_qq_bound_to_repo("90001", "group:1003")
        == "Alice"
    )

    # 5. DB-level enforcement rejects binding QQ 90001 to Bob in org/repoB directly as well.
    ok_bad, reason = await plugin.github_manager.bind_verified_github_qq_to_repo(
        "Bob", "90001", "org/repoB"
    )
    assert ok_bad is False
    assert reason == "already_bound_qq"

    # 6. Very long bound GitHub username (39 chars, GitHub max) -> reject reason stays <= 30 chars.
    long_gh = "a" * 39
    ok_long, _ = await plugin.github_manager.bind_verified_github_qq_to_repo(
        long_gh, "90099", "org/repoA"
    )
    assert ok_long is True
    await plugin.handle_event(
        FakeEvent(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "add",
                "group_id": 1002,
                "user_id": 90099,
                "flag": "flag-long-gh",
                "comment": "someoneelse",
            },
            bot_api,
        )
    )
    long_reject_calls = [
        c[1]
        for c in bot_api.calls
        if c[0] == "set_group_add_request" and c[1]["flag"] == "flag-long-gh"
    ]
    assert len(long_reject_calls) == 1
    assert long_reject_calls[0]["approve"] is False
    assert len(long_reject_calls[0]["reason"]) <= 30
    assert long_reject_calls[0]["reason"].endswith("…")

    await plugin.terminate()


@pytest.mark.asyncio
async def test_user_bindings_migration_and_db_constraints(tmp_path: Path):
    import sqlite3

    db_path = tmp_path / "legacy.db"
    # Build a pre-migration legacy database with only github_stars (including a synthetic group:* row).
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE github_stars (
                github_id TEXT NOT NULL,
                repo TEXT NOT NULL,
                qq_id TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (github_id, repo)
            )
            """
        )
        conn.executemany(
            "INSERT INTO github_stars VALUES (?, ?, ?, ?, ?)",
            [
                ("AliceDev", "org/repoA", "10001", 100, 200),
                ("AliceDev", "org/repoB", "10001", 150, 250),
                ("BobDev", "org/repoA", "10002", 110, 210),
                ("UnboundStar", "org/repoA", None, 120, 220),
                ("IdentityOnlyLegacy", "group:99999", "10003", 130, 230),
            ],
        )
        conn.commit()

    mgr = MultiRepoGitHubStarManager(
        github_token="",
        default_repo="org/repoA",
        group_repo_map={"1002": "org/repoB"},
        db_path=db_path,
    )
    await mgr.init_database()

    # 1. All 3 bound users migrated to user_bindings; synthetic group:* row deleted from github_stars.
    assert await mgr.get_total_bound_count() == 3
    assert await mgr.get_github_id_for_qq("10001") == "AliceDev"
    assert await mgr.get_qq_for_github_id("alicedev") == "10001"
    assert await mgr.get_github_id_for_qq("10003") == "IdentityOnlyLegacy"
    assert (await mgr.get_binding_info_for_qq("10001"))["verified_via"] == "legacy"
    assert await mgr.get_qq_bound_repos("10001") == ["org/repoA", "org/repoB"]
    assert await mgr.get_bound_count_for_repo("org/repoA") == 2

    with sqlite3.connect(db_path) as conn:
        synthetic_rows = conn.execute(
            "SELECT COUNT(*) FROM github_stars WHERE repo LIKE 'group:%'"
        ).fetchone()[0]
        assert synthetic_rows == 0

    # 2. Upgrading 10001 via OAuth sets verified_via='oauth'; re-running init_database preserves it.
    ok, _ = await mgr.bind_verified_github_qq_to_repo(
        "AliceDev", "10001", "org/repoA", verified_via="oauth"
    )
    assert ok is True
    await mgr.init_database()
    assert (await mgr.get_binding_info_for_qq("10001"))["verified_via"] == "oauth"

    # 3. Unbinding clears user_bindings and legacy github_stars.qq_id; restart never resurrects it.
    unbound = await mgr.unbind_qq_globally("10002")
    assert unbound == "BobDev"
    await mgr.init_database()
    assert await mgr.get_github_id_for_qq("10002") is None
    assert await mgr.get_qq_for_github_id("bobdev") is None

    # 4. Identity-only binding writes ONLY to user_bindings and inserts 0 rows into github_stars.
    with sqlite3.connect(db_path) as conn:
        stars_before = conn.execute("SELECT COUNT(*) FROM github_stars").fetchone()[0]
    ok_id, _ = await mgr.bind_verified_github_qq_to_repo(
        "PureIdentityUser", "10004", "", verified_via="oauth"
    )
    assert ok_id is True
    with sqlite3.connect(db_path) as conn:
        stars_after = conn.execute("SELECT COUNT(*) FROM github_stars").fetchone()[0]
    assert stars_after == stars_before
    assert await mgr.is_qq_bound_to_repo("10004", "group:55555") == "PureIdentityUser"
    assert await mgr.is_qq_bound_to_repo("10004", "org/repoA") is None

    # 5. Raw SQL engine-level PRIMARY KEY and UNIQUE constraints enforce 1-to-1 even outside Python helpers.
    with sqlite3.connect(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO user_bindings VALUES (?, ?, ?, ?, ?, ?)",
                ("10001", "OtherGH", "othergh", "oauth", 300, 300),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO user_bindings VALUES (?, ?, ?, ?, ?, ?)",
                ("99999", "ALICEDEV", "alicedev", "oauth", 300, 300),
            )

    await mgr.close()


@pytest.mark.asyncio
async def test_join_request_rejects_nonexistent_and_org_github_accounts(tmp_path: Path):
    import httpx

    bot_api = FakeBotAPI()
    plugin = make_plugin(tmp_path, bot_api, mode="oauth")
    plugin._check_github_user_exists = (
        GitHubStarVerifyPlugin._check_github_user_exists.__get__(
            plugin, GitHubStarVerifyPlugin
        )
    )

    api_responses = {
        "no-such-user-404": httpx.Response(404),
        "some-org-acct": httpx.Response(
            200, json={"login": "Some-Org-Acct", "type": "Organization"}
        ),
        "realuser": httpx.Response(200, json={"login": "RealUser", "type": "User"}),
        "rl-missing": httpx.Response(403),
        "rl-exists": httpx.Response(403),
    }
    head_status = {"rl-missing": 404, "rl-exists": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        slug = request.url.path.rsplit("/", 1)[-1]
        if request.method == "HEAD" and request.url.host == "github.com":
            return httpx.Response(head_status.get(slug, 503))
        return api_responses.get(slug, httpx.Response(503))

    await plugin.github_manager.http_client.aclose()
    plugin.github_manager.http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    await plugin.github_manager.init_database()

    async def submit(user_id: int, flag: str, comment: str) -> dict:
        await plugin.handle_event(
            FakeEvent(
                {
                    "post_type": "request",
                    "request_type": "group",
                    "sub_type": "add",
                    "group_id": 123456,
                    "user_id": user_id,
                    "flag": flag,
                    "comment": comment,
                },
                bot_api,
            )
        )
        return next(
            c[1]
            for c in bot_api.calls
            if c[0] == "set_group_add_request" and c[1]["flag"] == flag
        )

    res_404 = await submit(91001, "flag-404", "no-such-user-404")
    assert res_404["approve"] is False and "不存在" in res_404["reason"]
    assert await plugin.github_manager.consume_join_request("123456", "91001") is None

    res_org = await submit(91002, "flag-org", "some-org-acct")
    assert res_org["approve"] is False and "组织" in res_org["reason"]

    assert (await submit(91003, "flag-rl-404", "rl-missing"))["approve"] is False
    assert (await submit(91004, "flag-rl-ok", "rl-exists"))["approve"] is True

    assert (await submit(91005, "flag-real", "realuser"))["approve"] is True
    assert (
        await plugin.github_manager.consume_join_request("123456", "91005")
        == "RealUser"
    )

    await plugin.terminate()


@pytest.mark.asyncio
async def test_oauth_pending_survives_plugin_reload(tmp_path: Path):
    """Pending OAuth sessions must survive terminate() + fresh initialize() reload."""
    bot_api = FakeBotAPI()
    plugin1 = make_plugin(tmp_path, bot_api, mode="oauth")
    plugin1.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin1.oauth_client.ack_sessions = AsyncMock(return_value=True)
    await plugin1.github_manager.init_database()
    await plugin1.initialize()

    # User joins group -> muted and pending OAuth session persisted.
    await plugin1.handle_event(
        FakeEvent(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": 123456,
                "user_id": 92001,
            },
            bot_api,
        )
    )
    assert len(plugin1.oauth_pending) == 1
    sid = next(iter(plugin1.oauth_pending.keys()))

    # Simulate plugin reload: terminate old instance.
    await plugin1.terminate()

    # Regression check: cancelled timeout task must NOT delete oauth_sessions from SQLite!
    persisted = await plugin1.github_manager.get_all_oauth_sessions()
    assert len(persisted) == 1
    assert persisted[0]["sid"] == sid

    # Fresh plugin instance loads the same SQLite DB and initializes.
    plugin2 = make_plugin(tmp_path, bot_api, mode="oauth")
    plugin2.oauth_client.poll_sessions = AsyncMock(return_value={})
    plugin2.oauth_client.ack_sessions = AsyncMock(return_value=True)
    await plugin2.initialize()

    assert sid in plugin2.oauth_pending
    assert plugin2.oauth_user_sid[("123456", "92001")] == sid
    assert sid in plugin2.oauth_timeout_tasks
    assert plugin2.oauth_poll_task is not None and not plugin2.oauth_poll_task.done()

    # /github pending reports the restored session.
    admin_evt = FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 123456,
            "user_id": 10001,
        },
        bot_api,
    )
    admin_evt.plain_result = lambda msg: msg
    replies = [r async for r in plugin2.pending_command(admin_evt)]
    assert any("92001" in r for r in replies)

    # Worker returns verified result after reload -> completes binding & unmutes.
    session = plugin2.oauth_pending[sid]
    ok = await plugin2._complete_oauth_verification(
        session,
        {
            "sid": sid,
            "qq": "92001",
            "gid": "123456",
            "repo": "AstrBotDevs/AstrBot",
            "github_login": "reload-survivor",
        },
    )
    assert ok is True
    assert sid not in plugin2.oauth_pending
    assert await plugin2.github_manager.get_all_oauth_sessions() == []
    assert (
        await plugin2.github_manager.get_github_id_for_qq("92001") == "reload-survivor"
    )
    assert any(
        a == "set_group_ban" and p["user_id"] == 92001 and p["duration"] == 0
        for a, p in bot_api.calls
    )

    await plugin2.terminate()


@pytest.mark.asyncio
async def test_oauth_expired_during_downtime_polls_then_completes_or_kicks(
    tmp_path: Path,
):
    """Sessions expiring while offline should still poll Worker once before kicking."""
    bot_api = FakeBotAPI()
    plugin = make_plugin(tmp_path, bot_api, mode="oauth")
    plugin._bot_wait_retries = 0
    await plugin.github_manager.init_database()

    past_exp = int(time.time()) - 30
    # User 93001 actually completed OAuth before/during downtime.
    await plugin.github_manager.save_oauth_session(
        sid="sid-verified-offline",
        qq_id="93001",
        group_id="123456",
        repo="AstrBotDevs/AstrBot",
        expected_github_id="",
        nickname="VerifiedOffline",
        platform_id="default_aiocqhttp",
        is_join_verify=True,
        expires_at=past_exp,
    )
    # User 93002 never verified and expired during downtime.
    await plugin.github_manager.save_oauth_session(
        sid="sid-expired-offline",
        qq_id="93002",
        group_id="123456",
        repo="AstrBotDevs/AstrBot",
        expected_github_id="",
        nickname="ExpiredOffline",
        platform_id="default_aiocqhttp",
        is_join_verify=True,
        expires_at=past_exp,
    )

    async def fake_poll(sids: list[str]) -> dict:
        if "sid-verified-offline" in sids:
            return {
                "sid-verified-offline": {
                    "sid": "sid-verified-offline",
                    "qq": "93001",
                    "gid": "123456",
                    "repo": "AstrBotDevs/AstrBot",
                    "github_login": "verified-while-down",
                }
            }
        return {}

    plugin.oauth_client.poll_sessions = AsyncMock(side_effect=fake_poll)
    plugin.oauth_client.ack_sessions = AsyncMock(return_value=True)

    await plugin.initialize()
    # Let the restored already-expired timeout tasks run to completion.
    tasks = list(plugin.oauth_timeout_tasks.values())
    assert len(tasks) == 2
    await asyncio.gather(*tasks)

    # 93001 was verified & unmuted (NOT kicked, NOT self-cancelled).
    assert (
        await plugin.github_manager.get_github_id_for_qq("93001")
        == "verified-while-down"
    )
    assert any(
        a == "set_group_ban" and p["user_id"] == 93001 and p["duration"] == 0
        for a, p in bot_api.calls
    )
    assert not any(
        a == "set_group_kick" and p["user_id"] == 93001 for a, p in bot_api.calls
    )

    # 93002 was kicked directly and DB row cleaned up.
    assert any(
        a == "set_group_kick" and p["user_id"] == 93002 for a, p in bot_api.calls
    )
    assert await plugin.github_manager.get_all_oauth_sessions() == []

    await plugin.terminate()


@pytest.mark.asyncio
async def test_at_mode_pending_survives_plugin_reload(tmp_path: Path):
    """Legacy @-mode pending state should also persist across plugin reload."""
    bot_api = FakeBotAPI()
    plugin1 = make_plugin(tmp_path, bot_api, mode="at")
    await plugin1.github_manager.init_database()
    await plugin1.initialize()

    await plugin1.handle_event(
        FakeEvent(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": 123456,
                "user_id": 94001,
            },
            bot_api,
        )
    )
    assert plugin1.pending.get("94001") == "123456"
    assert len(await plugin1.github_manager.get_at_pending()) == 1

    await plugin1.terminate()
    # Must still be in SQLite after terminate().
    assert len(await plugin1.github_manager.get_at_pending()) == 1

    plugin2 = make_plugin(tmp_path, bot_api, mode="at")
    await plugin2.initialize()
    assert plugin2.pending.get("94001") == "123456"
    assert "94001" in plugin2.timeout_tasks

    # User completes @-mode verification after reload.
    await plugin2.github_manager.record_stargazer("at-survivor", "AstrBotDevs/AstrBot")
    verify_evt = FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 123456,
            "user_id": 94001,
            "message": [
                {"type": "at", "data": {"qq": "99999"}},
                {"type": "text", "data": {"text": " at-survivor"}},
            ],
        },
        bot_api,
        sender_id="94001",
        message_str="at-survivor",
    )
    await plugin2.handle_event(verify_evt)

    assert "94001" not in plugin2.pending
    assert await plugin2.github_manager.get_at_pending() == []
    assert await plugin2.github_manager.get_github_id_for_qq("94001") == "at-survivor"

    await plugin2.terminate()
