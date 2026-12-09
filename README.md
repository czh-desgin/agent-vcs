# agent-vcs

面向多 AI Agent 并发协作的本地 Git 协调工具：基于 **SQLite 原子锁**（`.git/repo.db`）、**Git Worktree 隔离工作区**、**Python AST 接口变更检测**与 **MCP Server 网关**，防止多个 Agent 同时修改同一文件引发合并冲突，并在接口契约发生变化时自动通知关注该文件的其他 Agent。

> 环境要求：Python 3.10+、Git（核心 CLI 模块**零第三方依赖**，兼容 Windows / Linux / macOS；仅 `mcp_server.py` 需安装 `mcp` SDK）

---

## 快速接入 MCP Server（推荐）

让 Claude Code、Cursor、Gemini CLI 等支持 MCP 的 AI 客户端原生调用 `agent-vcs`：

### 1. 安装 MCP SDK
```bash
pip install mcp
```

### 2. 在客户端 MCP 配置文件中添加服务
将路径替换为你的实际存放路径与目标代码仓库路径（通过 `AGENT_VCS_REPO` 指定要协调的 Git 仓库）：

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

### 3. 暴露的 13 个 MCP 工具

| 类别 | 工具名 | 作用说明 |
| :--- | :--- | :--- |
| **隔间与交付** | `vcs_spawn` | 原子抢锁并创建 `.worktrees/<agent_id>` 独立工作区（默认租约 300s） |
| | `vcs_finish` | 越界安检、提交、AST 接口比对通知并合并回主分支，随后自动清理 |
| | `vcs_abort` | 放弃改动，强制移除隔间、删分支、清订阅并释放锁 |
| | `vcs_list` | 列出当前活跃的 Git worktree 工作区 |
| **文件锁管理** | `vcs_lock` | 任务中途为同一 Agent 追加锁定新文件（原子全有或全无） |
| | `vcs_renew` | 延长当前有效锁的租约时间 |
| | `vcs_unlock` | 手动释放指定 Agent 持有的全部锁 |
| | `vcs_status` | 查看当前活跃锁及剩余租约秒数 |
| **关注与信箱** | `vcs_watch` | 订阅指定文件的对外接口变更提醒 |
| | `vcs_unwatch` | 取消关注指定文件（或 `remove_all=True` 清空全部） |
| | `vcs_inbox` | 查看未读消息（`include_read=True` 可看历史已读） |
| | `vcs_ack` | 将消息标记为已读（支持指定 `msg_ids` 或 `ack_all=True`） |
| **契约预览** | `vcs_inspect` | 提取指定 Python 文件的对外类与函数签名清单 |

### 4. 推荐配置给协作 Agent 的系统指令
> 1. 开始任务前，先调用 `vcs_inbox(agent_id)` 检查未读接口变更，并对依赖的上游文件调用 `vcs_watch(agent_id, [...])`。
> 2. 修改任何文件前，必须先调用 `vcs_spawn(agent_id, [...])`，并且**只在 `.worktrees/<agent_id>/` 目录内读写代码**，严禁直接修改主工作区。
> 3. 完成改动后调用 `vcs_finish(agent_id, message)` 交货合并。

---

## CLI 命令行工作流（零第三方依赖）

### 1. 抢锁并创建独立隔间（`spawn`）
```bash
python workspace_manager.py spawn agent_A src/weapon.py src/ammo.py --ttl 300
```

### 2. 安检、提交、AST 接口比对并合并（`finish`）
```bash
python workspace_manager.py finish agent_A "feat: implement weapon fire logic"
```

### 3. 取消任务或清理现场（`abort`）
```bash
python workspace_manager.py abort agent_A
```

### 4. 关注与变更信箱（`inbox_manager.py`）
```bash
python inbox_manager.py watch agent_B src/weapon.py
python inbox_manager.py watchers
python inbox_manager.py inbox agent_B
python inbox_manager.py ack agent_B --all
python inbox_manager.py prune agent_B
```

### 5. AST 接口签名分析器（`ast_analyzer.py`）
```bash
python ast_analyzer.py inspect src/weapon.py
python ast_analyzer.py diff old_weapon.py new_weapon.py
```

### 6. 锁管理辅助命令（`lock_manager.py`）
```bash
python workspace_manager.py list
python lock_manager.py status
python lock_manager.py renew agent_A --ttl 300
python lock_manager.py lock agent_A src/helper.py --ttl 300
python lock_manager.py unlock agent_A
```

---

## 使用注意事项（避坑清单）

1. **资源路径约定**：推荐使用相对仓库根目录的路径（如 `src/weapon.py`）。传入仓库内的绝对路径会被自动归一化为仓库相对路径；指向仓库外的路径会被直接拒绝。
2. **文件级锁粒度与重命名**：锁按具体文件路径精确匹配，**锁定目录名不会递归授权该目录下的子文件**；在隔间内重命名文件（`old.py` → `new.py`）会同时产生新旧两个改动路径，需事先锁定新旧两个路径才能通过越界安检。
3. **AST 通知过滤规则**：`.py` 文件仅修改注释、排版或函数体内部实现时自动静默跳过；只有对外接口签名发生新增、删除或修改时才向关注者投递通知。非 `.py` 文件任意变动均会通知。
4. **生命周期自动清理**：`finish` 或 `abort` 结束后会自动清空该 Agent 的文件关注记录，避免已退出 Agent 持续接收冗余通知。
5. **长任务必须续期**：`spawn` 默认租约 300 秒，`lock` 默认 60 秒。租约过期后锁会被自动清理，长任务请定期执行 `renew`。
6. **保留 `.worktrees/` 忽略规则**：请务必在 `.gitignore` 中保留 `.worktrees/`，防止隔离工作区被主仓库误追踪。
7. **网络盘 / 云同步目录**：工具会自动检测 UNC 路径及 OneDrive / Dropbox / 坚果云等同步目录并关闭 SQLite WAL 模式；也可通过环境变量 `AGENT_VCS_WAL=0` 手动关闭。