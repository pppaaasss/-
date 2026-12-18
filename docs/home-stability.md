# 家庭备用与长期稳定性

## 在 APTV 中使用

家里继续用原来的地址，刷新一次即可。下面两个地址都完整保留主台单的频道、顺序和节目单。每次家庭采集更新时，两份台单都只写入主源，不追加备用分组或同名频道。

- https://raw.githubusercontent.com/pppaaasss/-/home-control/aptv/tv.m3u
- https://raw.githubusercontent.com/pppaaasss/-/home-control/aptv/lines.m3u

后台继续检测并单独保存备用源。家庭普通订阅不提供台内切换。APTV [聚合配置说明](https://docs.aptvapp.com/config/ju-he-pei-zhi)介绍了同名合并，普通订阅没有这一保证。以下文件仅供单独维护，家庭电视无需添加。

- 第一备用 https://raw.githubusercontent.com/pppaaasss/-/home-control/aptv/backup-1.m3u
- 第二备用 https://raw.githubusercontent.com/pppaaasss/-/home-control/aptv/backup-2.m3u
- 带编号的备用清单 https://raw.githubusercontent.com/pppaaasss/-/home-control/aptv/remote.m3u

## 如何选择

只统计 tv-core.m3u 的核心频道。每个地址按频道和完整 URL 分开计算。只读取原有家庭检测档案和近 30 天校验通过的家庭报告。按北京时间同一时段最多计一次，冲突保留较差结果，排除午间缓存、非行动报告和整批网络故障。主源尚未形成完整报告时，分数可能落后于正在检测的这批。各项统计可查 https://raw.githubusercontent.com/pppaaasss/-/home-control/aptv/stability.json 。

1. 正式台单、历史跨台冲突、用户否决、过期、失败待复核、需要请求选项和不安全地址均不放入备用。验证要求有效的双样本、原有画质与码率标准、最近一次下载余量至少 1.5 倍。沿用 36 小时有效期，读取历史不会续期。
2. 最近已知合格比例占 35 分，晚间占 25 分，两项各加一次成功和失败平滑小样本。未知单列。成功样本的起播耗时第 90 百分位占 20 分，下载余量中位数占 15 分，帧率中位数占 5 分。起播指检测程序取播放清单和首段的用时，电视解码、首帧和长时间卡顿仍需观看验证。
3. 至少 7 个不同日期合格、2 次晚高峰合格且无已确认的高峰失败、总合格占比至少 90%、余量中位数至少 1.5 倍，才标记 stable 并优先选用。证据不够的新源只能作临时备用，不能据此自动换主源。picture_below_floor、low_margin、transfer_error 和 inconclusive 分别表示画质或码率不达标、下载余量不足、传输错误和证据不足。
4. 主备入口主机不重复，实际 CDN 落地可能相同。同一稳定等级内相差不超过 3 分时，优先挑选有直连提示的备用。提示只对精确的公开 IPv4 入口生效。域名、重定向和媒体分段的最终出口可能不同。未命中提示表示未知。此处不下发网络规则。
5. config/home-direct-hints.json 仅记录公开频道 IP 中匹配现有国内路由集合且未被强制代理的地址。快照 30 天后停止加权。更新时从正式台单和合格历史提取公网 IPv4，逐项只读核对 china_ip_route 和 ipset_proxy，更新 as_of_utc 和 direct_ipv4，勿上传设备清单、内网地址或完整规则。

## 任务边界

- 凌晨完成主源和必要复测后，从每日 800 个候选名额中优先分配最多 80 个给未来 24 小时内到期的备用，先第一备用，再第二备用。其余名额先测新源，不足再按旧规则补测。可查 status.json 中 daily_candidates.continuity_reserved。同日去重、用户否决、每日候选总额和流量限制继续生效。
- 下午不增加探测。正常晚间窗口先完成全部主源和必要复测。无大面积故障且预算允许时，只发一批最多 4 条已有第一备用。优先补齐有一次晚高峰合格记录或主源异常的频道，同条件下每两个自然日轮换。未确认、过期或中断的批次不追加第二批。单批沿用最多 64 MiB 和 240 秒的预留，计入原每日总预算。没有开放晚间新源搜索。
- 所有文件由原采集流程按次生成。评分依赖异常时输出空备用并记录告警，防止把旧版继续当作有效备用。收集器不写 master。没有新安装的路由器进程。
- 将 continuity_limit 设为 0 可停止优先复查。将 peak_backup_limit 设为 0 可关闭晚间备用检查。撤回整套变更可回退对应合并提交，保留 home-control 与 home-reports 的历史，另从 home-control 移除六份派生文件以免旧订阅继续使用失效地址。终端应切回原订阅。
