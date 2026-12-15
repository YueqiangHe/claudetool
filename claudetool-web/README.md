# claudetool-web

在服务器上直接启动 Claude Code 的网页 UI 与 HTTP/SSE API 服务（零外部依赖，纯 Python 3.10+ 标准库实现）。启动后在浏览器输入服务器网址即可打开对话，所有 Claude Code 执行、文件读写与工具调用均走你的服务器。

## 准备与启动

服务器需要 Python 3.10+ 以及已安装并完成认证、可正常运行的 Claude Code（`claude`）。

无需安装即可直接运行：

```bash
cd /path/to/claudetool-web
./claudetool-web
```

或者安装为命令行工具：

```bash
python3 -m pip install --user --no-build-isolation -e .
claudetool-web
```

默认监听 `0.0.0.0:8765` 并开启**免密直连**，启动后会在终端输出可直接访问的网址（例如 `http://<服务器IP>:8765/`）。

## 常用参数

- `--host` / `--port`：监听地址与端口（默认 `0.0.0.0:8765`）。
- `--token`：可选，设置访问密码/Token（也支持环境变量 `CLAUDETOOL_WEB_TOKEN`）；不传时免密直连，打开网页即用。
- `--random-token`：启动时自动生成随机访问 Token 并打印快捷登录链接。
- `--no-auth`：强制关闭 Token 认证（可覆盖环境变量）。
- `--claude-command`：服务器上的 Claude Code 启动命令，默认 `claude`（支持自动回退到 `bash -lic` 加载 nvm/alias）。
- `--cwd` / `--workspace-root` / `--allow-any-cwd`：设置默认工作目录与允许切换的工作区范围，防止越权访问。
- `--model` / `--permission-mode` / `--allowed-tools` / `--max-turns`：默认运行参数，额外参数可放在 `--` 后透传给 `claude`。
- `--data-dir`：会话历史持久化目录，默认 `~/.cache/claudetool/web`。

## HTTP / SSE API 接口

启用 `--token` 或 `--random-token` 后，所有 `/api/*`（除 `/api/health`）和 `/v1/*` 接口通过 `Authorization: Bearer <TOKEN>`、`X-API-Key: <TOKEN>` 或 `?token=<TOKEN>` 进行认证：

- `GET /`：自托管网页对话界面（无外部 CDN 依赖）。
- `GET /api/health`：健康检查与服务器 Claude Code 状态。
- `GET /api/workspaces`：查看允许的工作区目录。
- `GET / POST /api/sessions`、`GET / PATCH / DELETE /api/sessions/<id>`：会话管理与历史持久化。
- `POST /api/sessions/<id>/chat`：在指定会话发送消息（自动使用 `--resume` 延续 Claude 上下文；支持 `stream: true` SSE 流式或 `stream: false` JSON 返回）。
- `POST /api/sessions/<id>/stop`：中止当前正在生成的 Claude Code 进程。
- `POST /api/chat`：单次或指定 `session_id` 的便捷对话接口（默认返回完整 JSON）。
- `POST /v1/chat/completions`：OpenAI 兼容对话接口（支持 `stream: true/false`）。

示例：

```bash
curl -X POST "http://your-server:8765/api/chat" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "总结当前项目结构", "stream": false}'
```

## 验证

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖免密直连、Token 认证、工作区目录隔离、SSE 流式输出、多轮 `--resume` 续聊、会话中止、OpenAI 兼容接口及启动入口。模拟脚本测试不等于已在你的服务器上完成真实 `claude` 联调。
