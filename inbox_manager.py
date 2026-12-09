import argparse
import sqlite3
import sys
import time

import lock_manager


def ensure_inbox_schema(conn: sqlite3.Connection) -> None:
    """按需创建 watchers 与 inbox 表，避免只读查询触发不必要的写事务"""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('watchers', 'inbox')"
    ).fetchall()
    if len(rows) == 2:
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS watchers (
                agent_id TEXT NOT NULL,
                resource TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (agent_id, resource)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient TEXT NOT NULL,
                sender TEXT NOT NULL,
                resource TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at REAL NOT NULL,
                read INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_inbox_recipient_read
            ON inbox (recipient, read)
        """)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def get_conn() -> sqlite3.Connection:
    conn = lock_manager.get_conn()
    ensure_inbox_schema(conn)
    return conn


def _normalize_resources(raw_resources: list[str]) -> list[str]:
    roots = lock_manager.get_worktree_roots()
    return list(
        dict.fromkeys(lock_manager.resolve_resource_path(r, roots) for r in raw_resources)
    )


def watch(agent_id: str, raw_resources: list[str]) -> bool:
    """为指定 Agent 订阅一个或多个文件的变更提醒"""
    if not lock_manager.validate_agent_id(agent_id):
        return False
    if not raw_resources:
        print("[错误] 请至少指定一个要关注的文件路径。")
        return False

    try:
        resources = _normalize_resources(raw_resources)
    except ValueError as e:
        print(f"[错误] {e}")
        return False

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        for res in resources:
            conn.execute(
                "INSERT OR IGNORE INTO watchers (agent_id, resource, created_at) VALUES (?, ?, ?)",
                (agent_id, res, now),
            )
        conn.execute("COMMIT")
        print(f"[关注] {agent_id} 已关注 {resources}")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def unwatch(agent_id: str, raw_resources: list[str] | None = None, remove_all: bool = False) -> bool:
    """取消关注指定文件，或使用 --all 清空该 Agent 的全部关注"""
    if not lock_manager.validate_agent_id(agent_id):
        return False
    if not remove_all and not raw_resources:
        print("[错误] 请指定要取消关注的文件路径，或使用 --all 清空全部关注。")
        return False

    resources: list[str] = []
    if not remove_all and raw_resources:
        try:
            resources = _normalize_resources(raw_resources)
        except ValueError as e:
            print(f"[错误] {e}")
            return False

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if remove_all:
            cur = conn.execute("DELETE FROM watchers WHERE agent_id = ?", (agent_id,))
        else:
            placeholders = ",".join("?" for _ in resources)
            cur = conn.execute(
                f"DELETE FROM watchers WHERE agent_id = ? AND resource IN ({placeholders})",
                (agent_id, *resources),
            )
        conn.execute("COMMIT")
        print(f"[取消关注] {agent_id} 已移除 {cur.rowcount} 条关注记录")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def clear_watchers(agent_id: str) -> int:
    """清空指定 Agent 的全部关注记录（供 abort/finish 收尾调用，返回删除条数）"""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("DELETE FROM watchers WHERE agent_id = ?", (agent_id,))
        conn.execute("COMMIT")
        return cur.rowcount
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def list_watchers(agent_id: str | None = None) -> bool:
    """查看关注列表（可按 agent_id 过滤）"""
    if agent_id is not None and not lock_manager.validate_agent_id(agent_id):
        return False

    conn = get_conn()
    try:
        if agent_id:
            rows = conn.execute(
                "SELECT resource, agent_id FROM watchers WHERE agent_id = ? ORDER BY resource",
                (agent_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT resource, agent_id FROM watchers ORDER BY resource, agent_id"
            ).fetchall()
    finally:
        conn.close()

    if not rows:
        target = f" {agent_id} " if agent_id else "当前仓库"
        print(f"[关注列表] {target}没有任何文件关注记录。")
        return True

    print("[关注列表]")
    for res, watcher in rows:
        print(f"  - {res} <- {watcher}")
    return True


def notify_watchers(sender: str, resource: str, summary: str) -> list[str]:
    """向关注指定文件的其他 Agent 投递变更提醒，返回实际收到通知的 Agent 列表"""
    if not lock_manager.validate_agent_id(sender):
        return []
    if not summary.strip():
        return []

    roots = lock_manager.get_worktree_roots()
    norm_res = lock_manager.resolve_resource_path(resource, roots)

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        rows = conn.execute(
            "SELECT agent_id FROM watchers WHERE resource = ? AND agent_id != ? ORDER BY agent_id",
            (norm_res, sender),
        ).fetchall()
        recipients = [r[0] for r in rows]

        for recipient in recipients:
            conn.execute(
                """
                INSERT INTO inbox (recipient, sender, resource, summary, created_at, read)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (recipient, sender, norm_res, summary.strip(), now),
            )
        conn.execute("COMMIT")
        return recipients
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def format_safepoint_banner(
    agent_id: str,
    max_items: int = 2,
    max_summary_lines: int = 6,
) -> str:
    """读取指定 Agent 的未读变更并拼装为限长的安全点提示条（无未读时返回空串，不打印 stdout）。
    默认仅展开最新 max_items 条、每条最多 max_summary_lines 行，其余折叠为计数，控制上下文 Token 成本。
    """
    if not lock_manager.AGENT_ID_PATTERN.fullmatch(agent_id):
        return ""

    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT id, sender, resource, summary
            FROM inbox
            WHERE recipient = ? AND read = 0
            ORDER BY id ASC
            """,
            (agent_id,),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return ""

    total = len(rows)
    shown = rows[-max_items:] if max_items > 0 and total > max_items else rows
    hidden = rows[: total - len(shown)]

    lines = [
        "============================================================",
        f"[安全点提醒] {agent_id} 有 {total} 条未读上游变更（处理后请调用 vcs_ack 确认）：",
    ]
    for msg_id, sender, res, summary in shown:
        lines.append(f"  #{msg_id} | 来自 {sender} | 文件: {res}")
        summary_lines = summary.splitlines()
        for line in summary_lines[:max_summary_lines]:
            lines.append(f"      {line}")
        if len(summary_lines) > max_summary_lines:
            omitted = len(summary_lines) - max_summary_lines
            lines.append(f"      ...（省略 {omitted} 行，调用 vcs_inbox {agent_id} 查看完整内容）")

    if hidden:
        id_range = (
            f"#{hidden[0][0]}"
            if len(hidden) == 1
            else f"#{hidden[0][0]}~#{hidden[-1][0]}"
        )
        lines.append(
            f"  … 另有 {len(hidden)} 条较早变更（{id_range}），调用 vcs_inbox {agent_id} 查看完整内容"
        )

    lines.append("============================================================")
    return "\n".join(lines)


def check_inbox(agent_id: str, include_read: bool = False) -> bool:
    """查看指定 Agent 的信箱（默认只看未读，传 --all 可看历史已读）"""
    if not lock_manager.validate_agent_id(agent_id):
        return False

    conn = get_conn()
    try:
        if include_read:
            rows = conn.execute(
                """
                SELECT id, sender, resource, summary, created_at, read
                FROM inbox
                WHERE recipient = ?
                ORDER BY id ASC
                """,
                (agent_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, sender, resource, summary, created_at, read
                FROM inbox
                WHERE recipient = ? AND read = 0
                ORDER BY id ASC
                """,
                (agent_id,),
            ).fetchall()
    finally:
        conn.close()

    if not rows:
        label = "全部" if include_read else "未读"
        print(f"[信箱] {agent_id} 没有{label}消息。")
        return True

    print(f"[信箱] {agent_id} 共 {len(rows)} 条消息：")
    for msg_id, sender, res, summary, ts, is_read in rows:
        time_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        tag = "已读" if is_read else "未读"
        print(f"  #{msg_id} [{tag}] {time_str} | 来自 {sender} | 文件: {res}")
        for line in summary.splitlines():
            print(f"      {line}")
    return True


def ack(agent_id: str, msg_ids: list[int] | None = None, ack_all: bool = False) -> bool:
    """将指定 Agent 信箱中的消息标记为已读"""
    if not lock_manager.validate_agent_id(agent_id):
        return False
    if not ack_all and not msg_ids:
        print("[错误] 请指定要标记已读的消息 ID，或使用 --all 全部标记已读。")
        return False

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if ack_all:
            cur = conn.execute(
                "UPDATE inbox SET read = 1 WHERE recipient = ? AND read = 0",
                (agent_id,),
            )
        else:
            unique_ids = list(dict.fromkeys(msg_ids or []))
            placeholders = ",".join("?" for _ in unique_ids)
            cur = conn.execute(
                f"UPDATE inbox SET read = 1 WHERE recipient = ? AND read = 0 AND id IN ({placeholders})",
                (agent_id, *unique_ids),
            )
        conn.execute("COMMIT")
        print(f"[已读] {agent_id} 已确认 {cur.rowcount} 条消息")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def prune_inbox(agent_id: str | None = None) -> bool:
    """清理已读（read = 1）的历史信箱消息，防止数据库长期膨胀"""
    if agent_id is not None and not lock_manager.validate_agent_id(agent_id):
        return False

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if agent_id:
            cur = conn.execute(
                "DELETE FROM inbox WHERE recipient = ? AND read = 1",
                (agent_id,),
            )
        else:
            cur = conn.execute("DELETE FROM inbox WHERE read = 1")
        conn.execute("COMMIT")
        target = agent_id if agent_id else "全部 Agent"
        print(f"[清理] 已删除 {target} 的 {cur.rowcount} 条已读历史消息")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent-VCS 文件关注与变更信箱管理器")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_watch = sub.add_parser("watch", help="关注一个或多个文件")
    p_watch.add_argument("agent_id", help="Agent 标识")
    p_watch.add_argument("resources", nargs="+", help="要关注的文件路径")

    p_unwatch = sub.add_parser("unwatch", help="取消关注文件")
    p_unwatch.add_argument("agent_id", help="Agent 标识")
    p_unwatch.add_argument("resources", nargs="*", help="要取消关注的文件路径")
    p_unwatch.add_argument("--all", action="store_true", dest="remove_all", help="清空该 Agent 的全部关注")

    p_watchers = sub.add_parser("watchers", help="查看当前关注列表")
    p_watchers.add_argument("agent_id", nargs="?", help="按 Agent 过滤（可选）")

    p_notify = sub.add_parser("notify", help="手动向关注者投递变更通知（用于测试）")
    p_notify.add_argument("sender", help="触发变更的 Agent 标识")
    p_notify.add_argument("resource", help="发生变更的文件路径")
    p_notify.add_argument("summary", help="变更摘要内容")

    p_inbox = sub.add_parser("inbox", help="查看信箱消息")
    p_inbox.add_argument("agent_id", help="Agent 标识")
    p_inbox.add_argument("--all", action="store_true", dest="include_read", help="包含已读历史消息")

    p_ack = sub.add_parser("ack", help="将消息标记为已读")
    p_ack.add_argument("agent_id", help="Agent 标识")
    p_ack.add_argument("msg_ids", nargs="*", type=int, help="要标记已读的消息 ID")
    p_ack.add_argument("--all", action="store_true", dest="ack_all", help="全部标记已读")

    p_prune = sub.add_parser("prune", help="清理已读历史消息")
    p_prune.add_argument("agent_id", nargs="?", help="按收件人过滤（可选，不填则清理全部已读）")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        if args.cmd == "watch":
            ok = watch(args.agent_id, args.resources)
        elif args.cmd == "unwatch":
            ok = unwatch(args.agent_id, args.resources, remove_all=args.remove_all)
        elif args.cmd == "watchers":
            ok = list_watchers(args.agent_id)
        elif args.cmd == "notify":
            recipients = notify_watchers(args.sender, args.resource, args.summary)
            if recipients:
                print(f"[通知] 已向 {recipients} 投递关于 {args.resource} 的变更提醒")
            else:
                print(f"[通知] 没有其他 Agent 关注 {args.resource}，未投递消息。")
            ok = True
        elif args.cmd == "inbox":
            ok = check_inbox(args.agent_id, include_read=args.include_read)
        elif args.cmd == "ack":
            ok = ack(args.agent_id, args.msg_ids, ack_all=args.ack_all)
        else:
            ok = prune_inbox(args.agent_id)
        return 0 if ok else 1
    except (RuntimeError, ValueError) as e:
        print(f"[错误] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())