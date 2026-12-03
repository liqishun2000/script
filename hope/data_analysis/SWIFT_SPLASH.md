# Antivirus Swift 开屏与回切诊断

在 `E:\code\py` 运行：

```powershell
# 最近两个完整UTC-8自然日；当前为2026-10-10、2026-10-11
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.swift_splash

# 使用本次快照离线重算，日期从scope.json读取，不登录平台
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.swift_splash --offline

# 只采集Swift，不生成报告
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.swift_splash --end-date 2026-10-11 --capture-only

# 更换分析日期时必须使用新的快照目录；--date可重复指定
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.swift_splash --end-date 2026-10-12 --data .\hope\data_analysis\data\swift_splash\next --output .\hope\data_analysis\output\swift_splash\next
```

最后一条示例仅在UTC-8的10月12日结束后可执行。拒绝尚未完整的日期。`--reference-data` 默认使用之前的 Deep / Pure 数据目录，线上模式会补采缺失日期；已有数据不会覆盖。固定对照版本，较晚日期可能不再代表当时主流版本。修改产品、版本或代码基线应建立新配置和新快照，不复用旧清单。

Swift配置固定为产品857、日志App ID1596503093、版本1.7.0.0、提交 `9e060ba333f130267b4eb4782a562fe9dbedc5ce`。打包系统会替换仓库中的产品名、包名和版本配置，因此产品身份以平台日志验证为准。SDK源码使用该提交的精确依赖坐标，来源证据包含文件哈希。Android仓库只读。

默认数据在 `data/swift_splash/2026-10-13/`，报告在 `output/swift_splash/2026-10-13/`。登录复用本地已忽略的 `config_local.py`；会话仅保存在内存，不在输出中记录凭据。

## 为什么要另建进入流程

Swift 的页面先报 `startScene`，然后 `AdEntra2.showIntersWithoutEvent` 错调SDK的 `showInters`，后者会再次报40300。因此把每条40300作为新进入会切断真实流程，并低估原始展示率。

本分析以100301回切动画、100101其他开屏动画为起点。首个15秒内的场景40300确定场景；回切只能为2，其他开屏为1/4/5。每次窗口为60秒或下一次动画开始，以先到者为准。同用户、同场景的40301仅建立时间候选关联，没有SDK实例ID。场景26预加载和其他场景曝光不能借用。SDK重复标记采用“首条场景40300之后、准备展示事件后的500ms内再次40300”的签名，同时单列完全同时间重复及无法解释的额外事件。

三种口径分别保留：

- `raw_event_ratio_pct`：原始40301次数/40300次数，有打点重复偏差。
- `marker_exposure_ratio_pct`：40301次数/动画开始次数，是辅助次数比，不能视为实例成功概率。
- `flow_success_pct`：有效进入中至少匹配一次候选曝光的比例，每次进入最多计一次成功。

有效进入要求动画与场景标记均存在、时钟可用、没有同时间动画冲突、服务端日终还有至少60秒。无结束打点不直接判定用户退出；等待22秒后结束不直接判定网络超时。平台日志ID常为0，不能据此去重；同时间多次回调保留并计入原始核账。

## 输出与复核

- `report.md`、`analysis.xlsx`：中文报告与汇总工作簿。
- `entry_audit.csv`：原始次数、动画次数、校正候选率、重复打点及曝光关联覆盖率。
- `entry_summary.csv`、`entry_country.csv`、`entry_os.csv`：有效进入、互斥未曝光结果和等待时间。
- `matched_country.csv`、`matched_os.csv`：控制单个维度的逐次候选率比较。
- `source_resume_proxy.csv`、`matched_source_proxy.csv`：平台来源汇总，使用回切40301/100301辅助口径；不虚构逐人买量来源。
- `event_reconciliation.csv`、`scene_reconciliation.csv`：事件/人群/格式对账，以及场景次数和美元收入核对。原始金额与平台金额有差额时分别保留；本次有3组差额在数值上对应5条异常高额回调，不据此推断平台过滤阈值或改写金额。
- `sdk_stage_reconciliation.csv`、`sdk_guard_reasons.csv`：补采40404展示前拦截和101301派发展示事件，独立核账。40404.type2的4=页面失效、5=屏幕/前台/锁屏环境不满足、6=正在展示；有同场景时间候选，不保证同一广告实例。
- `swift_trend.csv`、`swift_overview.csv`：七日版本趋势。`supply_aggregate.csv`为全场景插页/App Open加载观察；该SDK请求事件为40101，填充为40201，错误为40202，不当作回切广告实例的填充率。
- `flow_candidates.csv.gz`：含本地用户标识的时间候选明细，仅保留本地；不写入工作簿和正文。
- `input_manifest.json`：输入清单、原始文件、汇总和源码哈希。`data/.../source/`保存源码证据。

匹配单元要求两边至少30名进入用户，采用Swift进入次数权重；覆盖率低于50%不推断整体策略优劣。国家与系统控制分别进行，没有同时控制所有用户差异。来源匹配为国家+来源。统计修正本身不会提高真实曝光或收入。
