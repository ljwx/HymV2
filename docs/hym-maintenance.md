# App 改版与公共操作复用手册

先记录改版前后的页面和预期结果，再选改动范围。最有效的抽象往往只覆盖两个流程中完全相同的一小段。

## 1. 从现象定位改动

| 观察到的变化 | 先改哪里 | 最小验证 |
| --- | --- | --- |
| 任务太慢，暂时不想运行 | [app-flows.json](../config/app-flows.json) | 预览对应设备的步骤与预算 |
| 同一按钮换了文案、ID 或位置 | App 的目标和定位策略 | 新旧截图或节点都能命中，附近相似按钮不会命中 |
| 首页新增弹层 | 对应页面的 PopupDismissSpec | 出现时能关闭，没有时不多点，签到回执不会被关掉 |
| 点击后多出一层确认面板 | 该 App 的签到阶段或任务处理器 | 从中间页面进入也能识别，缺回执不记成功 |
| 新增业务步骤 | 插件组装和显式流程配置 | 默认和配置两条路径各构建一次，检查范围和顺序 |
| 一组 App 的页面行为相同 | 先看已有任务，必要时抽一个共享组件 | 至少覆盖不同 App 的不同输入，以及相同的失败路径 |
| 多个 App 同时拿不到树 | 会话、观察请求和设备适配器 | 检查超时、前台包名、树来源和设备日志 |

[抖音](../hym/apps/app_specs/douyin/__init__.py)和[快手](../hym/apps/app_specs/kuaishou/__init__.py)的包入口只负责组装。页面和弹窗分别看 `pages.py`、`popups.py`，签到和其他奖励分别看 `check_in.py`、`rewards.py`。余额与提现看 `account.py`，广告和内容看 `ads.py`、`content.py`。较小的 App 沿用单文件。

## 2. 案例一，改按钮位置

假设悟空浏览器的计时红包整体下移。先看 [wukong_browser.py](../hym/apps/app_specs/wukong_browser.py) 的 `create_plugin()`。以下是现有目标声明的写法。

```python
from hym.apps.targets import region_text_target
from hym.core.models import Rect

pending = region_text_target(
    "悟空浏览器已达标计时红包", "待领取", Rect(0.03, 0.68, 0.70, 0.81),
    strategy="计时红包待领取", confidence=0.45,
)
```

矩形按左、上、右、下排列，取值为屏幕宽高的比例。若新截图中左右边界没变，上下边界落在高度的 72% 和 85%，把矩形改成 `Rect(0.03, 0.72, 0.70, 0.85)` 即可。这个数值仅演示换算，使用前需要核对目标机的实际页面。

构造器同时生成“计时红包待领取文本”和“计时红包待领取OCR”，两者使用同一搜索区域。默认精确匹配，也支持 `contains` 与 `regex`。策略名会进入诊断日志，给已有目标改位置时尽量保留原名。

[今日头条](../hym/apps/app_specs/toutiao_lite.py) 的时长红包也使用同一任务，但 UI 文本要求精确，OCR 允许包含。它仍用 `target(..., text_locator(...), ocr_locator(...))` 分别声明，避免改变现有规则。一个目标内的多种定位策略是备选关系。需要标题与按钮同时可见时，分别创建目标并用同一帧检查。

如果一行文字单独出现很常见，只有与另一行同时出现才可信，可用 `ocr_locator(..., required_text=ocr_locator(...))`。例如[百度畅听版](../hym/apps/app_specs/baidu_audio.py)的短剧海报要求右下角有“第 N 集”，左下角有“共 M 集”或“全 M 集”。两处各自满足区域和置信度才算命中，返回位置取自主定位策略。

画布弹窗可能连标题都不在控件树中。对这类启动弹窗，在 `PopupDismissSpec` 同时配置标题、关闭按钮和 `visual_on_launch=True`。普通启动规则都未命中时才为同一应用补图，只有关闭按钮而缺少标题时不会点击。复测时要覆盖切换到其他应用的情况。

## 3. 案例二，复用计时红包任务

头条和悟空的稳定流程都是恢复任务页、找已达标入口、点击、返回、重新识别。对应的公共代码在 [direct.py](../hym/runtime/rewards/direct.py)。

```python
from hym.runtime.rewards import TimedRewardTask

def make_timer_task(task_page, pending):
    return TimedRewardTask(
        task_page=task_page,
        pending=pending,
        limit=4,
        label="计时红包",
    )
```

`task_page` 是接收 AppContext 并返回是否进入任务页的函数。头条限制 2 次，悟空限制 4 次。第一次找不到入口就跳过。首次导航失败返回失败，提交一部分之后恢复失败返回部分完成。仅输入成功的次数不会产生已确认奖励事件。

**复用前要检查两个前提**。点击后确实需要返回一层，且下一次重新导航能重新判断还有没有可领取的档位。若旧按钮会长时间停留、动作一天只能提交一次、或必须看到回执后才能离开，就不能直接使用该循环。

- [番茄畅听](../hym/apps/app_specs/fanqie_audio.py) 顺序尝试两个不同入口，复用一次点击及返回。
- [喜番](../hym/apps/app_specs/xifan_theater.py) 每次领取前确认福利中心。页面未就绪时先等待并尝试恢复，恢复失败就停止点击。这样单独执行或改变顺序时也能复用 `tap_and_return`。
- [快手](../hym/apps/app_specs/kuaishou/rewards.py) 要核对任务完成奖励回执，并有本轮防重规则，继续由专用任务处理。

## 4. 案例三，在已有步骤前后加业务

在插件的 `create_daily_plugin(..., insertions=...)` 中传入插入项。下面的函数演示把已有的登录检查安排在启动弹窗处理之后，实际应用见[百度畅听版](../hym/apps/app_specs/baidu_audio.py)。

```python
from hym.apps.daily import StepInsertion
from hym.core.control import TaskScope
from hym.runtime.workflow import StepDefinition

def login_after_launch(check_login):
    return StepInsertion(
        "处理启动弹窗",
        StepDefinition(
            "检查登录状态", "检查登录状态", check_login,
            required=True, continue_on_failure=False,
            capture_on_failure=False, allow_interruption_after=False,
            task_scope=TaskScope.SETUP,
        ),
        after=True,
    )
```

定位步骤必须在默认流程中稳定存在。同一位置有多个插入项时，按声明顺序执行。不能引用另一个刚插入的步骤，缺失和重复会在构建时报告。不要锚定一个可能因概率而消失的可选步骤。

| 需求 | 选择 |
| --- | --- |
| 内容开始前先处理已达标奖励 | `ready_steps` |
| 增加一般的业务步骤 | `extra_steps` |
| 默认流程中必须紧靠某个已有步骤 | `StepInsertion`。抖音在每日签到前插入常规签到，百度极速版在余额前插入聚财领取 |
| 完成后关闭音频 App | `cleanup_steps` 配合 `stop_audio_step`，在插件构造时创建一次 |
| 整个流程都不符合每日工作流结构 | 通过 `create_custom_plugin` 提供专用构建器 |

有显式 `steps` 时，普通业务步骤还要加入配置；否则只出现在可选列表里。准备和清理步骤由框架保留。标为 SETUP 的检查应安排在准备阶段。配置会把所有 SETUP 放在业务之前，不能依赖一个插在业务中间的 SETUP 保持原位置。

## 5. 案例四，给单次提交加保护

抖音常规签到、百度聚财任务和百度内容红包的共同点是一次输入前必须先存状态。它们各自的页面和回执不同。

1. 给动作分配稳定的 ID。一个动作一天只能发一次就用一个键，多个独立档位分别使用不同键。不要把会横向滚动的屏幕位置直接当成业务身份。
2. 检查 `context.daily_action_status(action_id)`。已确认时直接返回已有结果，待确认或不确定时只做复核。
3. 在正确包名、正确面板里定位按钮，拿到 `ResolvedTarget`，传给 `submit_daily_once(context, action_id, button)`。它会再次检查资格，通过点击额度检查后写 PENDING_CONFIRMATION，再发输入。持久化异常向上抛出，输入失败则记录 UNCERTAIN。
4. 返回 True 后仍需在 App 内检查独立回执。只有核对成功才写 CONFIRMED 并记录证据。超时保留状态，禁止把重试做成重复点击。
5. 若 App 明确支持反证补交，应使用签到状态机已有的校验和限次规则。普通单次提交没有补交功能。

参考 [抖音签到](../hym/apps/app_specs/douyin/check_in.py) 的 `DouyinRegularCheckInTask`、[baidu_lite.py](../hym/apps/app_specs/baidu_lite.py) 的 `BaiduCoinPoolRewardTask` 和 [baidu_common.py](../hym/apps/app_specs/baidu_common.py) 的 `BaiduContentRewardTask`。

仅承诺发送输入的步骤用 `StepOutcome.submitted(...)`，汇总保留 `reward_state=unconfirmed`。必须确认到账的任务缺少凭据时用 `StepOutcome.unconfirmed(...)`，取得独立回执后用 `StepOutcome.confirmed(..., evidence_target_id=...)`。这些返回值不代写每日账本。

广告入口先解析为 `ResolvedTarget` 再传给 [run_optional_ad](../hym/runtime/reward_policy.py)。可退出提示放在 `exit_ready_markers`，独立完成凭据放在 `completion_markers`。只见“应用权限”时应能按时退出，且结果仍为部分完成。对照用例见 [test_ads.py](../tests/test_ads.py)。

### 签到入口离屏或提交按钮移动时怎么处理

先在该 App 的 `CheckInSpec.stages` 中按优先级排列阶段。公共状态机会先查弹窗和完成凭据，随后按顺序选择第一个满足条件的阶段。以抖音钱包为例，滚动后“返回顶部”和“天天领金币”能同时出现，所以打开钱包必须排在回顶前面。

- 入口在屏外时，给非提交阶段设置 `swipe=SwipeGesture(...)` 和 `commit_action=False`。用 `state_markers` 确认页面，用 `action_targets` 确认当前列表位置。两者同帧匹配才滑动，匹配到的锚点不会被点击。滑动后重新观察，不能把滑动记为已签到。
- 面板加载后按钮会移动时，给提交阶段设置 `recheck_before_submit=True`。写入待确认记录前，必须在同一 Activity 中用不同观察重新核对原阶段。按钮移位就用新位置，出现回执就按回执处理，按钮消失或切到其他应用就停止本次提交。避免给这类按钮设置坐标兜底，否则无法通过复核判断它是否消失。
- 测试至少覆盖入口和回顶同屏、滑动后页面不动、按钮移动或消失、复核时已有回执。排查时对照 `reward.check_in.stage.matched` 和 `action.checkpoint.changed`，前者表示识别到阶段，只有后者能说明账本是否记下提交。

用[抖音回放测试](../tests/test_douyin_wallet_evidence.py)检查页面身份和到账。样本只包含真实回执裁片和已有 OCR 标题记录，不能代替完整页面实测。换样本时同时补一个应拒绝的相似页面，核对输入次数、账本和回执来源。

## 6. 只替换一个 App 的一种任务

某个 App 的余额页改成了独立入口，可以保留其他默认任务，替换单个处理器。

```python
from dataclasses import replace
from hym.apps.plugin import create_daily_plugin, create_daily_task_set
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import BalanceTask

def plugin_with_balance_page(spec, go_balance_page):
    navigation = NavigationController(spec)
    tasks = create_daily_task_set(spec, navigation=navigation)
    tasks = replace(tasks, balance=BalanceTask(spec, go_balance_page).run)
    return create_daily_plugin(spec, navigation=navigation, tasks=tasks)
```

此例要求规格中已有余额采集定义，`go_balance_page` 负责进入正确页面。如果只有识别区域变化，直接修改余额规格即可。给已有插件做修改时还要保留原有导航、清理和额外步骤。

## 7. 新增 App 和验收

新增普通 App 时先在 [app_specs](../hym/apps/app_specs/) 定义身份、页面标记和业务规格，提供 `create_plugin()`。把工厂加入 [create_default_registry](../hym/apps/registry.py)，新增设备的 App 项与流程配置。跨 App 的目标 ID 要唯一。首次验证可以先保持停用，用预览核对步骤。

```bash
.venv/bin/python -m hym --check-config
.venv/bin/python -m hym --show-flows --app douyin
.venv/bin/python -m pytest -q tests/test_shared_operations.py tests/test_app_flows.py
.venv/bin/python -m pytest -q tests
```

测试至少覆盖目标存在、入口缺失、页面被遮挡、输入失败、回执延迟和再次执行。涉及公共组件时，找一个使用不同入口或不同确认规则的 App 一起回归。可参考[共性操作测试](../tests/test_shared_operations.py)。

需要补充真实页面证据时，使用[手动流程记录](usage.md#记录新流程)。先记录初始页面，手动操作一步后输入说明，最后输入 `:done`。检查截图和页面树中的个人信息，避免把未处理的现场材料提交到仓库。
