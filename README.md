# AI Build Up

`AI Build Up` 是个人 AI 工作环境的跨平台总控项目。它通过一份清单管理多个独立 Git 仓库，并调用各子项目自己的检查和安装入口。

支持的平台：

- WSL Ubuntu
- 原生 Ubuntu
- macOS

WSL Ubuntu 和原生 Ubuntu 共享 Linux/Ubuntu 能力，但总控工具会保留运行环境差异，不会在原生 Ubuntu 上执行 WSL 专属项目。

## Web 控制台

推荐通过本地 Web 控制台进行日常操作：

```bash
./ai-build-up web
```

浏览器打开终端显示的本地地址，默认是 `http://127.0.0.1:4318`。界面提供：

- 项目状态与平台适用性总览。
- `doctor`、`status`、`plan`、`apply`、`update`、`verify` 全部操作。
- 按项目选择和写操作二次确认。
- 原始命令输出与退出码。
- 通过 GitHub 仓库地址加入独立子仓库。
- 普通源码仓库与带检查/应用入口的配置仓库两种模式。

Web 服务固定监听本机回环地址，写请求使用启动时生成的随机令牌。完整说明见[用户操作手册](docs/user-guide.md)，控制台内也可以直接打开手册。

## 新电脑使用流程

前置条件是 Git 和 Python 3.11 或更高版本。macOS 可以通过 Homebrew 安装 Python：`brew install python`。

```bash
git clone https://github.com/CaoLiangqiang/ai-build-up.git "AI Build Up"
cd "AI Build Up"

./ai-build-up doctor
./ai-build-up plan
./ai-build-up apply
./ai-build-up verify
```

`apply` 会克隆缺失的子仓库，但不会更新已经存在的仓库。日常维护时显式运行：

```bash
./ai-build-up status
./ai-build-up update
./ai-build-up apply
./ai-build-up verify
```

## 安全边界

- `doctor`、`status`、`plan` 和 `verify` 不修改仓库。
- `update` 只快进干净、位于预期分支且未分叉的仓库。
- 有本地改动、领先提交、分叉历史、错误远程或错误目标目录时，更新会停止并报告。
- 工具不会自动执行 `stash`、`reset`、`clean`、强制切换分支或删除目录。
- `apply` 不会暗中拉取现有仓库；它直接应用当前工作树，因此本地尚未提交的配置改进也可以先被当前电脑使用。
- 删除清单项目不会删除任何本地目录。
- 子项目负责自己的备份、安装和检查逻辑；总控工具不复制这些实现。

## 命令

| 命令 | 用途 |
| --- | --- |
| `doctor` | 检查平台、依赖、清单和目标路径 |
| `status` | 查看本地修改及相对缓存上游的状态，不访问网络 |
| `plan` | 展示将克隆、应用和检查的内容 |
| `apply` | 克隆缺失仓库并调用子项目安装入口 |
| `update` | 获取远程状态并仅执行安全快进 |
| `verify` | 调用子项目检查入口并汇总结果 |

可以在命令前覆盖自动识别的平台或选择 Profile：

```bash
./ai-build-up --platform macos plan
./ai-build-up --profile experimental plan
./ai-build-up --all-profiles status
./ai-build-up status system-prompt
```

## 添加独立子仓库

向 [`projects.toml`](projects.toml) 添加一项即可，不需要修改总控代码：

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

字段说明：

- `path` 必须是相对 `projects.toml` 的路径。约定将子仓库统一放在 `repos/` 下；Web 控制台会自动生成 `repos/<仓库名>`。
- `platforms` 可使用 `wsl-ubuntu`、`ubuntu`、`macos` 或 `all`。
- `profiles` 用于区分核心工作环境、实验项目等集合。
- `depends_on` 是可选依赖；总控工具会先处理依赖并检测循环。
- `check` 和 `apply` 是可选的参数数组，不是 shell 字符串。没有安装动作的项目仍会被克隆、更新和检查仓库是否存在。

总控仓库忽略 `repos/` 等根目录下的子目录，因此其中的独立仓库不会被父仓库误收录。总控自身需要新增目录时，应在 `.gitignore` 中显式取消忽略。

## 开发验证

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile ai_build_up.py ai_build_up_web.py
./ai-build-up doctor
./ai-build-up plan
```
