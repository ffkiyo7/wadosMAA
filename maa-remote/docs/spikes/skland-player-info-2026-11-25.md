# 森空岛 `player/info` 实测字段口径（2026-11-25）

> 用途：供后续 Heads-up 零开游戏建议引擎参考。基于 2026-11-25 本机只读拉取一次真实接口的脱敏留样（仓库外 `~/Developer/cc-scratch/2026-11-25-skland-spike/`）。
> 核心前提：响应字段反映的是**上次登录游戏结算时刻的静态快照**（本次留样距今约 8.9 小时）。下游输出必须附带「数据截至 HH:MM」，快照过旧时降级或不出。

## 精确可用字段

| 场景 | 字段路径 | 实测口径与用法 |
|---|---|---|
| 理智溢出预警 | `status.ap` | `current` 为上次结算静态值，需结合 `lastApAddTime` 推算实时值；回满时刻直接读 `completeRecoveryTime` |
| 本周剿灭合成玉 | `campaign.reward.{current, total}` | 判断本周是否打满、临近周一 04:00 结算提醒 |
| 日常 / 周常任务 | `routine.daily.{current, total}`、`routine.weekly.{current, total}` | 临近日切或周一 04:00 未清提醒 |
| 当期活动与商店截止 | `activityInfoMap[actId].{endTime, rewardEndTime}` + `activity[]` | 区域级进度，需叠加 `StageActivityV2` |
| 公招槽位与刷新 | `recruit[].{state, startTs, finishTs}` + `building.hire.{refreshCount, completeWorkTime}` | 到点可收、槽位空闲、联络刷新可用 |
| 基建无人机 | `building.labor.{value, maxValue, remainSecs, lastUpdateTime}` | 满仓时刻精确可算为 `lastUpdateTime + remainSecs`（留样 `235/235, remainSecs=0`） |
| 基建制造站 | `building.manufactures[].completeWorkTime` | 按留样 `capacity / weight / speed` 反推，两站与满仓总耗时均差在单件生产周期内，高度吻合满仓停产时刻（**待进游戏对照确认一次口径**） |

## 额外实测可用（低噪提醒）

- 专精训练室完成待确认：`building.training.{trainee, remainSecs, lastUpdateTime}`
- 会客室线索交流 / 待领：`building.meeting.clue`
- 保全派驻周期奖励（模组数据块）：`tower.reward.{higherItem, lowerItem, termTs}`
- 月卡临近到期：`status.subscriptionEnd`

## 明确缺失 / 静态快照不可靠的规则（不要做）

- **基建干员实时疲劳精确预警**：`building.tiredChars` 与各房间 `chars[].ap` 均为上次进游戏结算时刻静态快照，不登录期间服务端不实时扣减，且进驻技能组合复杂无法精确反推心情（最多对 `tiredChars` 非空或距上次换班过久做弱提醒）。
- **贸易站实时满单爆仓预警**：`building.tradings[].completeWorkTime` 仅是下一笔订单完成时间（非满单时间），`stock` 为上次结算静态列表，订单耗时随机无法精确判爆仓。
- **公招高资 / 稀有词条提醒**：`recruit[]` 不含词条（`tags`）字段。
- **临期理智药过期提醒**：全响应不含道具 / 理智药库存与过期时间。
- **活动商店已搬空自动静音**：`activityInfoMap` 不含活动代币余额与兑换进度，只能按 `rewardEndTime` 触发。
- **集成战略月度周期提醒**：`rogue.records` 仅含历史战绩与等级，无周期截止时间戳。
