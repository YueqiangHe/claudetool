# claudetool-web

在服务器上直接启动 Claude Code 的网页 UI 与 HTTP/SSE API 服务（零外部依赖，支持 Python 3.10–3.14+）。启动后在浏览器输入服务器网址，先验证服务器系统登录（例如 `root` 及服务器密码），再注册/登录个人账号即可使用服务器上的 Claude Code，并按账号保存与恢复过往全部对话记录。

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

默认监听 `0.0.0.0:8765`，启动后会在终端输出可直接访问的网址（例如 `http://<服务器IP>:8765/`）。

## 两步登录与账号体系

1. **第 1 步（服务器验证）**：输入服务器系统用户名（如 `root`）和服务器登录密码。服务端通过 Linux PAM 校验真实系统密码（若以非 `root` 用户运行且需要校验其他用户密码，可使用 `sudo` 启动，或通过 `--server-password` 指定密码）。内置失败次数限流防爆破。
2. **第 2 步（个人账号注册/登录）**：通过服务器验证后，可注册或登录自己的网页账号。每个账号拥有独立的会话列表与历史对话记录，下次重新登录即可查看并继续之前的对话。

## 常用参数

- `--host` / `--port`：监听地址与端口（默认 `0.0.0.0:8765`）。
- `--server-user`：限制允许验证服务器登录的系统用户名，可重复指定（例如 `--server-user root`）。
- `--server-password`：可选，指定固定服务器验证密码（不传时调用 Linux PAM 校验真实系统密码）。
- `--max-register-per-ip`：同一 IP 最多允许发起的注册请求数，默认 `3`（持久化保存，重启后依然生效）。
- `--trust-proxy`：仅当部署在 Nginx/Caddy 等反向代理后方时开启，允许读取 `X-Forwarded-For` 识别真实客户端 IP。
- `--token` / `--random-token`：切换为 API Token 模式（适合纯脚本/第三方客户端调用，支持 `CLAUDETOOL_WEB_TOKEN` 环境变量）。
- `--no-auth`：关闭所有认证（仅限受信内网或本地调试）。
- `--claude-command`：服务器上的 Claude Code 启动命令，默认 `claude`（支持自动回退到 `bash -lic` 加载 nvm/alias）。
- `--cwd` / `--workspaces-dir` / `--workspace-root` / `--allow-any-cwd`：
  - 默认不传 `--cwd` 时，会为每个账号分配**独立工作区**（`~/.cache/claudetool/web/workspaces/<账号名>`），与 `claudetool-web` 源码目录及账号/会话元数据隔离，可在网页顶部点击 `+` 新建项目子文件夹。
  - 若明确指定 `--cwd` 或 `--workspace-root`，则使用指定目录并限制访问边界。
- `--model` / `--permission-mode` / `--allowed-tools` / `--max-turns`：默认运行参数，额外参数可放在 `--` 后透传给 `claude`。
- `--data-dir`：账号与会话数据持久化目录，默认 `~/.cache/claudetool/web`。

## HTTP / SSE API 接口

- `GET /`：自托管网页对话界面（无外部 CDN 依赖）。
- `GET /api/health`、`GET /api/auth/status`：健康检查与当前登录态查询。
- `POST /api/auth/server-login`、`POST /api/auth/register`、`POST /api/auth/login`、`POST /api/auth/logout`：服务器验证与个人账号注册/登录/退出接口（基于 `HttpOnly` 签名 Cookie）。
- `GET /api/workspaces`、`POST /api/workspaces`：查看与新建当前账号工作区目录。
- `GET /api/files`、`POST /api/files/upload`、`GET /api/files/download`、`DELETE /api/files`：工作区文件列表、多文件上传（支持网页按钮、拖拽、粘贴与 `multipart/form-data`）、文件下载与删除（单次上传上限 50 MB）。
- `GET / POST /api/sessions`、`GET / PATCH / DELETE /api/sessions/<id>`：按账号隔离的会话管理与历史持久化。
- `POST /api/sessions/<id>/chat`：在指定会话发送消息（自动使用 `--resume` 延续 Claude 上下文；支持 `stream: true` SSE 流式或 `stream: false` JSON 返回）。
- `POST /api/sessions/<id>/stop`：中止当前正在生成的 Claude Code 进程。
- `POST /api/chat`：单次或指定 `session_id` 的便捷对话接口（默认返回完整 JSON）。
- `POST /v1/chat/completions`：OpenAI 兼容对话接口（支持 `stream: true/false`）。

使用 API Token 模式时的 `curl` 示例：

```bash
curl -X POST "http://your-server:8765/api/chat" \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "总结当前项目结构", "stream": false}'
```

## 验证

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖两步服务器登录与限流、个人账号注册/登录与多账号历史隔离、Linux PAM ctypes 绑定校验、异常断开处理、Token 认证与 `--no-auth` 模式、工作区目录隔离、SSE 流式输出、多轮 `--resume` 续聊、会话中止及 OpenAI 兼容接口。模拟脚本测试不等于已在你的服务器上完成真实 `claude` 联调。
