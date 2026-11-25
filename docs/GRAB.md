# 抢卡模块（grab）

本项目的 GPU 抢卡功能来自 [AutoDL Grab](https://github.com/CassianW86/AutoDLGrab)，已整合为项目内的 `grab\` 包。本文说明它在统一工作台中的实际行为。

## 模块组成

| 文件 | 职责 |
| --- | --- |
| `app.py` | FastAPI 应用、页面与 API 路由、lifespan、单实例锁 |
| `engine.py` | 任务状态机、重试、订单核对与恢复 |
| `market.py` | AutoDL 市场适配、候选筛选、报价与提交 |
| `schedule.py` | 立即 / 每日 / 单次预约的时间窗口 |
| `bridge.py` | 浏览器扩展的只读请求桥 |
| `extension\` | 浏览器扩展源码（在此目录加载） |
| `asset\success.aiff` | macOS 提示音 |

模块内部使用相对导入，资源路径以 `grab\` 包目录为基准；`grab\extension\request.js` 是运行时必需资源，不能删除。

## 页面与接口

页面：`http://127.0.0.1:8765/`

主要接口：

- `GET /api/task`：任务状态轮询。
- `GET /api/options`、`GET /api/regions`、`GET /api/instances`：读取型号、地区、源实例。
- `POST /api/login`、`POST /api/preview`、`POST /api/start`：登录、检查匹配、开始抢卡。
- `POST /api/interval`、`POST /api/stop`、`POST /api/resume`、`POST /api/resolve`：调整间隔、停止、继续、结束核对。
- `POST /bridge/connect`、`/bridge/next`、`/bridge/reply`：扩展只读桥。

除扩展桥外，修改类请求要求同源并携带面板标记请求头。

## 两种登录方式

| 方式 | 操作 | 可用功能 |
| --- | --- | --- |
| 专用浏览器 | 在工作台点击“打开 AutoDL 登录”，在专用窗口登录并保持打开 | 查询、报价、自动创建一个实例 |
| 浏览器扩展 | 在已登录的 AutoDL 标签页点击扩展图标，保持连接页与标签页开启 | 只读查询型号、镜像、实例、库存与报价 |

扩展连接存在时，“开始抢卡”会被拒绝，这是设计上的只读限制。

## 从检查匹配到开始抢卡

1. 点击“读取选项”，勾选候选显卡，再选择镜像。
2. 设置同机卡数、重试间隔、整机小时上限（可留空）。
3. 点击“检查匹配”查看当前命中的型号、主机与报价；该操作只读，不会下单。
4. 点击“开始抢卡”后，工具按间隔检查市场，命中后提交按量订单。

命中并成功创建实例后任务结束，后续使用与关机请在 AutoDL 控制台操作。

## 创建与克隆

- **新建实例**：按选定镜像、卡数、地区与预算匹配主机。
- **克隆实例**：选择可克隆的关机源实例，系统盘自动复制；“同时复制数据盘”默认勾选，按源盘容量与目标主机免费容量计算扩容。源实例在每轮检查和提交前都会重新核验。

克隆订单同样使用唯一实例名核对，避免重复下单。真实账号付费克隆仍需在真实环境验证。

## 调度

立即、每日、单次预约三种模式的详细语义见 [SCHEDULING.md](SCHEDULING.md)。

## 数据与保护

- 默认数据目录：`<数据根目录>\grab\`（默认 `E:\AutoDL-SSH-Tools\AutoDLToolkit-Data\grab\`），可用 `AUTODLGRAB_DATA` 或 `AUTODL_TOOLKIT_DATA_DIR` 覆盖。
- 目录内 `browser\` 为专用浏览器配置，`tasks.db` 保存当前任务状态，`worker.lock.db` 为运行期排他锁。
- 服务启动时对 `worker.lock.db` 取得排他锁，防止两个进程同时恢复或提交同一任务。
- 任务状态每次变化都写入 SQLite，提交前先落盘，响应不确定时进入“待核对”，按唯一实例名查询，不会自动重复下单。
- 关闭服务会释放锁并关闭浏览器；`browser\` 与 `tasks.db` 属于用户数据，删除前请备份。

## 测试

抢卡相关的自动化测试位于 `tests\test_region.py`、`tests\test_clone_review.py` 与 `tests\test_integration.py`，使用模拟市场，不连接真实 AutoDL，也不下单。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## 许可证

抢卡模块采用 MIT 许可证，版权归原作者及贡献者所有，完整文本见项目根目录 `LICENSE-AutoDLGrab`。
