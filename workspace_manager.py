import argparse
import os
import random
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import lock_manager

DEFAULT_REAP_GRACE_SECONDS = 600


def _rmtree_force(path: Path) -> None:
    """强制删除目录树（兼容 Windows 下 .git/objects 只读属性与 POSIX 目录权限）"""
    def _on_error(func, target, _exc):
        os.chmod(target, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_error)
    else:
        shutil.rmtree(path, onerror=_on_error)


def run_git(
    args: list[str],
    cwd: Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """统一关闭中文路径转义并强制使用 UTF-8 编码"""
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=cwd,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=check,
    )


def run_git_retry(
    args: list[str],
    cwd: Path | None = None,
    attempts: int = 6,
    base_delay: float = 0.15,
) -> subprocess.CompletedProcess[str]:
    """仅对 .git/index.lock 竞争做带抖动的指数退避重试，其它错误立即抛出"""
    last: subprocess.CompletedProcess[str] | None = None
    for i in range(attempts):
        res = run_git(args, cwd=cwd, check=False)
        if res.returncode == 0:
            return res
        last = res
        if "index.lock" not in (res.stderr or "") or i == attempts - 1:
            raise subprocess.CalledProcessError(
                res.returncode, args, output=res.stdout, stderr=res.stderr
            )
        time.sleep(base_delay * (2**i) + random.uniform(0.0, 0.08))
    assert last is not None
    raise subprocess.CalledProcessError(
        last.returncode, args, output=last.stdout, stderr=last.stderr
    )


def _git_show_text(repo_root: Path, rev: str, git_path: str) -> str:
    """从指定 Git 提交读取文件内容；仅当确认文件不存在时返回空串，其余 Git 错误抛出异常"""
    res = subprocess.run(
        ["git", "-c", "core.quotepath=false", "show", f"{rev}:{git_path}"],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace")
        err_lower = err.lower()
        if any(
            hint in err_lower
            for hint in ("does not exist", "exists on disk", "unknown revision")
        ):
            return ""
        raise RuntimeError(f"无法读取 {rev}:{git_path}：{err.strip()}")

    raw = res.stdout
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_name_status_z(raw: str) -> list[tuple[str, str, str]]:
    """解析 git diff --name-status -z 输出，返回 [(status, old_path, new_path), ...]"""
    tokens = raw.split("\0")
    items: list[tuple[str, str, str]] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not status:
            i += 1
            continue
        if status.startswith(("R", "C")):
            if i + 2 < len(tokens):
                items.append((status, tokens[i + 1], tokens[i + 2]))
            i += 3
        else:
            if i + 1 < len(tokens) and tokens[i + 1]:
                items.append((status, tokens[i + 1], tokens[i + 1]))
            i += 2
    return items


def _notify_merged_changes(
    repo_root: Path,
    agent_id: str,
    before_sha: str,
    base_branch: str,
    message: str,
) -> list[str]:
    """合并完成后，对 .py 文件做 AST 接口比对并向关注者投递变更通知，返回本次变更的原始文件路径列表"""
    res = run_git(
        ["diff", "--name-status", "-z", before_sha, "HEAD"],
        cwd=repo_root,
        check=False,
    )
    if res.returncode != 0:
        return []

    parsed = _parse_name_status_z(res.stdout)
    merged_files = [new_path for _, _, new_path in parsed]

    try:
        import ast_analyzer
        import inbox_manager
    except ImportError as e:
        print(f"[警告] 未启用变更通知（缺少模块：{e}）")
        return merged_files

    for status, old_path, new_path in parsed:
        target_path = new_path
        if target_path.lower().endswith(".py"):
            try:
                if status.startswith("A"):
                    old_src = ""
                    new_src = _git_show_text(repo_root, "HEAD", new_path)
                elif status.startswith("D"):
                    old_src = _git_show_text(repo_root, before_sha, old_path)
                    new_src = ""
                else:
                    old_src = _git_show_text(repo_root, before_sha, old_path)
                    new_src = _git_show_text(repo_root, "HEAD", new_path)
            except RuntimeError as e:
                summary = f"[提醒] {e}，请手动确认 {target_path} 的接口变动。"
                recipients = inbox_manager.notify_watchers(agent_id, target_path, summary)
                if recipients:
                    print(f"[通知] {target_path} 的读取异常提醒已投递给：{recipients}")
                continue

            diff = ast_analyzer.diff_sources(old_src, new_src, file_path=target_path)
            if diff.get("error"):
                summary = (
                    f"[提醒] {target_path} 已合并到 {base_branch}，"
                    f"但 AST 解析失败（{diff['error']}），请手动确认接口变动。"
                )
            elif diff.get("has_changes"):
                summary = ast_analyzer.format_diff_report(diff)
            else:
                print(f"[AST] {target_path} 仅改动内部实现或注释，对外接口未变，跳过通知。")
                continue
        else:
            summary = (
                f"[文件更新] {target_path} 已被 {agent_id} 修改并合并到 {base_branch}"
                f"（提交说明：{message}）。"
            )

        recipients = inbox_manager.notify_watchers(agent_id, target_path, summary)
        if recipients:
            print(f"[通知] {target_path} 的变更提醒已投递给：{recipients}")

    return merged_files


def _validate_history_metadata(
    task_id: str | None,
    alternative_to: str | None,
    fixes: str | None,
) -> bool:
    """在隔间提交前预校验史官语义参数，非法输入提前拦截"""
    try:
        import history_manager
    except ImportError:
        return True

    if task_id is not None and task_id.strip():
        if not history_manager.validate_task_id(task_id.strip()):
            return False
    if alternative_to is not None and alternative_to.strip():
        if not history_manager.validate_commit_ref(alternative_to.strip(), "alternative_to"):
            return False
    if fixes is not None and fixes.strip():
        if not history_manager.validate_commit_ref(fixes.strip(), "fixes"):
            return False
    return True


def _record_task_history(
    commit_sha: str,
    agent_id: str,
    message: str,
    files: list[str],
    task_id: str | None = None,
    alternative_to: str | None = None,
    fixes: str | None = None,
) -> bool:
    """惰性调用 history_manager 归档本次交付的任务语义元数据（不覆盖已有人工状态标记）"""
    try:
        import history_manager
    except ImportError:
        return True

    resolved_task = (task_id or "").strip() or history_manager.DEFAULT_TASK_ID
    ok = history_manager.record_commit(
        commit_sha=commit_sha,
        agent_id=agent_id,
        message=message,
        files=files,
        task_id=resolved_task,
        alternative_to=alternative_to,
        fixes=fixes,
        status=None,
    )
    if ok:
        print(f"[史官] 已归档提交 {commit_sha[:8]} -> 任务 {resolved_task}")
    return ok


def _auto_watch_dependencies(agent_id: str, wt_path: Path) -> list[str]:
    """扫描 Agent 已锁定 .py 文件的本地 import 依赖，自动填充关注列表（异常隔离）"""
    try:
        import ast_analyzer
        import inbox_manager
    except ImportError:
        return []

    locked = lock_manager.get_agent_locks(agent_id)
    discovered: list[str] = []
    seen: set[str] = set()

    for rel in sorted(locked):
        if not rel.lower().endswith(".py"):
            continue
        target_file = wt_path / rel
        if not target_file.is_file():
            continue
        for dep in ast_analyzer.extract_local_dependencies(target_file, wt_path):
            norm_dep = lock_manager.normalize_path(dep)
            if norm_dep in locked or norm_dep in seen:
                continue
            seen.add(norm_dep)
            discovered.append(dep)

    if discovered:
        inbox_manager.watch(agent_id, discovered)
    return discovered


def get_main_repo_root() -> Path:
    """通过 git worktree list --porcelain 取主工作区根目录（兼容子目录、worktree 与子模块，拒绝 bare 仓库）"""
    res = run_git(["worktree", "list", "--porcelain"], check=False)
    if res.returncode != 0:
        raise RuntimeError("当前目录不在 Git 仓库中，无法定位主工作区。")

    blocks = res.stdout.strip().split("\n\n")
    if not blocks or not blocks[0].strip():
        raise RuntimeError("无法解析 Git worktree 信息。")

    first_lines = blocks[0].splitlines()
    if any(line.strip() == "bare" for line in first_lines):
        raise RuntimeError("不支持在 bare（裸）仓库中使用 workspace_manager。")

    for line in first_lines:
        if line.startswith("worktree "):
            return Path(line[len("worktree "):].strip()).resolve()

    raise RuntimeError("未能从 git worktree list 中解析出主仓库路径。")


def get_worktree_root(repo_root: Path) -> Path:
    return repo_root / ".worktrees"


def get_default_branch(repo_root: Path) -> str:
    """动态识别仓库默认主分支（兼容 main / master 等）"""
    res = run_git(
        ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        cwd=repo_root,
        check=False,
    )
    if res.returncode == 0 and "/" in res.stdout.strip():
        return res.stdout.strip().split("/", 1)[1]

    for candidate in ("main", "master"):
        chk = run_git(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{candidate}"],
            cwd=repo_root,
            check=False,
        )
        if chk.returncode == 0:
            return candidate

    cur = run_git(["branch", "--show-current"], cwd=repo_root, check=False)
    return cur.stdout.strip() or "main"


def get_changed_files(wt_path: Path) -> set[str]:
    """使用 status -z 解析隔间内所有改动，完整支持中文、空格与重命名文件"""
    res = run_git(["status", "--porcelain", "-z", "-uall"], cwd=wt_path)
    changed: set[str] = set()
    entries = res.stdout.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        if len(entry) < 4:
            i += 1
            continue
        status_code = entry[:2]
        path1 = entry[3:]
        changed.add(lock_manager.normalize_path(path1))
        if "R" in status_code or "C" in status_code:
            i += 1
            if i < len(entries) and entries[i]:
                changed.add(lock_manager.normalize_path(entries[i]))
        i += 1
    return changed


def reap(
    dry_run: bool = False,
    force: bool = False,
    quiet: bool = False,
    grace_seconds: int = DEFAULT_REAP_GRACE_SECONDS,
) -> list[str]:
    """回收租约已过期的僵尸隔间（六道保护闸 + 删除前二次复查）：
    1. 持有有效锁 -> 跳过（零 Git 开销）
    2. 持有有效 merge_mutex -> 跳过
    3. 锁过期未满 grace_seconds 宽限期 -> 默认跳过（已被 GC 的有效 worktree 回退按 mtime 判宽限）
    4. .git 为目录的独立外来仓库 -> 默认跳过（仅 force=True 放行）
    5. 分支存在未合并提交 -> 默认跳过（force=True 可绕过）
    6. 隔间存在未提交改动 -> 默认跳过（force=True 可绕过）；无 .git 空目录或失效 gitfile 视为可回收空壳
    """
    repo_root = get_main_repo_root()
    wt_root = get_worktree_root(repo_root)
    if not wt_root.exists():
        if not quiet:
            print("[回收] 当前没有活跃的 .worktrees 目录，无需清理。")
        return []

    grace = max(0, grace_seconds)
    if grace >= lock_manager.EXPIRED_LOCK_RETENTION_SECONDS and not quiet:
        print(
            f"[警告] grace_seconds ({grace}s) 达到或超过过期锁保留窗 "
            f"({lock_manager.EXPIRED_LOCK_RETENTION_SECONDS}s)，"
            "已超出保留窗被 GC 的有效 worktree 将回退按目录修改时间判定宽限。"
        )

    agent_max_exp, merge_owner = lock_manager.get_lock_snapshot()
    now = time.time()
    base_branch: str | None = None
    reaped: list[str] = []

    for entry in sorted(wt_root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        agent_id = entry.name
        if not lock_manager.AGENT_ID_PATTERN.fullmatch(agent_id):
            continue
        if agent_id == merge_owner:
            continue

        max_exp = agent_max_exp.get(agent_id)
        if max_exp is not None:
            if max_exp >= now:
                continue
            expired_for = now - max_exp
            if expired_for < grace and not force:
                if not quiet:
                    print(
                        f"[跳过回收] {agent_id} 锁刚过期 {int(expired_for)} 秒，仍在 {grace} 秒宽限期内"
                        "（确认立即清理请使用 --force）。"
                    )
                continue

        # 守卫外来仓库：git worktree add 生成的 .git 必然是文件，目录说明是独立 Git 仓库
        dot_git = entry / ".git"
        is_foreign_repo = dot_git.is_dir()
        if is_foreign_repo and not force:
            if not quiet:
                print(
                    f"[跳过回收] {agent_id} 包含独立 .git 目录（疑似外来 Git 仓库），已跳过"
                    "（确认强制删除请使用 --force）。"
                )
            continue

        # 区分未注册空壳与有效 worktree
        is_ghost_shell = False
        dirty: set[str] = set()
        if not dot_git.exists():
            has_entries = any(entry.iterdir())
            if has_entries and not force:
                if not quiet:
                    print(
                        f"[跳过回收] {agent_id} 不是有效的 Git worktree 且目录非空"
                        "（确认清理请使用 --force）。"
                    )
                continue
            is_ghost_shell = True
        elif dot_git.is_file():
            try:
                dirty = get_changed_files(entry)
            except subprocess.CalledProcessError as e:
                err_lower = (e.stderr or "").lower()
                if "not a git repository" in err_lower or "not a .git file" in err_lower:
                    is_ghost_shell = True
                elif not force:
                    if not quiet:
                        print(
                            f"[跳过回收] {agent_id} 隔间状态无法读取（疑似目录异常；确认清理请使用 --force）。"
                        )
                    continue

        # 有效 worktree 的锁记录若已被 GC（max_exp is None），回退按目录 mtime 执行宽限保护
        if max_exp is None and not is_ghost_shell and not is_foreign_repo and grace > 0 and not force:
            try:
                last_active = max(entry.stat().st_mtime, dot_git.stat().st_mtime)
            except OSError:
                last_active = now
            inactive_for = max(0.0, now - last_active)
            if inactive_for < grace:
                if not quiet:
                    print(
                        f"[跳过回收] {agent_id} 锁记录已不在保留窗中，按目录修改时间距今 {int(inactive_for)} 秒，"
                        f"仍在 {grace} 秒宽限期内（确认立即清理请使用 --force）。"
                    )
                continue

        if base_branch is None:
            base_branch = get_default_branch(repo_root)

        branch_name = f"agent/{agent_id}"
        commits_ahead = 0
        br_chk = run_git(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            cwd=repo_root,
            check=False,
        )
        if br_chk.returncode == 0:
            cnt = run_git(
                ["rev-list", "--count", f"{base_branch}..{branch_name}"],
                cwd=repo_root,
                check=False,
            )
            if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
                commits_ahead = int(cnt.stdout.strip())

        if commits_ahead > 0 and not force:
            if not quiet:
                print(
                    f"[跳过回收] {agent_id} 锁已过期，但分支 {branch_name} 存在 {commits_ahead} 个未合并提交"
                    "（疑似冲突保留现场；确认丢弃请使用 --force）。"
                )
            continue

        if dirty and not force:
            if not quiet:
                print(
                    f"[跳过回收] {agent_id} 锁已过期，但隔间内有 {len(dirty)} 个未提交改动：{sorted(dirty)}"
                    "（疑似正在作业或未保存现场；确认丢弃请使用 --force）。"
                )
            continue

        if dry_run:
            if not quiet:
                print(f"[待回收] {agent_id}（锁已过期且无未保存改动，隔间：{entry}）")
            reaped.append(agent_id)
        else:
            # 清理前二次复查，堵住快照与删除之间的 TOCTOU 窗口
            if (
                lock_manager.get_agent_locks(agent_id)
                or lock_manager.get_active_merge_mutex_owner() == agent_id
            ):
                if not quiet:
                    print(f"[跳过回收] {agent_id} 在清理前刚刚续约或进入合并阶段，已取消回收。")
                continue
            if not quiet:
                print(f"[回收] 检测到过期僵尸隔间 {agent_id}，正在清理...")
            if abort(agent_id, allow_foreign=force):
                reaped.append(agent_id)

    if not reaped and not quiet:
        print("[回收] 未发现可回收的过期僵尸工作区。")
    return reaped


def spawn(
    agent_id: str,
    resources: list[str],
    ttl: int = 300,
    auto_watch: bool = True,
) -> bool:
    """校验 ID -> 清理残留元数据并只读巡检过期空隔间 -> 原子抢锁 -> 开隔间 -> 自动追踪依赖"""
    if not lock_manager.validate_agent_id(agent_id):
        return False

    repo_root = get_main_repo_root()
    run_git(["worktree", "prune"], cwd=repo_root, check=False)

    # 仅做 dry_run 巡检提示，绝不在无关 Agent 的 spawn 中静默删除任何隔间
    try:
        stale = reap(dry_run=True, force=False, quiet=True)
        if stale:
            print(
                f"[提示] 检测到 {len(stale)} 个可回收的过期空隔间：{stale}，"
                "确认清理请执行 vcs_reap 或 python workspace_manager.py reap。"
            )
    except Exception as e:
        print(f"[警告] 检查过期工作区失败（继续执行 spawn）：{e}")

    wt_root = get_worktree_root(repo_root)
    wt_path = wt_root / agent_id
    branch_name = f"agent/{agent_id}"

    if wt_path.exists():
        print(f"[错误] {agent_id} 的工作区已存在：{wt_path}，请先 finish 或 abort。")
        return False

    branch_exists = run_git(
        ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
        cwd=repo_root,
        check=False,
    )
    if branch_exists.returncode == 0:
        print(
            f"[错误] 分支 {branch_name} 已存在（可能是上次合并冲突后保留的提交），"
            "为防止丢失数据已拒绝覆盖。请按需执行以下命令手动处理：\n"
            f"  git log --oneline {branch_name} -5   # 查看分支内容\n"
            f"  git merge {branch_name}              # 保留并合并改动\n"
            f"  git branch -D {branch_name}          # 确认丢弃该分支\n"
            "  （若删除时报 used by worktree，请先执行 git worktree prune）"
        )
        return False

    if not lock_manager.declare_lock(agent_id, resources, ttl=ttl):
        return False

    try:
        base_branch = get_default_branch(repo_root)
        wt_root.mkdir(exist_ok=True)
        run_git(
            ["worktree", "add", "-b", branch_name, str(wt_path), base_branch],
            cwd=repo_root,
        )
        print(
            f"[开房成功] {agent_id} 的独立工作区已就绪：{wt_path} "
            f"(基于 {base_branch}，分支: {branch_name})"
        )
    except (subprocess.CalledProcessError, RuntimeError, OSError) as e:
        detail = e.stderr.strip() if isinstance(e, subprocess.CalledProcessError) else str(e)
        print(f"[错误] 创建工作区失败，正在自动回滚清理：\n{detail}")
        abort(agent_id)
        return False

    if auto_watch:
        try:
            deps = _auto_watch_dependencies(agent_id, wt_path)
            if deps:
                print(f"[自动依赖] 已为 {agent_id} 自动订阅本地导入模块：{deps}")
        except Exception as e:
            print(f"[警告] 自动依赖扫描失败（不影响已创建的工作区）：{e}")

    return True


def finish(
    agent_id: str,
    message: str,
    task_id: str | None = None,
    alternative_to: str | None = None,
    fixes: str | None = None,
) -> bool:
    """安检验收 -> 隔间内提交 -> 获取合并互斥位 -> 切回主分支并合并 -> AST 通知 & 史官归档 -> 拆隔间并解锁"""
    if not lock_manager.validate_agent_id(agent_id):
        return False
    if not _validate_history_metadata(task_id, alternative_to, fixes):
        return False

    repo_root = get_main_repo_root()
    wt_path = get_worktree_root(repo_root) / agent_id
    branch_name = f"agent/{agent_id}"

    if not wt_path.exists():
        print(f"[错误] 找不到 {agent_id} 的工作区：{wt_path}")
        return False

    # 1. 核对租约是否有效（拒绝时保留现场）
    locked = lock_manager.get_agent_locks(agent_id)
    if not locked:
        print(
            f"[拦截] {agent_id} 当前没有有效锁（可能已过期），拒绝交货！\n"
            f"  提示：隔间现场已保留，请先重新加锁，或执行 abort {agent_id} 放弃本次改动。"
        )
        return False

    # 2. 扫描隔间内的真实改动
    changed = get_changed_files(wt_path)
    if not changed:
        print(
            f"[提示] {agent_id} 的工作区没有任何改动，无需提交。\n"
            f"  提示：若任务取消，可执行 abort {agent_id} 清理工作区并解锁。"
        )
        return False

    # 3. 越界修改安检（拒绝时保留现场）
    unauthorized = changed - locked
    if unauthorized:
        print(f"[拦截] 检测到越界修改！{agent_id} 修改了未上锁的文件，拒绝合并：")
        for f in sorted(unauthorized):
            print(f"  - {f}")
        print(
            f"  提示：隔间现场已保留。请删除越界文件、调用 lock 补锁，或执行 abort {agent_id} 放弃改动。"
        )
        return False

    # 4. 在隔间内暂存并提交（使用隔间独立索引，互不阻塞）
    try:
        run_git(["add", "-A"], cwd=wt_path)
        diff_chk = run_git(["diff", "--cached", "--quiet"], cwd=wt_path, check=False)
        if diff_chk.returncode == 0:
            print(f"[提示] {agent_id} 暂存区无实际内容变更，取消提交。")
            return False
        run_git(["commit", "-m", message], cwd=wt_path)
    except subprocess.CalledProcessError as e:
        print(f"[错误] 隔间提交失败（现场已保留）：\n{e.stderr.strip()}")
        return False

    # 5~7. 获取主分支合并互斥位，防止并发 finish 争抢 .git/index.lock 或相互中断 merge
    if not lock_manager.acquire_merge_mutex(agent_id, ttl=30, wait_timeout=15.0):
        print(
            f"[错误] 等待主分支合并通道超时（另一个 finish 正在进行中）。\n"
            f"请稍后重试 finish {agent_id}（隔间与提交已保留）。"
        )
        return False

    base_branch = get_default_branch(repo_root)
    try:
        try:
            run_git_retry(["checkout", base_branch], cwd=repo_root)
            before_sha = run_git(["rev-parse", "HEAD"], cwd=repo_root).stdout.strip()
        except subprocess.CalledProcessError as e:
            detail = (e.stderr or "").strip()
            if "index.lock" in detail:
                print(
                    f"[错误] 另一个 Git 进程正在占用主仓库索引（.git/index.lock）。\n"
                    f"这不是你有未提交改动，而是一次并发竞争。\n"
                    f"请稍后重试 finish {agent_id}（隔间与提交已保留）：\n{detail}"
                )
            else:
                print(
                    f"[错误] 无法切换到主分支 {base_branch}（主仓库可能有未提交改动，隔间提交已保留）：\n"
                    f"{detail}"
                )
            return False

        try:
            run_git_retry(["merge", "--no-edit", branch_name], cwd=repo_root)
            after_sha = run_git(["rev-parse", "HEAD"], cwd=repo_root).stdout.strip()
            print(
                f"[交货成功] {agent_id} 的改动 {sorted(changed)} 已安全合并到 {base_branch}！"
            )
        except subprocess.CalledProcessError as e:
            run_git(["merge", "--abort"], cwd=repo_root, check=False)
            detail = (e.stderr or "").strip()
            if "index.lock" in detail:
                print(
                    f"[错误] 合并时主仓库索引（.git/index.lock）被外部进程占用，已回滚合并。\n"
                    f"请稍后重试 finish {agent_id}（隔间与提交已保留）：\n{detail}"
                )
            else:
                print(
                    f"[回滚] 合并分支 {branch_name} 失败，已执行 git merge --abort 保全 {base_branch} 分支"
                    f"（隔间与提交已保留，请排查冲突）：\n{detail}"
                )
            return False

        merged_files = sorted(changed)
        try:
            detected = _notify_merged_changes(repo_root, agent_id, before_sha, base_branch, message)
            if detected:
                merged_files = detected
        except Exception as e:
            print(f"[警告] 变更分析或通知投递失败（不影响已完成的合并）：{e}")

        # 史官归档（在 merge_mutex 保护内使用精确的 after_sha；失败时给出跨 shell 免转义的 --from-git 补录命令）
        retry_task = (task_id or "").strip() or "unassigned"
        retry_parts = [
            "python",
            "history_manager.py",
            "record",
            after_sha,
            agent_id,
            "--from-git",
            "--task",
            retry_task,
        ]
        if alternative_to and alternative_to.strip():
            retry_parts.extend(["--alt", alternative_to.strip()])
        if fixes and fixes.strip():
            retry_parts.extend(["--fixes", fixes.strip()])
        retry_cmd = " ".join(retry_parts)

        try:
            archived = _record_task_history(
                commit_sha=after_sha,
                agent_id=agent_id,
                message=message,
                files=merged_files,
                task_id=task_id,
                alternative_to=alternative_to,
                fixes=fixes,
            )
            if not archived:
                print(
                    f"[警告] 已合并但未归档：提交 {after_sha[:8]} 的史官元数据归档返回失败。\n"
                    f"  请手动补录：{retry_cmd}"
                )
        except Exception as e:
            print(
                f"[警告] 已合并但未归档：提交 {after_sha[:8]} 的史官元数据归档失败（{e}）。\n"
                f"  请手动补录：{retry_cmd}"
            )
    finally:
        lock_manager.release_merge_mutex(agent_id)

    # 8. 合并成功后拆除隔间并解锁（同时清理该 Agent 的关注订阅）
    abort(agent_id)
    return True


def abort(agent_id: str, allow_foreign: bool = False) -> bool:
    """拆除隔间、清理索引、删除临时分支，且通过最外层 finally 保证清理关注与释放锁。
    默认拒绝删除 .git 为目录的独立外来仓库（allow_foreign=True 时才允许强制清理）。
    """
    if not lock_manager.validate_agent_id(agent_id):
        return False

    ok = True
    try:
        repo_root = get_main_repo_root()
        wt_path = get_worktree_root(repo_root) / agent_id
        branch_name = f"agent/{agent_id}"

        if wt_path.exists():
            if (wt_path / ".git").is_dir() and not allow_foreign:
                ok = False
                print(
                    f"[警告] 检测到 {wt_path} 包含独立 .git 目录（疑似外来 Git 仓库），"
                    "为防止误删已拒绝自动删除，请手动处理。"
                )
            else:
                res = run_git(
                    ["worktree", "remove", "--force", str(wt_path)],
                    cwd=repo_root,
                    check=False,
                )
                if res.returncode == 0:
                    print(f"[清理] 已移除工作区目录：{wt_path}")
                else:
                    err_lower = (res.stderr or "").lower()
                    if any(
                        hint in err_lower
                        for hint in ("not a working tree", "not a git repository", "not a .git file")
                    ):
                        try:
                            if allow_foreign:
                                _rmtree_force(wt_path)
                            else:
                                shutil.rmtree(wt_path)
                            print(f"[清理] 已移除未注册残留目录：{wt_path}")
                        except OSError as rm_err:
                            ok = False
                            print(f"[警告] 移除未注册残留目录失败：{rm_err}")
                    else:
                        ok = False
                        print(f"[警告] 移除工作区目录失败（可能被其他程序占用）：\n{res.stderr.strip()}")

        run_git(["worktree", "prune"], cwd=repo_root, check=False)

        br_res = run_git(["branch", "-D", branch_name], cwd=repo_root, check=False)
        if br_res.returncode == 0:
            print(f"[清理] 已删除临时分支：{branch_name}")
    finally:
        try:
            import inbox_manager

            removed = inbox_manager.clear_watchers(agent_id)
            if removed:
                print(f"[清理] 已移除 {agent_id} 的 {removed} 条文件关注记录")
        except Exception as e:
            print(f"[警告] 清理关注记录失败：{e}")
        lock_manager.unlock(agent_id)

    return ok


def list_workspaces() -> bool:
    repo_root = get_main_repo_root()
    res = run_git(["worktree", "list"], cwd=repo_root)
    print("[当前活跃工作区]")
    print(res.stdout.strip())
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent-VCS Git Worktree 隔离工作区管理器")
    sub = parser.add_subparsers(dest="cmd")

    p_spawn = sub.add_parser("spawn", help="原子抢锁并创建独立 worktree 隔间")
    p_spawn.add_argument("agent_id", help="Agent 标识")
    p_spawn.add_argument("resources", nargs="+", help="要锁定的文件路径列表")
    p_spawn.add_argument("--ttl", type=int, default=300, help="租约秒数（默认 300）")
    p_spawn.add_argument(
        "--no-auto-watch",
        action="store_true",
        help="禁用启动时自动扫描 Python 本地导入依赖并订阅",
    )

    p_finish = sub.add_parser("finish", help="越界安检、提交并合并回主分支")
    p_finish.add_argument("agent_id", help="Agent 标识")
    p_finish.add_argument("message", nargs="*", help="提交说明")
    p_finish.add_argument("--task", dest="task_id", help="归属的任务 ID（如 TASK-01）")
    p_finish.add_argument("--alt", dest="alternative_to", help="平行探索时指向对照方案的提交 SHA")
    p_finish.add_argument("--fixes", dest="fixes", help="指向所修复 Bug 的历史提交 SHA")

    p_abort = sub.add_parser("abort", help="强制拆除隔间、删分支并释放锁")
    p_abort.add_argument("agent_id", help="Agent 标识")

    p_reap = sub.add_parser("reap", help="清理锁已过期且无未保存改动的僵尸 worktree 隔间")
    p_reap.add_argument("--dry-run", action="store_true", help="仅列出可回收的僵尸隔间，不执行删除")
    p_reap.add_argument("--force", action="store_true", help="强制清理含未提交改动、未合并提交、外来仓库或未满宽限期的过期隔间")
    p_reap.add_argument(
        "--grace",
        type=int,
        default=DEFAULT_REAP_GRACE_SECONDS,
        help=f"锁过期后的宽限秒数（默认 {DEFAULT_REAP_GRACE_SECONDS}）",
    )

    sub.add_parser("list", help="列出当前活跃工作区")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    cmd = args.cmd or "list"

    try:
        if cmd == "spawn":
            ok = spawn(
                args.agent_id,
                args.resources,
                ttl=args.ttl,
                auto_watch=not args.no_auto_watch,
            )
        elif cmd == "finish":
            msg = " ".join(args.message) if args.message else f"feat({args.agent_id}): task done"
            ok = finish(
                args.agent_id,
                msg,
                task_id=args.task_id,
                alternative_to=args.alternative_to,
                fixes=args.fixes,
            )
        elif cmd == "abort":
            ok = abort(args.agent_id)
        elif cmd == "reap":
            reap(dry_run=args.dry_run, force=args.force, grace_seconds=args.grace)
            ok = True
        else:
            ok = list_workspaces()
        return 0 if ok else 1
    except (RuntimeError, subprocess.CalledProcessError) as e:
        print(f"[错误] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())