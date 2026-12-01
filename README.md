# QQBot Studio

基于 **OneBot v11 (NapCat)** 的多机器人、多群组独立沙箱 QQ AI 助手与 Web 后台管理系统。

## 核心特性

- **多机器人 & 多群独立沙箱**：支持同时接入多个 QQ 账号（`bots.json`）与多个 QQ 群（`sandboxes.json`），每个 `(bot_id, group_id)` 拥有独立的对话模型、人设、长期记忆、表情包库与插件开关，互不串群。
- **QQBot Studio Web 控制台**（`admin.py`）：内置现代化无框架 Web 管理台（端口默认 `6100`），支持：
  - 总览 KPI、实时群聊/问答/识图/报错日志流与热部署接口（`POST /api/deploy`）
  - 多模型 API 池管理、各 API 对应的「群 / Bot 号 / 角色卡」绑定视图与一键连通性测试
  - 四维结构化人设卡片编辑器
  - 群友印象档案与长期记忆事实管理
  - 表情包库管理与插件中心
- **多模型路由与容灾**：原生支持 **Gemini**（`google-genai` Interactions API）、**OpenAI 兼容中转站**（DeepSeek、Claude 中转等，自动补全 `/v1/chat/completions`）、**智谱 GLM**；支持 `429/5xx` 自动退避与同模型备选 Key 故障转移。
- **三层长期记忆 & 自动 `@`**：
  - 短期群聊上下文 + 群友印象档案（`<<<MEMORY>>>` 隐藏协议自动更新，支持手动 `@bot 记住/忘掉`）+ 关键词/说话人召回长期事实。
  - 回复中提及群友昵称或 `@QQ号` 时自动转换为真实 OneBot `@` 消息段；支持原生 QQ `@` 与纯文本 `@人设名` 触发。
- **多模态识图 & 自动偷表情包**：支持群内图片/表情包自动识别（不具备原生视觉的模型自动路由至独立 `vision_api_id`），并按情绪标签自动收藏群友表情包用于斗图。
- **指定贴吧搬运 & 定时暖群**：支持在指定若干贴吧直接搬运热帖（多图自动纵向拼接成一张长图发往群聊），在群聊冷场或指定时间点以人设口吻自然转述挑起话题。

## 系统架构

```mermaid
flowchart LR
  QQ["QQ 群聊"] <-->|"WebSocket (OneBot v11)"| NapCat["NapCat Docker"]
  NapCat <-->|"ws://127.0.0.1:3001+"| Bot["bot.py 核心引擎"]
  Bot -->|"沙箱隔离读写"| Data["sandboxes / memories / memes"]
  Bot -->|"对话 / 识图 / 联网"| LLM["Gemini / OpenAI / Zhipu"]
  Admin["admin.py Web 控制台 (:6100)"] -->|"配置热更新 & 服务重启"| Bot
  Admin <-->|"日志 / 记忆 / 状态"| Data
```

## 快速开始

### 1. 启动 NapCat（OneBot v11 正向 WebSocket）

参考 [`deploy/docker-compose.napcat.yml`](deploy/docker-compose.napcat.yml) 启动 NapCat 容器，并在 NapCat WebUI（默认 `6099` 端口）中配置正向 WebSocket 服务端（例如 `ws://127.0.0.1:3001`）。

### 2. 安装 Python 依赖

建议使用 Python 3.11+：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. 配置环境变量与示例文件

```bash
cp .env.example .env
# 编辑 .env，设置 ADMIN_PASSWORD、OB11_WS_URL、OB11_TOKEN、BOT_QQ 等

# 可选：复制示例配置作为初始数据（也可直接在 Web 后台添加）
cp examples/apis.example.json apis.json
cp examples/bots.example.json bots.json
cp examples/sandboxes.example.json sandboxes.json
```

### 4. 启动服务

```bash
# 启动管理后台（默认 http://127.0.0.1:6100）
python admin.py

# 另开终端启动机器人核心
python bot.py
```

生产环境可使用 [`deploy/qqbot.service`](deploy/qqbot.service) 与 [`deploy/qqbot-admin.service`](deploy/qqbot-admin.service) 注册为 `systemd` 守护进程。

## 后续开发指引

详细的模块划分、沙箱存储结构、隐藏记忆协议与扩展方式请参阅 [`ARCHITECTURE.md`](ARCHITECTURE.md)。

## License

[MIT](LICENSE)
