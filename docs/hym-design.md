# Hym 架构分析与源码导读

如果只想知道某个开关怎么改，先看[使用指南](hym-guide.md)。这里解释为什么一次 App 改版通常只需要改一个地方，以及哪些变化会影响其他 App。

## 1. 一轮任务怎样运行

以“只跑一台设备的抖音签到”为例。先用 `--show-flows --app douyin` 看完整流程。实际运行指定 `--once --direct --scope check_in` 后，框架会再做一次范围筛选。预览显示的是完整流程。

```mermaid
flowchart TD
    Cli["入口与配置"] --> Worker["DeviceWorker 设备会话"]
    Worker --> Plan["CyclePlanner 筛选与规划"]
    Plan --> Registry["AppRegistry 按 app_id 取插件"]
    Registry --> Plugin["ComposedAppPlugin"]
    Plugin --> Build["DailyWorkflowBuilder 默认步骤和插入项"]
    Build --> Flow["apply_app_flow 选择并排序"]
    Flow --> Scope["for_scope 筛选任务范围"]
    Scope --> Job["AppJob 持有本次运行状态"]
    Job --> Exec["WorkflowExecutor 推进一个步骤"]
    Exec --> Task["签到、余额或内容任务"]
    Task --> Nav["导航与操作"]
    Nav --> Locate["定位与页面判断"]
    Nav --> Session["DeviceSession 和设备适配器"]
    Task --> Outcome["StepOutcome 结果及证据"]
    Outcome --> Exec
    Exec --> Summary["CycleSummary 汇总结果"]
```

1. [cli.py](../hym/cli.py) 解析命令，读取配置并选择设备。非直接模式通过 [supervisor.py](../hym/runtime/supervisor.py) 管理设备进程。
2. [runner.py](../hym/runtime/runner.py) 组装会话、设备租约、时钟、随机源、定位器、状态存储和事件出口。启用远程控制时，常驻进程在 [control.py](../hym/runtime/control.py) 等待命令。单轮运行直接进入本轮。
3. [cycle_plan.py](../hym/runtime/cycle_plan.py) 检查启用状态、指定 App、空列表、风险记录、每日次数和到期时间。通过后向注册表取插件，创建上下文。首次真正启动 AppJob 才记录每日次数。切回已经开始的任务不会再扣一次。
4. [抖音插件](../hym/apps/app_specs/douyin/__init__.py) 的 `create_plugin()` 已经把应用规格、导航和任务组合好了。构建器把“领取常规签到”插到“每日签到”前。配置列表可以重新排列这两个业务步骤。
5. [flow_plan.py](../hym/runtime/flow_plan.py) 应用显式列表和重试覆盖。[WorkflowDefinition.for_scope](../hym/runtime/workflow.py) 从结果里保留准备、指定范围和清理步骤。若两种签到都在配置里，`check_in` 会选择两种。若都被删掉，则报告该范围不可执行。
6. `WorkflowExecutor.run_next` 一次推进一个步骤。步骤内部可以观察很多帧、导航多次或只查一次状态。完成后推进游标，运行器在安全点处理暂停、停止和切换。
7. 正常结束时，工作流生成结果，应用层发出结束事件，[cycle_summary.py](../hym/runtime/cycle_summary.py) 汇总计数。轮末由 [cycle_support.py](../hym/runtime/cycle_support.py) 尝试停止应用、检查音量、锁屏。远程停止走取消路径并返回桌面，断连耗尽走失败路径。不要把所有终止状态都理解为已锁屏。

## 2. 读源码时分清六种对象

| 对象 | 存什么 | 不宜放进去的东西 |
| --- | --- | --- |
| [AppSpec](../hym/apps/specs.py) | 应用身份、页面、签到阶段、内容、资产等声明 | 正在执行的第几步和当前截图 |
| [DailyTaskSet](../hym/apps/daily.py) | 本 App 选择的处理器，例如哪个函数做余额采集 | 设备连接、跨 App 调度 |
| [StepDefinition](../hym/runtime/workflow.py) | 步骤 ID、处理器、范围、恢复函数、尝试次数 | 本次执行已经尝试几次 |
| WorkflowDefinition | 一次构建得出的有序步骤 | 待确认的业务提交 |
| WorkflowExecution 与 AppJob | 当前进度、结果列表、暂停和完成状态 | 跨进程可用的领取授权 |
| [AppContext](../hym/runtime/context.py) | 当前设备和应用、配置选项、操作、状态、事件、预算 | 针对某个 App 的特殊点击分支 |

排查问题时先确认“任务有没有被排进去”，再看“处理器看到了什么”。如果预览里已经没有这一步，调大 OCR 超时无济于事。如果步骤已经执行但回执未确认，调整排序也无法证明到账。

## 3. 变化应该停在哪一层

| 变化类型 | 当下复用的公共机制 | App 仍然决定什么 |
| --- | --- | --- |
| 文案或位置变化 | [region_text_target](../hym/apps/targets.py) 同时构造 UI 和 OCR 定位策略 | 区域、文字、精度、匹配方式及日志名 |
| 任务前后多出一个步骤 | [StepInsertion](../hym/apps/daily.py) 在默认步骤前后插入 | 处理器、定位步骤、任务范围与遇错策略 |
| 不同 App 都有计时红包 | [TimedRewardTask](../hym/runtime/rewards/direct.py) 导航、点击、返回、有限循环 | 哪个区域可信、如何恢复任务页、允许多少次 |
| 一天只能提交一次 | [submit_daily_once](../hym/runtime/rewards/direct.py) 检查状态并先落盘后输入 | 动作 ID、什么算回执、什么时候只能复核 |
| 音频结束要停止后台播放 | [stop_audio_step](../hym/runtime/audio.py) 生成清理步骤 | 哪个 App 启用、怎样开始和恢复播放 |
| 设备返回不同格式的页面 | [android_observation.py](../hym/adapters/android_observation.py) 解析 Activity、Poco 树、系统 XML 树 | 哪些节点和页面组合才具有业务含义 |

两个 App 都显示“立即领取”，只能说明文案相同。若一个点完可以返回，另一个必须先读回执再点“开心收下”，就不能复用整个领取任务。可以只复用目标构造或提交保护。具体判断方法见[适配手册](hym-maintenance.md)。

## 4. 为什么会同时有成功和待确认

框架中有三种独立状态。

- **执行状态**由 `StepOutcome.status` 表达，描述处理器是否完成约定动作。步骤结果里保留耗时和其他输出。
- **业务结果**通过 `reward_state`、`collection_state` 和证据表达。直接点击任务可以成功完成输入，同时没有到账证据。主签到还会在 `DailyWorkflowBuilder._run_check_in` 再核对当天的确认记录。
- **每日动作记录**由 [DailyActionRecords](../hym/runtime/action_records.py) 持久化，决定后续运行是否还能提交。普通步骤重试不能自动清除这条记录。

以百度聚财基础金币为例，先检查面板身份，再把已定位按钮交给提交保护。只有原面板消失、同包页面出现独立回执，App 的任务才记录确认。提交后没有结果时保留待确认或不确定状态。

```mermaid
stateDiagram-v2
    [*] --> not_started
    not_started --> pending_confirmation : 提交前写入成功
    pending_confirmation --> confirmed : 核对到可信回执
    pending_confirmation --> uncertain : 输入失败或结果不清
    uncertain --> confirmed : 后续复核成功
```

这是普通单次动作的简图。写入失败会在输入前中止。若写入后进程退出，下一次会看到待确认。部分签到有单独的反证和有限补交策略，详见 [check_in_state.py](../hym/runtime/check_in_state.py)。该能力没有自动扩展到所有奖励。

## 5. 故障如何被限制

| 故障 | 框架的处理范围 | 需要留意的例外 |
| --- | --- | --- |
| 一个插件运行时构建失败 | 记录 `app.prepare.failed`，继续规划其余 App | 启动前的整体配置错误仍可能令整次启动失败 |
| 一次导航遇到遮挡 | 导航策略在同一截止时间内判断弹窗和恢复 | 已发出的设备调用无法保证瞬间中断 |
| 检测到风险或触发运行硬限制 | 跳过该 App 剩余业务，继续必要清理 | `on_failure: continue` 无法覆盖，清理成功也不抹掉原始失败 |
| 普通步骤失败 | 按尝试次数、恢复函数、必需性和继续策略决定后续步骤 | 已提交的业务仍须核对检查点 |
| 暂停期间收到停止 | 取消本轮，后续命令轮次不再连接 | 只有到达安全点或控制轮询点才能响应 |
| 设备连接重试耗尽 | 终止本轮并保留已返回的步骤和此前问题数 | 无法据此确认设备已经停止应用或锁屏 |
| 进程重启 | 重新识别页面并读取每日记录 | 内存切片不能从磁盘游标直接重放 |

## 6. 六个维度的复评

2026 年 12 月 21 日复评建议保留现有分层，下一阶段优先积累真实页面样本。下面的分数是基于源码、修改范围与离线测试的工程判断，每项满分 10 分，等权平均从 **8.4** 调整为 **8.9**。真机成功率需要按设备和 App 版本另行采样。

| 维度 | 前次 | 本次 | 判断依据 | 仍需关注 |
| --- | ---: | ---: | --- | --- |
| 简洁 | 8.0 | 8.6 | 抖音、快手按职责分文件，单次提交和奖励返回值有统一入口 | 简单 App 保留单文件，避免增加查找成本 |
| 干净 | 8.5 | 8.8 | 输入已发出、业务已确认和持久化状态分别表达 | 部分结果仍通过字符串键传递 |
| 灵活 | 9.0 | 9.2 | 保留步骤插入、配置排序与任务替换，喜番直接领取可独立恢复页面 | 步骤 ID 仍同时用于配置引用和中文显示 |
| 稳健 | 8.0 | 8.8 | 覆盖延迟到账、重复输入、断连、风险写入失败和设备锁冲突 | 补写前退出进程会丢失尚在内存的风险记录 |
| 职责分离 | 8.5 | 9.2 | 公共层检查输入限额和提交资格，App 判断页面及回执归属 | 导航仍需协调页面识别、恢复和弹窗 |
| 长期维护 | 8.5 | 9.0 | 规格与预览可比对，关键失败路径有回归，已有局部实图回放 | 还缺部分版本的完整页面及悟空累计金币真机回执 |

后续用具体改版检验这些判断。只换按钮文案时，应能仅改对应目标与样本。若还要修改运行器或设备适配器，重新检查依赖方向。多个 App 的流程、确认和失败恢复都一致时，再评估提取公共任务。可按[本次决策记录](architecture-decisions-2026-12-21.md)逐项复核。

## 7. 验收范围

前次离线验收对比了 15 个奖励 App 的 630 个可枚举目标。本次另在拆分前后对比抖音、快手的完整序列化规格和全量流程预览，均一致。这个对比用于检查文件移动，不覆盖方法内动态构造的目标。回执、重试和停止行为分别用模拟与局部实图回放验证，详见[复评记录](architecture-decisions-2026-12-21.md)。

详细的状态、证据和导航约束见[架构参考](architecture.md)，实际改动可从[适配手册](hym-maintenance.md)开始。
