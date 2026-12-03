# Hope 数据分析脚本

本机网页界面见相邻目录 [data_analysis_ui](../data_analysis_ui/README.md)，双击其中 `start_ui.bat` 可查看经营总览、广告、事件汇总与用户日志。

通用多产品采集入口：`python -m hope.data_analysis.toolkit`，或在本目录运行 `python run_toolkit.py`。支持 Ad Report、当前 Local Overview、完整事件日志、离线基础分析及只含空配置的代码目录导出。使用说明见 [TOOLKIT.md](TOOLKIT.md)，给其他 AI 的分析口径见 [AI_GUIDE.md](AI_GUIDE.md)。历史专项入口继续保留。

Rhythm Music Player 单用户播放流程入口为 `python -m hope.data_analysis.music_user`，默认分析截图用户在平台时间 2026-10-19、版本 1.2.0.0 的记录，支持 `--offline`。用法和口径见本文末尾。

Swift 开屏与回切低展示率诊断见 [SWIFT_SPLASH.md](SWIFT_SPLASH.md)。入口为 `python -m hope.data_analysis.swift_splash`，支持 `--offline`；结果独立保存在 `output/swift_splash/2026-10-13/`。

Deep / Pure 两个线上版本的开屏对比见 [SPLASH_COMPARE.md](SPLASH_COMPARE.md)。入口为 `python -m hope.data_analysis.splash_compare`，支持 `--offline`，结果独立保存在 `output/deep_vs_pure/2026-10-12/`。

已接通 Hopemobi 登录、日志采集及事件汇总对账，可重复分析 Glow Burn 的广告触发、曝光、失败和用户时间线。Android 项目只读。

## 使用

在 `E:\code\py` 执行，依赖见 `requirements.txt`，当前 `.venv` 已具备依赖。

```powershell
# 登录、采集、对账和分析
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis run --date 2026-09-14

# 单独采集；已完成的数据重新对账后复用
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis fetch --date 2026-09-14

# 使用已采集数据离线分析
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis analyze --date 2026-09-14

# 新用户 ROI：服务端筛选新用户，采集三个日期并独立输出
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis roi --date 2026-09-14 --compare-dates 2026-09-13 2026-09-15

# 使用保存的 ROI 快照离线重算，不请求平台
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis roi --date 2026-09-14 --offline

# 从全版本数据中筛选；输出到另一目录
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis analyze --date 2026-09-14 --version 1.2.0.1 --output .\hope\data_analysis\output\glow_burn\2026-09-14-v1201

.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s hope/data_analysis/tests -v
```

凭据位于 `config_local.py` 顶部的 `USERNAME`、`PASSWORD`，已填写；新环境参考 `config_local.example.py`。会话仅存内存。凭据、原始数据、报告均被本包 `.gitignore` 忽略，不应提交或在聊天中发送密码。

## 接口与完整性

- 产品选择器 ID 为 `1113`，日志 App ID 为 `1549182774`，包名 `com.burn.glow.workout.beauty`。
- 平台自然日使用 **UTC-8**，不是北京时间。采集时验证页面时区。
- 日志接口为 `POST /local/religion/report/event/logs/query`，只有 `limit`，页面默认的 10000 条不代表全天；响应的总数也受 limit 限制。
- 独立事件汇总接口为 `POST /local/religion/report/event/query`，先加载产品的事件注册表，再按事件、版本分组查询。
- 小于等于 50 万条时查询全日；更大的日期按事件、版本分区。每组原始记录数必须与汇总一致，否则停止并标记不完整。
- 2026-09-14 实测 **412,286 条、280 个事件/版本分组全部一致**。范围、文件校验值和完成证据保存在 `manifest.json`；汇总原文见 `event_counts.json`。

切换采集范围（例如从全版本变成单版本）时使用新的 `--data-dir`。服务端限流或单组记录过多时脚本会失败，不保证任意大数据量都能下载。

## 指标与产物

主展示率为 **40301 / 40300**。开屏场景 1/2/4/5 按同一业务流程统计，包括开屏流程中的插页兜底。`40301 / 40201` 另称填充利用率，不能替代主展示率；预加载和竞价导致它偏低不必然是展示故障。

输出默认位于 `output/glow_burn/<日期>/`：

- `report.md`、`analysis.xlsx`：自动统计报告及完整表格。
- `diagnosis.md`：2026-09-14 的人工复核结论快照，不随脚本运行自动改写。
- `trigger_funnel.csv`、`scenes.csv`、`scene_countries.csv`：分版本、业务流程、场景和国家的主指标。
- `opportunities.csv`、`opportunity_summary.csv`、`scene7_timeline.csv`：普通插页机会及场景 7 时间线；默认关注版本 1.2.0.1，可用 `--version` 指定。
- `failures.csv`、`format_errors.csv`：失败原因及广告格式不匹配事件。
- `events.sqlite`：保留原始 JSON；报告中的 `row_no` 可回溯原文。
- `quality.json`、`summary.json`、`event_catalog.json`、`source_evidence.json`：数据质量、统计、Excel 打点定义及代码证据。

`data/glow_burn/<日期>/` 保存压缩原始日志、清单和汇总对账依据。代码基线为 `master_v1.2.0.1` / `cb5d21e10a09105edbf8499912f43e3f4e9fa2ce`，每次分析重新采集源码证据。

## 分析边界

这些比率是同日事件次数比，不是广告实例级转化率。旧版触发埋点位置可能不同，不应直接把旧版 100% 与新版对比为回归。

没有流程 ID 时，同用户、场景、时间窗口只能建立候选关联；窗口未匹配不代表已证实 SDK 展示失败。机会窗口为 120 秒或下一次普通插页触发之前，前 10 秒错误标签可重叠，不相加计算损耗。场景 7 进入详情页后的新预加载错误不归到此前等待中。晚到填充也可能来自新请求。

填充到曝光候选窗口采用 SDK 缓存上限：普通广告 1 小时、开屏 4 小时。仅明确实例 ID 相同才标记确认关联。时钟异常、跨日缺少上下文、无场景/广告位等均保留不确定性。App 在 SDK 调用前的归因、频控和并发拦截可能没有线上事件，40300 分母并不覆盖所有用户点击。

支持 `--input` 导入 JSON 数组、JSONL、压缩 JSONL；该模式不声明全天完整。已适配平台 `userPseudoId`、`appVersionName`、`eventTime`/`clientTime` 毫秒时间戳和 JSON 字符串 `params`，同时兼容 `userId`、`version`、`dateTime`。平台 `id=0` 不是唯一标识，不用于去重。

其他命令：`discover` 保存登录后的页面与相关脚本；`catalog` 解析打点文档及代码证据。退出码：0 成功，2 缺少凭据，3 网络异常，4 协议/输入/完整性异常。

## 新用户 ROI

`roi` 默认对照 2026-09-13、2026-09-15，可通过 `--compare-dates` 替换，留空则只分析主日期。ROI 的 `--data-dir` 指向产品数据根目录（其下是各日期），`--output` 指向独立输出目录；不接受版本过滤，版本分析由明细分层完成。

日志接口支持 `userTypes=["0"]`，已用“全部/新用户/老用户”的10000事件差异验证筛选生效。原始行的userType、days默认值不可用来识别新用户。每个日期按事件/版本逐组核对，9月14日新用户日志共44,459条、535人，10000只覆盖438人。

默认输出 `output/glow_burn/<主日期>/roi/`：`report.md`为可重算报告，`diagnosis.md`为人工复核快照，`roi.xlsx`包含完整分析表，`users.csv`为新用户行为表。`reconciliation.csv`保留各接口差额，`summary.json`记录输入快照的哈希和修改时间。

ROI使用概览接口的nuERevenue、nuAdShow、adsCost+amount；事件分析使用40301曝光及40303收入，两者不混用。当前SDK的40303.type3为eCPM尺度，USD金额应除以1000，不是直接相加，也不是再除以100万。重复回调在缺少实例ID时保留并说明不确定性。

平台历史数据会回补，分组接口与总览也存在不守恒现象；不把分组差额强行分摊，不用事件收入替换概览收入。来源行为来自事件汇总接口，日志接口的adSources筛选实测返回HTTP500，因此不虚构逐人投放来源。

主动使用排除后台保活、通知到达及广告预加载；100606仅表示训练结果页到达，不能等同完整训练。首次页面后的1小时比较仅纳入当日剩余观察时间充足的人，使用服务端时间，不能解释为实际前台时长。国家、版本、来源匹配比较各自独立，且仅覆盖两天均至少5名新用户的共同分组。

## Antivirus Flux 版本与利润分析

产品 ID 为 `912`，代码仓库为 `E:\code\overseas-lx-xpx-sweep2`。
`flux_release` 只读 Git，保存 `ea3e2ba7` 之前、`5bc19cf5` 发布状态与当前待发布修复的代码快照，核对本地缓存 SDK。
`flux_capture` 使用已有本地登录配置，只读查询逐日的通知点击、系统版本、开屏/回切及广告格式聚合；逐份核对事件次数合计。通知未包含展现分母，不计算通知点击率。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.flux_release
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.flux_capture --date 2026-10-09 --date 2026-10-10
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.flux_review
```

数据与输出目录分别为 `data/antivirus_flux/2026-10-12`、`output/antivirus_flux/2026-10-12`。
`analysis.xlsx`、CSV 与 `tables.md` 可离线重算；`diagnosis.md` 为结合源码和数据的人工核查结论。
匹配表固定新版点击用户权重，各版组内至少 30 人；分组内用户数之和不保证产品级去重。平台 `mbrType` 不是 App 的场景编号。
2.0.0.2 尚未发布，少量同名版本记录不能用于证明修复有效。

## Rhythm Music Player 新用户流程

```powershell
# 登录、采集新用户群体、对账并输出截图用户的完整时间线
.\.venv\Scripts\python.exe -B -X utf8 -m hope.data_analysis.music_user

# 使用保存的文档、源码、日志和汇总快照离线重算，不请求平台
.\.venv\Scripts\python.exe -B -X utf8 -m hope.data_analysis.music_user --offline

# 更换用户和日期；版本、文档、源码Git引用、数据根目录、输出目录也可指定
.\.venv\Scripts\python.exe -B -X utf8 -m hope.data_analysis.music_user --date 2026-10-19 --user-id 7c65dde6de1f5abc --version 1.2.0.0

.\.venv\Scripts\python.exe -B -X utf8 -m unittest hope.data_analysis.tests.test_music_user -v
```

产品选择器 ID 为 `1130`，日志 App ID 为 `1654744288`，包名为 `music.local.rhythm.bitdan`。只读指定 Excel 的“新行为打点”“新广告场景”及通用“广告打点”，保留原始行号、续行参数与划掉标记，不混用旧版行为定义。默认源码参考为 `E:\code\overseas-lx-stream2` 的已提交 `HEAD`；`--code-ref` 可指定其他提交，读取不会修改 Android 工作区。未拿到线上构建与提交的对应证据，报告明确标注这个限制。

**事件汇总接口实测忽略 `userIds`。** 因此先采集该日期、版本的完整新用户群体，按每个事件/版本与取数前后的独立汇总对账，再离线筛选目标用户。原始行的 `userType` 不用于判断新用户；响应总数不用于证明完整。日志截断或持续变化时停止，最多重取三次。平台 UTC-8 自然日尚未结束时，完整性仅表示当前快照已对账，不表示全天数据最终完成。

原始数据保存在 `data/rhythm_music_player/<日期>/<用户ID>/capture-<UTC时间>/`，`latest.json` 指向最新成功快照；每次在线运行保留新的独立快照。离线模式校验范围、原始页、文档定义、汇总和源码文件的 SHA256，再生成报告。

结果位于 `output/rhythm_music_player/<日期>/<用户ID>/`，包括 `report.md`、`timeline.csv`、`ad_intervals.csv`、`event_counts.csv`、`summary.json`、`quality.json` 以及文档和源码证据。CSV 使用 UTF-8 BOM，时间同时保留客户端与服务器时间，原始行号可回溯压缩日志；相同事件不自动去重。

`100412(type=1)` 表示本地歌曲播放页进度达标。参考源码判断进度≥5秒，不要求连续收听5秒，重新创建播放页也可能再次上报；不据事件次数推断不同歌曲数或听歌总时长。`100413(type=6)` 是打开 Up next 队列。`100120.type1` 是首页模式，与歌曲来源参数含义不同。广告展示到关闭按唯一广告位/类型候选配对，缺少实例 ID 时保留关联不确定性；多个候选不强配，上传同秒不等同停留为零。

## Rhythm Music Player 通知开屏场景 4、5

```powershell
# 默认最近完整UTC-8日期、前一天及五天趋势；分别报告所有版本
.\.venv\Scripts\python.exe -B -X utf8 -m hope.data_analysis.music_splash --date 2026-10-20

# 完全离线复算保存的日志、文档和源码，不读取当前Android工作区
.\.venv\Scripts\python.exe -B -X utf8 -m hope.data_analysis.music_splash --date 2026-10-20 --offline

# 可选 --version、--compare-date、--trend-days、--code-dir、--code-ref、--event-doc、--data-dir、--output
.\.venv\Scripts\python.exe -B -X utf8 -m unittest hope.data_analysis.tests.test_music_splash -v
```

默认源码为 `E:\code\overseas-lx-stream` 的已提交HEAD；冻结相关源码、两个历史候选的差异及当前精确依赖版本的本地SDK源码，记录SHA256。当前提交与线上构建的对应关系尚未验证，报告不将候选路径当作已证实的线上根因。Android工作区保持原状。

平台产品1130混有正式包 `music.local.rhythm.bitdan`、`com.vibestream.music` 和 `com.terhy.player.kb`；同版本号也可能跨包名。脚本完整采集产品选择器的所有包名并逐事件/版本/服务端人群对账，再仅以正式包名计算线上指标。测试包单列在 `package_rates.csv`，平台原口径保存在 `platform_trend.csv`。来源聚合含测试包，不能给具体正式用户分配买量渠道。

数据目录为 `data/rhythm_music_player/splash/<日期>/<版本或all_versions>/capture-<UTC时间>/`；完整校验成功后才更新 `latest.json`。日志使用已验证的limit接口，按版本和服务端新老用户分区，必要时继续拆分事件；响应截断或前后汇总变化时重取，最多三次。离线模式验证元数据、日志页及清单、汇总、文档定义、冻结源码的哈希。缺失精确SDK源码时停止，不替换其他版本。

结果位于 `output/rhythm_music_player/splash/<日期>/<版本或all_versions>/`。`report.md` 是中文诊断，`attempts.csv` 是逐入口证据及互斥主原因，`timelines.csv` 提供脱敏用户标识、客户端/服务器时间、相对秒数及压缩日志行号；另有场景、新老用户、国家/系统、用户重复进入、原因贡献和趋势CSV，以及 `summary.json`、`quality.json`。CSV使用UTF-8 BOM并处理公式前缀。原始用户标识仅保留在忽略的原始快照中，报告使用SHA256短标识。

展示率采用40301/40300；另算可关联入口的成功比例，不自动去重同毫秒事件。关联按同用户、版本、包名、场景及相邻开屏入口进行，时钟异常或重复入口标为不确定；缺少广告实例ID时只作候选关联。60秒只限制展示的时间线片段，不截断曝光匹配。100103为加载结束，不等同广告关闭或退出；100116只证明填充时页面已失效。部分40302缺scene，不强行归入通知场景。新SDK中40404.type2=5为屏幕/前台/锁屏环境不满足。源文档20秒与参考代码25秒的差异在报告中保留。

## Rhythm Music Player 使用、收益与通知全链路诊断

```powershell
# 默认采集2026-10-20～25六个完整UTC-8日期，并取14天趋势
.\.venv\Scripts\python.exe -B -X utf8 -m hope.data_analysis.music_health

# 校验保存的日志、汇总、文档与源码后离线复算；不登录，不读取当前Android源码
.\.venv\Scripts\python.exe -B -X utf8 -m hope.data_analysis.music_health --offline

# 仅采集；--data-dir与--output可指定独立目录
.\.venv\Scripts\python.exe -B -X utf8 -m hope.data_analysis.music_health --capture-only

.\.venv\Scripts\python.exe -B -X utf8 -m unittest hope.data_analysis.tests.test_music_health hope.data_analysis.tests.test_music_splash hope.data_analysis.tests.test_music_user -v
```

默认原始数据位于 `data/rhythm_music_player/health/2026-10-25/`，每次在线采集新建 `capture-<UTC时间>`，成功后更新 `latest.json`。报告与CSV位于 `output/rhythm_music_player/health/2026-10-25/`；`report.md` 是完整中文报告，`summary.json` 保留所有统计表，`quality.json` 保存完整性与差额。`--start-date`、`--end-date`、`--trend-days`控制取数范围，本次报告针对1.2.0.0与1.3.0.0的发版审计，完整报告要求包含两版的新用户样本。

文档读取指定Excel的“新行为打点”“新广告场景”“新音乐播放器通知栏”以及通用“广告打点”。40300与部分SDK辅助事件不在文档中，仍明确补入采集范围；100415属于发版前源码新增的实际asset兜底展示。100232的FSI旧定义被划掉，新的保活定义有效，保留两处原始行号避免误解。

代码仓库默认为 `E:\code\overseas-lx-stream`。用户确认1.3.0.0于北京时间2026-10-23上线，此后提交不在线上；源码只读冻结 `480ce903` 与 `a8fa1c3` 两个发版前候选及各自三个精确SDK的全部源码，不使用10月26日修复解释线上已修复。没有APK构建到Git的精确对应，报告将代码解释标为候选。少量版本记录可能早于声明发版日期，单独披露。

先完整采集产品选择器下的所有包并按事件、版本、服务端新老用户与取数前后汇总对账；再过滤正式包 `music.local.rhythm.bitdan`。40300/40301/40303另与独立场景汇总交叉核对。日志、分区清单、汇总、文档和冻结源码均验证SHA256。原始行中的userType、days不能代替服务端新老筛选；响应默认10000条不能证明全日完整。

`users.csv`按日期和用户合并跨版本事件，版本以当天首次启动为主；同日跨版本用户不进入共同国家标准化比较。`first_flow.csv`观察第一个启动到下一启动/回切的窗口；可选宣传页、本地播放、搜索和推荐不能硬拼成一条必经漏斗。到达耗时仅针对到达且时钟可靠的人，不当作平均前台时长。100405是READY；100412是播放页进度≥5秒，既非连续听歌5秒，也不覆盖全部后台播放。

`platform_overview.csv`、`financial_periods.csv`和`financial_segments.csv`使用本地概览接口的 `nuERevenue`、`nuAdShow`、`adsCost+amount`重算估算ROI D0、AIPU和eCPM，不依赖历史概览接口填0的派生字段。概览收入与40303事件收入分别保留；SDK的40303.type3为eCPM尺度，USD金额除以1000。概览各分组不守恒时写入 `overview_reconciliation.csv`，不强行平摊。渠道成本仍是产品级聚合，不分配到具体正式包用户。

`matched_behavior.csv`以新版共同国家用户权重标准化两版行为，`matched_acquisition.csv`以10月23～25日共同国家×来源新增权重标准化前后期，每组各至少5人；同时保留覆盖率。非随机、小样本和不同投放日期的影响不会因此消失，不作版本因果承诺。

`errors.csv`保留错误码、媒体类型、完整消息节选、次数、独立受影响用户、日期和原始行号；次数失败率不解释成用户失败率。`notification_routes.csv`要求点击后120秒内唯一广告场景入口且不被其他点击争用，继续观察到下一开屏或10分钟截止，只作候选关联。通知内容scene与广告scene分开，100229.type=2是SDK主动跳过不允许的后台服务启动，不能计作系统异常。`retention.csv`连接同用户跨版本的成熟D1/D3/D7，分别记录任一所选事件、前台标记与播放进度标记，未来观察日留空。10月26日未完日数据不进入本次主要结论。
