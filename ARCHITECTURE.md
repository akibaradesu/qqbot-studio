# 开发者交接与架构说明 (ARCHITECTURE)

本文档帮助后续开发者快速理解代码结构并继续迭代。

## 目录与文件说明

- `bot.py`：核心异步事件循环与消息处理引擎（`asyncio` + `websockets`）。
  - `main()` / `bot_loop()` / `run_once()`：为 `bots.json` 中每个启用的机器人维护独立的 OneBot v11 WebSocket 长连接。
  - `on_group_message()`：群消息入口，负责记录上下文、触发后台识图（`bg_recognize_image`）与偷表情包（`bg_steal_memes`）、判断原生 `@` 或纯文本 `@人设名`，以及按 `reply_mode`（`patrol` / `mention`）路由至 `handle_mention()`。
  - `call_llm()` / `call_llm_with_retry()`：统一封装 `gemini`、`openai`、`zhipu` 三类接口，处理 `reasoning_effort`、思考预算、`400` 纯文本降级与 `429/5xx` 同模型备选 Key 故障转移。
  - `supports_native_vision()`：判断对话模型是否原生支持图片；不支持时自动先调用 `vision_api_id` 转写图片内容再注入上下文。
  - `parse_model_output()` / `apply_memory_update()`：解析回复气泡与 `<<<MEMORY>>>` 隐藏 JSON，更新群友印象与长期事实。
  - `topic_surf_loop()` / `trigger_topic_surf()`：冷场检测、定时槽位触发与百度贴吧冲浪暖群。
- `admin.py`：零外部前端依赖的 HTTP 管理后台（`ThreadingHTTPServer`），内置完整 SPA 前端（`LOGIN_HTML` / `DASHBOARD_HTML`，使用 Python raw string `r"""..."""`）。
  - 提供 `/api/status`、`/api/logs`、`/api/apis/*`、`/api/bots/*`、`/api/sandboxes/*`、`/api/personas/*`、`/api/memories/*`、`/api/memes/*`、`/api/topic/trigger` 与 `/api/deploy` 等 REST 接口。
  - 修改 `DASHBOARD_HTML` 中的 JS 后，建议用 `node --check` 提取 `<script>` 块做语法校验。

## 运行时数据布局（均已加入 `.gitignore`）

- `apis.json`：模型配置池与全局默认 `active_id` / `vision_api_id`。
- `bots.json`：多机器人实例列表（`id`, `qq`, `ws_url`, `ws_token`, `enabled`）。
- `sandboxes.json`：以 `"<bot_id>:<group_id>"` 为键的群沙箱配置。
- `sandboxes/<bot_id>_<group_id>/`：各沙箱独立的 `memories/` 与 `memes/` 目录。
- `personas/`：人设索引 `personas.json` 及对应文本文件。
- `chat_log.jsonl` / `quota.json`：统一日志流与每日配额计数。

## 扩展建议

1. **新增 LLM 提供商**：在 `bot.py` 的 `call_llm()` 中增加 `prov == "<name>"` 分支，并在 `admin.py` 的 API 表单下拉框中补充对应选项。
2. **新增群聊插件**：在 `sandboxes.json` schema 与 `admin.py` 插件面板中增加配置项，并在 `on_group_message()` 或独立 `asyncio` 后台循环中挂载逻辑。
3. **拆分模块化**：当前 `bot.py` 与 `admin.py` 为单文件设计（便于 `/api/deploy` 单文件热部署）；若后续功能继续膨胀，可将 `llm_client.py`、`memory_store.py`、`plugins/` 拆分为包结构。
