# bbox

个人命令行工具集。一个 Python 包提供多个独立命令，由 uv 统一管理安装、依赖和卸载。包名是 `saltbo-bbox`，仓库名是 `bbox`。

## 安装

需要 Python 3.11+、uv 和 Git。可直接从公开的 GitHub 仓库安装，无需发布到 PyPI。

```sh
uv tool install git+https://github.com/saltbo/bbox.git
bbox
```

命令入口默认安装到 `~/.local/bin`，工具环境在 `~/.local/share/uv/tools/saltbo-bbox`。可用 `uv tool dir --bin` 查询入口目录。

本地开发推荐：

```sh
git clone https://github.com/saltbo/bbox.git
cd bbox
uv sync
uv tool install --editable .
```

提交前由 pre-commit hook 跑 bstack-lint 和单元测试，每个 clone 执行一次 `pre-commit install` 启用。修改 Python 或 Shell 源文件后立即生效；修改依赖或增加命令后重新安装。Git 安装可用 `uv tool upgrade saltbo-bbox` 更新，`uv tool uninstall saltbo-bbox` 卸载全部入口。

## 命令

- Helm：`charts-pull`、`charts-push`、`charts-mirror`（默认读取当前目录的 `mirror.yaml`）。
- 容器：`docker-copy`、`nerdctl-copy`，以及经 Lima 调用的 `buildctl`、`containerd`、`nerdctl`、`runc`。
- Git：`git-cm`、`git-fire`、`git-update-history-author`。
- Agent：`skills`、`tend`、`agent-run`、`ask-advisor`（见下文）。
- 其他：`httptun`、`mkcourse`、`bark-notify`、`dns-flushall`、`gpg-pk-update`、`ha-service-do`、`istioctl-vsw`、`kubectl-vsw`、`psh-ipsw`、`psh-sproute`。

## skills

`skills` 把 agent skill 按来源存放在 `~/.local/share/bbox/skills/<来源>/<skill>/`，不放进 agent 会扫描的目录。`~/.claude/skills`、`~/.agents/skills` 和 `~/.gemini/config/skills` 里只保留一个 `skill-finder` 路由 skill，agent 需要时通过命令搜索并加载，避免上百个 skill 的描述常驻上下文。

```sh
skills install shadcn/ui                  # GitHub owner/repo 或 git URL；有顶层 skills/ 目录时只装其中的，否则扫描全仓库
skills install id.realmroot.dev -s realmroot   # /.well-known/agent-skills 索引，-s 只装指定 skill
skills install ~/Develop/bogit/bstack     # 本地目录以软链方式安装，修改即时生效
skills list                               # 按来源列出名称
skills list --search "pdf form"           # 按名称和描述搜索，输出描述
skills list -H                            # 给人看的对齐列表：按来源分组，带描述、pin 标记和使用次数；终端里默认就是这个，--plain 切回紧凑格式
skills show <name>                        # 输出 SKILL.md 和基准目录，供 agent 加载
skills pin <name> / skills unpin <name>   # 把常用 skill 软链回 agent 目录，恢复原生触发
skills update [来源] / skills remove <name|来源>
skills init                               # 写入 skill-finder 路由 skill
skills migrate [--apply] [--all]          # 把 agent 目录里的现有 skill 按 ~/.agents/.skill-lock.json 的来源迁入，默认只预览
```

安装、删除、pin 之后路由 skill 的描述会自动刷新：它不逐个列名称，而是按来源列主题词（小来源直接列名称），外加 `skills show` 调用过两次以上的常用 skill。搜索按词匹配名称、描述和正文中反复出现的词，稀有词和名称命中权重更高，搜不到时输出各来源的主题词。经 `skills show` 加载的 skill 是普通文本，`allowed-tools`、`context: fork` 等 frontmatter 功能和 `/名称` 调用不生效，需要这些功能的 skill 请 pin。可用 `BBOX_SKILLS_HOME`、`BBOX_SKILLS_AGENT_DIRS`（冒号分隔）、`BBOX_SKILLS_LOCK` 覆盖默认路径。

原有命令名和用途保留；部分命令执行网络、系统配置、Git 提交/推送或历史改写，按原用途运行。它们可能依赖 macOS、Homebrew 工具、Lima、Helm、Docker、本机应用或 `~/.env` 中的个人配置。包不包含凭据。

`kubectl-vsw` 和 `istioctl-vsw` 将下载内容保存在 `~/.local/share/bbox/`，只在 `~/.local/bin` 创建活动版本入口；可用 `BBOX_BIN_DIR` 指定该入口目录。kubectl/istioctl 自身的补全写入 `~/.local/share/zsh-completions`。

## tend

通用版的 Monitor：agent 把命令或等待交给 `tend`，写明关心什么，只在该看一眼的时候被叫醒。命令由 `tend` 托管，叫醒靠 agent 自带的“后台命令结束时通知”。

```sh
tend run --match 'FAIL|Error' -- pnpm test       # 跑命令，出现第一个事件就返回，命令继续跑
tend until --every 30s 'test -f dist/app.js'     # 反复检查，直到成功
tend run --match 'Local:' -- pnpm dev            # 起开发服务器，就绪时返回，服务器继续跑
tend next <id>                                   # 等下一个事件；--look 1h 表示一小时后再提醒
tend log <id> [--grep 正则 | -n 行数 | --all]    # 查看完整输出，运行中也可以
tend stop <id> / tend list
tend watch <输出文件>                            # 盯住不是由 tend 启动的后台命令，值得看一眼时返回
```

在 agent 的后台命令里运行 `run`、`until`、`next`。Claude 的 `Monitor` 里加 `--follow`，一次收到全部事件。哪些情况算事件见 [spec/tend.md](spec/tend.md)。任务存放在 `~/.local/state/tend/`。Codex 的受限沙箱不允许运行 `ps`，`tend` 在其中不可用。

Pi 没有后台命令结束的通知，由扩展 `src/bbox/pi/tend.ts` 提供 `monitor` 工具。把它软链到 `~/.pi/agent/extensions/tend.ts` 即可启用，`tend` 要在 `PATH` 里。

## agent-run

Agent 跑命令时，harness 只在命令结束时唤醒它，卡住的命令会让它一直等下去。`agent-run` 让命令在 agent 自己的 shell 后台运行，输出写入日志并实时转发：命令结束时原样返回输出、退出码和 `cd` 后的目录；日志连续 `AGENT_RUN_IDLE` 秒（默认 180）没有新输出，或本次等待满 `AGENT_RUN_LIMIT` 秒（默认 600）时，它以状态 75 先返回并说明情况，命令继续运行，agent 被唤醒后自己判断。

```sh
echo 'pnpm test' | agent-run wrap   # 输出包装后的 bash/zsh 文本，供 Claude Code 的 PreToolUse hook 改写命令
agent-run status [id]               # 列出任务，或看一个任务的进程树、CPU 和最近输出
agent-run wait <id>                 # 继续等待，规则同上
agent-run stop <id>                 # 停止任务及其全部子进程
```

任务存放在 `~/.local/state/agent-run/<id>/`（可用 `AGENT_RUN_HOME` 覆盖）。发起命令的 agent 进程退出后，它留下的任务会在下一个任务启动时被停止；结束超过一天的任务目录会被清理。hook 在个人 dotfiles 的 `~/.claude/hooks/bash-pretool.sh`。

## ask-advisor

Agent 本来要问 Saltbo 的问题，先交给他的 advisor 裁决，拿到能直接照做的结论，工作不必停下来等人。

```sh
ask-advisor "问题" [repo]                 # 打印 JSON：id、decision、reason、cites、confidence、escalate
ask-advisor correct <id> "应该……，因为……"   # 记下 Saltbo 对某条裁决的纠正，之后同类问题照它判
ask-advisor                               # 打开 advisor，和它直接对话
```

每次提问都起一个全新的 Claude 会话，系统提示是包内的 `advisor/ADVISOR.md`，问题之间互相隔离，可以并发。`escalate` 为 true 时，结论只是建议，提问方要带着它去问 Saltbo。裁决和纠正都追加到 `~/.config/bstack/advisor/rulings.jsonl`（可用 `BBOX_ADVISOR_HOME` 覆盖），记录提问方所在的 T3 thread 或 hc 终端。行为约定见 [spec/ask-advisor.md](spec/ask-advisor.md)。

## zsh 补全

bbox 自带原生 zsh 补全。在 `.zshrc` 的 `compinit`（或 Oh My Zsh 初始化）之后加载：

```zsh
source <(bbox completion zsh)
```

个人 dotfiles 已自动加载，无需逐个安装补全文件。更新 bbox 后重新打开终端即可使用新版补全。

支持 Helm 工具的参数、文件和目录，容器复制的布尔选项、`git-cm` 的提交类型、`git-fire` 的选项，以及本机缓存的 kubectl/Istio 版本。容器包装命令会复用已安装的上游补全，没有时提供文件补全。通知文本、实体 ID 等自由输入不生成候选；不查询远程仓库或服务。补全入口清单从包的命令声明自动生成，新增命令的具体参数规则维护在 `src/bbox/completion.zsh`。

## 开发

Python 命令放在 `src/bbox/` 并提供 `main()`，在 `pyproject.toml` 的 `[project.scripts]` 注册。Shell 命令放在 `src/bbox/scripts/`，入口声明为 `bbox.shell:main`；启动器通过对应的 shell 执行脚本，保留参数和退出码。

```sh
uv run python -m unittest discover -s tests -v
uv build
```

工具代码从 `saltbo/dotfiles` 的 chezmoi 脚本迁移而来，保留本机已有调整，并纳入此前尚未被 chezmoi 管理的 `mkcourse`。`git-fire` 原始来源为 <https://github.com/qw3rtman/git-fire>，保留脚本中的出处。
