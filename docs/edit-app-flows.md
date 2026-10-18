# 自己修改 App 运行流程

日常调整只改 `config/app-flows.json`。已列出全部 15 个奖励 App 的现有步骤，顺序与当前默认流程一致。设备和 App 的总开关仍在 `config/automation.json` 的 `devices[].apps[].enabled`；流程文件不会自动启用停用的 App。

## 调整顺序、开关和耗时

例如觉得快手浏览和额外广告不划算，可以把 `apps.kuaishou` 改成：

```json
{
  "description": "先拿直接奖励，本轮暂不浏览、不看额外广告",
  "steps": [
    "每日签到",
    "领取时段奖励",
    {"step": "浏览内容", "enabled": false},
    {"step": "广告奖励", "enabled": false},
    "记录余额",
    "更新提现信息"
  ],
  "options": {
    "content_time_budget_seconds": 60,
    "optional_ad_time_budget_seconds": 0
  }
}
```

上面是替换 `apps.kuaishou` 对象的内容，保留文件中其他 App 和最外层 `apps`、`devices`。

- 移动 `steps` 中的条目就改变执行顺序，按从上到下执行。
- 删除条目或设 `enabled: false` 就不执行；没有列出的步骤不会被自动补回。
- `steps: []` 表示整个 App 没有业务任务，跳过它，不启动、不消耗每日运行次数。
- 同一步骤只能出现一次。需要恢复时，从预览输出的“可选业务步骤”复制准确名称。
- `content_time_budget_seconds` 是每轮浏览的软预算；到安全点结束，仍需给导航和结果确认留时间。
- `navigation_timeout_seconds` 默认 60 秒，是一次导航（含 App 包装、返回、重进和嵌套恢复）共同使用的总时限。可以在单设备 `options` 中调整；内层等待不会重新拿一份完整预算。超时停止后续输入并退避，不强行打断正在进行的设备调用，所以实际耗时可能多出最后一次调用的时间。正常命中立即继续。
- `optional_ad_time_budget_seconds` 是每台设备、每个 App 当天共享的额外广告预算。设为 `0` 可关闭受预算管理的额外广告，签到本身必需的广告仍由签到任务处理。已开始的广告会正常收尾，不在中途强退。
- 显式 `steps` 的选择优先于旧的 `first_check_in_probability`、`execute_ad_probability`。想停用“广告奖励”就直接删除或关闭该步骤。

这里列的是业务任务。比如“浏览内容”内部的滑动次数、等待范围，也可通过该 App 的 `options` 调整已有参数；新增按钮路径、识别标记或全新奖励任务仍在对应 `hym/apps/app_specs/应用.py` 中修改。微信使用独立的微信配置，不在这 15 个奖励流程中。

## 只修改某一台设备

公共流程放在 `apps`，单台设备放在 `devices.<设备ID>.apps`。例如只让较慢的设备执行快手签到、直接奖励和余额：

```json
"devices": {
  "P7C0218124002089": {
    "apps": {
      "kuaishou": {
        "steps": ["每日签到", "领取时段奖励", "记录余额"],
        "options": {"optional_ad_time_budget_seconds": 0}
      }
    }
  }
}
```

设备下的 `steps` 完整替换公共列表；不填就继承，填 `[]` 就明确停用。`options` 逐项合并，只需写差异。优先级从低到高：运行配置中的设备参数 → 运行配置中的该 App 参数 → 流程文件中的公共 App 参数 → 流程文件中的设备 App 参数。页面等待等慢设备参数不会因没写在流程文件中而丢失。

## 重试和失败后的处理

字符串条目也可以换成对象：

```json
{"step": "每日签到", "enabled": true, "max_attempts": 1, "on_failure": "continue"}
```

`max_attempts` 是包含首次执行在内的总尝试次数，不填沿用原任务设置。`on_failure` 可以是 `continue`（失败后继续其他任务）或 `stop`（失败后停止本 App 本轮剩余流程），不填沿用原设置。它控制明确失败状态，不会把“未确认”“跳过”变成成功。每日领取检查点仍会阻止重复提交。

余额与提现信息有独立的每日采集限制，放在同一 App 的 `options` 中。`balance_navigation_attempts_per_day` 默认 3，限制到达任务页失败的次数；失败不消耗实际余额采集额度。`balance_observation_attempts_per_day` 默认 1，限制到达任务页后的采集尝试。`withdrawal_observation_attempts_per_day` 默认 2，限制抽中更新后的只读采集尝试。提高工作流 `max_attempts` 不会绕过这些每日限制；作出过抽样决策不代表已取得余额或提现快照。

启动、启动弹窗处理、登录检查和音频收尾由框架自动保留在两端，不放进业务列表。这些步骤仍遵守原来的失败处理规则。

## 修改后离线预览

```bash
# 校验全部流程，包括当前停用的奖励 App；不连接设备
.venv/bin/python -m hym --check-config

# 查看某台设备某个 App 的最终步骤、预算、重试次数
.venv/bin/python -m hym --show-flows --device P7C0218124002089 --app kuaishou

# 查看两台设备所有已配置的 App；会标记启用/停用
.venv/bin/python -m hym --show-flows

# 验证通过后，执行单台设备的一个 App
.venv/bin/python -m hym --once --direct --device P7C0218124002089 --app kuaishou
```

步骤名写错、流程结构字段拼错、重复步骤、设备/App ID 不存在都会报错，不会悄悄换回默认流程。`options` 沿用各任务支持的参数名，新增自定义参数需由任务代码读取。正常运行也会在启动设备工作进程前校验所选流程。

配置在启动时读取。修改后先预览，再停止旧运行并重新启动；正在执行中的旧进程不会自动换流程。未配置自定义 `steps` 的 App 预览会标记为“默认流程示例”，其中概率分支以实际运行时为准。

每日动作状态已统一到 `daily:<日期>:action:<动作名>` 的版本化记录中。签到状态、提交次数、补交次数、最近补交证据与确认凭据一同原子保存；旧记录首次读取自动迁移，不删除原数据，明确完成不会变成重新领取。旧提交次数未知会显式标记，不能把它当作零次提交许可。不要通过清除日状态、增加步骤重试或改顺序绕过待确认保护；记录损坏或版本不支持会保留原记录并阻止覆盖。

对于声明了明确未完成反证和单日补交的签到，补交额度用完后仍保留结果确认宽限。`check_in_confirmation_grace_seconds` 默认 60 秒；最近一次检查已过宽限、又连续两次看到今日仍未签到时，保持失败并进入只读确认冷却。已提交但在本轮有上限的确认等待后仍没有有效结果时，也进入同一冷却，避免每轮重复支付完整等待成本。`check_in_confirmation_cooldown_seconds` 默认 1800 秒。冷却期间不重复导航或看广告，其他任务继续；冷却过后仍可只读复核延迟入账。它不把失败变为成功，也不会重新给补交额度；未提交且找不到入口的情况不伪造提交记录来触发冷却。

`automation.json` 通过 `paths.app_flows` 指向流程文件。相对路径与其他 `paths` 一样，相对于项目根目录（运行配置放在 `config/` 时）；没有该字段的旧配置保持原有流程行为。
