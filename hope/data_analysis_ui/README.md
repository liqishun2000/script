# Hope 数据分析 UI

本机中文网页，支持经营总览、原始 Local Overview Report、广告报表、事件汇总和用户日志。后台复用 `hope/data_analysis` 的平台登录与只读接口，可切换任意有权限的产品。

## 启动

已安装依赖的当前工作区可直接双击本目录 `start_ui.bat`，自动打开：

**http://127.0.0.1:8765**

首次在新电脑使用，在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r hope/data_analysis_ui/requirements.txt
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis_ui
```

端口被占用时：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis_ui --port 8766
```

`--no-browser` 只启动服务，不自动打开页面。仅监听 `127.0.0.1`，不提供局域网访问。关闭网页不会退出服务；在启动窗口按 `Ctrl+C` 退出。

## 登录

使用相邻 `hope/data_analysis/config_local.py` 顶部的 `USERNAME`、`PASSWORD`。文件不存在时，从 `config_local.example.py` 复制并填写。界面不要求再次输入密码，也不读取浏览器 Cookie。

首次打开连接平台；运行期间复用同一个 HTTP 会话，刷新本地页面不会主动重新登录。修改配置后点击右上角“重新连接”。配置只在本机后端读取，不发送到前端，不写入运行日志。

服务端明确返回会话过期时，重新登录并重试一次；权限不足或验证码要求不重试。如果接口也开始要求验证码，界面会提示并停止请求。当前 UI 不实现验证码登录，不能保证免除平台将来的验证要求。

## 查数

- 左侧输入产品名称或 ID 搜索，再在下拉框选择产品。更换产品会清空旧产品的筛选与结果。
- 汇总默认最近 7 个完整平台日，日志默认最近一个完整平台日。日期按平台返回的时区计算，当前为 **UTC-8**；选择当天会提示“当日未结束”。
- 国家、版本等字段可选多项，也可直接输入原始值，按回车添加；多个值用逗号分隔。高级选项提供额外筛选与分组。
- 查询只在点击按钮后发生，不自动刷新。一次只向平台执行一个查询；期间可以查看其他页面已有结果。
- 经营总览中的“来源”为投放来源；广告报表中的“来源”为平台广告来源，两者选项独立。
- 用户日志支持用户 ID、事件 ID、版本、国家、新老用户等筛选。默认最新 1,000 条，最多 10,000 条，可切换为最早记录。它是有限条数的查阅结果，**不是整天全量下载**。
- 点击明细行展开完整字段与 JSON 参数。表格搜索、排序、分页和列显隐只作用于已返回的记录；不影响顶部卡片与日期趋势。
- CSV、JSON 导出包含这次查询的全部返回行，不限于当前页或搜索命中行。CSV 带 UTF-8 BOM，`_row_type` 区分总计与明细，原始字段名保留；JSON 还包含条件、时区、时间、原始响应和指标定义，适合交给其他 AI。

查询结果与 Cookie 不写磁盘；仅保留有限的内存任务供翻页和导出。退出服务后全部清空，结果从内存释放时重新查询即可。导出文件由浏览器按需保存。

## 原始 Local Overview Report

侧栏新增独立页面，复刻原平台 **Main 的 51 列**（含维度列），使用同一概览查询接口。此页有自己的多 App 筛选，侧栏单产品选择不影响它；支持搜索、全选、清空，App 留空表示当前账号全部有权限的产品。默认近 7 个完整平台日，仅勾选 Date，进入页面后点击“查询数据”。

**筛选值与复选框互相独立**：日期范围和下拉框所选值始终限制查询，旁边的复选框只决定是否按该维度拆行。修改后需重新查询。

| 条件与分组 | 表格结果 |
| --- | --- |
| 所有分组都不勾选 | 日期范围的一条总计 |
| 只勾选 Date | 每天一条汇总 |
| 选择一天，只勾选 App | 当天各 App 分别一行 |
| 同时勾选 Date、App | 每天、每个 App 分别一行 |
| 再勾选 Country 等 | 按勾选维度组合拆行 |

- 原页面可见的 Country、Version、Brand、Media Buy、Ad Source、Account、Campaign、Ad Group、Channel 均可筛选及分组。Media Buy 是投放负责人，不是新老用户。账户、Campaign、广告组和版本目录会按已选父条件过滤；父条件变更时清空依赖筛选。目录失败会提示，仍可输入原始值。
- **Show All 默认关闭**：按平台 `rowShow` 显示 `show` 明细、`onTotal` 上线包合计。打开后显示 `show` 和 `hide` 明细，使用 `total` 全部合计。切换不重新请求平台。没有这些标记的响应按实际分组识别总计；单日只返回一行时不额外复制一条合计。
- **Show Event** 显示/隐藏 Event Revenue、Event DNU Revenue、E ROAS、E ROI D0 四列。Custom Column 可选其他 Main 列。表格保留横向滚动，标题提示公式；CPI 显示三位、ARPU 四位、LT/LTV 三位小数。
- Main 的 **Cost = adsCost**；Profit、ROAS、ROI 的成本基数为 `adsCost + amount`。Main 与现有经营总览“总成本”标题的口径有明确区别。
- CSV/JSON 导出的分析行与当前 Show All 范围一致，包含该范围全部明细及一条对应总计，不受表格搜索、分页、列显隐影响。JSON 的 `raw.response` 保留平台全部原始行（包括另一种合计），用于溯源；分析时使用顶层 `rows` 和 `total`，不可将两者再次相加。
- 本版提供 Main 全指标；Inner/Ad 独立指标区及原平台的 LT 预测弹窗不在本页范围内，原始 LT 字段可在行详情和 JSON 中查看。

## 指标口径

- 总成本 = `adsCost + amount`；利润 = `revenue - 总成本`；ROAS = `revenue / 总成本`；ROI D0 = `nuERevenue / 总成本`。缺少成本字段时不假设为零。
- CPI = `adsCost / adConversion`；DNU CPI = `adsCost / dnu`。CDNU 与平台 DNU 不是同一个指标。
- 广告填充率 = `matched / request`；填充利用率（原平台 Show Rate）= `impression / matched`；eCPM = `estEarning / impression × 1000`。
- `40301 / 40300` 属于业务触发展示率，不与填充利用率混用。本版不猜测各产品的场景与打点含义。
- 事件人均次数 = `eventCount / userCount`；打点收入按原平台 `ecpm / 1000` 显示；平均时长按原平台 `useTime / eventCount` 显示，未确认的单位不推断成秒。
- 新用户为 `0`，老用户为 `1`；经营总览的内部负责人字段不当成新老用户筛选。
- 零分母与缺失值显示 `—`，有效零值正常显示。留存原始 `retain[D].rate` 和前台留存 `innerRate` 是百分点，统一除以 100 后格式化百分比，例如 `55.172414 → 55.17%`、`1 → 1.00%`；缺失周期显示 `—`，不自行平均各行留存率。
- ROI D3/D7 明细使用平台 `retainRoi[D]`（比例）；真正总计使用 `retainRevenue[D] / retainCost[D]`，不将日期为空的 App/国家明细误判为总计。金额使用平台报表币种，不做汇率换算。
- 原有四页的分组查询另取独立日期汇总作为卡片和趋势来源，不累加分组去重用户。单日仅返回一行、没有附加 Total 时，使用该平台日汇总。平台总计无法确认时留空；分组与日汇总不守恒会提示差额，不强行平摊。原始概览页则直接展示本次平台响应及其对应总计。
- 事件页的空事件筛选会展开为当前账号可见的已登记事件 ID，包括共享 SDK 事件。若要查未登记的事件，请手动填写 ID。原始日志不按该登记表过滤。

## 验证

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s hope/data_analysis_ui/tests -v
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s hope/data_analysis/tests -v
```

浏览器回归使用模拟平台，不请求线上数据，需要开发环境安装 Playwright 和 Chromium：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis_ui.tests.browser_smoke
```

## 本机接口兼容

- 原有报表继续使用 `POST /api/queries` 的 `product_id`。新增 `report: "overview_original"` 使用 `product_ids: ["1113", ...]`，空列表表示全部；支持原概览分组和 `buyers` 等筛选。
- `POST /api/options` 传入 `report: "overview_original", product_ids: []` 可读取多 App 选项目录；选项的 `parents` 描述关联筛选。
- `GET /api/jobs/{id}/rows` 新增 `row_view=online|all`；返回 `summary` 为当前对应合计，`total` 仍为搜索后的明细条数，`unfiltered_total` 为该显示范围的全部明细条数。
- `POST /api/jobs/{id}/export` 可传 `row_view`，默认 `online`。其他报表仅支持默认显示范围。列元数据可包含 `digits`、`formula` 和 `event`，供前端格式化、提示及 Show Event 切换。

## 共享目录

UI 依赖相邻的 `data_analysis` 包；复制时保留 `hope` 包结构。**共享前清空原 `data_analysis/config_local.py` 的账号密码，并移除不打算分享的 data/output 和虚拟环境。** `.gitignore` 不能保护手动复制出去的文件。UI 自己不复制配置、Cookie 或查询结果。
