<div align="center">

[![English](https://img.shields.io/badge/lang-English-blue.svg)](README.md)
[![简体中文](https://img.shields.io/badge/语言-简体中文-red.svg)](README.zh-CN.md)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-green.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B%20(纯标准库零依赖)-3776AB.svg)](scripts/roomctl.py)

# Agent War Room (`agent-warroom`)

**把 Claude Code、OpenAI Codex 与 Google Antigravity 拉进同一个持久化群聊 + 原子类 JIRA 战情室——支持唯一 Leader 汇报、物理只读审稿、4-Eyes 双人交叉验收，以及专为人类阅读打磨的实时流式 Web 看板。**

<p>
  <img src="docs/assets/warroom-web-ui.png" alt="Agent War Room 实时 Web 战情室实景：4 席位跨引擎自举会战，5/5 工单经 4-Eyes 独立复核全部闭环" width="100%" />
</p>

</div>

---

## 为什么需要 Agent War Room？

在复杂代码重构、论文审改或科研实验脚本排障中，临时手动串联 `claude`、`codex`、`agy`（或者把它们扔进没有状态约束的普通群聊）往往会遇到 **4 个典型痛点**：

1. **意见漏改**：审稿 Agent 洋洋洒洒提了十几条问题，改着改着悄悄漏掉两三条，没人追踪闭环。
2. **既当运动员又当裁判员**：写代码的 Agent 自己改完自己宣布「已修复」，缺少独立复核。
3. **并发改文件互相踩踏**：两个 Agent 同时改坏同一个脚本；而强制套用 `git worktree` 在未建 Git 的论文草稿、PPTX/图片/实验数据目录里又太重。
4. **上下文爆炸与主对话刷屏**：来回粘贴几十 KB 的全文 Markdown 狂烧 Token，内部冗长争论直接淹没人类的主聊天框。

**Agent War Room** 用 **100% Python 3.9+ 标准库（零第三方依赖、空闲 0 内存常驻）** 系统化解决上述问题：

- **Leader Mode 汇报隔离**：指定唯一 `--leader`（既可以是你当前正在对话的主控 Agent，也可以指定某个 CLI 席位自主领队）。组员内部查问题、贴单、抢单、打回全部沉淀在房间时间线里，**最终只由 Leader 向你输出干净的结论与看板摘要**。
- **原子类 JIRA 状态机 + 4-Eyes 双人验收硬约束**：每个问题都必须建为结构化工单（`ISS-001`，`P0`–`P3`），经 `fcntl` 文件锁保护流转：`OPEN → CLAIMED → IN_REVIEW（必填测试/Diff 凭据）→ CLOSED / REOPENED / WONTFIX`。**代码层硬性禁止修单人关自己的单**，必须由只读审稿席位、提单人或组长独立复核后才能结单。
- **系统级只读沙箱 + `<room_op>` 跨沙箱指令块**：`reviewer` 席位强制以物理只读权限运行（`codex -s read-only` / `claude` 禁用写工具 / `agy --mode plan`），绝无可能手滑改坏你的正文或代码；同时通过沙箱外解析 `<room_op>` 指令块，让只读席位照常建单、打回与关单。
- **双模式并发隔离（`file-lock` + `worktree`）**：默认开启**工单绑定的文件互斥写锁**（非 Git 目录开箱即用，抢单即锁关联 `files`，撞锁立即拦截）；纯代码 Git 仓库支持一键切换 `--isolation worktree` 独立分支工作树。
- **注重人类可读性的实时 Web 战情室（`warroom serve`）**：`250ms` SSE 秒级流式展示各席位实时思考与工具执行步骤；历史消息按 `seq` 做 **Keyed 增量 DOM 更新**（上翻阅读、拖选复制文字或展开源码预览时绝不跳动打断），内置 GFM 表格、长代码折叠复制与带行号的工作区源码抽屉。

---

## 架构与工单状态流转

```mermaid
flowchart LR
    U["人类决策者"] <-->|" 阶段简报 & 最高指令 "| L["Leader 组长 (@agy / @claude / @codex)"]
    subgraph Room["持久化战情室 (.warroom / ~/.warroom)"]
        L <-->|" @点名 增量游标投递 (seq > cursor) "| BUS["messages.jsonl + 席位级 flock"]
        R1["@claude-rev (只读审稿席位)"] <--> BUS
        R2["@codex-rev (只读审稿席位)"] <--> BUS
        W1["@codex-dev (读写开发席位)"] <--> BUS
        BUS <--> JIRA["issues.json (4-Eyes 验收 + 文件互斥锁 / Worktree)"]
    end
    Room -.->|" 250ms SSE 实时推送 "| WEB["Web 可视化战情室 (127.0.0.1:8765)"]
    U -.->|" 随时看盘 / 插话点名 / 一键裁决 "| WEB
```

```mermaid
stateDiagram-v2
    [*] --> OPEN: issue_create (审稿 / 开发 / 组长提单)
    OPEN --> CLAIMED: issue_claim (开发认领并锁定关联文件)
    CLAIMED --> OPEN: issue_unclaim (释放文件写锁)
    CLAIMED --> IN_REVIEW: issue_resolve + 实测凭据 (释放写锁并唤醒审稿人)
    IN_REVIEW --> CLOSED: issue_close (4-Eyes 独立复核: 验收人 != 修复人)
    IN_REVIEW --> REOPENED: issue_reopen + 具体打回原因
    REOPENED --> CLAIMED: issue_claim (重新加锁精修)
    OPEN --> WONTFIX: issue_wontfix (仅限组长或人类裁决)
```

---

## 一键安装

### 环境要求
- **Python 3.9+**（纯标准库，无需安装任何第三方包）
- 本机已安装并登录任意两款或三款编程 Agent CLI：`claude`（Claude Code）、`codex`（OpenAI Codex）、`agy`（Google Antigravity）

### 方式一：三端全局 Skill + `warroom` 命令一键挂载（推荐）

执行 `./install.sh` 会自动将 Skill 软链挂载到 **Antigravity**（`~/.gemini/config/skills`）、**Claude Code**（`~/.claude/skills`）和 **Codex**（`~/.codex/skills`），并在 `~/.local/bin/warroom` 生成快捷命令：

```bash
git clone https://github.com/shierxtQ/agent-warroom.git
cd agent-warroom
./install.sh
```

*(如需卸载全部软链：`./install.sh --uninstall`)*

### 方式二：通过 `skills` CLI 安装

```bash
npx skills add shierxtQ/agent-warroom
```

---

## 快速上手

### 1. 在任意一端直接用自然语言开局

挂载完成后，无论你在 **Antigravity**、**Claude Code** 还是 **Codex** 里，直接说：

> *「开个 `agent-warroom`，你当 Leader，拉 Claude 和 Codex 当只读 Reviewer 先把这套代码/论文稿里的所有隐患贴成 P0–P3 JIRA Issue，再派 Worker 逐单认领修复并附测试证据，全部通过 4-Eyes 交叉验收闭环后向我汇报。」*

### 2. 打开实时流式 Web 战情室

```bash
warroom serve --port 8765 --open
```

浏览器打开 `http://127.0.0.1:8765/` 即可实时监看与操控（默认全英文界面，顶栏点 **`🌐 中文`** 一键切换中英双语）：
- **三模式阅读布局**：顶部一键切换 **`Split View / 双栏同屏`**、**`Kanban / 专注看板`**、**`Reading / 专注阅读`**（居中宽屏精读技术交锋），支持浅色纸感 / 深色主题切换。
- **降噪时间线过滤**：一键切换 **`完整时间线`** / **`仅看讨论正文`**（隐藏所有工单状态横幅，只看推理对话）/ **`仅看工单节点`**。
- **工单与源码联动抽屉**：点击任一工单卡片或对话中的 `🎫 ISS-xxx` 徽章，右侧即滑出完整描述、测试凭据、四眼验收记录，并可**直接点击关联文件名带行号预览工作区源码**，或直接点按钮做人工裁决（核准结单 / 打回重修 / `Won't Fix` / 底部输入框 `@席位` 插话）。

### 3. 命令行编排示例

```bash
# 1. 初始化房间（默认 file-lock，Git 仓库可选 --isolation worktree）
warroom init \
  --workspace /path/to/project \
  --title "核心模块会战" \
  --goal "全面排查边界缺陷，逐单修复并完成 4-Eyes 独立复核" \
  --leader agy \
  --seat "agy:host:leader:总体架构统筹与用户汇报" \
  --seat "claude:claude:reviewer:只读逻辑与边界审计师" \
  --seat "codex:codex:worker:核心实现与自动化测试工程师"

# 2. 派发首轮任务（有序流水线规则：只给第一步要唤醒的席位加 @，下游成员直呼其名不加 @）
warroom --room /path/to/project/.warroom/<room-id> post --as agy \
  -m "请 @claude 全面审查目标模块并建立 P0-P3 工单，建完单后 @ 通知 codex 认领修复并交叉验收。"

# 3. 启动后台多 Agent 自动接力循环（同角色只读审稿席位会自动并行加速）
warroom --room /path/to/project/.warroom/<room-id> loop --max-hops 8

# 4. 输出干净的组长汇报摘要
warroom --room /path/to/project/.warroom/<room-id> report
```

---

## 运行代码规范检查与回归测试

```bash
ruff check --preview . && ruff format --check .
python3 -B tests/test_backend.py -v
python3 -B tests/test_e2e_workflow.py -v
node --test tests/web.cjs
```

## 开源许可

本项目基于 [Apache License 2.0](LICENSE) 开源。
