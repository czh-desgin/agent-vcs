import contextlib
import io
import os
import sys
import threading
from pathlib import Path
from typing import Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    from mcp.server.mcpserver import MCPServer  # mcp 2.x
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[assignment]  # mcp 1.x

import ast_analyzer  # noqa: E402
import inbox_manager  # noqa: E402
import lock_manager  # noqa: E402
import workspace_manager  # noqa: E402

mcp = MCPServer("agent-vcs")

# 保护进程级全局状态（sys.stdout / sys.stderr 重定向与 os.chdir），杜绝并发工具调用串台
_CALL_LOCK = threading.RLock()
_AUTO_RENEW_MIN_TTL = 300


def _apply_configured_repo_dir() -> None:
    """若通过环境变量 AGENT_VCS_REPO 指定了目标仓库目录，则切换到该目录"""
    repo_dir = os.environ.get("AGENT_VCS_REPO", "").strip()
    if repo_dir:
        os.chdir(repo_dir)


def _capture_call(
    func: Callable[..., object],
    *args: object,
    agent_id: str | None = None,
    auto_renew: bool = False,
    inject_inbox: bool = False,
    **kwargs: object,
) -> str:
    """线程安全地拦截所有 stdout/stderr 输出，并执行自动续约与安全点信箱注入"""
    with _CALL_LOCK:
        buf = io.StringIO()
        try:
            _apply_configured_repo_dir()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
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

        # 工具调用自动保活：静默续期当前仍有效的锁，不缩短既有更长租约
        if agent_id and auto_renew:
            try:
                lock_manager.touch_locks(agent_id, min_ttl=_AUTO_RENEW_MIN_TTL)
            except Exception:
                pass

        # 安全点注入（Safepoint Injection）：将高优先级未读变更强制拼接至返回结果顶部
        if agent_id and inject_inbox:
            try:
                banner = inbox_manager.format_safepoint_banner(agent_id)
                if banner:
                    return f"{banner}\n\n{body}"
            except Exception:
                pass

        return body


# ==================== 1. 隔离工作区与交付工作流 ====================


@mcp.tool()
def vcs_spawn(agent_id: str, resources: list[str], ttl: int = 300) -> str:
    """为指定 Agent 原子抢占文件锁并创建独立的 Git worktree 隔间（.worktrees/<agent_id>）。
    修改任何文件前必须先调用此工具获取锁与独立工作区，避免多 Agent 并发冲突。
    """
    return _capture_call(
        workspace_manager.spawn,
        agent_id,
        resources,
        ttl=ttl,
        agent_id=agent_id,
        auto_renew=False,
        inject_inbox=True,
    )


@mcp.tool()
def vcs_finish(agent_id: str, message: str) -> str:
    """对指定 Agent 的隔间执行越界修改安检、提交并合并回主分支，随后自动清理隔间与锁。
    若改动了 .py 文件的对外接口签名，会自动向关注该文件的其他 Agent 投递变更提醒。
    """
    return _capture_call(
        workspace_manager.finish,
        agent_id,
        message,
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
def vcs_list(agent_id: str | None = None) -> str:
    """列出当前仓库所有活跃的 Git worktree 工作区。传入 agent_id 时自动触发锁保活与未读信箱注入。"""
    return _capture_call(
        workspace_manager.list_workspaces,
        agent_id=agent_id,
        auto_renew=True,
        inject_inbox=True,
    )


# ==================== 2. 细粒度文件锁管理 ====================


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
    """为指定 Agent 当前仍有效的锁延长租约时间（秒），长任务请定期调用防止锁过期被抢占。"""
    return _capture_call(
        lock_manager.renew,
        agent_id,
        ttl=ttl,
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
def vcs_status(agent_id: str | None = None) -> str:
    """查看当前仓库所有活跃文件锁及其剩余租约时间。传入 agent_id 时自动触发锁保活与未读信箱注入。"""
    return _capture_call(
        lock_manager.status,
        agent_id=agent_id,
        auto_renew=True,
        inject_inbox=True,
    )


# ==================== 3. 文件关注与接口变更信箱 ====================


@mcp.tool()
def vcs_watch(agent_id: str, resources: list[str]) -> str:
    """订阅一个或多个文件的变更提醒。当其他 Agent 修改这些文件的对外接口并 finish 后，本 Agent 信箱会收到通知。"""
    return _capture_call(
        inbox_manager.watch,
        agent_id,
        resources,
        agent_id=agent_id,
        auto_renew=True,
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
        auto_renew=True,
        inject_inbox=True,
    )


@mcp.tool()
def vcs_inbox(agent_id: str, include_read: bool = False) -> str:
    """检查指定 Agent 的消息信箱（默认只返回未读的接口变更提醒，include_read=True 可查看历史已读消息）。"""
    return _capture_call(
        inbox_manager.check_inbox,
        agent_id,
        include_read=include_read,
        agent_id=agent_id,
        auto_renew=True,
        inject_inbox=False,
    )


@mcp.tool()
def vcs_ack(
    agent_id: str,
    msg_ids: list[int] | None = None,
    ack_all: bool = False,
) -> str:
    """将指定 Agent 信箱中的消息标记为已读（可传具体 msg_ids 列表，或设置 ack_all=True 全部确认）。"""
    return _capture_call(
        inbox_manager.ack,
        agent_id,
        msg_ids,
        ack_all=ack_all,
        agent_id=agent_id,
        auto_renew=True,
        inject_inbox=False,
    )


# ==================== 4. Python 接口签名预览 ====================


@mcp.tool()
def vcs_inspect(file_path: str, agent_id: str | None = None) -> str:
    """提取指定 Python 文件的对外类与函数签名清单（忽略内部实现细节），便于在修改前快速了解模块契约。"""
    def _inspect() -> None:
        path = Path(file_path)
        sigs = ast_analyzer.extract_signatures(
            ast_analyzer._read_text(path), filename=str(path)
        )
        print(f"[接口清单] {ast_analyzer._display_path(path)}（共 {len(sigs)} 项）：")
        for name, sig in sigs.items():
            print(f"  - {name}: {sig}")

    return _capture_call(
        _inspect,
        agent_id=agent_id,
        auto_renew=True,
        inject_inbox=True,
    )


if __name__ == "__main__":
    mcp.run()