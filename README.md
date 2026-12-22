# 美国商业房源采集与地址核查

面向 Windows 本机运行的商业房源采集工具。通过网页选择城市或州、数据源、月租预算和工人数，采集候选房源，核对办公用途、地址、房源照片、街景及同址公司信息，并导出带证据图片的 Excel。

本仓库是独立房源项目，默认分支为 `main`。初始版本来自原仓库的 `comp/项目` 代码快照，不包含原仓库的旧提交历史；后续更新正常保留提交记录。

## 主要功能

- 数据源：LoopNet、Crexi、CityFeet、CommercialCafe、CommercialSearch、OfficeSpace、CBRE。
- 城市选择、全州多城市轮次、预算筛选和多工人处理。
- 优先核对详情页的可租套间、面积及报价，将可核算报价换算为月租。
- Smarty 地址与套间验证；房源原图和 Google Maps 室外街景对比。
- OpenCorporates 同址公司核查，默认阈值为不超过 5 家。
- 联系人、电话、邮箱补全；付费来源由配置与页面选项控制。
- 通过、不通过、重试和核查中状态；支持对可重试记录再次核查。
- Excel 导出、房源照片与核查证据查看、显式补图。

网页访问受限、缺少街景或 API 异常不代表房源一定不合格，也不代表已经通过核查。程序保留明确地址、套间和用途冲突拦截。历史记录可能保留旧版本的状态名称。

## 安装

准备 Windows、Python，以及已安装的 Chrome / Edge。Python 版本建议与实际部署环境保持一致。

在项目目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

可运行 `check_device.bat` 检查本机环境。部分数据源可能需要使用项目提供的登录入口建立自己的登录态。

## 配置

在本机创建 `data/config.json`。下面仅为字段示例，需填写自己的服务配置：

```json
{
  "smarty_auth_id": "YOUR_SMARTY_AUTH_ID",
  "smarty_auth_token": "YOUR_SMARTY_AUTH_TOKEN",
  "deepseek_api_key": "YOUR_VISION_API_KEY",
  "deepseek_base_url": "https://your-provider.example/v1",
  "deepseek_model": "YOUR_VISION_CAPABLE_MODEL",
  "deepseek_direct": true,
  "proxy_mode": "auto",
  "hunter_api_key": "",
  "apollo_api_key": "",
  "serper_api_key": "",
  "phone_enrich_paid": false
}
```

- 模型接口需兼容程序的 OpenAI 风格请求，并实际支持图片输入；仅支持文本的模型不能完成街景对比。
- 支持环境变量配置，具体字段与优先级见 `server/config.py`。
- `deepseek_direct` 控制模型 HTTP 请求是否使用代理，不控制房源网站的网络路线。
- `proxy_mode` 默认自动检测。网络需能够访问所选数据源与核查服务；第三方网站可能返回 403、429 或验证码。
- Smarty、模型接口及可选补全/搜索服务可能消耗额度。邮件与电话补全的付费开关、密钥需按实际需求配置，运行前确认服务商计费。

**不要提交真实密钥、私钥、`data/config.json`、业务数据库、截图、浏览器登录配置或运行日志。** `data/` 用于本机运行数据，不随源码提供。

## 启动与停止

双击 `start.bat`，或在项目目录运行：

```powershell
.\.venv\Scripts\python.exe run.py
```

打开 <http://127.0.0.1:8000>。服务默认仅监听本机。

停止时，先在页面终止当前任务，等待核查收尾，再运行 `stop.bat`。不要手工结束其他应用的 Chrome / Edge 进程。

配置或 Python 代码更新后需要重启服务才能完整生效。源码拉取不会自动更新已经运行的进程。

## 使用流程

1. 配置本机服务与网络，在页面检查连接状态。
2. 选择城市，或勾选州内城市；选择来源和月租预算，设置工人数与目标。
3. 启动采集，查看来源状态、工人进度与日志。浏览器和内存压力较高时，可减少工人数。
4. 查看核查记录与证据，按需要对重试记录发起重试。
5. 在记录列表筛选后导出 Excel。普通导出不会自动发起新的街景识图；需要补图时使用显式补图入口，并确认是否允许额外街景工作。

同来源和同厂商请求会限速；暂时受限会按规则冷却。多城市轮次中，所有所选来源均耗尽恢复次数时，会停止切换城市并保留待续城市，需访问恢复后重新启动，不会无限自动重试。

Google Maps 受限视图与明确验证码分别处理。诊断截图不会作为有效街景图片送入 AI 或导出。网站是否恢复访问由第三方决定。

## 测试

回归测试通过 `tests` 包隔离本机配置和数据库。以下是调度、访问受限及短地址重试的针对性检查：

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_dispatch_backpressure tests.test_all_sources_guard tests.test_google_maps_limits tests.test_retry_search_context
```

离线测试通过不等于第三方网站当前可访问。不要为了测试直接清空业务库、反复重放已计费步骤或批量重试受限网站。

## 目录

| 路径 | 用途 |
| --- | --- |
| `run.py` | FastAPI 服务与 HTTP 接口 |
| `server/pipeline.py` | 采集和核查流程 |
| `server/steps/` | 数据源与核查步骤 |
| `server/config.py` | 配置项与加载规则 |
| `server/excel_export.py` | Excel 导出与补图 |
| `static/index.html` | 本机操作页面 |
| `scripts/stop-project.ps1` | 项目进程停止脚本 |
| `tests/` | 回归测试 |
| `deploy_device3/` | 其他设备部署相关文件，使用前核对当前主程序差异 |

## 只读访问

本仓库的只读 Deploy key 可以用于拉取代码，不能用于推送。私钥应仅保存在需要访问仓库的设备上，通过私密渠道交付，不要写进 README、配置样例或代码仓库。
