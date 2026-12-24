# 麦麦疯狂星期四

插件 ID：`github.haoxiangxia.crazy-thursday`
作者：HaoxiangXia

纯后台定时运行的 MaiBot 插件：每周四在指定时间窗口（默认 `10:00–20:00`）内随机抽一个时间点，主动触发麦麦在目标 QQ 群发送一条「疯狂星期四」抽象整活文案。

## 功能

- **随机时间触发**：每周目标日为每个目标群随机抽取一个触发时间点并写入状态文件，重启/重载不会重新抽签；若当前时间已超过窗口结束时间，则当天不再触发或重试，等待下一个目标日。
- **链路绑定判定**：不依赖关键词匹配。仅当触发链实际进入 `replyer` 注入写作要求、且 `send_service.after_send` 在 120 秒确认窗口内返回 `sent=True` 时，才标记当天完成。
- **有限重试**：若麦麦沉默或发送失败，按 `retry_interval_min`（默认 30 分钟）重试，达到 `max_attempts`（默认 3 次）后停止。
- **提示词可配置**：`planner_prompt` 与 `replyer_prompt` 均可在配置中自定义，无需改动代码。
- **非目标日静默**：非目标日及当日所有目标群结束后自动进入低频巡检静默状态。
- **零命令、无工具**：纯后台调度，无需配置管理员 QQ 号。

## 配置

实际生效的是插件目录下的 `config.toml`（不在版本控制内），也可参考 [config.example.toml](config.example.toml) 或在 WebUI 中编辑。

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `plugin.enabled` | `true` | 插件总开关 |
| `schedule.target_weekday` | `"周四"` | 目标星期（下拉选择 `周一`–`周日`，兼容旧版整数 `0`–`6`） |
| `schedule.window_start_hour` | `10` | 随机时间窗口起始小时（含，本地时间） |
| `schedule.window_end_hour` | `20` | 随机时间窗口结束小时（必须大于起始小时） |
| `schedule.max_attempts` | `3` | 每个群当天最多尝试触发次数 |
| `schedule.retry_interval_min` | `30` | 未确认发送成功时的重试间隔（分钟） |
| `schedule.non_target_check_interval_hours` | `12.0` | 静默期低频巡检间隔（小时） |
| `schedule.target_poll_interval_sec` | `60.0` | 目标日待触发期间的巡检间隔（秒） |
| `target.group_ids` | `[]` | 目标 QQ 群号列表，自动解析为内部 `stream_id` |
| `target.platform` | `"qq"` | 目标群所属平台 |
| `prompt.planner_prompt` | 见模板 | 注入给 planner 的触发提示词，支持 `{attempt}` 占位符 |
| `prompt.replyer_prompt` | 见模板 | 追加给 replyer 的文案写作要求 |

## 运行机制

1. 后台调度循环按本地时间判断是否处于目标日。
2. 处于目标日时，为每个未完成且未达重试上限的目标群获取/抽取当日随机触发时间。
3. 到达触发时间且满足重试间隔后，调用 `maisaka.proactive.trigger` 并武装 `planner` 注入。
4. `maisaka.planner.before_request`（兼容 Context Items 与旧版 `messages`）注入 `planner_prompt`，随后武装 `replyer`。
5. `maisaka.replyer.before_request` 追加 `replyer_prompt` 并开启 120 秒发送确认窗口。
6. `send_service.after_send` 收到 `sent=True` 且处于确认窗口内时，将当日状态标记为已完成并持久化到 `crazy_thursday_state.json`。

## 状态文件

运行期状态保存在统一持久化目录 `<模块根>/data/plugins/github.haoxiangxia.crazy-thursday/crazy_thursday_state.json`（由 `ctx.paths.data_dir` 提供；旧环境回退到插件目录）。

## 依赖

- MaiBot Plugin SDK ≥ 2.5.0
- 无第三方 Python 依赖（仅标准库 + SDK）

## 许可证

MIT
