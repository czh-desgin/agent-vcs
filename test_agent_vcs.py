import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import inbox_manager
import lock_manager
import workspace_manager


def _init_temp_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / ".gitignore").write_text(".worktrees/\n", encoding="utf-8")
    (repo_dir / "weapon.py").write_text(
        "class Weapon:\n    def fire(self, damage: int = 10) -> str:\n        return f'hit {damage}'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


class AgentVcsIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = Path.cwd()
        self._tmp = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self._tmp.name)
        _init_temp_repo(self.repo_dir)
        os.chdir(self.repo_dir)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self._tmp.cleanup()

    def _unread_messages(self, agent_id: str) -> list[tuple]:
        conn = inbox_manager.get_conn()
        try:
            return conn.execute(
                "SELECT sender, resource, summary FROM inbox WHERE recipient = ? AND read = 0 ORDER BY id",
                (agent_id,),
            ).fetchall()
        finally:
            conn.close()

    def _watcher_count(self, agent_id: str) -> int:
        conn = inbox_manager.get_conn()
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM watchers WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()[0]
        finally:
            conn.close()

    def test_signature_change_notifies_watcher_and_clears_sender_watch(self) -> None:
        self.assertTrue(inbox_manager.watch("agent_A", ["weapon.py"]))
        self.assertTrue(inbox_manager.watch("agent_B", ["weapon.py"]))

        self.assertTrue(workspace_manager.spawn("agent_A", ["weapon.py"]))
        wt_file = self.repo_dir / ".worktrees" / "agent_A" / "weapon.py"
        wt_file.write_text(
            "class Weapon:\n    def fire(self, damage: int = 10, crit: bool = False) -> str:\n        return 'crit'\n",
            encoding="utf-8",
        )
        self.assertTrue(workspace_manager.finish("agent_A", "feat: add crit param"))

        # 不应通知修改者自己，应通知 agent_B
        self.assertEqual(self._unread_messages("agent_A"), [])
        msgs_b = self._unread_messages("agent_B")
        self.assertEqual(len(msgs_b), 1)
        self.assertEqual(msgs_b[0][0], "agent_A")
        self.assertIn("Weapon.fire", msgs_b[0][2])

        # finish 后修改者自身的关注记录应自动清理
        self.assertEqual(self._watcher_count("agent_A"), 0)
        self.assertEqual(self._watcher_count("agent_B"), 1)

    def test_internal_only_change_skips_notification(self) -> None:
        self.assertTrue(inbox_manager.watch("agent_B", ["weapon.py"]))
        self.assertTrue(workspace_manager.spawn("agent_A", ["weapon.py"]))

        wt_file = self.repo_dir / ".worktrees" / "agent_A" / "weapon.py"
        wt_file.write_text(
            "# comment\nclass Weapon:\n    def fire(self, damage: int = 10) -> str:\n        return f'boom {damage * 2}'\n",
            encoding="utf-8",
        )
        self.assertTrue(workspace_manager.finish("agent_A", "refactor: internal calc"))
        self.assertEqual(self._unread_messages("agent_B"), [])

    def test_added_and_deleted_python_files(self) -> None:
        self.assertTrue(inbox_manager.watch("agent_B", ["brand_new.py", "weapon.py"]))
        self.assertTrue(workspace_manager.spawn("agent_A", ["brand_new.py", "weapon.py"]))

        wt_dir = self.repo_dir / ".worktrees" / "agent_A"
        (wt_dir / "brand_new.py").write_text("def hello() -> None:\n    pass\n", encoding="utf-8")
        (wt_dir / "weapon.py").unlink()

        self.assertTrue(workspace_manager.finish("agent_A", "feat: add brand_new and remove weapon"))
        msgs = self._unread_messages("agent_B")
        self.assertEqual(len(msgs), 2)
        summaries = "\n".join(m[2] for m in msgs)
        self.assertIn("+ 新增 hello", summaries)
        self.assertIn("- 删除 Weapon.fire", summaries)

    def test_abort_cleans_watches_and_locks(self) -> None:
        self.assertTrue(inbox_manager.watch("agent_C", ["weapon.py"]))
        self.assertTrue(workspace_manager.spawn("agent_C", ["weapon.py"]))
        self.assertEqual(self._watcher_count("agent_C"), 1)

        self.assertTrue(workspace_manager.abort("agent_C"))
        self.assertEqual(self._watcher_count("agent_C"), 0)
        self.assertEqual(lock_manager.get_agent_locks("agent_C"), set())

    def test_unauthorized_file_blocks_finish(self) -> None:
        self.assertTrue(workspace_manager.spawn("agent_A", ["weapon.py"]))
        wt_dir = self.repo_dir / ".worktrees" / "agent_A"
        (wt_dir / "hack.py").write_text("x = 1\n", encoding="utf-8")

        self.assertFalse(workspace_manager.finish("agent_A", "bad commit"))
        self.assertTrue(workspace_manager.abort("agent_A"))


if __name__ == "__main__":
    unittest.main()