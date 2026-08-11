# TG OpenCode Agent

通过 Telegram 远程驱动本机 [OpenCode](https://opencode.ai) 的个人 Coding Agent。

手机发消息 -> Telegram Bot -> 本地 TaskManager -> OpenCode 执行 -> 结果回传手机。

## 特性

- 消息/文件直接交给 opencode 执行，结果自动分段回传
- 会话自动续接（agent 有记忆），支持 `/attach` 续接电脑上任意会话
- 任务队列：单 worker 串行执行，支持排队、取消（`/cancel`，进程树清理）、`/tasks` 查看（短编号 #N）
- 模型选择：`/models` 列出可用模型（免费组/Go 组），`/model` 编号或格式切换
- 多用户隔离：白名单 + 会话归属 + 任务归属
- Windows 进程树终止（taskkill /T）、原子 state 写入、损坏自动备份
- 无第三方付费服务，纯本地运行，无公网 IP 需求（长轮询）

## 架构

```
Telegram
   |
bot.py (python-telegram-bot, 长轮询)
   |
TaskManager (asyncio.Queue + 单 worker)
   |
OpenCode subprocess (opencode run --format json)
   |
MCP 能力 (ida-pro-mcp / frida / chrome-devtools 等，按需配置)
```

## 安装

```powershell
# 1. 创建虚拟环境并安装依赖
python -m venv venv
venv\Scripts\python -m pip install -r requirements.txt

# 2. 配置（从 BotFather 创建 Bot 获取 Token）
copy .env.example .env
# 编辑 .env 填入 BOT_TOKEN

# 3. 安装 opencode CLI（必须，模型凭据复用 opencode 已有配置）
npm install -g opencode-ai
```

## 运行

```powershell
venv\Scripts\python -u bot.py
```

Windows 常驻：注册计划任务或使用 `run_bot.bat`（含防双开，支持任意安装路径）。

## 配置（.env）

| 变量 | 说明 |
|---|---|
| `BOT_TOKEN` | Telegram Bot Token（必填） |
| `OPENCODE_CMD` | opencode 可执行文件路径（默认自动查找） |
| `OPENCODE_MODEL` | 默认模型，格式 `provider/model` |
| `OPENCODE_WORKDIR` | 任务工作目录 |
| `OPENCODE_TIMEOUT` | 单任务超时秒数（默认 600） |
| `ALLOWED_USER_IDS` | 允许使用的用户 ID（逗号分隔；**留空 = 拒绝所有**） |
| `ADMIN_USER_IDS` | 管理员 ID，可查看电脑端(Desktop)会话（留空 = 等于白名单） |

## Bot 命令

| 命令 | 说明 |
|---|---|
| 直接发消息 / 发文件 | 交给 opencode 执行（自动续接上次会话） |
| `/new` | 重置会话 |
| `/sessions [N\|--all]` | 列出会话（📱手机 / 💻电脑 + 消息数） |
| `/attach <ID>` | 续接任意会话（支持短前缀） |
| `/history [N]` | 回看当前会话对话 |
| `/tasks [N]` | 查看我的任务（短编号 #N） |
| `/cancel <编号或ID>` | 取消任务（运行中：进程树终止） |
| `/models` | 列出可选模型（分组 + 编号） |
| `/model [编号或名称]` | 查看/切换模型 |
| `/workdir [路径]` | 查看/切换工作目录 |
| `/stats` | token 用量统计 |
| `/status` | 查看当前配置 |

## 测试

```powershell
# 默认单元测试（零 token、零真实 opencode、零真实 Telegram）
venv\Scripts\python -m unittest tests.test_task_manager -v

# 集成测试（需本机 opencode CLI）
$env:RUN_INTEGRATION = "1"
venv\Scripts\python -m unittest tests.test_task_manager
```

## 已知限制

- 任务表保存在内存（重启丢失），state.json 仅保存用户配置与会话映射
- 文件上传上限 20MB（Telegram Bot API 限制）
- 单 worker 串行执行（一次一个任务，其余排队）
- 编号为动态生成：列表刷新后编号可能变化，取消前先 `/tasks` 确认

## 免责声明

本项目仅供个人与学习用途。使用前请遵守 Telegram 服务条款、模型提供商条款及所在地区法律法规。
