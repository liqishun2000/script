# Hopemobi 通用产品数据工具

用于获取任意有权限产品的 Ad Report、Local Overview Report、Local Event Logs，并生成可供其他 AI 离线分析的数据。Python 3.11+；不需要 Android 工程、Gradle 或原来的 `E:\code` 目录。

## 安装和登录

在本目录打开终端：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

将本目录 `config_local.example.py` 复制为 `config_local.py`（如果不存在），在文件顶部填写 `USERNAME` 和 `PASSWORD`。分享目录内的配置默认为空，请填写自己的账号；不要把密码发给 AI。登录会话仅在进程内保存。

以下示例的 `python` 可换成 `.\.venv\Scripts\python.exe`。PowerShell 建议使用 `python -X utf8`。原工程也可以用 `python -m hope.data_analysis.toolkit` 替代 `python run_toolkit.py`。

## 选择产品和采集

```powershell
python run_toolkit.py products
python run_toolkit.py run --product "Chair Workout" --last-days 7
python run_toolkit.py fetch --product-id 1113 --start 2026-11-24 --end 2026-11-28
```

产品名称必须完整匹配；重名时使用数字 ID。产品名称可能变化，不把历史名称硬编码到脚本里。**日期均为平台自然日，当前 UTC-8，不是北京时间**。默认最近 7 个已经结束的自然日，在采集开始时固定范围。`--start`、`--end` 首尾均包含，不能与 `--last-days` 混用。显式采集当天须加 `--include-partial`，其快照始终标记不完整，不能当作完整日比较；不允许未来日期。

广告采集同时保存该产品的广告位、广告单元和版本属性目录。下拉框 HTML 中可能只有占位选项，因此使用页面实际的懒加载接口读取完整目录；广告 CSV 中 `label_` 列提供可获得的名称，原始 ID 保留。名称代表属性目录采集时的配置，不保证历史日期曾使用同一名称。

默认三类报表、所有版本、所有来源、全部用户。可选：

```powershell
python run_toolkit.py fetch --product "Chair Workout" --reports ad overview --last-days 7 --ad-source google
python run_toolkit.py fetch --product-id 1113 --reports logs --last-days 1 --version 1.3.0.0
python run_toolkit.py fetch --product-id 1113 --reports overview --last-days 7 --country US
```

`--version`、`--country`、`--ad-source` 可以重复指定。原始日志没有经过验证的投放来源筛选，因此 `--ad-source` 与 logs 同时使用会明确报错；请采集全体日志，另取来源汇总。不能将原始日志缺失的 utm 字段当作确定的买量来源。

某些产品的国家筛选在事件汇总与原始日志中的结果可能不一致。工具发现不一致会保留 incomplete 并停止，不强行对账。遇到这种情况，可另外采集不带国家筛选的完整日志，再离线按原始国家字段分析；不能把国家汇总的用户数直接拼接到逐用户日志上。

`--data-dir` 指定数据根目录。每次新采集生成独立时间戳目录，打印的 `Snapshot:` 路径用于后续命令。按产品 ID 分目录，保存产品名称、实际 App ID 和包名分布。

## 三类数据及完整性

- **Ad Report**：每日总览、每个当前已知维度的独立视图，以及可用维度的组合明细。视图包含平台返回的全部字段。合计行原样保留，但与明细分开。操作系统分组实测可能空表，组合分组也可能 HTTP 500；记录为 unavailable，并保留请求和失败状态，必要时尝试不带国家的组合。各独立视图仍保留，不能伪造完整的交叉明细。
- **Local Overview**：使用当前页面实际调用的 `/history/religion/report/overview/query`；不是旧脚本的 `/local/.../overview/query`。默认获取日、国家、来源、版本、国家×来源、来源×账户×Campaign×广告组、渠道、品牌视图，保留留存等嵌套字段。部分分组的收入/成本可能不守恒，会列出差额，不分摊给用户。
- **Local Event Logs**：流式请求整个平台日，**不按历史事件清单过滤原始日志、不传用户抽样大小、不排除事件**，显式使用 LATEST。事件汇总枚举当前账号可见的全部已登记 ID，包括共享 SDK 事件；逐事件、逐版本要求“采集前汇总 = 原始日志 = 采集后汇总”。limit 设置为独立总数+1，用于检测额外、漏登或回补记录。平台返回的 `iTotalRecords` 可能只是 limit 后的数量，不作为完整性证明。

日志按天保存 gzip JSONL，逐条解析，避免整天数据常驻内存；完全相同的记录也保留。如果平台限制大查询、返回截断、出现未登记事件或汇总回补，快照保持 incomplete，命令返回非零；不要把已有部分文件当成全量。文件校验值只能检查采集文件是否变化，不是平台数据永远不回补的承诺。

整天请求被截断或遇到查询体积错误时，工具尝试按互不重叠的事件×版本分区下载，同时要求 `excludeEventIds` 查询证明“已登记事件以外”的补集为空。每个分区也用独立数量+1检查；分区仍超限、补集非空或排除筛选失效时明确失败。分区文件和查询逐个保存，可续传；合并 gzip 后保留重复记录，不以去重来凑数。

中断后复用同一快照：

```powershell
python run_toolkit.py fetch --snapshot "实际Snapshot目录"
python run_toolkit.py verify --snapshot "实际Snapshot目录"
```

已完成的报表查询、整天日志和分区可复用；无真实分页游标，未完成的单个下载流需重新下载。中断前后计数变化时要求创建新快照；完整快照是不可变的历史采集，不自动刷新为最新平台数据。`verify` 默认检查哈希、证据并扫描日志；`--quick` 只检查哈希与保存的对账证据。

额外分组通过 `--views views.json`：

```json
{"overview":{"country_version":["event_date","country","app_version_name"]},"ad":{"country_placement":["date","country","ad_union"]}}
```

必须使用平台支持的维度且包含日期；不能覆盖 daily/detail，禁止把不支持的筛选静默忽略。工具获取指定日期和已请求视图的所有响应行，不枚举所有可能的分组组合或自动拉取全部历史。

## 离线分析

```powershell
python run_toolkit.py analyze --snapshot "实际Snapshot目录" --output "分析输出目录"
```

离线分析不登录、不请求平台，输入快照需通过校验。`--allow-incomplete` 仅供明确分析已有部分数据，报告保留不完整状态；不能补全缺失数据。

主要输出：`report.md`、`summary.json`、`quality.json`、`analysis_manifest.json`、`metric_definitions.json`、`data_dictionary.json`、各维度 CSV、`events.sqlite` 和 `AI_GUIDE.md`。CSV 保留原始报表字段，派生字段以 `calc_` 开头；嵌套字段序列化为 JSON。比率默认 0..1，未知或零分母为空，不补成 0。

日经营指标含收入、成本、利润、ROAS、ROI D0、CPI、人均曝光；广告指标含填充率、曝光/填充展示率、CTR、eCPM。日志提供事件用户数/次数、每用户每日事件量、版本国家分布、参数键统计、原始错误字段。未提供业务映射时不判断业务使用率或 SDK 错误含义。

复制 `event_map.example.json` 后按实际文档填写，再传 `--event-map my_events.json`。例如确认 SDK 语义后可将 `ad_trigger_event` 设为 `"40300"`、`ad_show_event` 设为 `"40301"`，生成独立场景展示率；这与 Ad Report 的 impression/matched 分开。`event_names` 可覆盖事件名称；`funnels` 示例 `{"main":["10000","100101","100104"]}`，按同平台日、同用户、服务端时间非递减统计顺序转化，同秒顺序存在歧义。不要将示例事件应用到未经核实的其他产品。

可选保留打点表作为证据：

```powershell
python run_toolkit.py analyze --snapshot "实际Snapshot目录" --event-doc "打点.xlsx" --sheets "新行为打点" "广告"
```

工作表行号和删除线会保留至 `event_document.json`，不凭表格位置自动猜测 SDK 参数单位。未指定 sheets 时保留所有工作表，注意新旧文档差异。

## 导出给其他人

```powershell
python run_toolkit.py export-toolkit --output "待分享的新目录"
```

导出使用代码白名单，含必要脚本、依赖、说明及**空** `config_local.py`。不复制实际账号、data、output、历史报告、登录页面、Cookie、虚拟环境或 Android 源码；目标目录必须不存在。复制/重命名导出目录后可直接使用 `python run_toolkit.py`，无需原来的 hope 包。

**如果你准备分享原来的整个目录，分享前请清空原目录 `config_local.py` 顶部的 `USERNAME` 和 `PASSWORD`，并移除不准备分享的本机数据。`.gitignore` 不会保护手动复制目录。** 本次对外交付选择只分享脚本，因此优先发送导出目录。

退出码：0 成功（分组限制仍在质量报告中）；2 缺少登录配置；3 网络错误；4 参数、协议或完整性问题。
