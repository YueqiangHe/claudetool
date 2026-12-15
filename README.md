# claudetool

本仓库包含两个**完全独立**的目录，可分别单独拷贝、安装和运行：

- **[`claudetool-cli/`](./claudetool-cli/)**：命令行 SSH 版本。在本地项目目录运行 `claudetool`，自动上传项目、SSH 透传远端真实 Claude Code 终端，退出后按三方比较回传文件变化。
- **[`claudetool-web/`](./claudetool-web/)**：网页 UI 与 HTTP/SSE API 版本。直接部署在服务器上运行 `./claudetool-web`，浏览器打开服务器网址即可使用服务器上的 Claude Code，同时提供标准 HTTP / SSE 与 OpenAI 兼容 API。

## 快速开始

### 1. 使用命令行版

```bash
cd claudetool-cli
./claudetool init --host user@your-server
./claudetool
```

详见 [claudetool-cli/README.md](./claudetool-cli/README.md)。

### 2. 使用网页 API 版

```bash
cd claudetool-web
./claudetool-web
```

详见 [claudetool-web/README.md](./claudetool-web/README.md)。
