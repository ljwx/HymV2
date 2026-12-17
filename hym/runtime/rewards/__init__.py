"""共享奖励任务，用于 App 工作流组合。"""
from hym.runtime.rewards.balance import BalanceTask
from hym.runtime.rewards.check_in import CheckInTask
from hym.runtime.rewards.direct import TimedRewardTask
from hym.runtime.rewards.opportunities import AdRewardTask, DurationRewardTask
from hym.runtime.rewards.withdrawal import WithdrawalTask

__all__ = ("AdRewardTask", "BalanceTask", "CheckInTask", "DurationRewardTask", "TimedRewardTask", "WithdrawalTask")
