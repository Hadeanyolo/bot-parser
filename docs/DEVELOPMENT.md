# 开发与验证

以下为开发者接口、回归及维护说明。用户安装与配置见 [README](../README.md)。

## 图标

根目录 `logo.png` 由 imagegen 内置工具生成，随普通插件 ZIP 打包；AstrBot 自动识别，无需新增配置。

设计提示词：简洁的 BotParser 应用图标，深蓝圆角方形底，醒目的青色链接符号与中央白色播放三角组合；无文字，留足边距，小尺寸清晰，圆角方块外透明。

## 验证入口与边界

Core 独立环境运行下方回归（Adapter 测试会明确跳过）。Adapter 测试需在安装官方 AstrBot 和本项目 wheel[adapter]、pytest-asyncio 的独立候选中运行 `python -m pytest tests/test_adapter.py`；已验证宿主包括 4.29.3、4.29.4 和 4.30.3。Core 回归另起进程运行 `python -m pytest tests --ignore=tests/test_adapter.py`，保持“Core 不导入框架”断言的含义。

插件版本约束为 `>=4.29.3`，不设上限。探针报告 `astrbot.__version__`，避免原地升级后发行包元数据仍为旧版本时误报；实际加载准入由宿主按 ZIP 中的 `metadata.yaml` 检查。4.30.3 已通过 Adapter 回归及离线 ZIP 安装、热更新、配置重载、事件分派、媒体序列化、设置页鉴权和卸载验证，真实平台下载及 QQ 送达仍需线上验收。

`tools/probe_candidate.py` 从全新隔离候选根目录运行真实 PluginManager ZIP 安装和热更新（显式禁止单独 Core 导入）、原生 schema 校验/持久化/重载、注册监听器经官方处理阶段调用、官方媒体序列化、settings 视图/安装说明、宿主鉴权及卸载清理。GET 验证通过内存 ASGI transport 执行官方路由，不启动监听 HTTP 服务；installed 分支模拟发行包元数据，不安装渲染包。用候选 Python 执行以下命令，脚本与 ZIP 均用实际绝对路径，`ASTRBOT_ROOT` 先指向该全新目录：

```sh
python -c "exec(compile(open('/absolute/BotParser/tools/probe_candidate.py', encoding='utf-8').read(), 'probe_candidate.py', 'exec'))" /absolute/BotParser/dist/astrbot_plugin_botparser-0.2.7.zip
```

探针禁止外连并关闭遥测（Windows 仅允许标准库创建事件循环内部 socketpair）；不启动平台、HTTP 服务或账号，官方发送的最末端由离线 transport double 接收。它证明真实插件加载与序列化，不能证明 OneBot ACK、NapCat 文件读取、QQ 送达或生产插件共存。官方 API 核对基线：[AstrBot v4.29.3](https://github.com/AstrBotDevs/AstrBot/tree/f61a7f42696da6df25dc7a249ec9b8d54ed9da18)。Linux 验证可在本地隔离环境执行，无需 Docker。实际 QQ 发送需在自己的测试环境另行验收。

## 独立 Core

```sh
python -m venv .venv
# 激活该项目环境后
python -m pip install -e '.[test]'
python -m pytest -q
python -m build
```


Adapter 的最小调用方式：

```python
from pathlib import Path
from botparser import MediaConfig, MediaService

config = MediaConfig(cache_dir=Path("/AstrBot/data/plugin_data/botparser/media"))
async with MediaService(config) as core:
    link = core.match_url("https://x.com/example/status/123")
    if link:
        lease = await core.parse(link, user_key="platform-instance:bot:user")
        try:
            bundle = lease.bundle
            trace_id = lease.trace_id
            # Adapter 在此按 bundle.nodes 的顺序构造官方媒体组件并发送。
        finally:
            lease.release()  # 默认再保留 600 秒；不是立即删文件
```

传入 `cache_dir` 必须是共享目录中 **BotParser 独占的子目录**，不能传整个共享目录或其他插件目录；同一目录由一个运行中的 service 管理。Core 的文件校验、清理只拥有该目录。下载、合并期间暂缓清理；持有中及释放后保留期内的文件均不会为了容量被删除。重启后无内存 lease，残留按文件 mtime 和 `residual_ttl_seconds` 处理。

容量由清理和新增工作准入共同控制：每个缓存未命中的任务，先以该平台 `max_size_mb` 的 **4 倍**检查并占用预算。取得元数据后逐项物化，每项开始前原子替换本任务预算（图片/音频 1 倍，视频/LivePhoto 4 倍，覆盖输入、DASH 合并输出和中间文件）；已经完成的文件按实际大小计入，不将整个多图集合同时按最大值预留。视频优先跳过的辅助内容不计。现有文件加其他在途预算加本项预算必须不超过 `cache_max_bytes`，磁盘可用空间还必须覆盖在途/本项预算并另留 **64 MiB**。未知长度仍受下载器的实际字节上限约束。每项开始前重新检查，即使预算不变也不会跳过实际占用检查；失败、超时或取消均归还预算。检查可能保守地重复计算在途文件。空间不足抛出 `OSError(errno.ENOSPC)`，不删保护文件、不等待或自动重试；有效缓存命中不检查新增预算。

这是单 service 的保守准入预算，不是文件系统硬配额：FFmpeg 实际输出超过文件大小上限时仍需事后检查，其他进程也可能在检查后消耗磁盘，运行中的真实磁盘错误仍会传播。需要硬性隔离存储上限时应由宿主提供配额。

| 接口 | 约定 |
|---|---|
| `core.match_url(url)` | 四平台匹配，返回 `SupportedLink(url, cache_key, platform)` 或 `None`，不做授权 |
| `supported_links(text, core.backend)` | 默认按全部四平台逐次计数，重复链接保留；Adapter 仍负责分享卡片字段去重、授权与恰好一条规则，不可先按授权网站过滤再计数 |
| `await core.parse(link_or_url, user_key=..., trace_id=None)` | 输入一条链接，返回 `MediaLease`；`user_key` 为 Adapter 提供的实例/Bot/用户组合键，不进入日志；可选 trace_id 让接收、Core 失败与发送关联，旧调用兼容 |
| `lease.bundle` | 不可变 `MediaBundle(nodes)`；`MediaNode` 有 `kind`、`text`、绝对 `Path`、`immediate`；种类为 text/image/video/audio |
| 顺序和组合 | `immediate=True` 的音视频逐条先发；余下节点一个普通发送、多个合并转发。视频优先、转帖分隔、图文和 LivePhoto 规则沿用来源；Core 不生成 OneBot 段或 URI |
| `lease.hold()` | 创建独立持有，返回新 lease；每个持有都要释放 |
| `lease.release(ttl_seconds=None)` | 幂等释放；指定正数可延长文件保留。发送结果未知时使用 `config.residual_ttl_seconds`，由 Adapter 提示检查 QQ，禁止自动重发 |
| `await core.cleanup()` | TTL/容量/残留清理及失效结果缓存清理；首次 parse 启动周期清理 |
| `await core.aclose()` | 停止新任务，取消并等待在途/排队任务、清理任务，关闭连接池；不立即删发送文件，幂等；同一事件循环中可同时使用不同独占缓存目录的多个 service |

每网站使用独立 `PlatformConfig(max_size_mb=150, max_duration_seconds=600, retries=2)`。`MediaConfig.platforms` 必须包含四个平台；配置在构造时校验并冻结。B 站另有 `bili_quality`（默认 80，对应最高 1080P）；可选上限 `16,32,64,80,100,112,116,120,127`，实际能取得的清晰度取决于平台响应。其他三站不展示清晰度选项；其现有实现使用固定/最佳媒体选择。Core 不提供登录、扫码或 Cookie 持久化入口。

```python
from dataclasses import replace
from botparser import PlatformConfig

sites = dict(config.platforms)
sites["bilibili"] = PlatformConfig(max_size_mb=90, max_duration_seconds=300,
                                   retries=1, bili_quality=64)
config = replace(config, platforms=sites)
```

公共配置保留并发/短队列、用户/全局分钟限流、元数据/下载/无进度/FFmpeg/任务总超时、TTL、残留 TTL 和容量。配置变更通过关闭旧 service、创建新 service 生效；同进程任务配置按上下文隔离，不修改共享全局参数。

重试分为元数据和文件传输，每个阶段最多 `retries + 1` 次；没有整任务外层重试，不会重做已完成下载。只重试传输异常、408/429/5xx；鉴权、元数据结构、文件、大小/时长错误不重试。X 自己保留一次 guest token 刷新，API 429/5xx 沿用来源不重试。`RateLimited`、`QueueFull`、`MediaTooLarge`、`MediaTooLong`、`TimeoutError` 可供 Adapter 分类；元数据/下载失败保留原异常类型、对象及因果链，并附受控 `media_stage=metadata/download` 信息。本地路径 stat 的 OSError 不再包装成 RuntimeError，保留文件类别并标记 file。Adapter 优先区分 ENOSPC、文件不存在、文件读取权限及其他文件读写错误，再判 HTTP 401/403 鉴权和元数据/下载阶段；没有阶段信息的网络错误不猜作下载。失败 WARNING 的 `stage` 与用户提示一致，并保留同一 Trace。官方发送中的明确本地文件错误单独提示；连接中断等未知语义及 residual TTL/不重发保持。不得将异常原文、文件路径、URL 或响应正文写日志/发给用户。取消通过 `CancelledError` 传播。

Core 使用标准 `logging` 的 `botparser` logger，不装 handler、不设置 stdout 或日志级别。Adapter 接入 AstrBot logger：INFO 任务开始/结束/总耗时，DEBUG 元数据、物化、下载字节/均速、重试和 FFmpeg，WARNING 错误类型。每条 Core 阶段记录含 trace；`lease.trace_id` 用于继续关联投递日志。来源诊断隐藏原始 payload，HTTPX 在 Core 上下文中的完整 URL 日志被过滤，不影响其他任务的 HTTPX 日志。不要使用 `logger.exception()` 直接输出来源异常或自行记录链接对象。

必要依赖以 [pyproject.toml](../pyproject.toml) 为准：aiofiles、anyio、curl_cffi、httpx、msgspec、pydantic、ujson、typing-extensions，以及 B 站导入链所需 cryptography、qrcode、yarl。不声明未注册平台的 protobuf/json_repair/BeautifulSoup，或渲染用 Playwright/Jinja/Rich/Blitz-Py。内部 vendor 仍保留其他平台及模板源码，不代表公开支持或安装其依赖。

来源及许可见 [PARSER_LITE_UPSTREAM.md](../third_party/PARSER_LITE_UPSTREAM.md)、[PARSER_LITE_BACKPORTS.json](../third_party/PARSER_LITE_BACKPORTS.json)、[BOTPARSER_CHANGES.json](../third_party/BOTPARSER_CHANGES.json)。ParserLite MIT 许可证随包保留；自有代码尚未选择公开许可证，不得将第三方 MIT 推定为全部代码的许可。

