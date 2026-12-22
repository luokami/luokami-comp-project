# 采集、图片与访问受限排查（2026-12-22）

## 1. 图片下载与入库

`records` 是核查流水账：先插入“核查中”，再核价、下载图片、Smarty、街景 AI 和查重。不能把插入流水账等同于通过收录；只有最终通过才写入 `known_addresses`。

当前主流程至少要求 1 张可导出图，0 张则待重试；3 张是图片完整度目标。可导出图包含挂牌原图及符合现有展示规则的街景，不能把它们全部称为“挂牌原图”或“本次 AI 已确认街景”。此次不修改准入标准。

本机只读历史快照：197 条通过中，64 条没有仍存在的挂牌原图，104 条不足 3 张挂牌原图。零原图/通过按来源为 CBRE 19/20、CommercialCafe 35/74、CommercialSearch 5/22、Crexi 2/38、CityFeet 3/27、OfficeSpace 0/2、LoopNet 0/14。这是混合历史版本、选图与补图后的存量，不能当作下载失败率，也不等于零有效展示图。

#2736 的旧服务日志确认图片下载发生网络错误和 HTTP 403。官网同一挂牌 US-SMPL-80951 在用户浏览器里可显示 6 张图；已备份后单独补回原图，其他业务字段不变。CBRE 延迟图库补读只是另外一个漏图修复，不能据此认定当时只有提取时机问题。

## 2. 请求日志和有效数据统计

`data/request_events.jsonl` 为结构化诊断日志，保留当前及两份轮转文件，每份约 5 MB。关联 task_id/source/stage/record_id；URL 仅保存站点及路径指纹，剔除参数、用户密码和原始异常文本。

- `source_read` 是一次来源读取操作（其中可能包含导航和重试），不是原始 HTTP 总次数；缓存命中单列。
- `photo_request` 逐次记录真实图片请求的状态、耗时、大小、重试序号及下载/校验/保存错误。
- `photo_summary` 分开记录提取的链接数、实际请求次数、成功保存数、去重后返回数。
- 错误区分网站 401/403/429/5xx、代理 CONNECT 403/407、DNS、TLS、超时、连接失败、过小、无效图片和保存失败。403 不能单独证明风控的内部策略。
- 本轮最终记录按物理记录 ID 去重统计；通过率分母为已完成记录。图片下载尝试、缓存命中和候选总量不混进这个分母。
- “通过且至少 3 张图”“通过但零挂牌原图”分开记录，避免只看通过数。

`GET /api/collection-health` 和 `/api/status` 暴露当前任务计数；前端来源面板显示有效数据概览。`data/collection_health.json` 保存简版诊断快照，服务重启后可读取。告警只在本机日志和接口出现，不主动向外部发消息。连续拒绝、零原图、通过但图片不足、五分钟无完成活动、全源受限均可告警。纯缓存命中不延长活动时间。告警不改变核查结论。

## 3. 拒绝原因与授权渠道

本次各取一个现有挂牌，通过原本地代理、无 Cookie、普通 HTTP 客户端读取。完整本机探测结果保存于 `data/diagnostics/collection_20261222/transport_probes.json`。

| 来源 | 本次结果 | 能确认的原因类别 | 不能据此认定 |
| --- | --- | --- | --- |
| Crexi | 403，`cf-mitigated: challenge` | 当前请求收到 Cloudflare 验证挑战 | 用户账户无权访问、所有浏览器都被封 |
| CommercialCafe | 403，`cf-mitigated: challenge` | 当前请求收到 Cloudflare 验证挑战 | 已确认具体封禁时长或 IP 策略 |
| CommercialSearch | ConnectError | 建链失败，未获得网站 HTTP 状态 | 网站返回 403 |
| CBRE | 403，`cf-mitigated: challenge` | 当前普通请求被验证挑战拦截 | 网站没有图片或普通浏览器也无法显示 |
| LoopNet | ConnectError | 建链失败，未获得网站 HTTP 状态 | 已证实账户或订阅问题 |
| CityFeet | 403，AkamaiGHost，Access Denied | 边缘节点拒绝当前请求 | 已确定拒绝规则或有权绕过 |

这些是一次性请求样本，不是全源成功率验收。未经授权不自动更换账号、解验证码或轮换出口规避限制。现有调度保持退避与全源受限停止切城。

官方资料核验：

- [Crexi Listing API](https://learn.crexi.com/listing-api-overview-crexi-help-center) 是向 Crexi 推送自有挂牌的单向同步；自有挂牌展示可看 FUSE。全站读取授权需单独向官方确认，不能把 Listing API 当作读取接口。[Crexi 服务条款](https://www.crexi.com/tos)。
- [Yardi CommercialSearch 条款](https://resources.yardi.com/legal/commercialsearch/commercialsearch-terms-of-service/) 和 [CommercialCafe 条款](https://resources.yardi.com/legal/commercialcafe-terms-of-service/) 包含自动抓取、复制和入库限制。[CommercialCafe 联系入口](https://www.commercialcafe.com/contactus) 可询问数据授权及使用范围。
- [CoStar 条款](https://www.costar.com/about/termsofuse) 将订阅访问与书面许可区分，并限制抓取、入库和绕过访问控制；登录或购买订阅本身不证明具备批量提取许可。[CoStar 官方联系](https://www.costar.com/contact) 可核对数据、照片、导出、AI 使用和自动化范围，不在此承诺存在公开读取 API 或固定报价。[CityFeet 条款](https://www.cityfeet.com/cont/Help/Terms) 也区分会员可见范围与使用限制。
- [CBRE 网站条款](https://www.cbre.com/about/disclaimer-terms-of-use) 适用于该网站。通用网站条款不能冒充用户已签的数据许可；需要批量同步时应向挂牌经纪人/公司确认可供使用的资料或 feed。未核验到本机持有的授权合同，也未联系任何第三方。

条款及访问策略会变化；以上只记录此次核验，不把技术探测当成法律或商业授权结论。

## 4. 增量、去重、缓存和运行

沿用原来源链接、标准化地址及套间的去重和同址冲突检查。新增 `data/source_sync.sqlite3` 是独立的成功详情快照，不是业务库；以来源和规范化 URL 的哈希索引，保留实质查询参数，仅去除明确追踪参数，保存内容指纹及 first_seen/last_seen/last_changed。内容相同不新增快照行，变更只更新该键；统计 new/changed/unchanged/hits/misses/errors。

成功详情最多复用 300 秒；过期只用于比较指纹，不用于当前业务判断。列表不落入持久缓存，以免错过新挂牌；名片也不持久化。拒绝、未核实、冲突、不完整、空图库、疑似凭据 URL 和浏览器对象均不缓存。明确重试或要求新截图时跳过详情缓存。缓存损坏、锁忙或日志落盘失败均不能阻断正常采集。价格在缓存期内可能有最多 5 分钟延迟；这是减少请求的代价，不能称实时行情。

今晚沿用用户确认的 CA、月租 0–5000、当前七来源，Smarty 双绿→街景 AI→OpenCorporates≤5。启动参数、任务 ID、代码版本和运行结果保存在本机诊断目录；仅启动一个主任务。来源恢复失败时停止空转并保留待续城市，不以持续重试来替代授权和正常访问条件。
