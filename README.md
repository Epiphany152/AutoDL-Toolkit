# AutoDL Toolkit

一个在本机运行、同时提供 **GPU 抢卡** 和 **SSH 实例管理** 的统一 AutoDL 工作台。

- **GPU 抢卡**：在 AutoDL 普通算力市场等待符合条件的空闲 GPU，按设定条件自动创建一个按量计费实例。
- **SSH 实例管理**：保存实例、部署公钥、建立反向 SSH 隧道、初始化远程代理与 Codex 环境。
- **统一前端**：两个独立页面共享同一套设计规范和顶部导航，切换时使用浏览器原生跨文档 View Transitions。
- **本地运行**：一个 FastAPI 服务、一个端口、一个虚拟环境，不依赖额外的云端服务。

## 项目结构

```text
AutoDL-Toolkit\
├─ Start-AutoDL-Toolkit.bat   唯一启动入口（Windows）
├─ start.py                   端口探测、独占监听、启动服务并打开浏览器
├─ app_paths.py               统一数据目录解析（默认位于项目同级 AutoDLToolkit-Data）
├─ hub.py                     后端组装：一个 FastAPI 实例，挂载 Grab、SSH 与前端资源
├─ check_deps.py              按 requirements.txt 校验依赖及版本
├─ requirements.txt           唯一依赖清单
├─ grab\                      抢卡后端（Python 包）
│  ├─ app.py                  FastAPI 应用、路由、lifespan
│  ├─ engine.py               任务状态机与重试
│  ├─ market.py               市场适配与浏览器登录
│  ├─ schedule.py             立即 / 每日 / 单次预约调度
│  ├─ bridge.py               浏览器扩展只读桥
│  ├─ extension\              浏览器扩展（加载此目录）
│  └─ asset\                  提示音
├─ sshmgr\                    SSH 后端
│  ├─ api.py                  /api/ssh/* 路由
│  ├─ flows.py                初始化与连接流程
│  ├─ tunnel.py               反向隧道生命周期
│  ├─ keys.py                 密钥与 known_hosts
│  ├─ sshconfig.py            autodl-current 别名
│  └─ store.py                实例记录
├─ frontend\                  统一前端
│  ├─ shared\                 设计变量、基础样式、组件、导航、转场
│  ├─ grab\                   抢卡页面
│  ├─ ssh\                    SSH 页面
│  └─ compat\                 旧 URL 的轻量兼容样式
├─ tests\                     自动化测试
├─ remote_init.sh             远程初始化脚本
├─ logs\                      预留的日志占位（实际日志写入数据根目录）
├─ LICENSE-AutoDLGrab         抢卡模块的上游 MIT 许可证
└─ CHANGELOG.md               更新记录
```

`docs/` 目录提供抢卡与调度的详细说明。

## 环境要求

- Windows 10/11。
- Python 3.11 或更新版本。
- Microsoft Edge，或 Playwright Chromium（二者满足其一）。
- Git 仅在开发维护时需要。
- Python 依赖见 `requirements.txt`：FastAPI、Uvicorn、Playwright、Paramiko、psutil。

## 安装与启动

首次部署：

1. 安装 Python 3.11+，确保 `python` 或 `py` 可用。
2. 双击 `Start-AutoDL-Toolkit.bat`。

首次启动会自动完成：创建项目根目录 `.venv`、安装缺失依赖、在既无 Edge 又无 Chromium 时安装 Playwright Chromium，然后启动服务。

日常使用只需：

```text
双击 Start-AutoDL-Toolkit.bat
```

启动器行为：

- 复用已存在的 `.venv`，不会重复创建。
- 用 `check_deps.py` 比对 `requirements.txt` 中每个直接依赖的已安装版本，全部满足时跳过安装。
- 仅当依赖缺失或版本不符时才执行一次 `pip install -r requirements.txt`，安装后再次校验。
- 端口固定 `127.0.0.1:8765`，使用独占绑定；若已有本工具实例在运行，只打开工作台，不重复启动。
- 服务启动后自动打开浏览器；关闭启动窗口会停止抢卡服务，但不会关闭已建立的 SSH 隧道。

## 页面说明

| 地址 | 页面 |
| --- | --- |
| `http://127.0.0.1:8765/` | GPU 抢卡工作台 |
| `http://127.0.0.1:8765/ssh` | SSH 连接管理 |

两个页面是独立 HTML 文档，共享同一套顶部导航：

- 当前页面使用 `aria-current="page"` 标识，选中背景为独立滑动指示器。
- 页面切换采用跨文档 View Transitions：抢卡 → SSH 向左切换，SSH → 抢卡向右切换，主体轻微位移并淡入淡出。
- 浏览器不支持 View Transitions、或开启“减少动态效果”时，自动回退为普通页面跳转。
- 导航使用普通 `<a href>`，浏览器前进、后退、刷新和直接输入地址均正常工作。

## 数据存储

用户数据统一放在项目目录之外的数据根目录中，默认位置：

```text
E:\AutoDL-SSH-Tools\AutoDLToolkit-Data\
├─ grab\
│  ├─ browser\          专用浏览器配置与 AutoDL 登录态
│  ├─ tasks.db          当前任务状态（SQLite）
│  └─ worker.lock.db    运行期排他锁（服务启动时自动创建）
├─ manager\
│  ├─ config\
│  │  └─ instances.json SSH 实例记录
│  └─ tunnels\          隧道 PID 记录
└─ logs\                会话与隧道日志
```

| 内容 | 位置 |
| --- | --- |
| 抢卡任务数据库、浏览器登录态、单实例锁 | `<数据根目录>\grab\` |
| SSH 实例记录 | `<数据根目录>\manager\config\instances.json` |
| SSH 隧道 PID 记录 | `<数据根目录>\manager\tunnels\` |
| 会话与隧道日志 | `<数据根目录>\logs\` |
| SSH 密钥、`config`、`known_hosts` | `%USERPROFILE%\.ssh\`（**不在数据目录内**） |

数据根目录默认取项目目录同级的 `AutoDLToolkit-Data`，因此项目放在
`E:\AutoDL-SSH-Tools\AutoDL-Toolkit` 时即为
`E:\AutoDL-SSH-Tools\AutoDLToolkit-Data`。移动项目目录后，数据根目录也随之落在新位置的同级目录。

可用环境变量覆盖（优先于默认值，单独覆盖优先于统一根目录）：

| 环境变量 | 作用 |
| --- | --- |
| `AUTODL_TOOLKIT_DATA_DIR` | 统一数据根目录 |
| `AUTODLGRAB_DATA` | 仅抢卡数据目录 |
| `AUTODL_MANAGER_DATA_DIR` | 仅 SSH 管理器数据目录 |
| `AUTODL_TOOLKIT_LOG_DIR` | 仅日志目录 |

相对路径按项目目录解析，因此结果不依赖当前工作目录。

数据根目录内的 `browser\`、`tasks.db`、`instances.json` 和 PID 记录均属于用户数据：删除 `browser\` 会导致 AutoDL 需要重新登录，删除 `tasks.db` 会丢失未结束任务的本地状态，删除 `instances.json` 会丢失已保存实例。升级或排障前请先备份整个数据根目录。

SSH 私钥、`known_hosts` 与用户 SSH `config` 仍保留在 `%USERPROFILE%\.ssh\`，不属于本次数据目录范围，也不会被程序迁移或删除。

### 已保存实例分组

在 SSH 页的「已保存实例」中点「新建分组」。拖动实例卡片的手柄可以调整组内顺序，也可以在另一个分组高亮时松开，将实例移入该组。空组、折叠组和「未分组」都可以接收实例。键盘用户可用 ↑ 和 ↓ 调整组内顺序，用「移动分组」选择归属。

分组标题显示实例数，点击标题即可折叠或展开。点「管理」可在该组标题下改名或删除分组。删除后，其中的实例全部回到「未分组」，空分组也可以保留。

已有实例和新建实例默认归入「未分组」。分组目录和归属保存在 `manager/config/instance-groups.json`。实例首次移入自定义分组时，原记录增加一个稳定的 `GroupKey`，改名或更新连接地址后仍能识别归属。备份数据目录时请一并保留这两个 JSON 文件。折叠偏好由当前浏览器记忆。

### SSH 密钥与远程目录

在 SSH 页右上角打开「本地环境」。点选文件名即可把当前 Windows 用户 `%USERPROFILE%\.ssh` 中的密钥设为默认。输入名称后点「生成新密钥」可创建一对免口令 Ed25519 密钥，留空会自动命名。自动连接支持免口令的 Ed25519、RSA 和 ECDSA 私钥。删除未绑定的本地密钥时，私钥及匹配的公钥会移入 Windows 系统回收站。选中这两个文件并点击「还原」，即可恢复到原位置。旧版移入 `.ssh\.autodl-trash` 的文件可手动移回 `.ssh`。

首次使用可直接初始化：旧版用户默认复用原专用密钥，全新安装默认使用 `autodl_toolkit`，缺失时自动生成。已保存实例优先使用各自的密钥。重新初始化或连接时，若原私钥不可用或服务器明确拒绝认证，工具会尝试当前默认密钥，必要时提示输入一次 SSH 密码。验证成功后更新绑定，并撤销同一远端账户上可辨认的旧公钥。网络或主机指纹异常会中止操作。远程初始化不再创建项目工作目录；旧实例记录的目录仍可在连接信息中查看。

删除实例时，第三种方式默认先通过 SSH 撤销该实例在远端账户 `~/.ssh/authorized_keys` 中绑定的公钥，再清理本地记录、隧道与别名。撤销需要实例在线，失败时保留记录供重试。取消勾选「同时撤销」可离线清理本机。使用同一把密钥登录同一远端账户的其他客户端也会受撤销影响。旧版已删除记录留下的授权无法自动认领，可对照公钥指纹在服务器上核对。

### 远端 Codex 的第三方 API Key

新建或克隆实例时可选择「API Key」。已有实例可从卡片的「Codex 认证」切换。填写服务商的 Base URL 和 API Key，模型仍可在 Codex 中选择。端点需支持 Responses API。

保存时会读取模型目录。服务商提供 Codex 原生目录时，由实例上的 CLI 校验其格式。密钥从本机通过 SSH 标准输入传到实例，实例通过认证请求头访问填写的服务商端点。

Toolkit 更新远端认证时只写入当前用户的 Codex 配置目录。如果 `config.toml` 链接到该目录之外，操作会停止并提示核对链接。

## 浏览器扩展

扩展位于 `grab\extension\`，用于在已登录 AutoDL 的标签页中执行**只读**查询。

安装：

1. 打开 Edge 的扩展管理页，启用“开发者模式”。
2. 选择“加载解压缩的扩展”，指向 `grab\extension\` 目录。
3. 打开并登录 `https://www.autodl.com`，保持该标签页开启。
4. 点击扩展图标，确认连接页显示“已连接”。
5. 回到工作台点击“读取选项”。

注意事项：

- 扩展只允许读取型号、镜像、实例、主机和报价；**不能**通过扩展提交付费订单。
- 连接期间 `tasks.db` 与扩展桥共用同一服务；扩展连接存在时“开始抢卡”会被拒绝。
- 扩展连接页需要与 AutoDL 标签页同时保持打开，超时后需重新点击扩展图标。
- 扩展的身份由 `grab\extension\manifest.json` 中的 `key` 固定，后端按对应 Origin 校验；不要自行更换或删除该 `key`。

## 故障排查

**端口 8765 被占用**

启动器会先探测该端口：若已有本工具在运行，直接打开工作台；若是其他程序（包括原版 AutoDL Grab），会提示先关闭其窗口。启动器不会自动结束进程。

**Clash / 系统代理导致连接失败**

本地服务探测与 SSH 连接均绕过系统代理。若 SSH 连接任务提示本地代理异常，请确认 Clash 等工具已运行，且远程代理端口可连通；远程初始化要求代理返回 HTTP 200。

**浏览器登录态异常**

抢卡使用专用浏览器配置。若提示需要登录或验证码，请在工作台点击“打开 AutoDL 登录”，在专用窗口完成登录后重试。不要直接删除 `browser\` 目录，除非确认可以重新登录。

**扩展连接失败**

确认扩展已加载、AutoDL 标签页已登录、连接页与标签页都保持打开，且本地服务正在运行。仍失败时重新点击扩展图标以获取新的连接票据。

**Python 依赖缺失**

手动执行：

```powershell
.\.venv\Scripts\python.exe check_deps.py
```

该命令会列出缺失或版本不符的依赖。需要安装时执行：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**SSH 隧道状态异常**

刷新实例列表会检查电脑上的 SSH 进程。Wi-Fi 断开后，进程可能还在等待网络响应，所以卡片仍会显示“本机隧道进程运行中”。换网后点击该实例的“连接”，工作台会从实例内部检查代理能否访问 ChatGPT。

如果远端代理接受 TCP 连接后一直没有返回 HTTP CONNECT 响应，工作台会短暂复查。旧代理恢复时会继续复用。如果旧端口仍在监听且超时，工作台会检查另一个远端回环端口是否空闲，从该端口建立到本机 Clash 的新转发。新代理通过健康检查后，工作台会保存这个远端端口，下次连接时优先使用。可在卡片的“连接信息”里查看“本机 Clash”和“远端代理”的地址。

连续换网时，工作台优先尝试原端口和本实例已登记的转发。固定备用端口都被占用时，每次连接还会尝试最多 6 个随机高端口。工作台只在确认候选端口已关闭并核实本机旧 SSH 进程身份后回收它。仍在监听的旧转发可能出现在“未关联隧道”中，用完后可以清理。所有候选均被占用时可再次点击“连接”。

在实例终端将 `port` 设为卡片显示的远端代理端口。有 iproute2 时，`ss` 可以显示监听地址，具备权限时还会显示进程。精简镜像可以使用 Bash 测试回环连接，或从 Linux 内核的 TCP 表读取监听记录。

```bash
port=7897
ss -ltnp "sport = :$port"
# 无 ss 时，成功表示该端口接受了 TCP 连接
timeout 3 bash -c 'exec 3<>/dev/tcp/127.0.0.1/"$1"' bash "$port" && echo OPEN
# 无 ss 时查监听记录，0A 是 LISTEN，末列为 socket inode
tables=(/proc/net/tcp)
if [ -r /proc/net/tcp6 ]; then tables+=(/proc/net/tcp6); fi
awk -v p="$(printf '%04X' "$port")" '$4 == "0A" && toupper($2) ~ (":" p "$") {print FILENAME, $2, $10}' "${tables[@]}"
```

TCP 可连接只说明有监听者。要确认归属，可用 `ss -p`，或在有权限时将该 inode 与已知进程的 `/proc/<PID>/fd` 套接字链接核对。代理能否工作还需看工作台的 HTTP 检查结果。

如果自动恢复未成功，需要临时在终端使用代理，也可以手动转发。以下示例假设实例卡片显示 `autodl-current` 指向该实例，本地 Clash 端口为 `7897`，远端 `17897` 空闲。在 Windows PowerShell 运行这条命令，并保持窗口开启。

```powershell
ssh -NT -o ExitOnForwardFailure=yes -R 127.0.0.1:17897:127.0.0.1:7897 autodl-current
```

在该实例的“终端”运行以下两行，再从这个终端启动需要代理的程序。临时设置仅对这个 Shell 和它启动的进程生效，用完可在 PowerShell 按 Ctrl+C 结束转发。

```bash
export http_proxy=http://127.0.0.1:17897
export https_proxy="$http_proxy" HTTP_PROXY="$http_proxy" HTTPS_PROXY="$http_proxy"
```

**Codex 桌面远程工作区无法连接**

1. 在 Windows PowerShell 运行 `ssh -G autodl-current | Select-String '^(hostname|port|user) '`，核对实例卡片，然后用 `ssh -o BatchMode=yes -o ConnectTimeout=10 autodl-current true` 验证认证。若 `hostname` 仍是 `autodl-current`，回工作台连接目标实例以更新别名。SSH 报端口拒绝或超时时，先检查实例开机状态及当前 SSH 地址和端口。
2. “连接”日志分别显示 ChatGPT 网页健康检查和经当前代理匿名访问 Codex 默认账户路由 `/backend-api/wham/accounts/check` 的结果。HTTP 401 表示有应答且要求认证，403 或 429 需分别考虑访问策略或限流。实际账号权限、定制服务商与模型请求需在对应的 Codex 会话中验证。
3. 在目标实例的新终端运行 `codex app-server daemon version`。支持此命令的版本会通过当前 `CODEX_HOME` 的控制套接字与 App Server 握手。若服务尚未启动，先从桌面打开该远程连接。若仍失败，可在确认账号、`CODEX_HOME` 和代理端口后，从该终端运行 `codex app-server daemon start`，再运行 `version`。若启动错误指向日志目录，核对桌面实际启动用户、日志路径、写权限和磁盘空间。CLI 使用临时 `-c log_dir=…` 的结果仅适用于那次调用。
4. 端口变化后重新连接实例。`codex app-server proxy` 将桌面通信转发到控制套接字，持久 App Server 使用启动时的环境。若实际服务进程仍使用旧端口，工作台会核对启动方式，再询问是否恢复。确认前先保存该远端会话的工作。受管 daemon 通过官方命令重启。由桌面直接启动的服务只向核实的进程请求退出，再由桌面重连拉起。根据页面提示复查新进程的代理端口。无法确认归属的服务请从原启动入口处理。[Codex 远程连接](https://learn.chatgpt.com/docs/remote-connections) · [Codex daemon 生命周期](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/app-server-daemon/README.md)

**控制台出现 View Transition 取消提示**

部分 Chromium/Edge 版本在跨文档切换时会输出：

```text
Transition was aborted because of invalid state. ViewTransition opt-in disabled
```

该信息不影响页面跳转、导航状态和业务功能，转场动画仍按预期播放；属于浏览器自身的诊断输出，无需处理。

## 开发与测试

```powershell
# 依赖与版本检查
.\.venv\Scripts\python.exe check_deps.py

# 完整离线测试
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Windows 完整测试使用项目虚拟环境、Git Bash 和 Chromium 或 Edge。另有 5 项与 POSIX 启动文件及符号链接相关的测试在 Linux/macOS 上运行。公钥回归测试通过本机回环 SSH 执行随项目分发的脚本，用一次性账户和密钥验证密码部署、OpenSSH 公钥登录及删除后的认证拒绝。

测试覆盖：

- 抢卡状态机、调度窗口、克隆核对与订单恢复。
- SSH 实例存储、密钥、隧道生命周期、API 防护。
- 统一应用组装、Grab lifespan 与 SQLite 排他锁。
- 前端页面结构、公共导航、兼容 URL 与转场契约。

测试不会连接真实 AutoDL、不会下单、不会执行真实 SSH 操作，也不读写真实用户数据。

## 许可证与第三方来源

- 抢卡模块来源于 [AutoDL Grab](https://github.com/CassianW86/AutoDLGrab)，采用 MIT 许可证，完整文本见 `LICENSE-AutoDLGrab`，版权归原作者及贡献者所有。
- 本仓库在整合时保留了该模块的源码、扩展和资源，并完成包化与前端重组。
- SSH 管理、统一前端与启动器为本项目自有代码；分发时请一并保留上述 MIT 声明。

## 已知限制

- 仅支持 Windows 启动脚本；服务本身为标准 Python 应用。
- 抢卡依赖 AutoDL 网页接口，平台改版可能导致适配失效。
- 定时任务依赖本机系统时间，不唤醒休眠或关机中的电脑。
- 真实付费下单、真实 SSH 连接与扩展联调需在具备账号与网络条件的环境中验证。
