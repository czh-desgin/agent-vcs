import argparse
import html
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import lock_manager

HISTORY_SCHEMA_VERSION = 1
VIEW_MARKER = "<!-- agent-vcs:review-view -->"
BACKTICK_HTML_ENTITY = "&" + "#96;"
TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
COMMIT_REF_PATTERN = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")
VALID_STATUSES = ("merged", "candidate", "discarded")
DEFAULT_TASK_ID = "unassigned"


def validate_task_id(task_id: str) -> bool:
    """校验 Task ID 格式（不含路径分隔符与 '..'），防止非法字符破坏 Markdown / Mermaid 输出"""
    if not TASK_ID_PATTERN.fullmatch(task_id) or ".." in task_id:
        print(
            f"[错误] 非法的 task_id: '{task_id}'。"
            "仅允许字母/数字开头，后续包含字母、数字、下划线、单个点或短横线（最长 64 字符，禁止 '/' 与 '..'）。"
        )
        return False
    return True


def validate_commit_ref(ref: str, field_name: str = "commit_sha") -> bool:
    """校验提交 SHA 或引用标识，防止空白、换行或 SQL/Mermaid 特殊字符注入"""
    if not COMMIT_REF_PATTERN.fullmatch(ref):
        print(
            f"[错误] 非法的 {field_name}: '{ref}'。"
            "仅允许字母/数字开头，后续包含字母、数字、点、下划线或短横线（最长 64 字符）。"
        )
        return False
    return True


def validate_status(status: str) -> bool:
    if status not in VALID_STATUSES:
        print(f"[错误] 非法状态 '{status}'，仅支持：{', '.join(VALID_STATUSES)}")
        return False
    return True


def ensure_history_schema(conn: sqlite3.Connection) -> None:
    """按需创建 schema_meta 与 task_commits 表并记录版本号，为后续字段迁移预留入口"""
    meta_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
    ).fetchone()
    if meta_exists is not None:
        ver_row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'history_schema_version'"
        ).fetchone()
        if ver_row is not None and ver_row[0].isdigit() and int(ver_row[0]) >= HISTORY_SCHEMA_VERSION:
            return

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_commits (
                commit_sha TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                message TEXT NOT NULL,
                files_json TEXT NOT NULL,
                alternative_to TEXT,
                fixes TEXT,
                status TEXT NOT NULL DEFAULT 'merged',
                created_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_task_commits_task_created
            ON task_commits (task_id, created_at)
        """)
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('history_schema_version', ?)",
            (str(HISTORY_SCHEMA_VERSION),),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def get_conn() -> sqlite3.Connection:
    conn = lock_manager.get_conn()
    ensure_history_schema(conn)
    return conn


def _clean_optional_ref(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def record_commit(
    commit_sha: str,
    agent_id: str,
    message: str,
    files: list[str] | None = None,
    task_id: str | None = None,
    alternative_to: str | None = None,
    fixes: str | None = None,
    status: str | None = None,
) -> bool:
    """将一次提交的轻量语义元数据写入 task_commits 表。
    同一 commit_sha 重复登记时：未显式传入 status 则保留既有状态（不冲掉人工 mark 结论）。
    """
    sha = commit_sha.strip()
    if not validate_commit_ref(sha, "commit_sha"):
        return False
    if not lock_manager.validate_agent_id(agent_id):
        return False
    resolved_task = (task_id or "").strip() or DEFAULT_TASK_ID
    if not validate_task_id(resolved_task):
        return False
    if status is not None and not validate_status(status):
        return False

    alt_ref = _clean_optional_ref(alternative_to)
    if alt_ref is not None and not validate_commit_ref(alt_ref, "alternative_to"):
        return False
    fix_ref = _clean_optional_ref(fixes)
    if fix_ref is not None and not validate_commit_ref(fix_ref, "fixes"):
        return False

    insert_status = status if status is not None else "merged"
    files_json = json.dumps(sorted(set(files or [])), ensure_ascii=False)

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if status is None:
            conn.execute(
                """
                INSERT INTO task_commits (
                    commit_sha, task_id, agent_id, message, files_json,
                    alternative_to, fixes, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(commit_sha) DO UPDATE SET
                    task_id = excluded.task_id,
                    agent_id = excluded.agent_id,
                    message = excluded.message,
                    files_json = excluded.files_json,
                    alternative_to = COALESCE(excluded.alternative_to, task_commits.alternative_to),
                    fixes = COALESCE(excluded.fixes, task_commits.fixes)
                """,
                (
                    sha,
                    resolved_task,
                    agent_id,
                    message.strip() or "(no message)",
                    files_json,
                    alt_ref,
                    fix_ref,
                    insert_status,
                    time.time(),
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO task_commits (
                    commit_sha, task_id, agent_id, message, files_json,
                    alternative_to, fixes, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(commit_sha) DO UPDATE SET
                    task_id = excluded.task_id,
                    agent_id = excluded.agent_id,
                    message = excluded.message,
                    files_json = excluded.files_json,
                    alternative_to = COALESCE(excluded.alternative_to, task_commits.alternative_to),
                    fixes = COALESCE(excluded.fixes, task_commits.fixes),
                    status = excluded.status
                """,
                (
                    sha,
                    resolved_task,
                    agent_id,
                    message.strip() or "(no message)",
                    files_json,
                    alt_ref,
                    fix_ref,
                    insert_status,
                    time.time(),
                ),
            )
        conn.execute("COMMIT")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def mark_status(commit_ref: str, status: str) -> bool:
    """按完整或前缀 SHA 更新提交状态（merged / candidate / discarded），精确前缀匹配无 LIKE 通配风险"""
    ref = commit_ref.strip()
    if not validate_commit_ref(ref, "commit_sha"):
        return False
    if not validate_status(status):
        return False

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        matches = conn.execute(
            "SELECT commit_sha FROM task_commits WHERE commit_sha = ? OR substr(commit_sha, 1, length(?)) = ?",
            (ref, ref, ref),
        ).fetchall()
        if not matches:
            conn.execute("ROLLBACK")
            print(f"[错误] 未找到匹配的提交记录：{ref}")
            return False
        if len(matches) > 1:
            conn.execute("ROLLBACK")
            candidates = [m[0][:10] for m in matches[:5]]
            print(f"[错误] 提交前缀 '{ref}' 匹配到多条记录，请提供更长前缀：{candidates}")
            return False

        full_sha = matches[0][0]
        conn.execute(
            "UPDATE task_commits SET status = ? WHERE commit_sha = ?",
            (status, full_sha),
        )
        conn.execute("COMMIT")
        print(f"[史官] 已将提交 {full_sha[:8]} 状态更新为：{status}")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def fetch_commits(
    task_id: str | None = None,
    include_discarded: bool = False,
) -> list[dict[str, Any]]:
    """查询任务提交记录，按时间升序返回"""
    conn = get_conn()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id.strip())
        if not include_discarded:
            clauses.append("status != 'discarded'")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"""
            SELECT commit_sha, task_id, agent_id, message, files_json,
                   alternative_to, fixes, status, created_at
            FROM task_commits
            {where}
            ORDER BY created_at ASC, rowid ASC
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    for row in rows:
        try:
            files = json.loads(row[4])
            if not isinstance(files, list):
                files = []
        except json.JSONDecodeError:
            files = []
        results.append(
            {
                "commit_sha": row[0],
                "task_id": row[1],
                "agent_id": row[2],
                "message": row[3],
                "files": files,
                "alternative_to": row[5],
                "fixes": row[6],
                "status": row[7],
                "created_at": row[8],
            }
        )
    return results


def _group_by_task(commits: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """保持首次出现顺序将提交按 task_id 归组"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for c in commits:
        grouped.setdefault(c["task_id"], []).append(c)
    return list(grouped.items())


def list_tasks(
    task_id: str | None = None,
    include_discarded: bool = False,
) -> bool:
    """在终端打印按 Task ID 归组的提交摘要"""
    if task_id is not None and not validate_task_id(task_id):
        return False

    commits = fetch_commits(task_id=task_id, include_discarded=include_discarded)
    if not commits:
        scope = f"任务 {task_id} " if task_id else "当前仓库"
        print(f"[史官] {scope}暂无已记录的提交历史。")
        return True

    groups = _group_by_task(commits)
    print(f"[史官] 共 {len(groups)} 个任务，{len(commits)} 条提交：")
    for tid, items in groups:
        agents = sorted({i["agent_id"] for i in items})
        all_files = sorted({f for i in items for f in i["files"]})
        print(
            f"\n[任务 {tid}] {len(items)} 条提交 | 参与: {', '.join(agents)} | 涉及文件: {len(all_files)} 个"
        )
        for item in items:
            short = item["commit_sha"][:8]
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item["created_at"]))
            tags = [item["status"]]
            if item["alternative_to"]:
                tags.append(f"alt:{item['alternative_to'][:8]}")
            if item["fixes"]:
                tags.append(f"fixes:{item['fixes'][:8]}")
            tag_str = " | ".join(tags)
            first_line = item["message"].splitlines()[0]
            print(f"  - {short} [{tag_str}] ({ts}, {item['agent_id']}): {first_line}")
    return True


def _escape_md_inline(text: str) -> str:
    """转义 Markdown 行内文本中的 HTML 特殊字符与反引号，防止破坏 <details>/<summary> 或围栏"""
    cleaned = re.sub(r"[\r\n\t]+", " ", text).strip()
    return html.escape(cleaned, quote=False).replace("`", BACKTICK_HTML_ENTITY)


def _format_code_span(text: str) -> str:
    """使用 HTML <code> 安全包裹文件名等文本，免疫 </details> 与反引号注入"""
    cleaned = re.sub(r"[\r\n\t]+", " ", text).strip()
    safe = html.escape(cleaned, quote=False).replace("`", BACKTICK_HTML_ENTITY)
    return f"<code>{safe}</code>"


def _render_fenced_block(content: str, lang: str = "text") -> list[str]:
    """使用动态长度（至少 4 个反引号）渲染围栏代码块，正文原样输出避免二次转义"""
    runs = [len(m.group(0)) for m in re.finditer(r"`+", content)]
    fence_len = max(4, (max(runs) + 1) if runs else 4)
    fence = "`" * fence_len
    return [f"{fence}{lang}", content, fence]


def _sanitize_mermaid_label(text: str, max_len: int = 48) -> str:
    """清洗并转义 Mermaid 节点标签中的危险字符（含反斜杠、引号与括号），防止解析失败"""
    cleaned = re.sub(r"[\r\n\t]+", " ", text).strip()
    cleaned = (
        cleaned.replace("\\", "/")
        .replace('"', "'")
        .replace("`", "'")
        .replace("<", "(")
        .replace(">", ")")
        .replace("[", "(")
        .replace("]", ")")
        .replace("{", "(")
        .replace("}", ")")
        .replace(";", ",")
    )
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1] + "…"
    return cleaned.rstrip("\\").strip()


def _mermaid_node_id(prefix: str, raw: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    return f"{prefix}_{safe}"


def _resolve_sha_node(ref: str, sha_to_node: dict[str, str]) -> str | None:
    """支持用完整 SHA 或唯一短 SHA 前缀匹配已有 Mermaid 节点"""
    if ref in sha_to_node:
        return sha_to_node[ref]
    matches = [node for sha, node in sha_to_node.items() if sha.startswith(ref)]
    if len(matches) == 1:
        return matches[0]
    return None


def _get_main_repo_root() -> Path:
    res = subprocess.run(
        ["git", "-c", "core.quotepath=false", "worktree", "list", "--porcelain"],
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError("当前目录不在 Git 仓库中，无法定位主工作区。")
    blocks = res.stdout.strip().split("\n\n")
    if blocks and blocks[0].strip():
        for line in blocks[0].splitlines():
            if line.startswith("worktree "):
                return Path(line[len("worktree "):].strip()).resolve()
    raise RuntimeError("未能从 git worktree list 中解析出主仓库路径。")


def _git_commit_stat(commit_sha: str, repo_root: Path | None = None) -> str:
    """按需读取单条提交的 --stat 摘要，不可用时安全返回空串"""
    res = subprocess.run(
        ["git", "-c", "core.quotepath=false", "show", "--stat", "--format=", commit_sha],
        cwd=repo_root,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        return ""
    return res.stdout.strip()


def _git_commit_message(commit_sha: str, repo_root: Path | None = None) -> str:
    """从 Git 仓库读取指定提交的完整提交说明（供 --from-git 跨 shell 无损补录）"""
    res = subprocess.run(
        ["git", "-c", "core.quotepath=false", "log", "-1", "--format=%B", commit_sha],
        cwd=repo_root,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        detail = (res.stderr or "").strip()
        raise RuntimeError(f"无法从 Git 读取提交 {commit_sha} 的说明：{detail}")
    return res.stdout.strip()


def _git_commit_files(commit_sha: str, repo_root: Path | None = None) -> list[str]:
    """从 Git 仓库读取指定提交相对第一父提交改动的文件路径列表"""
    res = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "show",
            "--pretty=format:",
            "--name-only",
            "-m",
            "--first-parent",
            "-z",
            commit_sha,
        ],
        cwd=repo_root,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        return []
    return [p.strip("\r\n") for p in res.stdout.split("\0") if p.strip("\r\n")]


def _read_message_file(file_path: str) -> str:
    """读取 UTF-8 / GB18030 提交说明文件（供 --message-file 跨 shell 安全补录）"""
    path = Path(file_path)
    if not path.is_file():
        raise ValueError(f"找不到提交说明文件：{file_path}")
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc).replace("\r\n", "\n").replace("\r", "\n").strip()
        except UnicodeDecodeError:
            continue
    raise ValueError(f"无法解码提交说明文件（已尝试 UTF-8 / GB18030）：{file_path}")


def render_mermaid(commits: list[dict[str, Any]]) -> str:
    """将按 Task ID 归组的提交渲染为 Mermaid flowchart 图"""
    groups = _group_by_task(commits)
    lines = ["```mermaid", "flowchart TD"]

    sha_to_node: dict[str, str] = {}
    for idx, c in enumerate(commits, start=1):
        sha_to_node[c["commit_sha"]] = f"C{idx}"

    discarded_nodes: list[str] = []
    candidate_nodes: list[str] = []

    for g_idx, (tid, items) in enumerate(groups, start=1):
        sg_id = _mermaid_node_id(f"T{g_idx}", tid)
        sg_title = _sanitize_mermaid_label(f"Task: {tid}", max_len=60)
        lines.append(f'    subgraph {sg_id}["{sg_title}"]')
        prev_main_node: str | None = None
        for item in items:
            node_id = sha_to_node[item["commit_sha"]]
            short = item["commit_sha"][:7]
            msg = _sanitize_mermaid_label(item["message"], max_len=36)
            status_mark = "" if item["status"] == "merged" else f" ({item['status']})"
            label = f"{short} ({item['agent_id']}){status_mark}: {msg}"
            lines.append(f'        {node_id}["{label}"]')
            if item["status"] == "discarded":
                discarded_nodes.append(node_id)
            elif item["status"] == "candidate":
                candidate_nodes.append(node_id)

            is_mainline = not item["alternative_to"] and item["status"] != "discarded"
            if prev_main_node is not None and is_mainline:
                lines.append(f"        {prev_main_node} --> {node_id}")
            if is_mainline:
                prev_main_node = node_id
        lines.append("    end")

    external_nodes: dict[str, str] = {}

    def _get_or_create_target(ref: str) -> str:
        existing = _resolve_sha_node(ref, sha_to_node)
        if existing is not None:
            return existing
        if ref not in external_nodes:
            ext_id = f"EXT{len(external_nodes) + 1}"
            ext_label = _sanitize_mermaid_label(f"Ref: {ref[:12]}", max_len=32)
            lines.append(f'    {ext_id}(["{ext_label}"])')
            external_nodes[ref] = ext_id
        return external_nodes[ref]

    for item in commits:
        src_node = sha_to_node[item["commit_sha"]]
        if item["alternative_to"]:
            dst_node = _get_or_create_target(item["alternative_to"])
            if dst_node != src_node:
                lines.append(f"    {src_node} -.->|alternative_to| {dst_node}")
        if item["fixes"]:
            dst_node = _get_or_create_target(item["fixes"])
            if dst_node != src_node:
                lines.append(f"    {src_node} -.->|fixes| {dst_node}")

    if discarded_nodes:
        lines.append("    classDef discarded fill:#f3f4f6,stroke:#9ca3af,color:#6b7280,stroke-dasharray: 4 4")
        lines.append(f"    class {','.join(discarded_nodes)} discarded")
    if candidate_nodes:
        lines.append("    classDef candidate fill:#fef3c7,stroke:#d97706,color:#92400e")
        lines.append(f"    class {','.join(candidate_nodes)} candidate")

    lines.append("```")
    return "\n".join(lines)


def render_markdown_view(
    task_id: str | None = None,
    include_discarded: bool = False,
    include_diff_stats: bool = True,
) -> str:
    """生成面向人类的任务聚合 Markdown 审查视图（含 Mermaid 图 + 可折叠 <details> 任务卡片）"""
    if task_id is not None and not validate_task_id(task_id):
        raise ValueError(f"非法的 task_id: {task_id}")

    commits = fetch_commits(task_id=task_id, include_discarded=include_discarded)
    title_scope = f"（任务 {_format_code_span(task_id)}）" if task_id else ""
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    if not commits:
        return (
            f"# Agent-VCS 任务审查视图{title_scope}\n"
            f"{VIEW_MARKER}\n\n"
            f"> 生成时间：{now_str}\n\n"
            "当前没有可展示的任务提交记录。\n"
        )

    repo_root: Path | None = None
    if include_diff_stats:
        try:
            repo_root = _get_main_repo_root()
        except RuntimeError:
            repo_root = None

    groups = _group_by_task(commits)
    lines = [
        f"# Agent-VCS 任务审查视图{title_scope}",
        VIEW_MARKER,
        "",
        f"> 生成时间：{now_str} | 任务数：**{len(groups)}** | 提交数：**{len(commits)}**"
        + (" | 含已淘汰备选方案" if include_discarded else " | 已折叠隐藏淘汰方案"),
        "",
        "## 任务依赖与演化视图（Mermaid）",
        "",
        render_mermaid(commits),
        "",
        "## 任务折叠审查卡片",
        "",
    ]

    for tid, items in groups:
        safe_tid = _escape_md_inline(tid)
        agents = ", ".join(_escape_md_inline(a) for a in sorted({i["agent_id"] for i in items}))
        all_files = sorted({f for i in items for f in i["files"]})
        alt_count = sum(1 for i in items if i["alternative_to"])
        fix_count = sum(1 for i in items if i["fixes"])
        badges = [f"{len(items)} 提交", f"Agent: {agents}", f"{len(all_files)} 文件"]
        if alt_count:
            badges.append(f"{alt_count} 平行探索")
        if fix_count:
            badges.append(f"{fix_count} 缺陷修复")

        lines.append("<details>")
        lines.append(f"<summary><strong>Task: {safe_tid}</strong> — {' · '.join(badges)}</summary>")
        lines.append("")
        if all_files:
            file_list = ", ".join(_format_code_span(f) for f in all_files)
            lines.append(f"- **涉及文件**：{file_list}")
            lines.append("")

        for item in items:
            short = _escape_md_inline(item["commit_sha"][:8])
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item["created_at"]))
            meta_parts = [
                f"状态: {_format_code_span(item['status'])}",
                f"Agent: {_format_code_span(item['agent_id'])}",
                f"时间: {ts}",
            ]
            if item["alternative_to"]:
                meta_parts.append(
                    f"平行探索: {_format_code_span('alternative_to ' + item['alternative_to'][:8])}"
                )
            if item["fixes"]:
                meta_parts.append(
                    f"缺陷修复: {_format_code_span('fixes ' + item['fixes'][:8])}"
                )

            msg_lines = item["message"].splitlines()
            heading_raw = msg_lines[0].strip() if msg_lines else "(no message)"
            heading_safe = _escape_md_inline(heading_raw) or "(no message)"
            lines.append(f"### <code>{short}</code> — {heading_safe}")
            lines.append(f"- {' | '.join(meta_parts)}")
            if item["files"]:
                lines.append(f"- 改动文件：{', '.join(_format_code_span(f) for f in item['files'])}")

            extra_body = "\n".join(msg_lines[1:]).strip()
            if extra_body:
                lines.append("")
                lines.append("**补充说明：**")
                lines.append("")
                lines.extend(_render_fenced_block(extra_body, lang="text"))

            if include_diff_stats:
                stat = _git_commit_stat(item["commit_sha"], repo_root=repo_root)
                if stat:
                    lines.append("")
                    lines.extend(_render_fenced_block(stat, lang="text"))
            lines.append("")

        lines.append("</details>")
        lines.append("")

    return "\n".join(lines)


def _resolve_safe_output_path(output_path: str) -> Path:
    """限制导出路径必须位于当前主仓库内（保留原始文件名大小写），拦截任意层级的 .git / .worktrees 与目录"""
    cleaned = output_path.strip()
    if not cleaned:
        raise ValueError("输出路径不能为空。")

    repo_root = _get_main_repo_root()
    p = Path(cleaned)
    target = p.resolve() if p.is_absolute() else (repo_root / p).resolve()
    try:
        rel = target.relative_to(repo_root)
    except ValueError as e:
        raise ValueError(f"导出路径不在当前 Git 仓库内，已拒绝写入：{output_path}") from e

    if not rel.parts:
        raise ValueError(f"导出路径不能指向仓库根目录：{output_path}")
    if any(part.lower() in (".git", ".worktrees") for part in rel.parts):
        raise ValueError(f"禁止导出到任何 .git 或 .worktrees 目录内：{output_path}")
    if target.exists() and target.is_dir():
        raise ValueError(f"导出路径是一个已存在的目录，请指定具体文件名：{output_path}")
    return target


def _is_generated_review_file(path: Path) -> bool:
    """检查已有文件是否包含本工具的视图标记，防止静默覆盖源码或手工文档"""
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            head = f.read(512)
        return VIEW_MARKER in head
    except OSError:
        return False


def export_view(
    output_path: str | None = None,
    task_id: str | None = None,
    include_discarded: bool = False,
    include_diff_stats: bool = True,
    force: bool = False,
) -> str:
    """渲染审查视图；若指定 output_path 则安全写入仓库内文件（默认禁止覆盖非本工具产物）"""
    md = render_markdown_view(
        task_id=task_id,
        include_discarded=include_discarded,
        include_diff_stats=include_diff_stats,
    )
    if output_path:
        target = _resolve_safe_output_path(output_path)
        if target.exists() and not force and not _is_generated_review_file(target):
            raise ValueError(
                f"目标文件已存在且不是 agent-vcs 生成的审查视图，已拒绝覆盖：{output_path}"
                "（确认覆盖请传 --force / force=True）。"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(md, encoding="utf-8")
        print(f"[史官] 已导出任务审查视图到：{target}")
    return md


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent-VCS 史官：任务聚合元数据与审查视图生成器")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_log = sub.add_parser("log", help="按 Task ID 归组查看提交历史")
    p_log.add_argument("--task", dest="task_id", help="仅查看指定 Task ID")
    p_log.add_argument("--all", action="store_true", dest="include_discarded", help="包含已淘汰的备选方案")

    p_view = sub.add_parser("view", help="生成或导出 Markdown + Mermaid 任务折叠审查视图")
    p_view.add_argument("--task", dest="task_id", help="仅导出指定 Task ID")
    p_view.add_argument("--all", action="store_true", dest="include_discarded", help="包含已淘汰的备选方案")
    p_view.add_argument("--no-stat", action="store_true", help="跳过 git show --stat 差异统计")
    p_view.add_argument("-o", "--output", dest="output_path", help="输出 Markdown 文件路径（限主仓库内）")
    p_view.add_argument("--force", action="store_true", help="允许覆盖非本工具生成的已有文件")

    p_record = sub.add_parser("record", help="手动登记或补录一条提交")
    p_record.add_argument("commit_sha", help="提交 SHA")
    p_record.add_argument("agent_id", help="Agent 标识")
    p_record.add_argument("message", nargs="?", help="提交说明（与 --from-git / --message-file 三选一）")
    p_record.add_argument("--from-git", action="store_true", help="直接从 Git 提交读取说明与改动文件（跨 shell 免转义）")
    p_record.add_argument("--message-file", dest="message_file", help="从指定文本文件读取提交说明（跨 shell 免转义）")
    p_record.add_argument("--task", dest="task_id", default=DEFAULT_TASK_ID, help="所属 Task ID")
    p_record.add_argument("--alt", dest="alternative_to", help="指向平行探索对比的提交 SHA")
    p_record.add_argument("--fixes", dest="fixes", help="指向所修复 Bug 的历史提交 SHA")
    p_record.add_argument("--status", choices=VALID_STATUSES, default=None, help="提交状态（不填时新记录默认 merged，更新时保留已有状态）")
    p_record.add_argument("--files", nargs="*", default=[], help="涉及文件列表（--from-git 且未传时自动读取）")

    p_mark = sub.add_parser("mark", help="更新提交状态（merged / candidate / discarded）")
    p_mark.add_argument("commit_sha", help="完整或前缀提交 SHA")
    p_mark.add_argument("status", choices=VALID_STATUSES, help="目标状态")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        if args.cmd == "log":
            ok = list_tasks(task_id=args.task_id, include_discarded=args.include_discarded)
        elif args.cmd == "view":
            md = export_view(
                output_path=args.output_path,
                task_id=args.task_id,
                include_discarded=args.include_discarded,
                include_diff_stats=not args.no_stat,
                force=args.force,
            )
            if not args.output_path:
                # 仅在交互式终端预览时解码 HTML 实体；管道或重定向写文件时保持完整防注入转义
                print(html.unescape(md) if sys.stdout.isatty() else md)
            ok = True
        elif args.cmd == "record":
            sources = sum(
                bool(x)
                for x in (
                    args.message is not None,
                    args.from_git,
                    args.message_file is not None,
                )
            )
            if sources == 0:
                raise ValueError("请提供提交说明，或使用 --from-git / --message-file 指定来源。")
            if sources > 1:
                raise ValueError("位置参数 message、--from-git 与 --message-file 只能三选一。")

            files = list(args.files)
            if args.from_git:
                repo_root = _get_main_repo_root()
                resolved_message = _git_commit_message(args.commit_sha, repo_root=repo_root)
                if not files:
                    files = _git_commit_files(args.commit_sha, repo_root=repo_root)
            elif args.message_file is not None:
                resolved_message = _read_message_file(args.message_file)
            else:
                resolved_message = args.message

            ok = record_commit(
                commit_sha=args.commit_sha,
                agent_id=args.agent_id,
                message=resolved_message,
                files=files,
                task_id=args.task_id,
                alternative_to=args.alternative_to,
                fixes=args.fixes,
                status=args.status,
            )
            if ok:
                status_label = args.status or "merged/保留原状态"
                print(f"[史官] 已登记提交 {args.commit_sha[:8]} -> Task {args.task_id} ({status_label})")
        else:
            ok = mark_status(args.commit_sha, args.status)
        return 0 if ok else 1
    except (RuntimeError, ValueError) as e:
        print(f"[错误] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())