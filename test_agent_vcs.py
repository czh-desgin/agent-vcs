import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import inbox_manager
import lock_manager
import workspace_manager

SCRIPT_DIR = Path(__file__).resolve().parent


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

        self.assertEqual(self._unread_messages("agent_A"), [])
        msgs_b = self._unread_messages("agent_B")
        self.assertEqual(len(msgs_b), 1)
        self.assertEqual(msgs_b[0][0], "agent_A")
        self.assertIn("Weapon.fire", msgs_b[0][2])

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


class ConcurrencyTests(unittest.TestCase):
    """进程级并发测试：验证 SQLite 串行化与主工作区合并互斥。"""

    AGENTS = 4

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        self._git("init", "-b", "main")
        self._git("config", "user.email", "t@example.com")
        self._git("config", "user.name", "Tester")
        (self.repo / ".gitignore").write_text(".worktrees/\n", encoding="utf-8")
        for i in range(1, self.AGENTS + 1):
            (self.repo / f"f{i}.py").write_text(
                f"def fn{i}(x):\n    return x\n", encoding="utf-8"
            )
        self._git("add", ".")
        self._git("commit", "-m", "init")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def _cmd(self, script: str, *args: str) -> list[str]:
        return [sys.executable, "-X", "utf8", str(SCRIPT_DIR / script), *args]

    def _run(self, script: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self._cmd(script, *args),
            cwd=self.repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _popen(self, script: str, *args: str) -> subprocess.Popen:
        return subprocess.Popen(
            self._cmd(script, *args),
            cwd=self.repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _db(self) -> closing[sqlite3.Connection]:
        return closing(sqlite3.connect(self.repo / ".git" / "repo.db"))

    def test_concurrent_notify_no_message_loss(self) -> None:
        """8 个进程同时向同一 watcher 投递，消息一条都不能丢"""
        self._run("inbox_manager.py", "watch", "watcher", "f1.py")

        procs = [
            self._popen("inbox_manager.py", "notify", f"sender_{i}", "f1.py", f"msg{i}")
            for i in range(8)
        ]
        for p in procs:
            p.communicate()

        with self._db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM inbox WHERE recipient='watcher'"
            ).fetchone()[0]
        self.assertEqual(n, 8)

    def test_concurrent_watch_no_subscription_loss(self) -> None:
        """8 个进程同时关注不同文件，订阅一条都不能丢"""
        targets = [f"m{i}.py" for i in range(8)]
        procs = [
            self._popen("inbox_manager.py", "watch", "watcher2", t) for t in targets
        ]
        for p in procs:
            p.communicate()

        with self._db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM watchers WHERE agent_id='watcher2'"
            ).fetchone()[0]
        self.assertEqual(n, 8)

    def test_concurrent_spawn_single_winner(self) -> None:
        """多个进程抢同一文件，只能有一个拿到锁"""
        procs = [
            self._popen("workspace_manager.py", "spawn", f"r{i}", "f1.py")
            for i in range(4)
        ]
        winners = 0
        outputs = []
        for p in procs:
            out, _ = p.communicate()
            outputs.append((p.returncode, out.strip()))
            if p.returncode == 0 and "开房成功" in out:
                winners += 1

        self.assertEqual(winners, 1, f"outputs={outputs}")
        with self._db() as conn:
            holders = conn.execute(
                "SELECT agent_id FROM locks WHERE resource='f1.py'"
            ).fetchall()
        self.assertEqual(len(holders), 1)

    def test_concurrent_finish_all_succeed(self) -> None:
        """4 个进程同时 finish 应当全部成功合并、清理隔间并释放锁"""
        for i in range(1, self.AGENTS + 1):
            agent = f"agent_{i}"
            self.assertEqual(
                self._run("workspace_manager.py", "spawn", agent, f"f{i}.py").returncode,
                0,
            )
            (self.repo / ".worktrees" / agent / f"f{i}.py").write_text(
                f"def fn{i}(x, y):\n    return x + y\n", encoding="utf-8"
            )

        procs = [
            self._popen("workspace_manager.py", "finish", f"agent_{i}", f"feat: {i}")
            for i in range(1, self.AGENTS + 1)
        ]
        failures = []
        for i, p in enumerate(procs, start=1):
            out, _ = p.communicate()
            if p.returncode != 0:
                failures.append((i, out.strip()))

        self.assertEqual(failures, [], f"并发 finish 存在失败：{failures}")

        with self._db() as conn:
            remaining_locks = conn.execute("SELECT COUNT(*) FROM locks").fetchone()[0]
            remaining_mutex = conn.execute("SELECT COUNT(*) FROM merge_mutex").fetchone()[0]
        self.assertEqual(remaining_locks, 0)
        self.assertEqual(remaining_mutex, 0)


if __name__ == "__main__":
    unittest.main()