import tempfile
import unittest
from pathlib import Path

from github_manager import MultiRepoGitHubStarManager


class TestPurgeModeDatabase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_purge.db"
        self.manager = MultiRepoGitHubStarManager(
            github_token="",
            default_repo="owner/repo",
            db_path=self.db_path,
        )
        await self.manager.init_database()

    async def asyncTearDown(self):
        await self.manager.close()
        self._tmp.cleanup()

    async def test_purge_whitelist_crud(self):
        await self.manager.add_purge_whitelist("10001", "")
        await self.manager.add_purge_whitelist("10002", "999")

        wl_other = await self.manager.get_purge_whitelist("888")
        self.assertEqual(wl_other, {"10001"})

        wl_999 = await self.manager.get_purge_whitelist("999")
        self.assertEqual(wl_999, {"10001", "10002"})

        removed = await self.manager.remove_purge_whitelist("10002", "999")
        self.assertTrue(removed)
        self.assertEqual(await self.manager.get_purge_whitelist("999"), {"10001"})

    async def test_purge_targets_crud(self):
        targets = [
            {"qq_id": "20001", "nickname": "Alice", "platform_id": "p1", "deadline": 2000},
            {"qq_id": "20002", "nickname": "Bob", "platform_id": "p1", "deadline": 1000},
        ]
        count = await self.manager.upsert_purge_targets("999", targets)
        self.assertEqual(count, 2)

        rows = await self.manager.get_purge_targets("999")
        self.assertEqual([r["qq_id"] for r in rows], ["20002", "20001"])

        self.assertTrue(await self.manager.remove_purge_target("999", "20002"))
        rows_after = await self.manager.get_purge_targets("999")
        self.assertEqual([r["qq_id"] for r in rows_after], ["20001"])

        cleared = await self.manager.clear_purge_targets("999")
        self.assertEqual(cleared, 1)
        self.assertEqual(await self.manager.get_purge_targets("999"), [])


if __name__ == "__main__":
    unittest.main()
