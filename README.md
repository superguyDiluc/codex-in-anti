# codex-in-anti

[简体中文](README.md) | [English](README.en.md)

让 Antigravity 作为主编排者、进度与边界监督者、代码审查者及最终验收者，通过 OpenAI Codex CLI 指挥 GPT 完成有界编码、调试与重构任务。本仓库基于上游 [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti) 派生并持续维护。

### 核心特性

`codex-in-anti` 采用白名单配置隔离、非错误在途脉搏通信协议、活跃心跳完整闭环看门狗与实时过程面板协同工作。

在默认 `isolated` 模式下，封装层通过 `--ignore-user-config` 跳过桌面端 `~/.codex/config.toml` 中的 GUI 插件、第三方重型 MCP Server、Hooks、Memories 与 `chronicle`，由 Python 标准库 `tomllib` 提取 `model`、`model_provider`、`model_catalog_json`、`model_context_window`、`model_reasoning_effort`、`service_tier`、`features.fast_mode`、当前供应商连接参数及 `[shell_environment_policy]` 注入子进程，同时自动检测宿主机解释器环境并在缺少裸 `python` 命令时补充 `python3` 调用说明。Python 3.10 环境会自动切换至 `-p worker` 模式运行。

MCP 服务端针对长耗时工程任务实现了安全的分段轮询协议与零阻塞探针机制。单次 `wait_codex_task` 调用默认等待 `90` 秒并自动钳制在 `120` 秒以内，稳定保持在 Antigravity 宿主 `180` 秒单次工具调用时限下方；当 Codex 仍在后台推进代码与测试时，`wait_codex_task` 返回 `isError: false` 与 3 至 5 行紧凑的 `[CODEX_IN_PROGRESS]` 脉搏摘要，待任务完成后再一次性交付完整结构化 JSON。主代理可随时调用零阻塞探针 `probe_codex_task`（`<10ms`）核查静默秒数、最近活动步骤及已修改文件是否超出 `allowed_paths` 授权范围，一旦发现越界漂移或死循环即可调用 `stop_codex_task` 优雅终止任务。

后台工作进程由基于流式输出的活跃心跳看门狗（默认 `idle_timeout = 900` 秒无输出才判定死锁）守护，保障 Codex 完整走完编码实现、单元测试、静态门禁、边缘修复与交接单输出闭环。会话默认开启持久化（`persist = true`），并在传入 `session_id` 恢复前预先核验磁盘 rollout 文件。

内嵌与侧边栏 MCP App 面板（预打包于 `assets/app.html`，运行无需安装 Node.js）提供实时命令流、可点击打开侧边栏的文件变更芯片及 Token 消耗统计。面板自动将 `rg`、`grep` 无匹配返回 `exit=1` 及 `git diff --quiet`、`test` 条件检查识别为正常探索步骤，对编码迭代中途的过程调试非零返回采用温和的 `exit N` 胶囊折叠展示，将醒目的红色高亮保留给真正导致任务终止的故障步骤。

### 环境要求

运行环境需具备 Antigravity（用户级技能目录 `~/.gemini/config/skills`、插件目录 `~/.gemini/config/plugins`）、已安装并完成鉴权的 OpenAI Codex CLI（支持 `~/.codex/auth.json` 登录态、自定义 `model_providers` 令牌或 `OPENAI_API_KEY`），以及 Python 3.10 及以上版本（推荐 Python 3.11+ 以启用标准库 `tomllib` 白名单隔离）。

### 快速安装

支持 macOS、Linux 与 Windows 跨平台一键安装：

```bash
git clone https://github.com/superguyDiluc/codex-in-anti.git
cd codex-in-anti
python3 install.py
```

安装脚本会自动将独立 CLI 技能安装到 `~/.gemini/config/skills/codex-worker/`，将 Codex Worker MCP App 插件安装到 `~/.gemini/config/plugins/codex-in-anti/`，按需初始化 `~/.codex/worker.config.toml`（传入 `--force` 可覆盖已有文件），并在末尾运行 `codex_run.py doctor` 验证 CLI 路径、鉴权配置、白名单提取与 Schema 完整性。

可通过命令行参数或环境变量指定自定义目录：

```bash
python3 install.py --skills-dir /custom/skills --plugins-dir /custom/plugins --codex-home /custom/.codex
```

### MCP 编排与探针工具

安装插件后，Antigravity 会加载 `codex_worker` MCP 服务与 `codex-worker-mcp` 技能，包含五个面向编排与监控的核心工具：

| 工具名 | 作用说明 |
| :--- | :--- |
| `start_codex_task` | 在后台启动白名单隔离的 Codex 任务，默认持久化会话并挂载内联实时过程面板，立即返回 `run_id` |
| `wait_codex_task` | 按 `<=120s` 安全窗口（默认 `90s`）等待任务；在途返回非错误 `[CODEX_IN_PROGRESS]` 紧凑脉搏，完工返回完整交接单 |
| `probe_codex_task` | 零阻塞探针（`<10ms`），巡检活跃度、最近操作轨迹，并比对 `allowed_paths` 检测越界修改漂移 |
| `stop_codex_task` | 在探针检测到范围漂移或死循环时，附带原因向活跃运行发送终止信号并同步更新面板状态 |
| `open_codex_panel` | 在侧边栏或全局视图打开运行监控面板，支持查看历史记录与外部 CLI 实时同步任务 |

### 命令行封装脚本用法

在纯终端场景或调试自检时，可直接调用 `codex_run.py`：

```bash
# 环境健康自检
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py doctor

# 有界写入任务（默认 isolated 白名单 + workspace-write + 会话持久化 + 900s 活跃看门狗）
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py exec \
  -C /path/to/repo \
  --effort medium \
  --prompt "在 src/config.py 中实现 parse_config()，并运行 pytest tests/test_config.py 验证通过。"

# 在独立 Git Worktree 分支中隔离执行
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py exec \
  -C /path/to/repo \
  --worktree feat-config \
  --prompt "重构配置加载模块并补全单元测试，最后运行 pytest。"

# 凭 session_id 多轮续接会话
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py resume \
  -C /path/to/repo \
  <session_id> \
  --prompt "补充处理过期时间字段缺失的边界条件并重跑单测。"
```

常用命令行参数说明如下：

| 参数 | 说明 |
| :--- | :--- |
| `-C`, `--cwd` | 工作目录（默认 `.`） |
| `--mode` | 沙箱策略：`write`（`workspace-write`）或 `read-only` |
| `--config-mode` | 配置模式：`isolated`（默认白名单隔离）、`profile`（`-p worker`）或 `inherit` |
| `--worktree [NAME]` | 在临时独立 Git Worktree 分支中执行（`exec` 专用） |
| `-m`, `--model` | 覆盖本次运行的 Codex 模型 |
| `--effort` | 覆盖推理强度：`low`、`medium` 或 `high` |
| `--persist` / `--ephemeral` | 保留会话记录以供后续 `resume`（默认 `--persist`）或退出后丢弃 |
| `--idle-timeout` | 连续无流式输出的死锁保护秒数（默认 `900`） |
| `--timeout` | 可选的硬性挂钟总时长上限秒数（默认 `0`，代表由活跃看门狗守护直至完成闭环） |
| `--no-panel-sync` | 禁用 CLI 任务向 MCP 面板目录同步实时状态 |

### 二次开发与验证

修改前端面板源码 `plugin/codex-in-anti/ui-src/main.ts` 或 `index.html` 后，可在 `ui-src` 目录执行打包并运行仓库自带的协议与看门狗测试套件：

```bash
cd plugin/codex-in-anti/ui-src && npm install && npm run build
cd ../../.. && python3 -m unittest discover -s tests -v
```

### 目录结构

```text
codex-in-anti/
├── install.py                                  # 跨平台一键安装脚本
├── install.sh                                  # POSIX 安装入口脚本
├── plugin/
│   └── codex-in-anti/                          # Antigravity MCP App 插件
│       ├── plugin.json                         # 插件清单（0.3.0）
│       ├── mcp_config.json                     # MCP 服务端启动配置
│       ├── assets/
│       │   ├── app.html                        # 预构建单文件前端面板
│       │   └── logo.svg                        # 插件图标
│       ├── server/
│       │   └── mcp_server.py                   # MCP 通信协议、探针与生命周期服务端
│       ├── skills/
│       │   └── codex-worker-mcp/
│       │       └── SKILL.md                    # MCP 编排与探针监督技能
│       └── ui-src/                             # 前端 TypeScript 源码与 esbuild 构建脚本
├── profiles/
│   └── worker.config.toml                      # Codex Worker 默认配置文件
├── skill/
│   └── codex-worker/
│       ├── SKILL.md                            # 独立 CLI 编排技能
│       ├── resources/
│       │   └── handoff_schema.json             # 结构化交接单 JSON Schema
│       └── scripts/
│           └── codex_run.py                    # 白名单隔离与活跃看门狗封装脚本
└── tests/
    └── test_protocol_and_ui.py                 # 通信协议、探针、看门狗与面板规则测试
```

### 开源协议

本项目遵循 [MIT](LICENSE) 协议开源。
