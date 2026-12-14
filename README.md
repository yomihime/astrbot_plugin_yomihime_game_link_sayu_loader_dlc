# Sayu Loader DLC

Sayu Loader 是 [Yomihime Game Link](https://github.com/yomihime/astrbot_plugin_yomihime_game_link) 的 AstrBot 扩展。它将 YGL 的命令、身份、权限和消息转换为上游插件使用的 GsCore 接口。每个插件在独立的常驻 Python 进程中加载原包，使用自己的依赖、配置和 SQLite 数据库。运行时无需 GsCore 服务。

## 使用

| 插件 | 路由 | 命令示例 |
| --- | --- | --- |
| StarRailUID | `sayusr` | `/ygl sayusr query sr三月七别名` |
| GenshinUID | `sayugs` | `/ygl sayugs query gs伤害乘区` |
| XutheringWavesUID | `sayuww` | 私聊 `/ygl sayuww query ww抽卡帮助` |

上游装饰器注册触发器。路由后的指令按原插件的前缀、匹配规则和权限分派。星铁和原神的 `query` 使用公开卡片，私聊可以使用 `direct` 接收可复制文本。鸣潮的 `query` 使用私聊投递。所有入口均须经 YGL 授权，部分上游指令会修改个人配置。

账号操作使用私聊 `/ygl <路由> account <上游指令>`。宿主必须为命令提供可信的私聊类型、所有者和对应来源授权。账号记录按插件、平台和用户隔离。账号库为本机明文 SQLite，聊天平台也可能保存输入。请勿在聊天框输入生产凭据。

支持 `MessageAccess.ask` 的宿主可以在已授权的私聊里接收文本回答。收到提示后，在同一会话向同一机器人发送 `/ygl !<提示中的一次性代码> <回答>`。每次提问使用新代码。命令超时或停用后，旧代码失效。

消息缓存默认关闭。启用 `CacheHours` 后，有个人写入授权的普通私聊可将消息正文、原始消息段及发送者信息缓存在本机明文 SQLite 中。群聊和账号指令不进入该缓存。设回 `0` 会停止缓存和过期清理，已保存的消息不会自动删除。

## 接口边界

- YGL Core 负责调度和超时。Loader 负责进程启停、重载和故障恢复。结果未知的已发请求不会自动重放。
- 回调可以按顺序发送文本、静态图片和多页结果。指定目标、文件、交互与账号请求受宿主能力和调用作用域限制。仅保存订阅偏好不会启动跨会话推送。
- 支持的插件快照和依赖见 [profiles](profiles/)。[接口索引生成器](scripts/contract_inventory.py)可用于核对声明和行为测试。未覆盖全部 GsCore 接口，外部服务可用性由各插件及其服务方决定。

## 本机构建

在仓库根目录执行。以下命令使用 Windows Python Launcher。构建器从两份固定源码中校验并提取接口定义、绘图资源和翻译。请保持检出的原始文件字节不变。

```powershell
git clone --no-checkout https://github.com/Genshin-bots/gsuid_core.git .sayu-local/reference
git -C .sayu-local/reference -c core.autocrlf=false checkout --detach 96cd7353be3100ff982bccc33e554961837c778e
git clone --no-checkout .sayu-local/reference .sayu-local/gs-c6d31c1b/reference
git -C .sayu-local/gs-c6d31c1b/reference -c core.autocrlf=false checkout --detach c6d31c1b594718ed3934ca0c1508093e17b5811d

py -3.12 scripts/prepare.py starrail
py -3.13 scripts/prepare.py genshin
py -3.13 scripts/prepare.py waves
py -3.12 scripts/build_local.py
```

`--fresh-data` 使用新的空数据目录。`--offline` 禁用外部网络，`--public-resources-only` 仅允许声明的公开资源读取。两个网络选项互斥。使用公开资源时，读取进程按来源、路径、大小和适用的摘要约束校验文件。

通过 AstrBot 插件安装入口上传 `dist/` 下生成的 ZIP。安装包引用本机解释器、worker 和源码归档的绝对路径。移动目录或更换机器后需要重新构建。回退前请保留旧 ZIP、对应私有环境、基础 Python 和归档，再从相同入口上传旧包。停用 DLC 会撤下所属路由。

## 许可

外壳沿用 Yomihime Steam DLC 的生命周期实现，采用 [AGPL-3.0](LICENSE)。GsCore 派生内容保留[上游许可](worker/licenses/gsuid_core-COPYING.txt)。各插件许可证随其源码快照保存。
