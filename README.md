# 美国商业房源采集与地址核查

用于采集美国商业办公房源，核对租金、地址、办公用途、房源照片、街景及同址公司信息，并导出带图片的 Excel。

## 能做什么

- 从 LoopNet、Crexi、CityFeet、CommercialCafe、CommercialSearch、OfficeSpace、CBRE 采集房源。
- 按城市或州内多个城市、月租预算筛选，支持多工人处理。
- 获取可租套间、面积、报价及经纪人联系方式，换算月租。
- 使用 Smarty 验证地址和套间，通过房源原图与 Google Maps 街景核对楼体及办公用途。
- 查询 OpenCorporates 同址公司数量，默认要求不超过 5 家。
- 查看通过、不通过、重试和核查中记录，导出带证据图片的 Excel。

## 安装

运行环境：Windows、Python，以及已安装的 Chrome / Edge。

下载代码后，在项目目录打开 PowerShell，执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

双击 `check_device.bat` 可以检查运行环境。

## 配置

在项目目录创建 `data` 文件夹，在其中新建 `config.json`，填写自己的服务信息：

```json
{
  "smarty_auth_id": "填写 Smarty Auth ID",
  "smarty_auth_token": "填写 Smarty Auth Token",
  "deepseek_api_key": "填写模型 API Key",
  "deepseek_base_url": "填写模型服务地址",
  "deepseek_model": "填写支持图片输入的模型名称",
  "deepseek_direct": true,
  "proxy_mode": "auto",
  "hunter_api_key": "",
  "apollo_api_key": "",
  "serper_api_key": "",
  "phone_enrich_paid": false
}
```

| 配置项 | 用途 |
| --- | --- |
| Smarty | 验证美国地址和套间 |
| 模型 API 地址、密钥及模型名 | 办公用途识别、房源照片与街景对比；需支持图片输入及 OpenAI 兼容请求 |
| `deepseek_direct` | `true` 为模型请求直连，`false` 为使用代理 |
| `proxy_mode` | `auto` 自动检测本机网络代理 |
| Hunter、Apollo | 可选的联系方式补全服务，不使用可留空 |
| Serper | 可选的公开信息搜索服务，不使用可留空 |
| `phone_enrich_paid` | 是否允许付费补充电话，默认关闭 |

Smarty、模型及可选补全服务使用各自账户的额度。

## 启动

双击 `start.bat`，浏览器会打开操作页面：

<http://127.0.0.1:8000>

也可以在项目目录执行：

```powershell
.\.venv\Scripts\python.exe run.py
```

## 怎么用

1. 在页面检查网络与服务配置。
2. 选择一个城市，或选择州并勾选要采集的城市。
3. 勾选数据源，填写月租预算、目标数量和工人数。
4. 点击开始，查看来源状态、工人进度和运行日志。
5. 在记录列表查看结果、房源照片和核查证据；需要重新核查的记录可点击重试。
6. 按来源、日期和结果筛选，导出 Excel。缺少图片时，可使用补图入口；需要重新获取街景时勾选对应选项。

部分数据源需要登录时，使用程序提供的登录入口完成登录后再采集。遇到访问受限可等待冷却；所有所选来源均受限而暂停后，待网络访问恢复再启动。

电脑运行吃力时，可以减少工人数。

## 停止与更新

先在页面停止当前任务，等待收尾后双击 `stop.bat` 关闭服务。

更新代码或修改配置后，重新启动服务使改动生效。
