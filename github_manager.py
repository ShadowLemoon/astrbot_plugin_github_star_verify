import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Any

import aiosqlite
import httpx

from astrbot.api import logger
from astrbot.api.star import StarTools

# Default SQLite database path inside plugin data directory.
DB_PATH: Path = StarTools.get_data_dir("github_star_verify") / "github_stars.db"


def _is_real_repo(repo: str) -> bool:
    """Return True if repo is a real 'owner/repo' string (not empty or synthetic 'group:*')."""
    r = (repo or "").strip()
    return bool(r) and not r.startswith("group:") and "/" in r


async def init_database(db_path: Path | None = None):
    """Initialize SQLite tables for stars, join requests, and OAuth sessions."""
    target_db = Path(db_path) if db_path is not None else DB_PATH
    target_db.parent.mkdir(parents=True, exist_ok=True)

    async with aiosqlite.connect(target_db) as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS github_stars (
                github_id TEXT NOT NULL,
                repo TEXT NOT NULL,
                qq_id TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (github_id, repo)
            )
        """)

        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_github_stars_qq_id ON github_stars(qq_id)
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_github_stars_repo ON github_stars(repo)
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_github_stars_repo_lower_id
            ON github_stars(repo, LOWER(github_id))
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS join_requests (
                group_id TEXT NOT NULL,
                qq_id TEXT NOT NULL,
                github_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (group_id, qq_id)
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS oauth_sessions (
                sid TEXT PRIMARY KEY,
                qq_id TEXT NOT NULL,
                group_id TEXT NOT NULL,
                repo TEXT NOT NULL,
                expected_github_id TEXT NOT NULL DEFAULT '',
                nickname TEXT NOT NULL DEFAULT '',
                platform_id TEXT NOT NULL DEFAULT '',
                is_join_verify INTEGER NOT NULL DEFAULT 1,
                expires_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_oauth_sessions_group_qq
            ON oauth_sessions(group_id, qq_id)
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS at_pending_verifications (
                group_id TEXT NOT NULL,
                qq_id TEXT NOT NULL,
                repo TEXT NOT NULL DEFAULT '',
                nickname TEXT NOT NULL DEFAULT '',
                platform_id TEXT NOT NULL DEFAULT '',
                expires_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (group_id, qq_id)
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS group_settings (
                group_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 1,
                require_star INTEGER NOT NULL DEFAULT 1,
                repo TEXT NOT NULL DEFAULT '',
                updated_at INTEGER NOT NULL
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS purge_whitelist (
                group_id TEXT NOT NULL DEFAULT '',
                qq_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (group_id, qq_id)
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS purge_targets (
                group_id TEXT NOT NULL,
                qq_id TEXT NOT NULL,
                nickname TEXT NOT NULL DEFAULT '',
                platform_id TEXT NOT NULL DEFAULT '',
                deadline INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (group_id, qq_id)
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_purge_targets_deadline
            ON purge_targets(deadline)
        """)

        # Seamlessly migrate older group_settings tables that lacked enabled/repo columns.
        async with conn.execute("PRAGMA table_info(group_settings)") as cursor:
            existing_cols = {row[1] for row in await cursor.fetchall()}
        if "enabled" not in existing_cols:
            await conn.execute(
                "ALTER TABLE group_settings ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1"
            )
        if "repo" not in existing_cols:
            await conn.execute(
                "ALTER TABLE group_settings ADD COLUMN repo TEXT NOT NULL DEFAULT ''"
            )

        # Normalized 1-to-1 global QQ <-> GitHub identity binding table.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_bindings (
                qq_id TEXT PRIMARY KEY,
                github_id TEXT NOT NULL,
                github_id_lower TEXT NOT NULL UNIQUE,
                verified_via TEXT NOT NULL DEFAULT 'legacy',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
        """)

        # Idempotent migration from legacy github_stars.qq_id rows into user_bindings.
        await conn.execute("""
            INSERT OR IGNORE INTO user_bindings (
                qq_id, github_id, github_id_lower, verified_via, created_at, updated_at
            )
            SELECT qq_id, github_id, LOWER(github_id), 'legacy', created_at, updated_at
            FROM github_stars
            WHERE qq_id IS NOT NULL AND TRIM(qq_id) != ''
            ORDER BY updated_at DESC
        """)

        # Remove synthetic group:* rows from github_stars now that identity lives in user_bindings.
        await conn.execute("DELETE FROM github_stars WHERE repo LIKE 'group:%'")

        await conn.commit()

    logger.info(f"[GitHub Star Verify] 数据库初始化完成: {target_db}")


class GitHubStarManager:
    """Single-repository GitHub Star manager."""

    def __init__(
        self,
        github_token: str,
        github_repo: str,
        http_client: httpx.AsyncClient,
        db_path: Path | None = None,
    ):
        self.github_token = github_token
        self.github_repo = github_repo
        self.http_client = http_client
        self.db_path = Path(db_path) if db_path is not None else DB_PATH

    async def fetch_stargazers(self) -> list[str]:
        """Fetch all stargazers of the repository."""
        if not self.github_token:
            logger.error(
                "[GitHub Star Verify] 缺少 GitHub token 配置，无法拉取 Star 列表"
            )
            return []
        stargazers = []
        page = 1
        per_page = 100
        max_retries = 3
        backoff_base = 1.0

        headers = {
            "Authorization": f"token {self.github_token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "AstrBot-GitHub-Verification",
        }

        logger.info(
            f"[GitHub Star Verify] 开始获取仓库 {self.github_repo} 的Star用户..."
        )

        while True:
            url = f"https://api.github.com/repos/{self.github_repo}/stargazers"
            params = {"page": page, "per_page": per_page}

            for attempt in range(1, max_retries + 1):
                try:
                    response = await self.http_client.get(
                        url, headers=headers, params=params
                    )

                    if response.status_code == 200:
                        try:
                            data = response.json()
                        except Exception as e:
                            logger.error(
                                f"[GitHub Star Verify] 解析JSON失败（页 {page}）: {e}"
                            )
                            data = None

                        if not data:  # 没有更多数据
                            if page == 1:
                                logger.warning(
                                    f"[GitHub Star Verify] 仓库 {self.github_repo} 暂时没有Star用户"
                                )
                            logger.info(
                                f"[GitHub Star Verify] 已获取完所有页面，共 {len(stargazers)} 个Star用户"
                            )
                            return stargazers

                        for user in data:
                            if user and user.get("login"):
                                stargazers.append(user.get("login"))

                        logger.info(
                            f"[GitHub Star Verify] 获取第 {page} 页，{len(data)} 个用户，累计: {len(stargazers)}"
                        )
                        page += 1
                        await asyncio.sleep(0.1)
                        break  # 当前页成功，跳出重试循环

                    elif response.status_code == 401:
                        logger.error(
                            f"[GitHub Star Verify] 认证失败: {response.text[:500]}"
                        )
                        return stargazers

                    elif response.status_code == 403:
                        remaining = response.headers.get(
                            "X-RateLimit-Remaining", "unknown"
                        )

                        # 检查是否是API限制还是权限问题
                        if remaining == "0" or "rate limit" in response.text.lower():
                            logger.warning(
                                f"[GitHub Star Verify] API限制，已收集到 {len(stargazers)} 个Star用户"
                            )
                        else:
                            logger.error(
                                f"[GitHub Star Verify] 权限不足: {response.text[:500]}"
                            )
                        return stargazers

                    elif response.status_code == 404:
                        logger.error(
                            f"[GitHub Star Verify] 仓库不存在: {response.text[:500]}"
                        )
                        return stargazers

                    elif response.status_code == 422:
                        # 页码超出范围，正常结束
                        logger.info(
                            f"[GitHub Star Verify] 获取完成，共 {len(stargazers)} 个Star用户"
                        )
                        return stargazers

                    elif 500 <= response.status_code < 600:
                        # 服务端错误，重试
                        if attempt < max_retries:
                            await asyncio.sleep(backoff_base * attempt)
                            continue
                        else:
                            logger.error(
                                f"[GitHub Star Verify] 服务器错误: {response.text[:500]}"
                            )
                            return stargazers

                    else:
                        logger.error(
                            f"[GitHub Star Verify] 请求失败: {response.status_code} - {response.text[:500]}"
                        )
                        return stargazers

                except httpx.TimeoutException:
                    if attempt < max_retries:
                        await asyncio.sleep(backoff_base * attempt)
                        continue
                    else:
                        logger.error("[GitHub Star Verify] 请求超时")
                        return stargazers
                except Exception as e:
                    logger.error(f"[GitHub Star Verify] 请求异常: {e}")
                    return stargazers

            else:
                # 所有重试都失败
                logger.error("[GitHub Star Verify] 重试失败，停止获取")
                return stargazers

    async def check_user_starred_directly(self, github_username: str) -> bool:
        """Directly check whether a user starred the repository via GitHub API."""
        if not self.github_token:
            logger.error(
                "[GitHub Star Verify] 缺少 GitHub token 配置，无法调用 GitHub API 校验 Star"
            )
            return False
        headers = {
            "Authorization": f"token {self.github_token}",
            "Accept": "application/vnd.github.star+json",  # 包含时间戳
            "User-Agent": "AstrBot-GitHub-Verification",
        }

        try:
            # 使用GitHub API检查特定用户的starred仓库列表
            url = f"https://api.github.com/users/{github_username}/starred"
            params = {"per_page": 100}

            logger.info(
                f"[GitHub Star Verify] 开始检查用户 {github_username} 的Star列表"
            )

            page = 1
            user_starred = False
            checked_count = 0
            star_time = None

            # 通过 Link 响应头判断是否还有下一页，直到没有下一页为止
            while True:
                params["page"] = page
                response = await self.http_client.get(
                    url, headers=headers, params=params
                )

                if response.status_code == 200:
                    data = response.json()
                    if not data:  # 没有更多数据
                        break

                    # 检查当前页是否包含目标仓库
                    for starred_repo_data in data:
                        starred_repo = starred_repo_data.get("repo", {})
                        repo_full_name = starred_repo.get("full_name", "")
                        checked_count += 1

                        if repo_full_name == self.github_repo:
                            # 获取Star时间戳
                            star_time = starred_repo_data.get("starred_at", "未知时间")
                            logger.info(
                                f"[GitHub Star Verify] 用户 {github_username} 已Star仓库 {self.github_repo} (时间: {star_time})"
                            )
                            user_starred = True
                            break  # 找到仓库后立即跳出当前页的循环

                    if user_starred:
                        break  # 找到仓库后跳出分页循环

                    # 若 Link 头存在 next 则继续翻页，否则结束
                    link_header = response.headers.get("Link", "")
                    if 'rel="next"' in link_header:
                        page += 1
                        await asyncio.sleep(0.1)  # 避免API限制
                        continue
                    else:
                        break

                elif response.status_code == 401:
                    logger.error(
                        f"[GitHub Star Verify] 认证失败: {response.text[:500]}"
                    )
                    return False
                elif response.status_code == 403:
                    logger.warning(
                        f"[GitHub Star Verify] API限制或权限不足: {response.text[:500]}"
                    )
                    return False
                elif response.status_code == 404:
                    logger.warning(
                        f"[GitHub Star Verify] 用户 {github_username} 不存在或仓库不可见"
                    )
                    return False
                else:
                    logger.error(
                        f"[GitHub Star Verify] 检查Star状态失败: {response.status_code} - {response.text[:500]}"
                    )
                    return False

            # 根据是否找到仓库返回结果
            if user_starred:
                return True
            else:
                logger.info(
                    f"[GitHub Star Verify] 用户 {github_username} 在其 {checked_count} 个Star仓库中未找到 {self.github_repo}"
                )
                return False

        except Exception as e:
            logger.error(f"[GitHub Star Verify] 检查Star状态异常: {e}")
            return False

    async def record_stargazer(self, github_username: str) -> bool:
        """Save or update a stargazer record in SQLite (case-insensitive on github_id)."""
        try:
            current_time = int(time.time())
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    """
                    SELECT github_id FROM github_stars
                    WHERE LOWER(github_id) = LOWER(?) AND repo = ?
                    """,
                    (github_username, self.github_repo),
                ) as cursor:
                    existing = await cursor.fetchone()

                if existing:
                    await conn.execute(
                        """
                        UPDATE github_stars
                        SET updated_at = ?
                        WHERE github_id = ? AND repo = ?
                        """,
                        (current_time, existing[0], self.github_repo),
                    )
                else:
                    await conn.execute(
                        """
                        INSERT INTO github_stars (github_id, repo, created_at, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (github_username, self.github_repo, current_time, current_time),
                    )
                await conn.commit()
                logger.info(
                    f"[GitHub Star Verify] 已将用户 {github_username} 保存到数据库"
                )
                return True
        except Exception as e:
            logger.warning(f"[GitHub Star Verify] 保存用户到数据库失败: {e}")
            return False

    async def sync_stargazers(self, stargazers: list[str]):
        """Sync fetched stargazers into SQLite."""
        current_time = int(time.time())

        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    "SELECT github_id FROM github_stars WHERE repo = ?",
                    (self.github_repo,),
                ) as cursor:
                    rows = await cursor.fetchall()
                    existing_lower = {row[0].lower() for row in rows}

                new_users = [
                    github_id
                    for github_id in dict.fromkeys(stargazers)
                    if github_id.lower() not in existing_lower
                ]
                for github_id in new_users:
                    await conn.execute(
                        """
                        INSERT OR IGNORE INTO github_stars (github_id, repo, created_at, updated_at)
                        VALUES (?, ?, ?, ?)
                    """,
                        (github_id, self.github_repo, current_time, current_time),
                    )

                await conn.commit()
                logger.info(
                    f"[GitHub Star Verify] 同步完成: 新增 {len(new_users)} 个Star用户到仓库 {self.github_repo}"
                )

        except Exception as e:
            logger.error(f"[GitHub Star Verify] 同步数据失败: {e}")

    async def is_stargazer_for_repo(self, github_id: str, repo: str) -> bool:
        """Check whether github_id is recorded as a stargazer of repo (case-insensitive)."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    "SELECT 1 FROM github_stars WHERE LOWER(github_id) = LOWER(?) AND repo = ?",
                    (github_id, repo),
                ) as cursor:
                    result = await cursor.fetchone()
                    return result is not None
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 检查Star状态失败: {e}")
            return False

    async def is_github_id_bound_to_repo(self, github_id: str, repo: str) -> str | None:
        """Return the QQ ID globally bound to github_id (case-insensitive), if any."""
        return await self.get_qq_for_github_id(github_id)

    async def is_qq_bound_to_repo(self, qq_id: str, repo: str) -> str | None:
        """Return the GitHub ID bound to qq_id for repo (or globally if repo is not a real owner/repo)."""
        if not _is_real_repo(repo):
            return await self.get_github_id_for_qq(qq_id)
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    """
                    SELECT u.github_id
                    FROM user_bindings u
                    INNER JOIN github_stars s
                        ON LOWER(s.github_id) = u.github_id_lower
                    WHERE u.qq_id = ? AND s.repo = ?
                    LIMIT 1
                    """,
                    (str(qq_id), repo),
                ) as cursor:
                    result = await cursor.fetchone()
                    return result[0] if result else None
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 检查QQ绑定状态失败: {e}")
            return None

    async def get_github_id_for_qq(self, qq_id: str) -> str | None:
        """Return the GitHub ID globally bound to qq_id, if any."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    "SELECT github_id FROM user_bindings WHERE qq_id = ?",
                    (str(qq_id),),
                ) as cursor:
                    row = await cursor.fetchone()
                    return row[0] if row else None
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 查询 QQ 全局绑定状态失败: {e}")
            return None

    async def get_binding_info_for_qq(self, qq_id: str) -> dict[str, Any] | None:
        """Return full global binding record for qq_id, if any."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    """
                    SELECT qq_id, github_id, verified_via, created_at, updated_at
                    FROM user_bindings
                    WHERE qq_id = ?
                    """,
                    (str(qq_id),),
                ) as cursor:
                    row = await cursor.fetchone()
                    if not row:
                        return None
                    return {
                        "qq_id": row[0],
                        "github_id": row[1],
                        "verified_via": row[2],
                        "created_at": row[3],
                        "updated_at": row[4],
                    }
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 查询 QQ 绑定详情失败: {e}")
            return None

    async def get_qq_for_github_id(self, github_id: str) -> str | None:
        """Return the QQ ID globally bound to github_id (case-insensitive), if any."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    "SELECT qq_id FROM user_bindings WHERE github_id_lower = LOWER(?)",
                    (github_id,),
                ) as cursor:
                    row = await cursor.fetchone()
                    return row[0] if row else None
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 查询 GitHub 全局绑定状态失败: {e}")
            return None

    async def _upsert_user_binding_conn(
        self,
        conn: aiosqlite.Connection,
        github_id: str,
        qq_id: str,
        verified_via: str,
        current_time: int,
    ) -> tuple[bool, str]:
        """Atomically enforce and upsert 1-to-1 binding in user_bindings within an open connection."""
        qq_str = str(qq_id)
        gh_lower = github_id.lower()

        async with conn.execute(
            "SELECT github_id, verified_via FROM user_bindings WHERE qq_id = ?",
            (qq_str,),
        ) as cursor:
            qq_row = await cursor.fetchone()
        if qq_row and qq_row[0].lower() != gh_lower:
            return False, "already_bound_qq"

        async with conn.execute(
            "SELECT qq_id FROM user_bindings WHERE github_id_lower = ?",
            (gh_lower,),
        ) as cursor:
            gh_row = await cursor.fetchone()
        if gh_row and str(gh_row[0]) != qq_str:
            return False, "already_bound_github"

        if qq_row:
            existing_via = qq_row[1] or "legacy"
            # Preserve or upgrade to 'oauth' once verified via OAuth.
            next_via = (
                "oauth" if "oauth" in (existing_via, verified_via) else verified_via
            )
            await conn.execute(
                """
                UPDATE user_bindings
                SET github_id = ?, verified_via = ?, updated_at = ?
                WHERE qq_id = ?
                """,
                (github_id, next_via, current_time, qq_str),
            )
            return True, "ok"

        try:
            await conn.execute(
                """
                INSERT INTO user_bindings (
                    qq_id, github_id, github_id_lower, verified_via, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (qq_str, github_id, gh_lower, verified_via, current_time, current_time),
            )
            return True, "ok"
        except sqlite3.IntegrityError:
            return False, "conflict"

    async def bind_github_qq_to_repo(
        self, github_id: str, qq_id: str, repo: str, verified_via: str = "at"
    ) -> bool:
        """Bind an existing stargazer github_id and qq_id for repo (enforcing DB-level global 1-to-1)."""
        current_time = int(time.time())

        try:
            async with aiosqlite.connect(self.db_path) as conn:
                stored_github_id = github_id
                if _is_real_repo(repo):
                    async with conn.execute(
                        """
                        SELECT github_id FROM github_stars
                        WHERE LOWER(github_id) = LOWER(?) AND repo = ?
                        """,
                        (github_id, repo),
                    ) as cursor:
                        row = await cursor.fetchone()

                    if not row:
                        logger.warning(
                            f"[GitHub Star Verify] 绑定失败: GitHub用户 {github_id} 不存在于仓库 {repo}"
                        )
                        return False
                    stored_github_id = row[0]

                ok, reason = await self._upsert_user_binding_conn(
                    conn, stored_github_id, str(qq_id), verified_via, current_time
                )
                if not ok:
                    logger.warning(
                        f"[GitHub Star Verify] 全局绑定冲突 ({reason}): GitHub={stored_github_id}, QQ={qq_id}"
                    )
                    return False

                if _is_real_repo(repo):
                    await conn.execute(
                        """
                        UPDATE github_stars
                        SET qq_id = ?, updated_at = ?
                        WHERE github_id = ? AND repo = ?
                        """,
                        (str(qq_id), current_time, stored_github_id, repo),
                    )

                await conn.commit()
                logger.info(
                    f"[GitHub Star Verify] 成功绑定: GitHub用户 {stored_github_id} <-> QQ号 {qq_id}（repo={repo or 'identity_only'}）"
                )
                return True

        except Exception as e:
            logger.error(f"[GitHub Star Verify] 绑定失败: {e}")
            return False

    async def bind_verified_github_qq_to_repo(
        self,
        github_id: str,
        qq_id: str,
        repo: str = "",
        verified_via: str = "oauth",
    ) -> tuple[bool, str]:
        """Atomically bind github_id <-> qq_id in user_bindings and record repo Star if repo is real."""
        current_time = int(time.time())
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                ok, reason = await self._upsert_user_binding_conn(
                    conn, github_id, str(qq_id), verified_via, current_time
                )
                if not ok:
                    return False, reason

                if _is_real_repo(repo):
                    async with conn.execute(
                        """
                        SELECT github_id FROM github_stars
                        WHERE LOWER(github_id) = LOWER(?) AND repo = ?
                        """,
                        (github_id, repo),
                    ) as cursor:
                        gh_row = await cursor.fetchone()

                    if gh_row:
                        await conn.execute(
                            """
                            UPDATE github_stars
                            SET qq_id = ?, updated_at = ?
                            WHERE github_id = ? AND repo = ?
                            """,
                            (str(qq_id), current_time, gh_row[0], repo),
                        )
                    else:
                        await conn.execute(
                            """
                            INSERT INTO github_stars (github_id, repo, qq_id, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (github_id, repo, str(qq_id), current_time, current_time),
                        )

                await conn.commit()
                logger.info(
                    f"[GitHub Star Verify] 验证绑定成功 ({verified_via}): GitHub用户 {github_id} <-> QQ号 {qq_id}（repo={repo or 'identity_only'}）"
                )
                return True, "ok"
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 验证绑定失败: {e}")
            return False, "error"

    async def unbind_qq_globally(self, qq_id: str) -> str | None:
        """Unbind qq_id from user_bindings and clear legacy github_stars.qq_id, returning the unbound GitHub ID."""
        current_time = int(time.time())
        qq_str = str(qq_id)
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    "SELECT github_id FROM user_bindings WHERE qq_id = ?",
                    (qq_str,),
                ) as cursor:
                    row = await cursor.fetchone()
                unbound_gh = row[0] if row else None

                await conn.execute(
                    "DELETE FROM user_bindings WHERE qq_id = ?",
                    (qq_str,),
                )
                await conn.execute(
                    """
                    UPDATE github_stars
                    SET qq_id = NULL, updated_at = ?
                    WHERE qq_id = ?
                    """,
                    (current_time, qq_str),
                )
                await conn.commit()

                if unbound_gh:
                    logger.info(
                        f"[GitHub Star Verify] 已全局解绑QQ号 {qq_str} <-> GitHub用户 {unbound_gh}"
                    )
                return unbound_gh
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 全局解绑失败: {e}")
            return None

    async def unbind_qq_from_repo(self, qq_id: str, repo: str) -> bool:
        """Unbind qq_id globally (kept for backward compatibility)."""
        return bool(await self.unbind_qq_globally(qq_id))

    async def get_stars_count_for_repo(self, repo: str) -> int:
        """Get total recorded stargazers for repo."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    "SELECT COUNT(*) FROM github_stars WHERE repo = ?", (repo,)
                ) as cursor:
                    result = await cursor.fetchone()
                    return result[0] if result else 0
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 获取Star用户数量失败: {e}")
            return 0

    async def get_bound_count_for_repo(self, repo: str) -> int:
        """Get count of globally bound QQ users who starred repo."""
        if not _is_real_repo(repo):
            return await self.get_total_bound_count()
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    """
                    SELECT COUNT(DISTINCT u.qq_id)
                    FROM user_bindings u
                    INNER JOIN github_stars s
                        ON LOWER(s.github_id) = u.github_id_lower
                    WHERE s.repo = ?
                    """,
                    (repo,),
                ) as cursor:
                    result = await cursor.fetchone()
                    return result[0] if result else 0
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 获取绑定用户数量失败: {e}")
            return 0

    async def get_total_bound_count(self) -> int:
        """Get total globally bound QQ users in user_bindings."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute("SELECT COUNT(*) FROM user_bindings") as cursor:
                    result = await cursor.fetchone()
                    return result[0] if result else 0
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 获取全局绑定用户数量失败: {e}")
            return 0

    def __str__(self):
        return f"GitHubStarManager(repo={self.github_repo}, db={self.db_path})"


class MultiRepoGitHubStarManager:
    """Multi-repository GitHub Star manager."""

    def __init__(
        self,
        github_token: str,
        default_repo: str,
        group_repo_map: dict[str, str],
        db_path: Path | None = None,
    ):
        self.github_token = github_token
        self.default_repo = default_repo
        self.group_repo_map = group_repo_map or {}
        self.db_path = Path(db_path) if db_path is not None else DB_PATH
        self.http_client = httpx.AsyncClient(timeout=30.0)
        self._managers_cache: dict[str, GitHubStarManager] = {}

    async def init_database(self):
        """Initialize SQLite schema."""
        await init_database(self.db_path)

    def get_manager_for_repo(self, repo: str) -> GitHubStarManager:
        """Get or create a single-repo manager instance."""
        if repo not in self._managers_cache:
            self._managers_cache[repo] = GitHubStarManager(
                github_token=self.github_token,
                github_repo=repo,
                http_client=self.http_client,
                db_path=self.db_path,
            )
        return self._managers_cache[repo]

    def get_repo_for_group(self, group_id: str) -> str | None:
        """Get the configured repository for a group."""
        repo = self.group_repo_map.get(group_id)
        if repo:
            return repo
        elif self.default_repo:
            return self.default_repo
        else:
            return None

    async def sync_stargazers_for_repo(self, repo: str) -> bool:
        """Sync stargazers for a repository."""
        if not self.github_token:
            logger.error(
                "[GitHub Star Verify] 缺少 GitHub token 配置，无法同步 Star 用户"
            )
            return False
        try:
            manager = self.get_manager_for_repo(repo)
            stargazers = await manager.fetch_stargazers()

            if stargazers:
                logger.info(
                    f"[GitHub Star Verify] 成功获取 {len(stargazers)} 个Star用户，开始同步到数据库..."
                )
                await manager.sync_stargazers(stargazers)
                return True
            else:
                logger.info(
                    f"[GitHub Star Verify] 仓库 {repo} 当前没有Star用户，数据库已初始化"
                )
                return True
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 同步仓库 {repo} 的Star用户失败: {e}")
            return False

    async def sync_all_repos(self) -> dict[str, bool]:
        """Sync all configured repositories."""
        results = {}

        if self.default_repo:
            results[self.default_repo] = await self.sync_stargazers_for_repo(
                self.default_repo
            )

        unique_repos = set(self.group_repo_map.values())
        for repo in unique_repos:
            if repo and repo != self.default_repo:
                results[repo] = await self.sync_stargazers_for_repo(repo)

        return results

    async def check_user_starred_directly(
        self, github_username: str, repo: str
    ) -> bool:
        """Directly check whether a user starred repo via GitHub API."""
        manager = self.get_manager_for_repo(repo)
        return await manager.check_user_starred_directly(github_username)

    async def record_stargazer(self, github_username: str, repo: str) -> bool:
        """Record a stargazer in SQLite."""
        manager = self.get_manager_for_repo(repo)
        return await manager.record_stargazer(github_username)

    async def is_stargazer(self, github_id: str, repo: str) -> bool:
        """Check whether github_id is a stargazer of repo."""
        manager = self.get_manager_for_repo(repo)
        return await manager.is_stargazer_for_repo(github_id, repo)

    async def is_github_id_bound_to_repo(self, github_id: str, repo: str) -> str | None:
        """Return the QQ ID bound to github_id for repo, if any."""
        manager = self.get_manager_for_repo(repo)
        return await manager.is_github_id_bound_to_repo(github_id, repo)

    async def is_qq_bound_to_repo(self, qq_id: str, repo: str) -> str | None:
        """Return the GitHub ID bound to qq_id for repo, if any."""
        manager = self.get_manager_for_repo(repo)
        return await manager.is_qq_bound_to_repo(qq_id, repo)

    async def get_github_id_for_qq(self, qq_id: str) -> str | None:
        """Return the GitHub ID globally bound to qq_id."""
        manager = self.get_manager_for_repo(self.default_repo or "__global__")
        return await manager.get_github_id_for_qq(qq_id)

    async def get_binding_info_for_qq(self, qq_id: str) -> dict[str, Any] | None:
        """Return full global binding info for qq_id."""
        manager = self.get_manager_for_repo(self.default_repo or "__global__")
        return await manager.get_binding_info_for_qq(qq_id)

    async def get_qq_for_github_id(self, github_id: str) -> str | None:
        """Return the QQ ID globally bound to github_id."""
        manager = self.get_manager_for_repo(self.default_repo or "__global__")
        return await manager.get_qq_for_github_id(github_id)

    async def unbind_qq_globally(self, qq_id: str) -> str | None:
        """Unbind qq_id globally and return the unbound GitHub ID, if any."""
        manager = self.get_manager_for_repo(self.default_repo or "__global__")
        return await manager.unbind_qq_globally(qq_id)

    async def bind_github_qq_to_repo(
        self, github_id: str, qq_id: str, repo: str, verified_via: str = "at"
    ) -> bool:
        """Bind github_id and qq_id for repo."""
        manager = self.get_manager_for_repo(repo)
        return await manager.bind_github_qq_to_repo(
            github_id, qq_id, repo, verified_via=verified_via
        )

    async def bind_verified_github_qq_to_repo(
        self,
        github_id: str,
        qq_id: str,
        repo: str = "",
        verified_via: str = "oauth",
    ) -> tuple[bool, str]:
        """Atomically bind github_id <-> qq_id in user_bindings and record repo Star if applicable."""
        manager = self.get_manager_for_repo(repo or self.default_repo or "__global__")
        return await manager.bind_verified_github_qq_to_repo(
            github_id, qq_id, repo, verified_via=verified_via
        )

    async def unbind_qq_from_repo(self, qq_id: str, repo: str) -> bool:
        """Unbind qq_id globally."""
        manager = self.get_manager_for_repo(repo)
        return await manager.unbind_qq_from_repo(qq_id, repo)

    async def get_stars_count_for_repo(self, repo: str) -> int:
        """Get stargazer count for repo."""
        manager = self.get_manager_for_repo(repo)
        return await manager.get_stars_count_for_repo(repo)

    async def get_bound_count_for_repo(self, repo: str) -> int:
        """Get bound user count for repo."""
        manager = self.get_manager_for_repo(repo)
        return await manager.get_bound_count_for_repo(repo)

    async def get_total_bound_count(self) -> int:
        """Get total globally bound QQ users."""
        manager = self.get_manager_for_repo(self.default_repo or "__global__")
        return await manager.get_total_bound_count()

    # --- Join request persistence (for OAuth mode expected GitHub ID matching) ---

    async def save_join_request(
        self, group_id: str, qq_id: str, github_id: str
    ) -> bool:
        """Persist a join request's submitted GitHub ID for later OAuth verification."""
        current_time = int(time.time())
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                await conn.execute(
                    """
                    INSERT INTO join_requests (group_id, qq_id, github_id, created_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(group_id, qq_id) DO UPDATE SET
                        github_id = excluded.github_id,
                        created_at = excluded.created_at
                    """,
                    (str(group_id), str(qq_id), github_id, current_time),
                )
                await conn.commit()
                return True
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 保存入群申请记录失败: {e}")
            return False

    async def consume_join_request(
        self, group_id: str, qq_id: str, max_age: int = 86400
    ) -> str | None:
        """Fetch and remove a recent join request GitHub ID for (group_id, qq_id)."""
        cutoff = int(time.time()) - max_age
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    """
                    SELECT github_id, created_at FROM join_requests
                    WHERE group_id = ? AND qq_id = ?
                    """,
                    (str(group_id), str(qq_id)),
                ) as cursor:
                    row = await cursor.fetchone()

                if row:
                    await conn.execute(
                        "DELETE FROM join_requests WHERE group_id = ? AND qq_id = ?",
                        (str(group_id), str(qq_id)),
                    )
                    await conn.commit()
                    github_id, created_at = row
                    if created_at >= cutoff:
                        return github_id
                return None
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 读取入群申请记录失败: {e}")
            return None

    async def cleanup_expired_join_requests(self, max_age: int = 86400) -> int:
        """Delete stale join request records older than max_age seconds."""
        cutoff = int(time.time()) - max_age
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                cursor = await conn.execute(
                    "DELETE FROM join_requests WHERE created_at < ?",
                    (cutoff,),
                )
                await conn.commit()
                return cursor.rowcount
        except Exception as e:
            logger.warning(f"[GitHub Star Verify] 清理过期入群申请记录失败: {e}")
            return 0

    # --- OAuth session persistence (survives plugin restarts) ---

    async def save_oauth_session(
        self,
        *,
        sid: str,
        qq_id: str,
        group_id: str,
        repo: str,
        expected_github_id: str,
        nickname: str,
        platform_id: str,
        is_join_verify: bool,
        expires_at: int,
    ) -> bool:
        """Persist an active OAuth session so verification can resume after restarts."""
        current_time = int(time.time())
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO oauth_sessions (
                        sid, qq_id, group_id, repo, expected_github_id,
                        nickname, platform_id, is_join_verify, expires_at, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        str(qq_id),
                        str(group_id),
                        repo,
                        expected_github_id or "",
                        nickname or str(qq_id),
                        platform_id or "",
                        1 if is_join_verify else 0,
                        int(expires_at),
                        current_time,
                    ),
                )
                await conn.commit()
                return True
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 保存 OAuth 会话失败: {e}")
            return False

    async def get_active_oauth_sessions(self) -> list[dict[str, Any]]:
        """Load unexpired OAuth sessions and prune expired ones."""
        now = int(time.time())
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                await conn.execute(
                    "DELETE FROM oauth_sessions WHERE expires_at <= ?", (now,)
                )
                await conn.commit()
                conn.row_factory = aiosqlite.Row
                async with conn.execute(
                    "SELECT * FROM oauth_sessions WHERE expires_at > ?", (now,)
                ) as cursor:
                    rows = await cursor.fetchall()
                    return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 加载活跃 OAuth 会话失败: {e}")
            return []

    async def get_all_oauth_sessions(self) -> list[dict[str, Any]]:
        """Load all persisted OAuth sessions without pruning expired ones.

        Used on plugin startup/reload so expired-during-downtime sessions can
        still run a final Worker poll and timeout cleanup.
        """
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                conn.row_factory = aiosqlite.Row
                async with conn.execute(
                    "SELECT * FROM oauth_sessions ORDER BY created_at ASC"
                ) as cursor:
                    rows = await cursor.fetchall()
                    return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 加载全部 OAuth 会话失败: {e}")
            return []

    async def delete_oauth_session(self, sid: str) -> bool:
        """Delete a single OAuth session by sid."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                await conn.execute("DELETE FROM oauth_sessions WHERE sid = ?", (sid,))
                await conn.commit()
                return True
        except Exception as e:
            logger.warning(f"[GitHub Star Verify] 删除 OAuth 会话失败: {e}")
            return False

    async def delete_oauth_sessions_for_user(
        self, group_id: str, qq_id: str
    ) -> list[str]:
        """Delete all OAuth sessions for a user in a group and return deleted sids."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    "SELECT sid FROM oauth_sessions WHERE group_id = ? AND qq_id = ?",
                    (str(group_id), str(qq_id)),
                ) as cursor:
                    sids = [row[0] for row in await cursor.fetchall()]
                if sids:
                    await conn.execute(
                        "DELETE FROM oauth_sessions WHERE group_id = ? AND qq_id = ?",
                        (str(group_id), str(qq_id)),
                    )
                    await conn.commit()
                return sids
        except Exception as e:
            logger.warning(f"[GitHub Star Verify] 删除用户 OAuth 会话失败: {e}")
            return []

    # --- Legacy @-mode pending verification persistence ---

    async def save_at_pending(
        self,
        *,
        group_id: str,
        qq_id: str,
        repo: str,
        nickname: str,
        platform_id: str,
        expires_at: int,
    ) -> bool:
        """Persist an active @-mode pending verification across plugin reloads."""
        now = int(time.time())
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO at_pending_verifications (
                        group_id, qq_id, repo, nickname, platform_id, expires_at, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(group_id),
                        str(qq_id),
                        repo or "",
                        nickname or str(qq_id),
                        platform_id or "",
                        int(expires_at),
                        now,
                    ),
                )
                await conn.commit()
                return True
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 保存 @验证待处理状态失败: {e}")
            return False

    async def get_at_pending(self) -> list[dict[str, Any]]:
        """Load all persisted @-mode pending verifications."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                conn.row_factory = aiosqlite.Row
                async with conn.execute(
                    "SELECT * FROM at_pending_verifications ORDER BY created_at ASC"
                ) as cursor:
                    rows = await cursor.fetchall()
                    return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 加载 @验证待处理状态失败: {e}")
            return []

    async def delete_at_pending(self, group_id: str, qq_id: str) -> bool:
        """Delete a persisted @-mode pending verification."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                if group_id:
                    cursor = await conn.execute(
                        "DELETE FROM at_pending_verifications WHERE group_id = ? AND qq_id = ?",
                        (str(group_id), str(qq_id)),
                    )
                else:
                    cursor = await conn.execute(
                        "DELETE FROM at_pending_verifications WHERE qq_id = ?",
                        (str(qq_id),),
                    )
                await conn.commit()
                return cursor.rowcount > 0
        except Exception as e:
            logger.warning(f"[GitHub Star Verify] 删除 @验证待处理状态失败: {e}")
            return False

    # --- Per-group settings persistence ---

    async def get_group_setting(self, group_id: str) -> dict[str, Any] | None:
        """Return per-group override {enabled, require_star, repo}, or None if unset."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    """
                    SELECT enabled, require_star, repo
                    FROM group_settings
                    WHERE group_id = ?
                    """,
                    (str(group_id),),
                ) as cursor:
                    row = await cursor.fetchone()
                    if row is None:
                        return None
                    return {
                        "enabled": bool(row[0]),
                        "require_star": bool(row[1]),
                        "repo": str(row[2] or "").strip(),
                    }
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 查询群组验证规则失败: {e}")
            return None

    async def set_group_setting(
        self,
        group_id: str,
        *,
        enabled: bool = True,
        require_star: bool = True,
        repo: str = "",
    ) -> bool:
        """Persist per-group verification rule override."""
        current_time = int(time.time())
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                await conn.execute(
                    """
                    INSERT INTO group_settings (group_id, enabled, require_star, repo, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(group_id) DO UPDATE SET
                        enabled = excluded.enabled,
                        require_star = excluded.require_star,
                        repo = excluded.repo,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(group_id),
                        1 if enabled else 0,
                        1 if require_star else 0,
                        repo.strip(),
                        current_time,
                    ),
                )
                await conn.commit()
                return True
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 保存群组验证规则失败: {e}")
            return False

    async def reset_group_setting(self, group_id: str) -> bool:
        """Remove per-group override so WebUI config applies."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                await conn.execute(
                    "DELETE FROM group_settings WHERE group_id = ?",
                    (str(group_id),),
                )
                await conn.commit()
                return True
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 重置群组验证规则失败: {e}")
            return False

    async def get_group_require_star(self, group_id: str) -> bool | None:
        """Backward-compatible wrapper returning per-group require_star override."""
        setting = await self.get_group_setting(group_id)
        return setting["require_star"] if setting is not None else None

    async def set_group_require_star(
        self, group_id: str, require_star: bool, repo: str = ""
    ) -> bool:
        """Backward-compatible wrapper saving per-group require_star override."""
        return await self.set_group_setting(
            group_id, enabled=True, require_star=require_star, repo=repo
        )

    async def reset_group_require_star(self, group_id: str) -> bool:
        """Backward-compatible wrapper resetting per-group override."""
        return await self.reset_group_setting(group_id)

    async def get_qq_bound_repos(self, qq_id: str) -> list[str]:
        """Return all real repos starred by qq_id's globally bound GitHub account."""
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                async with conn.execute(
                    """
                    SELECT DISTINCT s.repo
                    FROM user_bindings u
                    INNER JOIN github_stars s
                        ON LOWER(s.github_id) = u.github_id_lower
                    WHERE u.qq_id = ?
                    """,
                    (str(qq_id),),
                ) as cursor:
                    rows = await cursor.fetchall()
                    found = {row[0] for row in rows if _is_real_repo(row[0])}
        except Exception as e:
            logger.error(f"[GitHub Star Verify] 查询绑定仓库失败: {e}")
            return []

        if not found:
            return []

        bound_repos: list[str] = []

        if self.default_repo and self.default_repo in found:
            bound_repos.append(self.default_repo)

        added = set(bound_repos)
        for r in self.group_repo_map.values():
            if not r or r in added:
                continue
            if r in found:
                bound_repos.append(r)
                added.add(r)

        others = sorted(found - added)
        bound_repos.extend(others)

        return bound_repos

    async def get_all_bound_qq_ids(self, repo: str | None = None) -> set[str]:
        """Return all QQ IDs bound globally, or bound and starred for a specific repo."""
        async with aiosqlite.connect(self.db_path) as conn:
            if repo and _is_real_repo(repo):
                cursor = await conn.execute(
                    """
                    SELECT DISTINCT u.qq_id
                    FROM user_bindings u
                    INNER JOIN github_stars s
                        ON LOWER(s.github_id) = u.github_id_lower
                    WHERE u.qq_id != '' AND s.repo = ?
                    """,
                    (repo,),
                )
            else:
                cursor = await conn.execute(
                    "SELECT qq_id FROM user_bindings WHERE qq_id != ''"
                )
            rows = await cursor.fetchall()
        return {str(row[0]).strip() for row in rows if row and row[0]}

    async def add_purge_whitelist(self, qq_id: str, group_id: str = "") -> bool:
        """Add a QQ ID to the purge whitelist (global when group_id is empty)."""
        qq = str(qq_id or "").strip()
        gid = str(group_id or "").strip()
        if not qq:
            return False
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                """
                INSERT INTO purge_whitelist (group_id, qq_id, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id, qq_id) DO NOTHING
                """,
                (gid, qq, now),
            )
            await conn.commit()
        return True

    async def remove_purge_whitelist(self, qq_id: str, group_id: str = "") -> bool:
        """Remove a QQ ID from the purge whitelist for the exact scope (group or global)."""
        qq = str(qq_id or "").strip()
        gid = str(group_id or "").strip()
        if not qq:
            return False
        async with aiosqlite.connect(self.db_path) as conn:
            cursor = await conn.execute(
                "DELETE FROM purge_whitelist WHERE group_id = ? AND qq_id = ?",
                (gid, qq),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def get_purge_whitelist(self, group_id: str = "") -> set[str]:
        """Return whitelisted QQ IDs (global + optional group-specific)."""
        gid = str(group_id or "").strip()
        async with aiosqlite.connect(self.db_path) as conn:
            if gid:
                cursor = await conn.execute(
                    "SELECT qq_id FROM purge_whitelist WHERE group_id = '' OR group_id = ?",
                    (gid,),
                )
            else:
                cursor = await conn.execute(
                    "SELECT qq_id FROM purge_whitelist WHERE group_id = ''"
                )
            rows = await cursor.fetchall()
        return {str(row[0]).strip() for row in rows if row and row[0]}

    async def upsert_purge_targets(
        self, group_id: str, targets: list[dict[str, Any]]
    ) -> int:
        """Insert or update purge targets for a group."""
        gid = str(group_id or "").strip()
        if not gid or not targets:
            return 0
        now = int(time.time())
        rows: list[tuple[str, str, str, str, int, int]] = []
        for item in targets:
            qq = str(item.get("qq_id", "")).strip()
            if not qq:
                continue
            nickname = str(item.get("nickname", "") or qq)
            platform_id = str(item.get("platform_id", "") or "")
            deadline = int(item.get("deadline", now))
            rows.append((gid, qq, nickname, platform_id, deadline, now))
        if not rows:
            return 0
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.executemany(
                """
                INSERT INTO purge_targets
                    (group_id, qq_id, nickname, platform_id, deadline, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, qq_id) DO UPDATE SET
                    nickname = excluded.nickname,
                    platform_id = excluded.platform_id,
                    deadline = excluded.deadline
                """,
                rows,
            )
            await conn.commit()
        return len(rows)

    async def get_purge_targets(
        self, group_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return active purge targets, optionally filtered by group_id."""
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            if group_id is not None:
                cursor = await conn.execute(
                    """
                    SELECT group_id, qq_id, nickname, platform_id, deadline, created_at
                    FROM purge_targets
                    WHERE group_id = ?
                    ORDER BY deadline ASC
                    """,
                    (str(group_id).strip(),),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT group_id, qq_id, nickname, platform_id, deadline, created_at
                    FROM purge_targets
                    ORDER BY deadline ASC
                    """
                )
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def remove_purge_target(self, group_id: str, qq_id: str) -> bool:
        """Remove a single user from purge_targets."""
        gid = str(group_id or "").strip()
        qq = str(qq_id or "").strip()
        if not gid or not qq:
            return False
        async with aiosqlite.connect(self.db_path) as conn:
            cursor = await conn.execute(
                "DELETE FROM purge_targets WHERE group_id = ? AND qq_id = ?",
                (gid, qq),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def remove_purge_target_for_qq(self, qq_id: str) -> int:
        """Remove a user from purge_targets across all groups."""
        qq = str(qq_id or "").strip()
        if not qq:
            return 0
        async with aiosqlite.connect(self.db_path) as conn:
            cursor = await conn.execute(
                "DELETE FROM purge_targets WHERE qq_id = ?",
                (qq,),
            )
            await conn.commit()
            return cursor.rowcount

    async def clear_purge_targets(self, group_id: str) -> int:
        """Clear all purge targets for a group."""
        gid = str(group_id or "").strip()
        if not gid:
            return 0
        async with aiosqlite.connect(self.db_path) as conn:
            cursor = await conn.execute(
                "DELETE FROM purge_targets WHERE group_id = ?",
                (gid,),
            )
            await conn.commit()
            return cursor.rowcount

    async def close(self):
        """Close the shared HTTP client."""
        if self.http_client:
            await self.http_client.aclose()
            logger.debug("[GitHub Star Verify] HTTP客户端已关闭")

    def __str__(self):
        return f"MultiRepoGitHubStarManager(default_repo={self.default_repo}, group_count={len(self.group_repo_map)})"
