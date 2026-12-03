# Antivirus Deep / Pure 开屏对比脚本

报告也核对常驻通知召回入口：准确 Nty SDK 源码和 App 封装已冻结。Deep 线上默认调用固定传 `onlyAlertOnce=true`，Pure 传默认 `false`。`notification_recall` 表用100214次数/点击用户数观察重复点击，不能当通知CTR，也不把入口变化混同进入后的展示率。

在 `E:\code\py` 执行：

```powershell
# 冻结线上源码和SDK、登录、采集、对账、生成报告
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.splash_compare

# 使用已保存的数据重算，不登录、不访问网络、不读取当前Android代码
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.splash_compare --offline

# 仅采集聚合数据 / 仅恢复未完成的日志分区
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.splash_capture --trends-only
.\.venv\Scripts\python.exe -X utf8 -m hope.data_analysis.splash_capture
```

本次固定分析 UTC-8 的 2026-10-10、11日，背景趋势为5日至11日。Deep 为产品1124 / App1010839970 / 1.2.0.0，Pure 为产品865 / App1966076524 / 1.6.0.0。不混入 Deep 1.3.0.0 或1.1.0.0；后者只出现在背景趋势。

线上源码取自 Git 发布快照，使用 `git show`，不切换工作区。Deep 发布快照 `a6b35da3` 对应发布前分支 `cdd3f583`；Pure 的 `e6b8f013` 是实际1.6.0.0发布快照，其分支当前的 `30365f7c` 包含发布后改动，差异另存。

凭据继续使用已忽略的 `config_local.py`。数据保存在 `data/deep_vs_pure/2026-10-12/`，报告保存在 `output/deep_vs_pure/2026-10-12/`，两者均已忽略。用 `--data`、`--output` 指定新目录；不要把不同采集范围混入同一快照。

采集先核对登录页产品和时区，再查询独立事件聚合，按产品、版本、日期、新老用户、事件、广告类型分区下载。每个分区限制50万条，要求记录数精确相等；校验App、版本、服务器自然日、事件、广告类型和用户标识。不用平台默认10000条作为全量，不以原始日志默认userType判断新老用户。

平台的场景聚合正确参数为 `eventParam="scene"`，`group` 中直接放 `"scene"`，响应值位于 `params`；界面内部的 `param_value` 不能直接照搬到接口。场景×国家×买量来源聚合与原始40300/40301/40303次数、收入另外对账。事件聚合的 `ecpm` 是收入打点千次价格之和，必须除1000得到USD收入。

收入单位已分别核对两个精确SDK源码：40303 `type3` 为千次价格单位，`type4=USD` 时收入=`type3/1000`。广告类型5是开屏，1是插页，0是横幅。业务scene 1/2/4/5包含插页，不把scene26预加载算开屏。

等待以同用户同scene的40300到第一条40301为候选，最多60秒并止于下次开屏进入。分别列出客户端时间异常、日末截断、重复同时进入和中断。100103/100302不代表广告结束；缺少曝光或scene的40302不直接判为SDK开屏失败。`flow_candidates.csv.gz` 保留本地用户标识，公开汇总报告和Excel不含用户标识、IP或GAID。

同国家×同来源×同日×同新老用户×同scene，每边至少30位进入用户，以Deep构成加权。Deep覆盖不足50%的结果只能解释已匹配的那部分用户；包、SDK、广告配置、投放没有随机分配，不能把观察差异直接归为策略因果。

检查：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s hope/data_analysis/tests
```
