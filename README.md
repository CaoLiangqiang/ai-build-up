# AI Build Up

AI Build Up 是一个本机工作环境总控：用 [`projects.toml`](projects.toml) 管理多个独立 Git 仓库，调用每个项目自己的检查与安装入口，并提供一个只监听本机的 Web 控制台。v0.2.0 还包含 Skill 管理页，用于盘点本机技能的来源、入口和维护责任。

支持 WSL Ubuntu、原生 Ubuntu 与 macOS。项目可按平台限制；原生 Ubuntu 不会执行仅支持 WSL 的项目。

## 快速开始

需要 Git 和 Python 3.11+。macOS 可用 `brew install python`。Ubuntu 24.04 的系统 Python 满足要求；系统默认 Python 较旧时，可让启动器从 PATH 找到 `python3.11` 或更新的解释器。已安装 uv 的机器也可使用 `uv run --python 3.11 ./ai-build-up web`。

```bash
git clone https://github.com/CaoLiangqiang/ai-build-up.git "AI Build Up"
cd "AI Build Up"
./ai-build-up --version
./ai-build-up web
```

打开终端给出的地址即可浏览项目和技能。首次打开只读取本地状态。更新第三方安装包还需要 Node.js 22.20.0+、npm/npx 和网络连接。macOS 支持每日后台计划，Ubuntu 和 WSL Ubuntu 支持手动维护。

准备应用清单中的项目配置时，先运行 `./ai-build-up doctor` 和 `./ai-build-up plan`，确认项目及安装动作后再运行 `apply` 和 `verify`。日常同步可以依次运行以下命令。

```bash
./ai-build-up status
./ai-build-up update
./ai-build-up apply
./ai-build-up verify
```

`apply` 只克隆缺失仓库，不会更新已有仓库；它会直接使用已有仓库的当前工作树执行该项目的安装入口。

## 本地控制台

控制台地址默认是 `http://127.0.0.1:4318`。服务固定监听回环地址，写请求使用本次启动生成的随机令牌。

- **项目工作台**：查看主仓库与受管项目的 Git 状态，预览、应用、验证、安全快进，或在检查后提交并推送一个项目。
- **Skill 管理**（`/skills`）：盘点安装包、Git 技能、研究仓库、项目技能、本地文件和宿主插件；显示来源、路径、别名、状态与运行记录。macOS 可为符合条件的项目设置每日维护。

完整操作步骤、变更影响与恢复方式见 [Web 使用手册](web/manual.html)；实现边界、发现配置与 HTTP 契约见 [Skill Center 技术说明](docs/skill-center.md)。

## 命令与安全边界

| 命令 | 用途 |
| --- | --- |
| `doctor` | 检查平台、依赖、清单和目标路径 |
| `status` | 查看工作树及相对缓存上游的状态，不访问网络 |
| `plan` | 预览克隆、应用和检查动作 |
| `apply` | 克隆缺失项目并调用其安装入口 |
| `refresh` | 执行 `git fetch`，不修改工作树 |
| `update` | 刷新远端状态并只做安全快进 |
| `verify` | 调用项目检查入口并汇总结果 |
| `publish` | 提交一个项目的全部可见变更并安全推送 |
| `web` | 启动本地控制台 |

- `doctor`、`status` 和 `plan` 只读取项目状态。`verify` 和控制台的“全面检查”会以当前用户身份执行清单中的 `check` 命令。运行前请核对这些命令及其脚本的实际行为。
- `update` 只处理预期分支、远程地址正确且可以快进的仓库；有本地改动、领先提交或分叉时停止。
- `publish` 会先刷新远端；成功时会提交全部可见变更，包含未跟踪文件。不会强推；远端领先或分叉时停止。
- Git 项目操作不会自动执行 `stash`、`reset`、`clean`、强制切换分支或删除目录。删除清单项目也不会删除本地仓库。

项目工作台和项目 CLI 可按目标平台、Profile 或项目筛选。Skill 管理始终盘点实际运行主机上的安装。

```bash
./ai-build-up --platform macos plan
./ai-build-up --profile experimental plan
./ai-build-up --all-profiles status
./ai-build-up status system-prompt
./ai-build-up publish --message "fix: describe the change" system-prompt
```

## 加入项目与升级

控制台的“添加仓库”支持 GitHub HTTPS 和常见 SSH 地址；保存前验证清单并备份旧文件，保存本身不克隆或运行代码。也可直接编辑 `projects.toml`：

```toml
[[projects]]
name = "my-skill"
url = "https://github.com/example/my-skill.git"
path = "repos/my-skill"
branch = "main"
platforms = ["wsl-ubuntu", "ubuntu", "macos"]
profiles = ["core"]
depends_on = ["system-prompt"]
check = ["bash", "scripts/configure.sh", "--check"]
apply = ["bash", "scripts/configure.sh", "--install"]
```

`path` 必须相对清单；`platforms` 可为 `wsl-ubuntu`、`ubuntu`、`macos` 或 `all`。`check` 和 `apply` 是参数数组，不是 shell 字符串。将清单变更审阅、提交并合并后，其他电脑更新总控仓库再运行 `apply` 即可。

从 v0.1.0 的 `main` 检出升级时，先用 `git status` 核对本地修改（尤其是自定义的 `projects.toml`），再运行 `git pull --ff-only origin main`。用 `./ai-build-up --version` 核对版本，重启正在运行的 Web 服务即可加载新代码。总控升级和子项目的应用配置是两个独立操作。

各版本的变更记录以 [GitHub Releases](https://github.com/CaoLiangqiang/ai-build-up/releases) 为准。

## 开发检查

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile ai_build_up.py ai_build_up_web.py skill_runtime.py skill_sources.py skill_packages.py
node --check web/app.js
node --check web/skills.js
sh -n ai-build-up
```
