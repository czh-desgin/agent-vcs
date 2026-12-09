import argparse
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

AGENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SYNC_HINTS = ("onedrive", "dropbox", "坚果云", "nutstore", "googledrive", "icloud")
# 过期锁行保留窗口（秒）：大于 reap 默认宽限期（600s），避免其他 Agent 加锁 GC 架空宽限判定
EXPIRED_LOCK_RETENTION_SECONDS = 3600
_WAL_WARNED = False


def validate_agent_id(agent_id: str) -> bool:
    """白名单校验 agent_id，防止路径穿越和非法分支名"""
    if not AGENT_ID_PATTERN.fullmatch(agent_id):
        print(
            f"[错误] 非法的 agent_id: '{agent_id}'。"
            "仅允许字母/数字开头，后续包含字母、数字、下划线或短横线（最长 64 字符）。"
        )
        return False
    return True


def get_db_path() -> str:
    """强制使用绝对路径定位 Git 公共目录下的 repo.db，不在仓库内则直接报错"""
    try:
        common_dir = subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            encoding="utf-8",
            errors="replace",
            stderr=subprocess.DEVNULL,
        ).strip()
        return str(Path(common_dir) / "repo.db")
    except subprocess.CalledProcessError as e:
        raise RuntimeError("当前目录不在 Git 仓库中，无法定位 .git/repo.db。") from e


def normalize_path(res: str) -> str:
    """统一路径格式：洗成正斜杠相对路径；Windows 下统一小写防止大小写绕过"""
    cleaned = res.replace("\\", "/")
    norm = Path(os.path.normpath(cleaned)).as_posix()
    if os.name == "nt":
        norm = norm.lower()
    return norm


def get_worktree_roots() -> list[Path]:
    """获取当前仓库所有工作区根路径（按目录深度降序，优先匹配具体 worktree 隔间）"""
    res = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError("当前目录不在 Git 仓库中，无法解析仓库路径。")

    roots: list[Path] = []
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            roots.append(Path(line[len("worktree "):].strip()).resolve())
    roots.sort(key=lambda p: len(p.parts), reverse=True)
    return roots


def resolve_resource_path(res: str, roots: list[Path]) -> str:
    """将仓库内绝对路径或相对路径统一归一化为仓库相对路径，拒绝仓库外路径"""
    cleaned = res.strip()
    if not cleaned:
        raise ValueError("资源路径不能为空。")

    p = Path(cleaned)
    if p.is_absolute():
        resolved = p.resolve()
        rel: Path | None = None
        for root in roots:
            try:
                rel = resolved.relative_to(root)
                break
            except ValueError:
                continue
        if rel is None:
            raise ValueError(f"绝对路径不在当前 Git 仓库内，无法加锁：{res}")
        norm = normalize_path(rel.as_posix())
    else:
        norm = normalize_path(cleaned)

    if norm in ("", ".") or norm == ".." or norm.startswith("../"):
        raise ValueError(f"非法资源路径（不能指向仓库根目录或越出仓库外）：{res}")
    return norm


def _wal_disable_reason(db_path: str) -> str | None:
    """检查是否因环境变量、网络盘或云同步目录而禁用 WAL"""
    if os.environ.get("AGENT_VCS_WAL") == "0":
        return "环境变量 AGENT_VCS_WAL=0"
    if db_path.startswith("\\\\") or db_path.startswith("//"):
        return "检测到网络共享路径 (UNC)"
    lower_path = db_path.lower()
    for hint in SYNC_HINTS:
        if hint in lower_path:
            return f"检测到云同步目录特征 ({hint})"
    return None


def _set_journal_mode_with_retry(
    conn: sqlite3.Connection, target_mode: str, retries: int = 25
) -> None:
    """多进程冷启动同时建库时，安全重试 PRAGMA journal_mode 切换"""
    for attempt in range(retries):
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if mode.lower() != target_mode:
                conn.execute(f"PRAGMA journal_mode = {target_mode.upper()}")
            return
        except sqlite3.OperationalError as e:
            err = str(e).lower()
            if ("locked" not in err and "busy" not in err) or attempt == retries - 1:
                raise
            time.sleep(random.uniform(0.01, 0.05))


def ensure_schema(conn: sqlite3.Connection, db_path: str):
    """按需开启 WAL（规避网络盘与云同步目录）并建表，兼容多进程同时冷启动建库"""
    global _WAL_WARNED
    disable_reason = _wal_disable_reason(db_path)
    target_mode = "delete" if disable_reason else "wal"
    if disable_reason and not _WAL_WARNED:
        print(f"[提示] 已关闭 SQLite WAL 模式（原因：{disable_reason}），改用 DELETE 日志模式。")
        _WAL_WARNED = True

    _set_journal_mode_with_retry(conn, target_mode)

    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('locks', 'merge_mutex')"
    ).fetchall()
    if len(rows) == 2:
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS locks (
                resource TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS merge_mutex (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                agent_id TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
        """)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def get_conn() -> sqlite3.Connection:
    db_path = get_db_path()
    conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 5000")
    ensure_schema(conn, db_path)
    return conn


def acquire_merge_mutex(agent_id: str, ttl: int = 30, wait_timeout: float = 15.0) -> bool:
    """获取主分支合并互斥锁（独立表，不与文件路径锁重叠），防止并发 finish 争抢主工作区索引"""
    if not validate_agent_id(agent_id):
        return False

    deadline = time.monotonic() + max(0.0, wait_timeout)
    while True:
        conn = get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            conn.execute("DELETE FROM merge_mutex WHERE expires_at < ?", (now,))
            row = conn.execute("SELECT agent_id FROM merge_mutex WHERE id = 1").fetchone()
            if row is None or row[0] == agent_id:
                conn.execute(
                    "INSERT OR REPLACE INTO merge_mutex (id, agent_id, expires_at) VALUES (1, ?, ?)",
                    (agent_id, now + ttl),
                )
                conn.execute("COMMIT")
                return True
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        if time.monotonic() >= deadline:
            return False
        time.sleep(random.uniform(0.04, 0.12))


def release_merge_mutex(agent_id: str) -> None:
    """释放当前 Agent 持有的主分支合并互斥锁"""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM merge_mutex WHERE id = 1 AND agent_id = ?",
            (agent_id,),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_active_merge_mutex_owner() -> str | None:
    """查询当前处于有效租约内的合并互斥锁持有者（用于 reap 执行前复查防误伤）"""
    conn = get_conn()
    try:
        now = time.time()
        row = conn.execute(
            "SELECT agent_id FROM merge_mutex WHERE id = 1 AND expires_at >= ?",
            (now,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def get_lock_snapshot() -> tuple[dict[str, float], str | None]:
    """单次连接批量查询 (每个 Agent 的最大锁过期时间戳映射, 当前有效合并互斥锁持有者)，
    避免 reap 按隔间数线性建连。
    """
    conn = get_conn()
    try:
        now = time.time()
        lock_rows = conn.execute(
            "SELECT agent_id, MAX(expires_at) FROM locks GROUP BY agent_id"
        ).fetchall()
        agent_max_exp = {row[0]: float(row[1]) for row in lock_rows}
        mutex_row = conn.execute(
            "SELECT agent_id FROM merge_mutex WHERE id = 1 AND expires_at >= ?",
            (now,),
        ).fetchone()
        merge_owner = mutex_row[0] if mutex_row else None
        return agent_max_exp, merge_owner
    finally:
        conn.close()


def declare_lock(agent_id: str, raw_resources: list[str], ttl: int = 60) -> bool:
    if not validate_agent_id(agent_id):
        return False
    if not raw_resources:
        print("[错误] 请至少指定一个要锁定的文件路径。")
        return False
    if ttl <= 0:
        print("[错误] 租约时间 ttl 必须大于 0。")
        return False

    try:
        roots = get_worktree_roots()
        resources = list(
            dict.fromkeys(resolve_resource_path(r, roots) for r in raw_resources)
        )
    except ValueError as e:
        print(f"[错误] {e}")
        return False

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()

        # 仅清理超出保留窗口的陈旧过期行，近期过期行留作 reap 宽限期基准
        conn.execute(
            "DELETE FROM locks WHERE expires_at < ?",
            (now - EXPIRED_LOCK_RETENTION_SECONDS,),
        )

        # 冲突检查显式限定 expires_at >= now，避免保留中的已过期行误拦新加锁
        placeholders = ",".join("?" for _ in resources)
        conflicts = conn.execute(
            f"SELECT resource, agent_id FROM locks WHERE resource IN ({placeholders}) AND agent_id != ? AND expires_at >= ?",
            (*resources, agent_id, now),
        ).fetchall()

        if conflicts:
            conn.execute("ROLLBACK")
            print(f"[等待] {agent_id} 抢锁失败，以下资源被占用：")
            for res, owner in conflicts:
                print(f"  - {res} (当前持有者: {owner})")
            return False

        for res in resources:
            conn.execute(
                "INSERT OR REPLACE INTO locks (resource, agent_id, expires_at) VALUES (?, ?, ?)",
                (res, agent_id, now + ttl),
            )
        conn.execute("COMMIT")
        print(f"[成功] {agent_id} 已锁定 {resources} (租约 {ttl} 秒)")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def touch_locks(agent_id: str, min_ttl: int = 300) -> int:
    """静默为指定 Agent 当前仍有效的锁续期（供显式心跳保活）。
    不会复活已过期锁，也不会缩短剩余时间超过 min_ttl 的既有租约。
    """
    if min_ttl <= 0 or not AGENT_ID_PATTERN.fullmatch(agent_id):
        return 0

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        conn.execute(
            "DELETE FROM locks WHERE expires_at < ?",
            (now - EXPIRED_LOCK_RETENTION_SECONDS,),
        )
        cur = conn.execute(
            "UPDATE locks SET expires_at = MAX(expires_at, ?) WHERE agent_id = ? AND expires_at >= ?",
            (now + min_ttl, agent_id, now),
        )
        conn.execute("COMMIT")
        return cur.rowcount
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def renew(agent_id: str, ttl: int = 60) -> bool:
    """为指定 Agent 当前仍有效的锁续期，若期间有部分锁已过期则明确告警"""
    if not validate_agent_id(agent_id):
        return False
    if ttl <= 0:
        print("[错误] 续期时间 ttl 必须大于 0。")
        return False

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()

        total_before = conn.execute(
            "SELECT COUNT(*) FROM locks WHERE agent_id = ?", (agent_id,)
        ).fetchone()[0]

        conn.execute(
            "DELETE FROM locks WHERE expires_at < ?",
            (now - EXPIRED_LOCK_RETENTION_SECONDS,),
        )
        cur = conn.execute(
            "UPDATE locks SET expires_at = ? WHERE agent_id = ? AND expires_at >= ?",
            (now + ttl, agent_id, now),
        )
        conn.execute("COMMIT")

        renewed = cur.rowcount
        expired_dropped = total_before - renewed

        if renewed == 0:
            if expired_dropped > 0:
                print(f"[失败] {agent_id} 原有 {total_before} 把锁已全部过期，无法续期。")
            else:
                print(f"[失败] {agent_id} 当前没有可续期的有效锁（未加锁）。")
            return False

        if expired_dropped > 0:
            print(
                f"[警告] {agent_id} 原有 {total_before} 把锁，其中 {expired_dropped} 把已过期，"
                f"仅 {renewed} 把成功续期 {ttl} 秒！"
            )
        else:
            print(f"[续期] {agent_id} 的 {renewed} 把锁已续期 {ttl} 秒")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def unlock(agent_id: str) -> bool:
    """释放指定 Agent 的锁（不做正则拦截，确保历史脏锁也能安全释放）"""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("DELETE FROM locks WHERE agent_id = ?", (agent_id,))
        conn.execute("COMMIT")
        print(f"[解锁] {agent_id} 已释放 {cur.rowcount} 把锁")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_agent_locks(agent_id: str) -> set[str]:
    """查询某个 Agent 当前仍处于有效租约内的已锁文件集合"""
    if not validate_agent_id(agent_id):
        return set()

    conn = get_conn()
    try:
        now = time.time()
        rows = conn.execute(
            "SELECT resource FROM locks WHERE agent_id = ? AND expires_at >= ?",
            (agent_id, now),
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        conn.close()


def status() -> bool:
    db_path = get_db_path()
    conn = get_conn()
    try:
        now = time.time()
        active_rows = conn.execute(
            "SELECT resource, agent_id, expires_at FROM locks WHERE expires_at >= ? ORDER BY resource",
            (now,),
        ).fetchall()
        expired_count = conn.execute(
            "SELECT COUNT(*) FROM locks WHERE expires_at < ?",
            (now,),
        ).fetchone()[0]
    finally:
        conn.close()

    print(f"[数据库位置] {db_path}")
    if not active_rows:
        if expired_count > 0:
            print("[状态] 当前仓库无活跃锁。")
        else:
            print("[状态] 当前仓库完全空闲，无锁。")
    else:
        print("[状态] 当前活跃锁：")
        for res, owner, exp in active_rows:
            left = max(0, int(exp - now))
            print(f"  - {res} -> {owner} (剩余 {left}s)")

    if expired_count > 0:
        print(f"[提示] 过期待清理：{expired_count} 条（保留窗内）")
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent-VCS SQLite 资源锁管理器")
    sub = parser.add_subparsers(dest="cmd")

    p_lock = sub.add_parser("lock", help="原子抢锁")
    p_lock.add_argument("agent_id", help="Agent 标识")
    p_lock.add_argument("resources", nargs="+", help="要锁定的文件路径列表")
    p_lock.add_argument("--ttl", type=int, default=60, help="租约秒数（默认 60）")

    p_renew = sub.add_parser("renew", help="为已有有效锁续期")
    p_renew.add_argument("agent_id", help="Agent 标识")
    p_renew.add_argument("--ttl", type=int, default=60, help="续期秒数（默认 60）")

    p_unlock = sub.add_parser("unlock", help="释放指定 Agent 的全部锁")
    p_unlock.add_argument("agent_id", help="Agent 标识")

    sub.add_parser("status", help="查看当前锁状态")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    cmd = args.cmd or "status"

    try:
        if cmd == "lock":
            ok = declare_lock(args.agent_id, args.resources, ttl=args.ttl)
        elif cmd == "renew":
            ok = renew(args.agent_id, ttl=args.ttl)
        elif cmd == "unlock":
            ok = unlock(args.agent_id)
        else:
            ok = status()
        return 0 if ok else 1
    except RuntimeError as e:
        print(f"[错误] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())