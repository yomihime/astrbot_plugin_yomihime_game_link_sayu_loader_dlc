# Sayu Loader DLC

把使用 GsCore 接口的 Python 插件接入 [Yomihime Game Link](https://github.com/yomihime/astrbot_plugin_yomihime_game_link)。插件自己注册触发器、执行回调和生成回复。每个路由运行独立常驻进程，依赖、配置和数据库分开。运行时无需启动 GsCore。

## 第一次安装

请下载 `sayu-loader-v0.1.0-builder.zip` 和同名的 `.sha256` 校验文件。核对 SHA-256 后，将构建包解压到 **AstrBot 所在环境的持久目录**。安装包会引用这里的绝对路径，容器部署时也要确保进程能访问相同的解释器和文件。

需要 Git、Python 3.12、AstrBot 4.29.1 或更高版本，并启用 Yomihime Game Link。下面的私聊示例可使用 [YGL Core v0.2.16](https://github.com/yomihime/astrbot_plugin_yomihime_game_link/releases/tag/v0.2.16)。在解压后包含 `scripts/` 的目录内运行以下 PowerShell 命令。如果没有 `py` 启动器，请把 `py -3.12` 换成你的 Python 3.12 解释器。

```powershell
py -3.12 scripts/prepare.py --fetch-reference --plugin examples/HelloSayu.py --route hello
py -3.12 scripts/build_local.py --plugin hello --offline
```

1. 将生成的 `dist/astrbot_plugin_yomihime_game_link_sayu_loader_dlc.zip` 上传到 AstrBot 的插件安装入口。请勿直接上传构建包或 GitHub 源码包。
2. 启用 DLC，在有权限的私聊中发送 `/ygl hello direct 你好早柚`。示例插件会回复「你好！早柚已收到你的消息。」
3. 保留当前目录及其隐藏的 `.sayu-local/`。安装包绑定本机路径，移动目录或更换机器后要重新准备并构建。不要对外分发安装包。

首次准备需要访问 GitHub 和 PyPI。`--fetch-reference` 只取固定提交的构建输入，已有相同版本时复用，不会安装或启动 GsCore。依赖装入插件的独立环境。`--offline` 限制插件运行时联网。示例不需要游戏账号，也不会加载游戏样本。

## 接入插件

只加载可信源码。独立进程仍有当前系统用户的权限。将自己的插件 Git 仓库放在 `.sayu-local/Notes`。构建器从固定版本的 GsCore 源码校验并提取接口定义、绘图资源和翻译。

```powershell
py -3.12 scripts/prepare.py --fetch-reference --plugin .sayu-local/Notes --route notes
py -3.12 scripts/build_local.py --plugin notes --offline
```

通过 AstrBot 插件安装入口上传生成的 `dist/astrbot_plugin_yomihime_game_link_sayu_loader_dlc.zip`。启用后在私聊发送 `/ygl notes direct <原插件指令>`，保留原指令的前缀和参数。宿主负责授权、排队和超时。Loader 负责进程启停与恢复，已发送而结果未知的请求不会自动重放。

- `--plugin` 在准备时接收本地 Git 仓库根目录或独立的 `.py` 文件。目录取当前 HEAD 的文件，忽略工作树修改和未跟踪文件。单文件按原始字节保存。导入名默认取目录名或文件名，可用 `--package` 指定。
- 通用依赖见 [worker-requirements.txt](profiles/worker-requirements.txt)。需要额外依赖时用 `--requirements` 指定完整锁文件，每行一项 `名称==版本`，保留 `gscore-sdk==0.1.2` 和 `structlog==26.1.0`。新旧插件共享独立 SDK 的消息类型。旧环境缺少依赖时重新准备并构建，无需安装 GsCore。
- SDK 插件在各自的 Loader 进程内运行，可通过 `Plugin.database()` 声明独立数据库。私聊 `direct` 可以读写按适配器和用户隔离的普通业务表。账号、绑定和订阅仍受各自的授权约束。包内服务可直接调用，跨包查询要在构建时单独声明。
- 单文件 `Notes.py` 的服务和配置以 `Notes` 注册，原有数据库仍按文件名隔离。命令入口由宿主核对插件声明的用户和群名单，插件进程只收到每份名单的匹配结果。涉及群身份时，适配器必须能确认当前群和成员角色。身份无法核实时，受名单限制的指令默认拒绝。
- 本地路由默认只声明私聊 `direct`。只有确认指令允许公开调用和展示时才在准备阶段添加 `--public`，开放 `query`。不会自动继承样本的账号、网络来源或资源授权。
- 构建时用 `--plugin` 选已准备的路由，用 `--profile` 选样本。二者都可重复，只有列出的插件会装入同一个包。`--fresh-data` 分配新的空数据目录。`--offline` 禁用外网，省略时上游代码可能直接联网。`--public-resources-only` 仅用于带有固定资源策略的样本，与 `--offline` 互斥。
- ZIP 引用本机解释器、worker 和源码快照的绝对路径，不能跨机器分发。回退需要保留旧 ZIP、基础 Python、原私有环境和归档。重装旧包不会撤销数据写入。
- 环境记录缺失、损坏或与依赖锁不符时，重新运行该路由的准备命令，再构建新包。准备成功后才切换环境。已绑定的插件不会借用其他版本的解释器。

## 按需开放能力

以下选项面向可信插件。准备时加 `--account` 才会为本地插件声明私聊账号入口。下列构建选项按路由分别生效，宿主仍会独立检查权限。

| 构建选项 | 用途 |
| --- | --- |
| `--read-service reader=notebook:Notebook:lookup` | 允许 `reader` 的私聊 `direct` 通过 `ctx.call_service("Notebook", "lookup", payload)` 查询 `notebook` 声明的服务。构建时同时选择两个本地路由，每项服务单独授权，不允许循环依赖。 |
| `--account-api notes=hk4e` | 为已声明 `account` 的路由加入固定来源策略。也可选 `hkrpg`，需要两项时重复传入。不会导入样本的账号或授权。 |
| `--mcp-vault notes` | 允许账号入口使用系统保管库加密 MCP 凭据。私有依赖须包含 `cryptography` 和支持系统后端的 `keyring`。 |
| `--local-ai-tools notes` | 仅配合 `--offline`，允许插件使用 PydanticAI 在本地注册和调用工具，包括 `to_ai` 与 `on_ai_register`。新配置默认开启，已保存的 AI 开关优先。不会连接模型或开启外部服务。 |
| `--notifications notes` | 开放私聊 `notify`。带公开 `query` 的路由另开放群管理命令 `notify_group`。需要含 `MessageAccess.request_notifications` 的 YGL Core 和支持主动发送的适配器。 |
| `--upload-policy 路径` | 读取本地 JSON 上传许可。仅用于联网构建，不能与 `--offline` 或 `--public-resources-only` 并用。 |

跨包查询只传递有大小限制的 JSON 参数和结果。提供方读取自己模块中当前调用者的数据，不能通过 Loader 写库、上传图片、使用账号凭据或代发消息。这些限制只覆盖托管接口。请只为可信插件的只读服务授权，插件自己的文件操作和网络请求仍需独立评估。

本地 AI 工具可以读取当前授权范围内的会话、记忆和资料。写入需要对应的数据权限。插件的隔离环境装有相应 SDK 时，可离线构造 OpenAI、Anthropic、Gemini 和 Vertex 模型对象，检查任务路由和请求设置。Vertex 凭据文件限插件自己的 `vertex_config` 目录，禁止读取宿主默认凭据。模型推理、远程向量库、外部 MCP 服务和全局后台任务仍需独立的宿主能力。

`StringConfig` 和 `ConfigSetManager` 共用相对路径。默认保存在插件数据目录下的 `relative-config`，重载后可继续使用。插件主动切换到自己的数据目录内时，相对路径以该工作目录为准。绝对路径须留在当前插件数据目录内。

启用 MCP 保管库前，在运行 worker 的系统用户下，为服务 `Yomihime.SayuLoader.MCP.notes`、条目 `v1` 独立配置一个随机 32 字节的 URL 安全 Base64 值，保留填充。将 `notes` 换成实际路由。支持 Windows 凭据管理器、macOS 钥匙串和 Linux Secret Service。请备份此条目，丢失后无法解密旧记录。不要将值写入构建参数、仓库或聊天消息。

上传许可按模块 ID 列出目标，例如 `{"notes":[{"provider":"custom","endpoint":"https://upload.example.org/images","operations":["upload"]}]}`。目标必须是精确 HTTPS 地址，不含查询串或凭据。`s3` 另需 `bucket`，`smms` 限 `https://sm.ms/api/v2`。后两者需要删除时另加 `delete` 操作。许可只约束 Loader 提供的上传接口。

发送 `/ygl notes notify on` 并按宿主提示确认，用 `status` 查询、`off` 关闭。一个私聊收件人仅保留最近确认的会话。群内用 `notify_group`，须由群主或管理员确认。授权最长 24 小时，停用、重载或进程退出后失效。适配器接收不保证终端已读，发送结果不明时不会重放。

## 可选样本

```powershell
py -3.12 scripts/prepare.py starrail --fetch-reference
py -3.12 scripts/prepare.py genshin
py -3.12 scripts/prepare.py waves
py -3.12 scripts/build_local.py --profile starrail --profile genshin --profile waves --offline
```

| 插件 | 路由 | 命令示例 |
| --- | --- | --- |
| StarRailUID | `sayusr` | `/ygl sayusr query sr三月七别名` |
| GenshinUID | `sayugs` | `/ygl sayugs query gs伤害乘区` |
| XutheringWavesUID | `sayuww` | 私聊 `/ygl sayuww query ww抽卡帮助` |

上游装饰器注册触发器。路由后的指令按原插件的前缀、匹配规则和权限分派。星铁和原神的 `query` 允许公开回复，私聊可以使用 `direct`。鸣潮的 `query` 仅限私聊。所有入口均须经 YGL 授权，部分上游指令会修改个人配置。

## 权限和消息

账号操作使用私聊 `/ygl <路由> account <上游指令>`。宿主必须为命令提供可信的私聊类型、所有者和对应来源授权。账号记录按插件、平台和用户隔离。账号库为本机明文 SQLite，聊天平台也可能保存输入。请勿在聊天框输入生产凭据。

账号查询只有在 Core 提供 `SourceHttp.can_reuse_player_read` 时才能复用已完成的 GET。每次复用都要重新核对当前角色、凭据和授权。每个 worker 在内存中最多保留 16 份响应，每份不超过 256 KiB，最长 60 秒，重载或停用时清除。指定缓存控制的响应和带请求体的操作不参加复用。授权被撤销或复核出错时拒绝返回旧数据。

插件用 `Plugins(force=True)` 替换同名声明后，原有服务仍绑定注册时的声明。Loader 同时检查当前声明的限制，停用新声明也会阻止旧服务响应。原生 GsCore 只检查服务注册时的声明。

需要原生图文顺序、附件和多轮对话时，请使用提供 `CommandInput`、`CommandReply` 和 `MessageAccess.ask` 的 YGL Core。旧版显示接口只适合可由文档或卡片表达的内容。

- 消息按原插件的发送顺序投回当前会话。WebChat 会将合并转发中的文字和图片逐条保存。文件、语音、视频和群聊引用取决于平台支持。宿主无法确认的投递不会自动重发。
- 同一回调先回复当前会话、再发送通知时，需要 Core 的 `MessageAccess.send_reply`。中途投递和问答共用每条命令的 8 轮上限。上一次投递无法确认时，后续通知会被拒绝。
- 插件等待回复时，由原发送者在同一会话向同一机器人发送 `/ygl !<提示中的一次性代码> <回答>`。每轮使用新代码，超时或停用后失效。群聊里的回答对群成员可见。
- 单次命令最多接收 8 个附件。回复最多 32 段、16,384 个文字字符。输入与输出分别限制为 4 MiB 媒体，其中普通文件合计不超过 1 MiB。

消息缓存默认关闭。启用 `CacheHours` 后，有个人写入授权的普通私聊可将消息正文、原始消息段及发送者信息缓存在本机明文 SQLite 中。群聊和账号指令不进入该缓存。设回 `0` 会停止缓存和过期清理，已保存的消息不会自动删除。

当前会话以外的投递、主动推送、外部账号服务和远程管理都需要独立的宿主能力与授权。请勿假定所有 GsCore 接口均可用，也不要将宿主 WebConsole 视为原生 GsCore 的管理面板。

## 代码与构建

- 在开发仓库中运行 `py -3.12 scripts/build_release.py`，从当前 Git 提交生成可分发的构建包和 SHA-256 校验文件。发布包不含测试、虚拟环境、插件快照或本机安装包。版本说明见 [CHANGELOG.md](CHANGELOG.md)。
- `packages/sayu_loader/` 对接 YGL，`worker/` 实现插件进程内的兼容接口。新增运行文件时同步更新 [打包清单](scripts/sayu_build/inputs.toml)。清单区分宿主、worker 和两端共用的文件。插件快照、上游资源和二进制文件保持原始字节。
- `scripts/prepare.py` 与 `scripts/build_local.py` 是准备和构建入口，内部工具位于 `scripts/sayu_build/`。构建不需要测试目录。
- 使用装有 [星铁样本锁定依赖](profiles/starrail-requirements.txt) 的独立 Python 3.12 环境，在仓库根目录运行 `python -B -m unittest discover -s tests`。原生对照另用隔离环境。
- 用 `python -IB tests/contracts list` 查看功能分组及场景数，`python -IB tests/contracts list waves` 查看组内场景。通过 `python -IB tests/contracts <分组> <场景> --help` 查询参数。每次只载入选定场景，按需分别启动原生、Loader 和重开进程。
- 例如 `waves owner_rows` 用 `--operation touch` 或 `--operation delete` 选择操作。`media published_media` 可选 `ledger` 或 `delivery`，`integration core_command` 可选 `receiver` 或 `restart`。鸣潮匿名读取对照使用 `--public-http-core` 时，需提供用 `--public-resources-only` 构建的配套包和 worker。
- 保留 `integration/check_local.py` 和 `paired.py` 两个入口。在原生环境运行 `python -IB tests/contracts/paired.py list` 查看成对测试所需的 worker。使用 `python -IB tests/contracts/paired.py run <用例> --worker <pyz> --worker-sha256 <摘要> --loader-python <解释器> --output <结果文件>` 对比两端。标为 `full` 的用例需要完整 SDK 依赖。原生源码、游戏快照与测试输出都保留在本机。

## 许可

外壳沿用 Yomihime Steam DLC 的生命周期实现，采用 [AGPL-3.0](LICENSE)。GsCore 派生内容保留[上游许可](worker/licenses/gsuid_core-COPYING.txt)。各插件许可证随其源码快照保存。
