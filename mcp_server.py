import io
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    from mcp.server.mcpserver import MCPServer  # mcp 2.x
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[assignment]  # mcp 1.x

import ast_analyzer  # noqa: E402
import history_manager  # noqa: E402
import inbox_manager  # noqa: E402
import lock_manager  # noqa: E402
import workspace_manager  # noqa: E402

mcp = MCPServer("agent-vcs")

_ORIG_STDERR = sys.stderr
_STREAM_LOCK = threading.Lock()
_CHDIR_LOCK = threading.Lock()
_AUTO_RENEW_MIN_TTL = 300
_MCP_MAX_INLINE_COMMITS = 20
_MCP_MAX_INLINE_CHARS = 12000


class _ThreadRoutedStream:
    """按线程路由 stdout/stderr：工具调用线程写入各自的 StringIO，其它线程透传至原始流。
    彻底消除全局串行锁，保证多 Agent 并发调用既不串台也不互相阻塞。
    """

    def __init__(self, fallback: Any) -> None:
        self._fallback = fallback
        self._local = threading.local()

    def _target(self) -> Any:
        buf = getattr(self._local, "buf", None)
        return buf if buf is not None else self._fallback

    def swap_buffer(self, buf: io.StringIO | None) -> io.StringIO | None:
        prev = getattr(self._local, "buf", None)
        self._local.buf = buf
        return prev

    def write(self, data: str) -> int:
        return self._target().write(data)

    def writelines(self, lines: Any) -> None:
        self._target().writelines(lines)

    def flush(self) -> None:
        self._target().flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fallback, name)


def _ensure_routed_streams() -> tuple[_ThreadRoutedStream, _ThreadRoutedStream]:
    """惰性包装当前 sys.stdout / sys.stderr，兼容测试中的 contextlib.redirect_stdout"""
    with _STREAM_LOCK:
        if not isinstance(sys.stdout, _ThreadRoutedStream):
            sys.stdout = _ThreadRoutedStream(sys.stdout)  # type: ignore[assignment]
        if not isinstance(sys.stderr, _ThreadRoutedStream):
            sys.stderr = _ThreadRoutedStream(sys.stderr)  # type: ignore[assignment]
        return sys.stdout, sys.stderr


def _log_stderr(msg: str) -> None:
    """向进程原始 stderr 打印运维告警（独立于 MCP JSON-RPC stdout 通道）"""
    try:
        _ORIG_STDERR.write(f"[agent-vcs-mcp] {msg}\n")
        _ORIG_STDERR.flush()
    except Exception:
        pass


def _apply_configured_repo_dir() -> None:
    """若通过环境变量 AGENT_VCS_REPO 指定了目标仓库目录且尚未切换，则切换到该目录"""
    repo_dir = os.environ.get("AGENT_VCS_REPO", "").strip()
    if not repo_dir:
        return
    target = Path(repo_dir).resolve()
    try:
        if Path.cwd().resolve() == target:
            return
    except OSError:
        pass
    with _CHDIR_LOCK:
        try:
            if Path.cwd().resolve() != target:
                os.chdir(target)
        except OSError:
            os.chdir(target)


def _capture_call(
    func: Callable[..., object],
    *args: object,
    agent_id: str | None = None,
    auto_renew: bool = False,
    inject_inbox: bool = False,
    **kwargs: object,
) -> str:
    """无全局阻塞地拦截当前线程的 stdout/stderr，并按需执行受控续约与限长安全点注入"""
    out_stream, err_stream = _ensure_routed_streams()
    buf = io.StringIO()
    prev_out = out_stream.swap_buffer(buf)
    prev_err = err_stream.swap_buffer(buf)
    try:
        _apply_configured_repo_dir()
        result = func(*args, **kwargs)
    except Exception as e:
        captured = buf.getvalue().strip()
        prefix = f"{captured}\n" if captured else ""
        body = f"{prefix}[错误] {e}"
    else:
        output = buf.getvalue().strip()
        if output:
            body = output
        elif isinstance(result, bool):
            body = "[成功] 操作完成。" if result else "[失败] 操作未完成。"
        else:
            body = str(result) if result is not None else "[成功] 操作完成。"
    finally:
        out_stream.swap_buffer(prev_out)
        err_stream.swap_buffer(prev_err)

    warnings: list[str] = []

    if agent_id and auto_renew:
        try:
            lock_manager.touch_locks(agent_id, min_ttl=_AUTO_RENEW_MIN_TTL)
        except Exception as e:
            _log_stderr(f"auto_renew 失败 (agent_id={agent_id}): {e}")
            warnings.append(
                f"[警告] 本次自动续约失败（{e}），你的锁可能即将过期，请立即手动调用 vcs_heartbeat 或 vcs_renew！"
            )

    if agent_id and inject_inbox:
        try:
            banner = inbox_manager.format_safepoint_banner(agent_id)
            if banner:
                warnings.append(banner)
        except Exception as e:
            _log_stderr(f"safepoint 注入失败 (agent_id={agent_id}): {e}")

    if warnings:
        return "\n\n".join([*warnings, body])
    return body


# ==================== 1. 隔离工作区与交付工作流 ====================


@mcp.tool()
def vcs_spawn(
    agent_id: str,
    resources: list[str],
    ttl: int = 300,
    auto_watch: bool = True,
) -> str:
    """为指定 Agent 原子抢占文件锁并创建独立的 Git worktree 隔间（.worktrees/<agent_id>）。
    默认自动扫描所锁 .py 文件的本地导入依赖并加入关注列表，并只读巡检过期空隔间（不自动删除）。
    """
    return _capture_call(
        workspace_manager.spawn,
        agent_id,
        resources,
        ttl=ttl,
        auto_watch=auto_watch,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=True,
    )


@mcp.tool()
def vcs_finish(
    agent_id: str,
    message: str,
    task_id: str | None = None,
    alternative_to: str | None = None,
    fixes: str | None = None,
) -> str:
    """对指定 Agent 的隔间执行越界修改安检、提交并合并回主分支，随后自动清理隔间与锁。
    建议传入 task_id（如 TASK-01）由史官按任务归组；平行探索或修 Bug 时可选填 alternative_to / fixes。
    """
    return _capture_call(
        workspace_manager.finish,
        agent_id,
        message,
        task_id=task_id,
        alternative_to=alternative_to,
        fixes=fixes,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=True,
    )


@mcp.tool()
def vcs_abort(agent_id: str) -> str:
    """放弃当前任务：强制删除指定 Agent 的 worktree 隔间、临时分支、关注订阅并释放全部文件锁。"""
    return _capture_call(
        workspace_manager.abort,
        agent_id,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=False,
    )


@mcp.tool()
def vcs_reap(
    dry_run: bool = False,
    force: bool = False,
    grace_seconds: int = workspace_manager.DEFAULT_REAP_GRACE_SECONDS,
) -> str:
    """清理锁已过期且超过宽限期的空僵尸 worktree 隔间。
    默认具备六道保护闸（有效锁、合并中、宽限期/mtime 回退、外来仓库、未合并提交、未提交改动）；force=True 才强制清理。
    """
    return _capture_call(
        workspace_manager.reap,
        dry_run=dry_run,
        force=force,
        grace_seconds=grace_seconds,
    )


@mcp.tool()
def vcs_list() -> str:
    """纯只读查询：列出当前仓库所有活跃的 Git worktree 工作区（不续约、不注入）。"""
    return _capture_call(workspace_manager.list_workspaces)


# ==================== 2. 细粒度文件锁与显式心跳 ====================


@mcp.tool()
def vcs_lock(agent_id: str, resources: list[str], ttl: int = 60) -> str:
    """为同一 Agent 追加锁定新的文件路径（原子全有或全无），适合任务中途需要修改额外文件时补锁。"""
    return _capture_call(
        lock_manager.declare_lock,
        agent_id,
        resources,
        ttl=ttl,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=True,
    )


@mcp.tool()
def vcs_renew(agent_id: str, ttl: int = 60) -> str:
    """为指定 Agent 当前仍有效的锁重置租约时间（秒）。"""
    return _capture_call(
        lock_manager.renew,
        agent_id,
        ttl=ttl,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=True,
    )


@mcp.tool()
def vcs_heartbeat(agent_id: str, ttl: int = 300) -> str:
    """显式报活：延长指定 Agent 当前有效锁的租约（只延长不缩短），并拉取最新未读的上游变更安全点提醒。"""
    def _beat() -> None:
        if not lock_manager.validate_agent_id(agent_id):
            return
        if ttl <= 0:
            print("[错误] 续约时间 ttl 必须大于 0。")
            return
        renewed = lock_manager.touch_locks(agent_id, min_ttl=ttl)
        if renewed > 0:
            print(f"[心跳] {agent_id} 已保活 {renewed} 把有效锁（至少延续至 {ttl} 秒后）")
        else:
            print(f"[心跳] {agent_id} 当前没有持有中的有效锁。")

    return _capture_call(
        _beat,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=True,
    )


@mcp.tool()
def vcs_unlock(agent_id: str) -> str:
    """手动释放指定 Agent 持有的全部文件锁。"""
    return _capture_call(
        lock_manager.unlock,
        agent_id,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=False,
    )


@mcp.tool()
def vcs_status() -> str:
    """纯只读查询：查看当前仓库所有活跃文件锁及其剩余租约时间（不续约、不注入）。"""
    return _capture_call(lock_manager.status)


# ==================== 3. 文件关注与接口变更信箱 ====================


@mcp.tool()
def vcs_watch(agent_id: str, resources: list[str]) -> str:
    """订阅一个或多个文件的变更提醒。当其他 Agent 修改这些文件的对外接口并 finish 后，本 Agent 信箱会收到通知。"""
    return _capture_call(
        inbox_manager.watch,
        agent_id,
        resources,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=True,
    )


@mcp.tool()
def vcs_unwatch(
    agent_id: str,
    resources: list[str] | None = None,
    remove_all: bool = False,
) -> str:
    """取消指定 Agent 对某些文件的关注；若 remove_all=True 则清空该 Agent 的全部关注。"""
    return _capture_call(
        inbox_manager.unwatch,
        agent_id,
        resources,
        remove_all=remove_all,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=True,
    )


@mcp.tool()
def vcs_inbox(agent_id: str, include_read: bool = False) -> str:
    """检查指定 Agent 的消息信箱（默认只返回未读变更；不触发锁续约，保活请显式调用 vcs_heartbeat）。"""
    return _capture_call(
        inbox_manager.check_inbox,
        agent_id,
        include_read=include_read,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=False,
    )


@mcp.tool()
def vcs_ack(
    agent_id: str,
    msg_ids: list[int] | None = None,
    ack_all: bool = False,
) -> str:
    """将指定 Agent 信箱中的消息标记为已读（不触发锁续约，保活请显式调用 vcs_heartbeat）。"""
    return _capture_call(
        inbox_manager.ack,
        agent_id,
        msg_ids,
        ack_all=ack_all,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=False,
    )


# ==================== 4. Python 接口签名预览 ====================


@mcp.tool()
def vcs_inspect(file_path: str) -> str:
    """纯只读查询：提取指定 Python 文件的对外类与函数签名清单（忽略内部实现细节，不续约、不注入）。"""
    def _inspect() -> None:
        path = Path(file_path)
        sigs = ast_analyzer.extract_signatures(
            ast_analyzer._read_text(path), filename=str(path)
        )
        print(f"[接口清单] {ast_analyzer._display_path(path)}（共 {len(sigs)} 项）：")
        for name, sig in sigs.items():
            print(f"  - {name}: {sig}")

    return _capture_call(_inspect)


# ==================== 5. 史官：任务聚合历史与审查视图 ====================


@mcp.tool()
def vcs_history(
    task_id: str | None = None,
    include_discarded: bool = False,
) -> str:
    """纯只读查询：按 Task ID 归组查看提交历史（默认隐藏已淘汰的备选方案，不续约、不注入）。"""
    return _capture_call(
        history_manager.list_tasks,
        task_id=task_id,
        include_discarded=include_discarded,
    )


@mcp.tool()
def vcs_review_view(
    task_id: str | None = None,
    include_discarded: bool = False,
    output_path: str | None = None,
    include_diff_stats: bool = False,
    force: bool = False,
) -> str:
    """生成面向人类的任务聚合 Markdown 审查视图（含 Mermaid 任务关系图与 <details> 折叠卡片）。
    默认关闭逐条 git --stat 以节省延迟；不传 output_path 且超过内联阈值时自动降级为摘要并提示落盘。
    传入主仓库内相对路径 output_path（如 REVIEW.md）时写入文件；覆盖非本工具产物需传 force=True。
    """
    def _run() -> str | None:
        if output_path:
            history_manager.export_view(
                output_path=output_path,
                task_id=task_id,
                include_discarded=include_discarded,
                include_diff_stats=include_diff_stats,
                force=force,
            )
            return None

        if task_id is not None and not history_manager.validate_task_id(task_id):
            return None

        commits = history_manager.fetch_commits(
            task_id=task_id,
            include_discarded=include_discarded,
        )
        if len(commits) > _MCP_MAX_INLINE_COMMITS:
            print(
                f"[提示] 共 {len(commits)} 条提交，超过 MCP 内联阈值（{_MCP_MAX_INLINE_COMMITS} 条），"
                '为避免占用过多上下文已切换为任务摘要。请传入 task_id 缩小范围，或指定 output_path="REVIEW.md" 落盘查看。\n'
            )
            history_manager.list_tasks(
                task_id=task_id,
                include_discarded=include_discarded,
            )
            return None

        md = history_manager.render_markdown_view(
            task_id=task_id,
            include_discarded=include_discarded,
            include_diff_stats=include_diff_stats,
        )
        if len(md) > _MCP_MAX_INLINE_CHARS:
            print(
                f"[提示] 视图正文长度（{len(md)} 字符）超过 MCP 内联上限（{_MCP_MAX_INLINE_CHARS} 字符），"
                '已切换为任务摘要。请传入 task_id 缩小范围，或指定 output_path="REVIEW.md" 落盘查看。\n'
            )
            history_manager.list_tasks(
                task_id=task_id,
                include_discarded=include_discarded,
            )
            return None
        return md

    return _capture_call(_run)


@mcp.tool()
def vcs_mark_commit(commit_sha: str, status: str) -> str:
    """更新指定提交（支持唯一前缀 SHA）的状态为 merged / candidate / discarded，用于标记平行探索结果。"""
    return _capture_call(history_manager.mark_status, commit_sha, status)


if __name__ == "__main__":
    mcp.run()