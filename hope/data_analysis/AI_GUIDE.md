# 给分析产品数据的 AI

先阅读本目录 `TOOLKIT.md`。只获取数据与生成分析文件，不修改 Android 工程、不改变平台配置。使用者应在本机 config_local.py 填自己的账号，不要请求其在聊天中提供凭据。

## 工作顺序

1. `python run_toolkit.py products` 查询产品 ID；按完整名称或数字 ID 选择，不沿用其他产品的固定常量。
2. `python run_toolkit.py run --product "产品名称" --last-days 7` 获取最近 7 个完整平台日。保留终端打印的快照位置，日期按平台时区。
3. 阅读快照 `manifest.json` 的 scope、complete、status、limitations，以及分析目录 `quality.json`、`metric_definitions.json`、`data_dictionary.json`。
4. 优先使用每日总览确定变化，再比较国家、来源、版本、广告位及行为事件；引用具体 CSV 行或原始请求文件作为依据。
5. 已有快照使用 analyze 离线重算。需要判断业务漏斗、广告场景或 SDK 错误含义时，再索取对应版本的打点表/源码或填写 event-map；不能根据事件号猜业务原因。

## 原始数据和查询

快照 `raw/ad/<日期>/<视图>.json`、`raw/overview/...` 保存 query、endpoint、captured_at_utc、response；失败的分组 response=null，并有 unavailable 与 HTTP 状态。原始字段不丢弃，新增字段也在 response 内。

`attribute_catalogs.json` 保存所选产品的广告位、广告单元和版本属性，来源为页面的懒加载接口；`label_` 列为名称辅助，不能覆盖原始 ID，也不能据此假设历史名称从未改变。

`raw/logs/<日期>/all.jsonl.gz` 保存逐行原始对象。before/after.json 是独立汇总证据，stream_info.json 保存实际下载查询、包名/App ID 分布、条数；cohorts.json 为独立的新老用户分组。优先整天不限定事件下载、不随机抽样；超限后可分事件×版本采集，此时 stream_info.strategy 为 event_version_partitions，并保留每个分区和 excludeEventIds 补集为空的证明，避免静默漏掉未登记事件。

分析目录 `events.sqlite`：

```sql
SELECT day,event_id,COUNT(*) events,
       COUNT(DISTINCT NULLIF(user_id,'')) users
FROM events GROUP BY day,event_id;

SELECT day,view,json_extract(row_json,'$.revenue') revenue,
       json_extract(row_json,'$.adsCost') ads_cost
FROM report_rows WHERE report='overview' AND view='daily' AND is_total=0;

SELECT event_id,params_json,raw_path,raw_line
FROM events WHERE user_id=? ORDER BY server_ts,row_no;
```

raw_path 相对原始快照，raw_line 为 gzip JSONL 中从 1 开始的行号。SQLite 只建立常用字段索引；其他字段、原始参数字符串、标识与归因字段仍可从原始行获取。不要将 SQLite 未展开的字段判定为平台没有采集。

## 必须保留的口径

- unavailable 不等于零。包含合计的明细直接相加会翻倍；Total 只用作核对。DAU、事件用户数不跨事件/广告位/日期求和当作周期去重用户。
- Ad Report 展示率为 impression/matched；SDK 事件场景展示率需确认触发/曝光事件定义后另算。不要把两者混用。
- ROI D0 为 nuERevenue/(adsCost+amount)。CPI 为 adsCost/adConversion；DNU CPI 为 adsCost/dnu。平台 DNU 与渠道归因转化数不相等。
- raw userType/days 曾存在默认值，不能用来直接筛出新用户。使用独立的服务端 cohort 分组；平台新用户数与单个安装事件用户数也可能不同。
- observed_span_s 包含后台上报，不是前台使用时长。SDK 启动、后台存活和预加载不能直接证明用户使用了产品核心功能。
- 同秒同事件可能合法重复，id=0 不是唯一 ID。没有广告实例 ID 时，按用户/场景/时间关联只代表候选关系。
- type/type1/type2/type3 的语义、收入单位及错误码含义依赖具体 SDK 和版本。保留原值；无法核实时标明未知。
- 分组收入/成本可能与总览不守恒；报告原始差额和采集时间，不强行平账、不平均摊给用户、不填造投放渠道。
- 数据截断、文件损坏、回补导致前后对账不同或缺少日期时，不得把已有日志称为全量。更换产品/筛选后不能复用旧产品快照。
- 本工具的基本统计用于提供证据，无法单凭版本前后相关性证明发版导致指标变化；还需检查国家/渠道构成和版本覆盖。

对外只分享脚本时使用 export-toolkit；它生成空配置且不包含本机原始数据。分享原目录前提醒使用者清空 config_local.py 的 USERNAME、PASSWORD，不能仅依赖 Git 忽略规则。
