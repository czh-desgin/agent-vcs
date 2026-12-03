# agent-vcs

面向多 AI Agent 并发协作的本地 Git 协调工具：基于 **SQLite 原子锁**（`.git/repo.db`）、**Git Worktree 隔离工作区**与 **Python AST 接口变更检测**，防止多个 Agent 同时修改同一文件引发合并冲突，并在接口契约发生变化时自动通知关注该文件的其他 Agent。

> 环境要求：Python 3.10+、Git（零第三方依赖，兼容 Windows / Linux / macOS）

---

## 核心工作流

### 1. 抢锁并创建独立隔间（`spawn`）
为 Agent 申请文件锁并创建独立的 `.worktrees/<agent_id>` 目录和临时分支 `agent/<agent_id>`（默认租约 300 秒）：

```bash
python workspace_manager.py spawn agent_A src/weapon.py src/ammo.py --ttl 300
```

### 2. 在独立隔间内修改代码
所有文件改动都在 `.worktrees/agent_A/` 中进行，互不干扰其他 Agent 或主工作区。

### 3. 安检、提交、AST 接口比对并合并（`finish`）
自动核对锁是否有效、检查是否修改了未上锁文件；全部通过后提交并合并回默认主分支，随后自动分析改动文件并向关注者投递变更提醒，最后清理隔间、锁与该 Agent 的关注订阅：

```bash
python workspace_manager.py finish agent_A "feat: implement weapon fire logic"
```

> 若被拦截（锁过期、越界修改、合并冲突），工具会**保留隔间现场与分支**，不会删除已写代码。

### 4. 取消任务或清理现场（`abort`）
放弃本次改动，强制移除工作区目录、删除临时分支、清理该 Agent 的文件关注记录并释放锁：

```bash
python workspace_manager.py abort agent_A
```

---

## 文件关注与变更信箱（`inbox_manager.py`）

用于多 Agent 之间的接口变更异步通知闭环（`watch` → `finish` 自动投递 → `inbox` → `ack`）：

```bash
# 1. 订阅指定文件的变更提醒
python inbox_manager.py watch agent_B src/weapon.py

# 2. 查看当前关注列表（可加 agent_id 过滤）
python inbox_manager.py watchers

# 3. 查看未读信箱消息（加 --all 可查看已读历史）
python inbox_manager.py inbox agent_B

# 4. 将消息标记为已读（可指定具体消息 ID 或 --all）
python inbox_manager.py ack agent_B --all

# 5. 取消关注或清理已读历史消息
python inbox_manager.py unwatch agent_B src/weapon.py
python inbox_manager.py prune agent_B
```

**通知触发规则**：
* **`.py` 文件**：`finish` 合并后自动调用 AST 分析器对比合并前后的对外接口签名（顶层函数、类、类方法、装饰器、参数列表与返回标注）。**仅修改注释、排版或函数体内部实现时自动静默跳过**，避免无意义的 Token 噪音；只有对外接口发生新增、删除或签名变更时才向关注者（不含修改者本人）投递差异摘要。
* **非 `.py` 文件**：任意改动合并后均向关注者投递文件更新提醒。

---

## AST 接口签名分析器（`ast_analyzer.py`）

可独立调用以查看单个 Python 文件的对外接口清单，或比对两个版本的接口差异（退出码 `0` 表示成功，`1` 表示文件读取或语法解析失败）：

```bash
python ast_analyzer.py inspect src/weapon.py
python ast_analyzer.py diff old_weapon.py new_weapon.py
```

---

## 常用辅助命令

```bash
# 查看当前活跃工作区
python workspace_manager.py list

# 查看当前锁状态与剩余租约时间
python lock_manager.py status

# 长任务续期（默认续期 60 秒，可自定义 --ttl）
python lock_manager.py renew agent_A --ttl 300

# 中途为同一 Agent 补锁新文件（需无人占用）
python lock_manager.py lock agent_A src/helper.py --ttl 300

# 手动释放锁
python lock_manager.py unlock agent_A
```

---

## 使用注意事项（避坑清单）

1. **资源路径约定**：推荐使用相对仓库根目录的路径（如 `src/weapon.py`）。传入仓库内的绝对路径会被自动归一化为仓库相对路径；指向仓库外的路径会被直接拒绝。
2. **文件级锁粒度与重命名**：锁按具体文件路径精确匹配，**锁定目录名不会递归授权该目录下的子文件**；在隔间内重命名文件（`old.py` → `new.py`）会同时产生新旧两个改动路径，需事先锁定新旧两个路径才能通过越界安检。
3. **生命周期自动清理**：`finish` 或 `abort` 结束后会自动清空该 Agent 的文件关注记录，避免已退出 Agent 持续接收冗余通知。
4. **长任务必须续期**：`spawn` 默认租约 300 秒，`lock` 默认 60 秒。租约过期后锁会被自动清理，其他 Agent 可抢占同一文件，长任务请定期执行 `lock_manager.py renew <agent_id> --ttl <秒数>`。
5. **保留 `.worktrees/` 忽略规则**：请务必在 `.gitignore` 中保留 `.worktrees/`，防止隔离工作区被主仓库误追踪。
6. **网络盘 / 云同步目录**：工具会自动检测 UNC 路径及 OneDrive / Dropbox / 坚果云等同步目录并关闭 SQLite WAL 模式；也可通过环境变量 `AGENT_VCS_WAL=0` 手动关闭。