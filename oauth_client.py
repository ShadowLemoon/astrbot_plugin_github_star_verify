import base64
import hashlib
import hmac
import json
import secrets
import struct
from typing import Any
from urllib.parse import urlencode

import httpx

from astrbot.api import logger

COMPACT_TOKEN_VERSION = 2
COMPACT_TAG_LEN = 16  # 128-bit truncated HMAC-SHA256
COMPACT_NONCE_LEN = 6  # 48-bit session id (8 base64url chars)
MAX_UINT48 = (1 << 48) - 1


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(data + padding)


def create_compact_oauth_token(
    *,
    sid_bytes: bytes,
    qq_id: str,
    group_id: str,
    repo: str,
    expected_github: str,
    expires_at: int,
    require_star: bool,
    secret: str,
) -> str | None:
    """Create a compact binary v2 stateless token signed with 128-bit HMAC-SHA256.

    Binary layout:
      [1B version=2][1B flags][4B exp][6B sid_bytes][6B qq][6B gid]
      [1B expected_len][expected_utf8][1B repo_len][repo_utf8][16B hmac_tag]
    """
    if (
        len(sid_bytes) != COMPACT_NONCE_LEN
        or not str(qq_id).isdigit()
        or not str(group_id).isdigit()
    ):
        return None
    qq_int = int(qq_id)
    gid_int = int(group_id)
    if (
        qq_int <= 0
        or qq_int > MAX_UINT48
        or gid_int <= 0
        or gid_int > MAX_UINT48
        or expires_at <= 0
        or expires_at > 0xFFFFFFFF
    ):
        return None

    expected_bytes = (expected_github or "").encode("utf-8")
    repo_bytes = (repo or "").encode("utf-8")
    if len(expected_bytes) > 255 or len(repo_bytes) > 255:
        return None

    flags = 0x01 if require_star else 0x00
    body = (
        struct.pack(">BBI", COMPACT_TOKEN_VERSION, flags, int(expires_at))
        + sid_bytes
        + qq_int.to_bytes(6, "big")
        + gid_int.to_bytes(6, "big")
        + bytes([len(expected_bytes)])
        + expected_bytes
        + bytes([len(repo_bytes)])
        + repo_bytes
    )
    tag = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()[
        :COMPACT_TAG_LEN
    ]
    return _b64url_encode(body + tag)


def verify_compact_oauth_token(token: str, secret: str) -> dict[str, Any] | None:
    """Verify and decode a compact binary v2 stateless token."""
    try:
        raw = _b64url_decode(token)
    except Exception:
        return None
    min_len = 26 + COMPACT_TAG_LEN
    if len(raw) < min_len or raw[0] != COMPACT_TOKEN_VERSION:
        return None

    body = raw[:-COMPACT_TAG_LEN]
    tag = raw[-COMPACT_TAG_LEN:]
    expected_tag = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()[
        :COMPACT_TAG_LEN
    ]
    if not hmac.compare_digest(tag, expected_tag):
        return None

    try:
        flags = body[1]
        exp = struct.unpack(">I", body[2:6])[0]
        sid = _b64url_encode(body[6:12])
        qq = str(int.from_bytes(body[12:18], "big"))
        gid = str(int.from_bytes(body[18:24], "big"))
        exp_len = body[24]
        idx = 25 + exp_len
        if idx >= len(body):
            return None
        expected = body[25:idx].decode("utf-8")
        repo_len = body[idx]
        repo_start = idx + 1
        repo_end = repo_start + repo_len
        if repo_end != len(body):
            return None
        repo = body[repo_start:repo_end].decode("utf-8")
    except Exception:
        return None

    return {
        "sid": sid,
        "qq": qq,
        "gid": gid,
        "repo": repo,
        "expected": expected,
        "req_star": bool(flags & 0x01),
        "exp": exp,
    }


def create_oauth_token(payload: dict[str, Any], secret: str) -> str:
    """Create a legacy JSON HMAC-SHA256 signed token compatible with the Cloudflare Worker."""
    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    body = _b64url_encode(raw_json)
    sig = hmac.new(
        secret.encode("utf-8"),
        body.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{body}.{_b64url_encode(sig)}"


def verify_oauth_token(token: str, secret: str) -> dict[str, Any] | None:
    """Verify either a compact v2 token or a legacy JSON v1 token."""
    if "." not in token:
        return verify_compact_oauth_token(token, secret)
    parts = token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    body, sig = parts
    expected_sig = _b64url_encode(
        hmac.new(
            secret.encode("utf-8"),
            body.encode("ascii"),
            hashlib.sha256,
        ).digest()
    )
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        parsed = json.loads(_b64url_decode(body).decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


class OAuthWorkerClient:
    """Client for communicating with the Cloudflare Worker OAuth service."""

    def __init__(self, worker_url: str, oauth_secret: str):
        self.worker_url = worker_url.strip().rstrip("/")
        self.oauth_secret = oauth_secret.strip()
        self.http_client = httpx.AsyncClient(timeout=15.0)

    def is_configured(self) -> bool:
        return bool(self.worker_url and self.oauth_secret)

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.oauth_secret}",
            "Accept": "application/json",
            "User-Agent": "AstrBot-GitHub-Star-Verify",
        }

    @staticmethod
    def generate_sid() -> tuple[str, bytes]:
        """Generate a compact 48-bit session ID and its raw 6-byte form."""
        raw = secrets.token_bytes(COMPACT_NONCE_LEN)
        return _b64url_encode(raw), raw

    def build_auth_url(
        self,
        *,
        sid: str,
        qq_id: str,
        group_id: str,
        repo: str,
        expected_github: str,
        expires_at: int,
        require_star: bool = True,
        sid_bytes: bytes | None = None,
    ) -> str:
        """Build a compact stateless /a/<token> URL (0ms, zero KV writes)."""
        raw_sid = sid_bytes
        if raw_sid is None:
            try:
                decoded = _b64url_decode(sid)
                if len(decoded) == COMPACT_NONCE_LEN:
                    raw_sid = decoded
            except Exception:
                raw_sid = None

        if raw_sid is not None:
            compact = create_compact_oauth_token(
                sid_bytes=raw_sid,
                qq_id=qq_id,
                group_id=group_id,
                repo=repo,
                expected_github=expected_github,
                expires_at=expires_at,
                require_star=require_star,
                secret=self.oauth_secret,
            )
            if compact:
                return f"{self.worker_url}/a/{compact}"

        payload = {
            "sid": sid,
            "qq": str(qq_id),
            "gid": str(group_id),
            "repo": repo,
            "expected": expected_github or "",
            "req_star": bool(require_star),
            "exp": int(expires_at),
        }
        token = create_oauth_token(payload, self.oauth_secret)
        return f"{self.worker_url}/auth?{urlencode({'token': token})}"

    async def ping(self) -> tuple[bool, dict[str, Any] | str]:
        """Check connectivity, secret authentication, and Worker bindings."""
        if not self.is_configured():
            return False, "未配置 oauth_worker_url 或 oauth_secret"
        try:
            resp = await self.http_client.get(
                f"{self.worker_url}/api/ping",
                headers=self._auth_headers(),
            )
            if resp.status_code == 200:
                data = resp.json()
                return True, data
            if resp.status_code == 401:
                return (
                    False,
                    "密钥校验失败（401），请确认插件 oauth_secret 与 Worker OAUTH_SECRET 一致",
                )
            return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            return False, f"请求异常: {e}"

    async def poll_sessions(self, sids: list[str]) -> dict[str, dict[str, Any]]:
        """Batch-poll verified OAuth results for pending session IDs."""
        if not sids or not self.is_configured():
            return {}
        results: dict[str, dict[str, Any]] = {}
        # Respect Worker batch limit of 50 per call.
        for i in range(0, len(sids), 50):
            chunk = sids[i : i + 50]
            try:
                resp = await self.http_client.post(
                    f"{self.worker_url}/api/poll",
                    headers=self._auth_headers(),
                    json={"sids": chunk},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    chunk_results = data.get("results", {})
                    if isinstance(chunk_results, dict):
                        results.update(chunk_results)
                else:
                    logger.warning(
                        f"[GitHub Star Verify] 轮询 OAuth 状态失败: HTTP {resp.status_code} - {resp.text[:200]}"
                    )
            except Exception as e:
                logger.warning(f"[GitHub Star Verify] 轮询 OAuth 状态异常: {e}")
        return results

    async def ack_sessions(self, sids: list[str]) -> bool:
        """Delete consumed or invalidated session entries from Worker KV."""
        if not sids or not self.is_configured():
            return True
        all_ok = True
        for i in range(0, len(sids), 50):
            chunk = sids[i : i + 50]
            try:
                resp = await self.http_client.post(
                    f"{self.worker_url}/api/ack",
                    headers=self._auth_headers(),
                    json={"sids": chunk},
                )
                if resp.status_code != 200:
                    all_ok = False
                    logger.warning(
                        f"[GitHub Star Verify] 清理 Worker OAuth 会话失败: HTTP {resp.status_code}"
                    )
            except Exception as e:
                all_ok = False
                logger.warning(f"[GitHub Star Verify] 清理 Worker OAuth 会话异常: {e}")
        return all_ok

    async def close(self) -> None:
        if self.http_client:
            await self.http_client.aclose()
