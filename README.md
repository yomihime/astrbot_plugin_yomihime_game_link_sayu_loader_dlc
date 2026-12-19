# Sayu Loader DLC

把使用 GsCore 接口的 Python 插件接入 [Yomihime Game Link](https://github.com/yomihime/astrbot_plugin_yomihime_game_link)。插件自己注册触发器、执行回调和生成回复。每个路由运行独立常驻进程，依赖、配置和数据库分开。运行时无需启动 GsCore。

## 接入插件

只加载可信源码。独立进程仍有当前系统用户的权限。下面的 Windows 示例在仓库根目录运行，需要 Git 和 Python 3.12。将自己的插件放在 `.sayu-local/Notes`。构建器从两份固定源码中校验并提取接口定义、绘图资源和翻译。

```powershell
git clone --no-checkout https://github.com/Genshin-bots/gsuid_core.git .sayu-local/reference
git -C .sayu-local/reference -c core.autocrlf=false checkout --detach 96cd7353be3100ff982bccc33e554961837c778e
git clone --no-checkout .sayu-local/reference .sayu-local/gs-dc76579f/reference
git -C .sayu-local/gs-dc76579f/reference -c core.autocrlf=false checkout --detach dc76579f125cbca3a93a7c6b339d339b90d2a85b

py -3.12 scripts/prepare.py --plugin .sayu-local/Notes --route notes
py -3.12 scripts/build_local.py --plugin notes --offline
```

通过 AstrBot 插件安装入口上传 `dist/` 中的 ZIP。启用后在私聊发送 `/ygl notes direct <原插件指令>`，保留原指令的前缀和参数。宿主负责授权、排队和超时。Loader 负责进程启停与恢复，已发送而结果未知的请求不会自动重放。

- `--plugin` 在准备时接收本地 Git 仓库根目录或独立的 `.py` 文件。目录取当前 HEAD 的文件，忽略工作树修改和未跟踪文件。单文件按原始字节保存。导入名默认取目录名或文件名，可用 `--package` 指定。
- 通用依赖见 [worker-requirements.txt](profiles/worker-requirements.txt)。需要额外依赖时用 `--requirements` 指定包含全部依赖的锁文件，每行一项 `名称==版本`。准备阶段会在私有环境检查版本和启动所需的导入。改动源码或依赖后重新准备并构建。
- 本地路由默认只声明私聊 `direct`。只有确认指令允许公开调用和展示时才在准备阶段添加 `--public`，开放 `query`。不会自动继承样本的账号、网络来源或资源授权。
- 构建时用 `--plugin` 选已准备的路由，用 `--profile` 选样本。二者都可重复，只有列出的插件会装入同一个包。`--fresh-data` 分配新的空数据目录。`--offline` 禁用外网，省略时上游代码可能直接联网。`--public-resources-only` 仅用于带有固定资源策略的样本，与 `--offline` 互斥。
- ZIP 引用本机解释器、worker 和源码快照的绝对路径，不能跨机器分发。回退需要保留旧 ZIP、基础 Python、原私有环境和归档。重装旧包不会撤销数据写入。

## 可选样本

```powershell
py -3.12 scripts/prepare.py starrail
py -3.13 scripts/prepare.py genshin
py -3.13 scripts/prepare.py waves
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

插件用 `Plugins(force=True)` 替换同名声明后，原有服务仍绑定注册时的声明。Loader 同时检查当前声明的限制，停用新声明也会阻止旧服务响应。原生 GsCore 只检查服务注册时的声明。

需要原生图文顺序、附件和多轮对话时，请使用提供 `CommandInput`、`CommandReply` 和 `MessageAccess.ask` 的 YGL Core。旧版显示接口只适合可由文档或卡片表达的内容。

- 消息按原插件的发送顺序投回当前会话。WebChat 会将合并转发中的文字和图片逐条保存。文件、语音、视频和群聊引用取决于平台支持。宿主无法确认的投递不会自动重发。
- 插件等待回复时，由原发送者在同一会话向同一机器人发送 `/ygl !<提示中的一次性代码> <回答>`。每轮使用新代码，超时或停用后失效。群聊里的回答对群成员可见。
- 单次命令最多接收 8 个附件。回复最多 32 段、16,384 个文字字符。输入与输出分别限制为 4 MiB 媒体，其中普通文件合计不超过 1 MiB。

消息缓存默认关闭。启用 `CacheHours` 后，有个人写入授权的普通私聊可将消息正文、原始消息段及发送者信息缓存在本机明文 SQLite 中。群聊和账号指令不进入该缓存。设回 `0` 会停止缓存和过期清理，已保存的消息不会自动删除。

当前会话以外的投递、主动推送、外部账号服务和远程管理都需要独立的宿主能力与授权。请勿假定所有 GsCore 接口均可用，也不要将宿主 WebConsole 视为原生 GsCore 的管理面板。

## 许可

外壳沿用 Yomihime Steam DLC 的生命周期实现，采用 [AGPL-3.0](LICENSE)。GsCore 派生内容保留[上游许可](worker/licenses/gsuid_core-COPYING.txt)。各插件许可证随其源码快照保存。
