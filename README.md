# agent-vcs

面向多 AI Agent 并发协作的本地 Git 协调系统（完整落地 **事前防撞车 / 事中防跑偏 / 事后易审查** 三大机制）：
* **事前防撞车**：SQLite 原子锁（`.git/repo.db`）+ Git Worktree 物理隔离 + 合并互斥位 + 六道保护闸僵尸回收（`reap`）。
* **事中防跑偏**：`spawn` 自动扫描本地 Python `import` 依赖 + 交付时 AST 对外接口契约比对 + MCP 限长安全点提醒注入。
* **事后易审查（史官）**：轻量 `task_commits` 元数据表（`Task ID`、`alternative_to`、`fixes`）+ 导出含 **Mermaid 关系图** 与 `<details>` **折叠卡片**的 Markdown 审查视图。

> 环境要求：Python 3.10+、Git（核心 CLI 模块**零第三方依赖**，兼容 Windows / Linux / macOS；仅 `mcp_server.py` 需安装 `mcp` SDK）

---

## 快速接入 MCP Server（推荐）

### 1. 安装 MCP SDK
```bash
pip install mcp
```

### 2. 在 AI 客户端配置 MCP 服务（Claude Code / Cursor / Gemini CLI 通用）
```json
{
  "mcpServers": {
    "agent-vcs": {
      "command": "python",
      "args": ["E:/Agent-vcs/agent-vcs/mcp_server.py"],
      "env": {
        "AGENT_VCS_REPO": "E:/your-target-project"
      }
    }
  }
}
```

### 3. 暴露的 18 个 MCP 工具

| 类别 | 工具名 | 作用说明 |
| :--- | :--- | :--- |
| **隔间与交付** | `vcs_spawn` | 原子抢锁并创建 `.worktrees/<agent_id>` 隔间（默认租约 300s），自动扫描本地 `.py` 依赖并订阅，同时只读巡检过期空隔间 |
| | `vcs_finish` | 越界安检、提交、AST 接口比对通知、史官按 `task_id` 归档并合并回主分支，随后自动清理 |
| | `vcs_abort` | 放弃改动，强制移除隔间、删分支、清订阅并释放锁（默认拒绝删除独立外来仓库） |
| | `vcs_reap` | 回收过期僵尸隔间（**六道保护闸**：跳过有效锁、合并中、默认 600s 宽限期及锁被 GC 后的目录 mtime 回退、`.git` 为目录的独立外来仓库、含未合并提交及含未提交改动的隔间；`force=True` 才强制清理） |
| | `vcs_list` | 纯只读：列出当前活跃的 Git worktree 工作区 |
| **锁与心跳** | `vcs_lock` | 任务中途为同一 Agent 追加锁定新文件（原子全有或全无） |
| | `vcs_renew` | 重置当前有效锁的租约时间 |
| | `vcs_heartbeat` | 显式报活：延长有效锁（只延不缩）并拉取最新未读安全点提醒 |
| | `vcs_unlock` | 手动释放指定 Agent 持有的全部锁 |
| | `vcs_status` | 纯只读：查看当前活跃锁及保留窗内过期待清理计数 |
| **关注与信箱** | `vcs_watch` | 手动订阅指定文件的对外接口变更提醒 |
| | `vcs_unwatch` | 取消关注指定文件（或 `remove_all=True` 清空全部） |
| | `vcs_inbox` | 查看未读消息（`include_read=True` 可看历史已读；不触发锁续约） |
| | `vcs_ack` | 将消息标记为已读（支持指定 `msg_ids` 或 `ack_all=True`；不触发锁续约） |
| **契约预览** | `vcs_inspect` | 纯只读：提取指定 Python 文件的对外类与函数签名清单 |
| **史官审查** | `vcs_history` | 纯只读：按 `Task ID` 归组查看提交历史（默认隐藏已淘汰方案） |
| | `vcs_review_view` | 生成或导出带 Mermaid 图与 `<details>` 折叠卡片的 Markdown 审查视图；默认关闭 `include_diff_stats`，内联超过 20 条提交或 12000 字符自动降级为摘要并提示落盘，覆盖非本工具产物需传 `force=True` |
| | `vcs_mark_commit` | 更新指定提交状态（`merged` / `candidate` / `discarded`），标记平行探索结果 |

### 4. 安全点注入（Safepoint Injection）与推荐系统指令
当某 Agent 存在未读的上游接口变更时，其调用 `vcs_heartbeat` / `vcs_spawn` / `vcs_lock` / `vcs_watch` / `vcs_finish` 等协同工具时，服务端会自动把**最新 2 条**变更摘要置顶拼接在返回结果最前面（其余折叠为计数，防止撑爆上下文）。

推荐配置给协作 Agent 的系统指令：
> 1. 动工前调用 `vcs_spawn(agent_id, [...])`（系统会自动订阅本地 Python 依赖），并且**只在 `.worktrees/<agent_id>/` 目录内读写代码**，严禁直接修改主工作区。
> 2. 长任务期间定期调用 `vcs_heartbeat(agent_id)` 保活并感知上游接口变更；收到 `[安全点提醒]` 并适配后调用 `vcs_ack` 确认。
> 3. 完成改动后调用 `vcs_finish(agent_id, message, task_id="TASK-XX")` 交货合并；若属于平行探索或修 Bug 可附带 `alternative_to` / `fixes`。

---

## CLI 命令行工作流（零第三方依赖）

```bash
# 1. 抢锁并创建独立隔间（自动扫描本地 Python 导入依赖并订阅）
python workspace_manager.py spawn agent_A src/weapon.py src/ammo.py --ttl 300

# 2. 安检、提交、AST 接口比对、史官归档并合并
python workspace_manager.py finish agent_A "feat: implement weapon fire logic" --task TASK-01 --fixes a1b2c3d4

# 3. 放弃任务 / 巡检与清理过期僵尸隔间
python workspace_manager.py abort agent_A
python workspace_manager.py reap --dry-run
python workspace_manager.py reap --grace 0

# 4. 史官：查看按任务归组的历史、导出审查视图 & 维护状态
python history_manager.py log
python history_manager.py view -o REVIEW.md
python history_manager.py view -o existing.md --force
python history_manager.py mark bbbb2222 discarded
python history_manager.py record a1b2c3d4 agent_A "feat: manual backfill" --task TASK-01

# 5. 关注与变更信箱
python inbox_manager.py watch agent_B src/weapon.py
python inbox_manager.py watchers
python inbox_manager.py inbox agent_B
python inbox_manager.py ack agent_B --all
python inbox_manager.py prune agent_B

# 6. AST 接口签名与本地依赖分析器
python ast_analyzer.py inspect src/weapon.py
python ast_analyzer.py deps src/player.py
python ast_analyzer.py diff old_weapon.py new_weapon.py

# 7. 锁管理辅助命令
python workspace_manager.py list
python lock_manager.py status
python lock_manager.py renew agent_A --ttl 300
python lock_manager.py lock agent_A src/helper.py --ttl 300
python lock_manager.py unlock agent_A
```

---

## 自动化测试

```bash
python -m unittest -v
```

---

## 使用注意事项（避坑清单）

1. **资源路径约定**：推荐使用相对仓库根目录的路径（如 `src/weapon.py`）。传入仓库内的绝对路径会被自动归一化为仓库相对路径；指向仓库外的路径会被直接拒绝。
2. **文件级锁粒度与重命名**：锁按具体文件路径精确匹配，**锁定目录名不会递归授权该目录下的子文件**；在隔间内重命名文件（`old.py` → `new.py`）会同时产生新旧两个改动路径，需事先锁定新旧两个路径才能通过越界安检。
3. **AST 通知过滤规则**：`.py` 文件仅修改注释、排版或函数体内部实现时自动静默跳过；只有对外接口签名发生新增、删除或修改时才向关注者投递通知。非 `.py` 文件任意变动均会通知。
4. **生命周期自动清理与保护闸**：`finish` 或 `abort` 结束后会自动清空该 Agent 的文件关注记录；`spawn` 只巡检提示过期空隔间，实际清理需显式调用 `reap` / `vcs_reap`。`.worktrees/` 下 `.git` 为目录的独立外来仓库默认被保护跳过，仅 `--force` / `force=True` 才允许强制清理。
5. **史官导出保护与状态保留**：`history_manager.py view -o` / `vcs_review_view(output_path=...)` 拒绝写入仓库外及任意层级的 `.git` / `.worktrees` 目录，且默认拒绝覆盖非本工具生成的已有文件（确认覆盖需传 `--force` / `force=True`）；`record` 重复登记同一提交且不传 `--status` 时会保留既有人工标记状态，不会冲掉 `discarded` / `candidate` 结论。
6. **长任务必须显式保活**：`spawn` 默认租约 300 秒，`lock` 默认 60 秒。只读与信箱类工具均不续约，保活只有显式调用 `vcs_heartbeat` / `vcs_renew`（或 `lock` / `spawn` 重新加锁）。
7. **保留 `.worktrees/` 忽略规则**：请务必在 `.gitignore` 中保留 `.worktrees/`，防止隔离工作区被主仓库误追踪。
8. **网络盘 / 云同步目录**：工具会自动检测 UNC 路径及 OneDrive / Dropbox / 坚果云等同步目录并关闭 SQLite WAL 模式；也可通过环境变量 `AGENT_VCS_WAL=0` 手动关闭。