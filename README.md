# claudetool

在本地项目目录输入 `claudetool`，连接服务器上真实的 Claude Code。启动前上传项目，SSH 实时透传终端，退出后回传文件变化。

这是可运行的第一版命令行工具，适用于 Linux/macOS 本地终端和具备 Bash 的 Linux/macOS 服务器。Windows 可在 WSL 中使用。界面由远端 Claude Code 原样输出；显示效果取决于终端、字体和服务器上的 Claude Code 版本。

## 准备环境

本机需要 Python 3.10+、OpenSSH 客户端、rsync。服务器需要 Python 3、rsync、Bash，以及已经安装并完成认证、可以正常运行的 Claude Code。工具不安装 Claude Code，不修改其认证方式。服务器也需要具备项目编译、测试所需的运行环境。

连接时会检测并显示本机和服务器的 rsync 具体版本，同时检查参数支持情况。两端都支持时使用 `--protect-args`；macOS 旧版 rsync 2.6.9 或不支持该参数的 openrsync 使用兼容模式，远端工作区绝对路径只能包含字母、数字、`_`、`-`、`.` 和 `/`（默认路径通常满足）。远端路径含空格等特殊字符时，请更换 `--remote-root`，或升级两端 rsync 至支持该参数的 3.x 版本。Mac 可用 `brew install rsync` 安装，再用 `which rsync` 和 `rsync --version` 确认 claudetool 启动环境的 PATH 优先使用新版本。

安装本地命令：

```bash
cd /home/hyq/claude
python3 -m pip install --user --no-build-isolation -e .
```

确保 Python 用户安装目录的 `bin` 在 `PATH` 中。也可以暂时使用绝对路径 `/home/hyq/claude/claudetool`，无需安装 Python 包。

## 配置与启动

先确认可以通过 SSH 登录服务器，然后进入你要修改的项目：

```bash
cd /path/to/your/project
claudetool init --host user@your-server
claudetool
```

`user@your-server` 是待替换的服务器地址，也可以使用 `~/.ssh/config` 中已有的主机别名。首次 SSH 连接的指纹确认及密码提示由系统 SSH 处理。

非默认端口、私钥和 Claude Code 路径可以这样配置：

```bash
claudetool init \
  --host user@your-server \
  --port 2222 \
  --identity ~/.ssh/id_ed25519 \
  --claude-command /home/user/.local/bin/claude
```

配置保存在当前项目的 `.claudetool/config.json`，不上传服务器。私钥只供本地 SSH 使用，不会作为项目文件上传。

Claude Code 的参数放在 `--` 后：

```bash
claudetool -- --resume
claudetool -- "帮我修复当前项目的测试"
```

终端菜单、确认操作、颜色和输出均来自远端程序，SSH 负责键盘输入及窗口尺寸传递。在 Claude Code 中正常退出后，工具开始回传文件。没有每轮对话回传或后台持续同步。

启动使用交互式登录 Bash（`bash -lic`），以加载交互环境中的 PATH、nvm 等配置；支持启动配置定义的 `claude` 函数或别名。如果仍然提示找不到命令，请手动登录服务器执行 `type -a claude`，然后用 `claudetool init --claude-command /实际路径/claude` 保存实际可执行文件路径。如果你手动使用的是其他 shell，也可以用绝对路径配置绕过 Bash 的 PATH 差异。

## 文件同步

服务器默认使用 `~/.cache/claudetool/workspaces/<项目标识>/project/`。项目标识由本机主机名及项目绝对路径计算，避免常见的同名目录冲突。需要时通过 `--remote-root /absolute/server/path` 修改根目录。

每次启动会创建本地上传快照，再用 rsync 上传到工具拥有的远端项目目录。远端此前存在、但本次本地快照已不存在的普通文件会被删除；排除项保留。不要把这个远端目录用作独立维护的项目，也不要在会话之外向其中写入需要保留的结果。

默认排除以下名称，规则在所有层级生效：

```text
.claudetool  .git  .env  .env.*  node_modules  .venv
venv  __pycache__  .DS_Store
```

不会自动读取 `.gitignore`；上述名称以外的项目内容都会参与同步。可以添加排除项，例如：

```bash
claudetool init --host user@your-server --exclude models --exclude '*.bin'
```

`--exclude` 支持名称通配符，不能包含 `/`；再次提供此参数会替换之前的额外排除列表。默认排除项始终生效。

回传支持普通文件、二进制文件、执行权限、符号链接、目录及删除操作。符号链接按链接本身同步，不上传其指向的外部文件；绝对链接在另一台机器上可能无效。不支持 socket、FIFO 等特殊文件。

回传按启动快照、本地当前内容、远端结果进行文件级三方比较：

- 只有远端改动：应用远端变化，包括删除。
- 只有本地改动：保留本地变化。
- 两边修改成相同内容：无需操作。
- 两边对同一路径作不同修改：保留本地版本，保存远端副本。
- 远端删除目录，但本地目录有新文件、修改或未同步文件：保留整个本地目录，记录冲突。

冲突记录在 `.claudetool/conflicts/<会话编号>/report.json`。报告包含原路径、原因、远端是否删除、对应远端副本文件名；请根据报告手动合并。不会自动做文本行级合并。

同步前后需要额外磁盘空间保存快照。回传不是整个项目的原子事务；请避免在回传的短暂过程中继续修改文件。

## 连接失败与恢复

如果 SSH 连接中断或下载失败，会保留 `.claudetool/pending.json`。下一次启动会阻止再次上传，以免覆盖尚未回传的远端结果。

确认服务器上的上次 Claude Code 进程已停止写入后运行：

```bash
claudetool pull
```

恢复命令使用原会话保存的服务器配置。回传成功后清除等待记录；冲突副本继续保留。不要手动删除等待记录来跳过回传。此版本不提供断线后终端重新连接、会话进程保活、多用户服务或实时双向同步。

## 当前边界

- 命令、测试、MCP、网络请求和文件读取都发生在服务器；本地数据库、端口、剪贴板、图片粘贴、IDE 集成和浏览器认证不保证透明可用。
- 默认不上传 `.git`，所以服务器上没有本地项目的 Git 历史，也不会把远端提交回传到本地仓库。需要 Git 操作时应扩展仓库同步机制。
- 项目外文件、项目外 `CLAUDE.md`、本机用户配置和本机依赖不会自动上传；服务器使用自己的 Claude Code 配置和认证。
- 本地同一项目只能运行一个工具会话。不提供跨机器并发协调。
- SSH 退出码 255 按连接中断处理；其他退出码仍会尝试回传。文件冲突时返回 2，普通错误返回 1。
- 工具不记录完整终端聊天日志；会话历史由服务器上 Claude Code 自身保存，文件变化由工具回传。

## 验证

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖三方文件合并、冲突保存、目录与文件互换、符号链接路径保护、二进制文件和权限，以及使用真实 rsync、本地 PTY 和模拟 SSH 传输的完整启动与恢复流程。模拟传输测试不等于已在你的服务器上完成 Claude Code 联调。
