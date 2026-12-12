# 社区泳池无障碍升降椅使用资料

柳湾游泳馆接待台为社区团体核对教学池的无障碍升降椅资料。设施状态、团体协助许可和临时暂停记录分别由不同班组登记，口头确认无法留存查阅依据。

从已发布保养核验、协助许可和临时暂停的时窗计算连续可约分钟，返回引用与适用的预约时间。

## 在线操作

| 操作 | 用途 |
| --- | --- |
| `open-evidence-shelf`、`advance-evidence-clock` | 登记证据架并按当前值推进业务时钟 |
| `stage-pool-access-bundle` | 固化草案及脏数据隔离结果，重复提交同样内容可重放 |
| `publish-pool-access-bundle` | 校验草案依赖的代数，再原子调整当前资料版次 |
| `register-audience`、`revoke-audience` | 按预期纪元更新读取角色、可引用范围与交付渠道 |
| `find-lift-access-permit` | 按 `words`、`facility`、`pool`、`lift`、`season`、`visitor_group`、`day`、`minutes`、`required_minutes` 检索当前证据并返回原文 |
| `diagnose-lift-booking-window`、`record-evidence-diagnostic` | 根据有效来源计算期望值与实际观测，保存同一问题的核对过程 |
| `open-lift-access-question`、`refine-evidence-question` | 保存首次问题，并按当前回合号提交追问 |
| `prepare-evidence-copy`、`issue-evidence-copy` | 基于可交付回合生成摘要，签发前重新校对证明 |
| `seed-handover-shift`、`record-handover-check`、`register-handover-retry`、`reconcile-shift-handover` | 建立 12 份问询各 5 次核对（60 次，40 可约/20 待补），按稳定范围/渠道/主办方核对续证后交班 0 次的差异，重试登记不重复计数 |
| `draft-review-pack`、`read-review-draft` | 按包号出固定 6 名额草稿，冻结六项判断与日期，草稿事后仍可回看 |
| `acknowledge-review-draft`、`record-pack-preparation` | 下一班看过草稿后备料，逐槽记录且签署后不丢失 |
| `publish-handover-correction` | 发布更正材料并把指定核对从可约转为待补 |
| `sign-review-pack`、`read-signed-review-pack`、`compare-review-packs` | 班长按签署时点状态签署并落决定依据；待补不得当可办；被另一包在覆盖单数与新转待补上双维不劣且一项更多的较差包不得接受 |
| `current-handover-list` | 下一班当前名单；权限收窄后遮蔽受限原文与指标，草稿仍回看六项与不含限阅的次数 |

资料架中的版次以已发布指针为准，同一草案保留当时的底稿与逐条验收结果。更正草案只替换或撤下指定来源，正常材料随版次继承。标题、原文和结构化条件进带权倒排，候选按业务匹配度、词项分值和来源编号排序。公开引文返回文档版本和读者的引用指印。任何新发布或权限纪元变化都会使旧版证明失效。

运行环境默认面向可信操作端。外部接入方负责鉴别来访者和编目员身份，并把 `actor`、来源更新与授权操作绑定到真实操作身份。逻辑时钟记录已确认的资料生效切片，日期字段与业务条款按各自定义的刻度处理。

用 `python3 -m service --db state/demo.sqlite3 demo` 可以在全新数据库走完整日班流程。先导入并隔离损坏行，再签发首份回执。收到的材料草案暂不改变查询，发布后旧回执失效。用当前材料的原始字段计算统计偏差，再以复核修订发布并记录恢复。随后提交一个新问答回合，重新签发，并撤销访问以核对引用权限。重复演示可换一个新的数据库文件。

## 边界与退化

- 不同池区和升降椅的记录不能混用。
- 校验记录必须与访问日期有效区间重合。
- 许可绑定团体身份。
- 当天许可的起止位置可与校验条件不同。
- 较短的多个可约切片不能拼成连续预约。
- 预约需满足许可和请求两种时长中较严格的条件。
- 倒序时窗拒绝导入。
- 回执重新签发采用当前文件版本。
