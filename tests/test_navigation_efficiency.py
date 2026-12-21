import unittest
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hym.apps.app_specs.baidu_lite import (
    BaiduLiteNavigationController,
    baidu_lite_spec,
    create_plugin as create_baidu_lite_plugin,
)
from hym.apps.app_specs.fanqie_audio import FanqieAudioPlayback, fanqie_audio_spec
from hym.apps.app_specs.qutoutiao import QutoutiaoTaskPageNavigator
from hym.apps.app_specs.ximalaya import XimalayaPlayback
from hym.apps.catalog import douyin_spec, kuaishou_spec, qutoutiao_spec, ximalaya_spec
from hym.core.models import ActivityInfo, ImageFrame, Observation, Point, Rect, SystemKey, UiNode, UiTreeSource, WorkflowStatus
from hym.core.pages import PageMatchResult, PageMatchStatus
from hym.core.targets import LocatorKind, ResolveResult, ResolveStatus, ResolvedTarget
from hym.runtime.interruption import InterruptionKind, InterruptionRequest, WorkflowYield
from hym.runtime.audio import DefaultAudioPlayback
from hym.runtime.navigation import NavigationController
from hym.runtime.video import VideoContentTask
from hym.locators.hybrid import HybridLocator
from hym.testing import DeterministicRandom


def _found(target, observation):
    return ResolveResult(
        ResolveStatus.FOUND,
        ResolvedTarget(
            target.target_id,
            "测试定位",
            Point(0.5, 0.5),
            1.0,
            observation.observation_id,
        ),
    )


class StubActions:
    def __init__(self, pages, packages=None, activities=None, visual_match=None):
        self.pages = list(pages)
        self.packages = list(packages or [])
        self.activities = list(activities or [])
        self.visual_match = visual_match
        self.current = set()
        self.observation_count = 0
        self.tapped = []
        self.pressed = []
        self.swipe_count = 0
        self.resolve_many_calls = []

    def observe(self, *, include_ui_tree, include_screenshot, ui_tree_source=None):
        self.current = self.pages.pop(0)
        self.observation_count += 1
        package = self.packages.pop(0) if self.packages else "com.kuaishou.nebula"
        activity = self.activities.pop(0) if self.activities else "HomeActivity"
        return Observation(
            "device-1",
            ActivityInfo(package, activity),
            observation_id=f"observation-{self.observation_count}",
        )

    def observe_for(self, targets, *, include_screenshot):
        return self.observe(include_ui_tree=True, include_screenshot=include_screenshot)

    def with_screenshot(self, observation):
        return self.observe(include_ui_tree=False, include_screenshot=True)

    def wait_until(self, targets, predicate, *, timeout):
        return predicate(self.observe_for(targets, include_screenshot=False))

    def match_page(self, page, *, observation=None, extra_targets=(), visual_fallback=True):
        observation = observation or self.observe(include_ui_tree=True, include_screenshot=False)
        forbidden = tuple(
            target.target_id for target in page.forbidden_markers if target.target_id in self.current
        )
        matched = tuple(target.target_id for target in page.markers if target.target_id in self.current)
        status = (
            PageMatchStatus.MATCHED
            if not forbidden
            and observation.activity.package_name == page.package_name
            and len(matched) >= page.minimum_markers
            else PageMatchStatus.NOT_MATCHED
        )
        message = ""
        if observation.activity.package_name != page.package_name:
            message = f"前台包名不符: {observation.activity.package_name}"
        elif page.activity_patterns and not any(
            re.search(pattern, observation.activity.activity_name or "")
            for pattern in page.activity_patterns
        ):
            message = f"Activity 不符: {observation.activity.activity_name}"
        return PageMatchResult(
            page.page_id,
            status,
            observation,
            matched_markers=matched,
            forbidden_markers=forbidden,
            message=message,
        )

    def resolve_in(self, target, observation):
        if target.target_id == "快手任务内容已加载" and "快手任务页标记" in self.current:
            return _found(target, observation)
        if target.target_id in self.current:
            return _found(target, observation)
        return ResolveResult(ResolveStatus.NOT_FOUND)

    def tap_resolved(self, target):
        self.tapped.append(target.target_id)
        return True

    def tap_target(self, target, timeout=2.0):
        observation = self.observe(include_ui_tree=True, include_screenshot=False)
        result = self.resolve_in(target, observation)
        if not result.found or result.target is None:
            return False
        return self.tap_resolved(result.target)

    def press(self, key):
        self.pressed.append(key)
        return True

    def swipe_up(self):
        self.swipe_count += 1
        return True

    def needs_screenshot(self, targets):
        return self.visual_match is not None and any(
            target.target_id == self.visual_match for target in targets
        )

    def resolve_many(self, *args, **kwargs):
        if self.visual_match is None:
            raise AssertionError("没有视觉目标时不应重复解析 UI")
        self.resolve_many_calls.append(kwargs)
        target = next(item for item in args[0] if item.target_id == self.visual_match)
        observation = Observation(
            "device-1",
            ActivityInfo("com.kuaishou.nebula", "HomeActivity"),
        )
        return target, _found(target, observation)


class StubTiming:
    def __init__(self):
        self.operation_delays = 0
        self.waits = []
        self.elapsed = 0.0
        self.started = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.clock = SimpleNamespace(sleep=self._sleep, now=self._now)

    def _sleep(self, seconds):
        self.elapsed += seconds

    def _now(self):
        return self.started + timedelta(seconds=self.elapsed)

    def operation_delay(self, *args):
        self.operation_delays += 1

    def baseline_seconds(self, seconds, *, reward_wait=False):
        return seconds

    def wait(self, seconds):
        self.waits.append(seconds)

    def range_seconds(
        self,
        start,
        end,
        *,
        center=None,
        stddev=None,
        reward_wait=False,
    ):
        return start


class StubRandom:
    def randint(self, start, end):
        return start

    def random(self):
        return 1.0


def _context(actions):
    session = SimpleNamespace(starts=[])
    session.start_app = lambda app: session.starts.append(app.package_name)
    session.media_playback_state = lambda package_name: None
    runtime_progress = {}
    events = []
    context = SimpleNamespace(
        actions=actions,
        session=session,
        timing=StubTiming(),
        random=StubRandom(),
        option=lambda key, default: 1 if key in {"content_count_min", "content_count_max"} else default,
        emit=lambda *args, **kwargs: events.append((args, kwargs)),
        events=events,
    )
    context.step_progress = lambda step_id: runtime_progress.setdefault(step_id, {})
    context.clear_step_progress = lambda step_id: runtime_progress.pop(step_id, None)
    context.reach_safe_point = lambda checkpoint, **data: None
    context.sample_count = lambda prefix, minimum, maximum, **kwargs: int(
        context.option(f"{prefix}_min", minimum)
    )
    context.sample_seconds = lambda prefix, minimum, maximum, **kwargs: context.timing.range_seconds(
        float(context.option(f"{prefix}_min", minimum)),
        float(context.option(f"{prefix}_max", maximum)),
    )

    def wait_for_page(default_seconds=None):
        seconds = context.option("page_wait_seconds", default_seconds)
        if seconds is None:
            context.timing.operation_delay()
        else:
            context.timing.wait(float(seconds))

    context.wait_for_page = wait_for_page
    return context


class NavigationEfficiencyTest(unittest.TestCase):
    def setUp(self):
        self.spec = kuaishou_spec()
        self.navigation = NavigationController(self.spec)
        self.video = VideoContentTask(self.spec.identity, self.spec.video, self.navigation)

    def test_task_page_lost_during_settling_uses_latest_page_before_reentry(self):
        page = self.spec.navigation.task_page
        observation = Observation("device-1", ActivityInfo(self.spec.identity.package_name, "HomeActivity"))
        matched = PageMatchResult(page.page_id, PageMatchStatus.MATCHED, observation)
        loading = PageMatchResult(page.page_id, PageMatchStatus.NOT_READY, observation)
        for still_on_task in (False, True):
            with self.subTest(still_on_task=still_on_task):
                actions = Mock()
                actions.match_page.side_effect = [matched, PageMatchResult(
                    page.page_id,
                    PageMatchStatus.MATCHED if still_on_task else PageMatchStatus.NOT_MATCHED,
                    observation,
                )]
                actions.tap_target.return_value = True
                context = _context(actions)
                with patch.object(NavigationController, "_dismiss_then_match_task_page",
                                  side_effect=[loading, matched]) as settle, \
                     patch.object(NavigationController, "go_home", return_value=True) as home:
                    result = self.navigation.navigate_task_page(context)
                self.assertEqual(not still_on_task, bool(result))
                self.assertEqual(0 if still_on_task else 1, home.call_count)
                self.assertEqual(0 if still_on_task else 1, actions.tap_target.call_count)
                self.assertEqual(1 if still_on_task else 2, settle.call_count)
                actions.press.assert_not_called()

    def test_home_and_tab_use_one_observation(self):
        actions = StubActions(
            [{self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id}]
        )

        self.assertTrue(self.navigation.go_home(_context(actions), select_tab=True))

        self.assertEqual(1, actions.observation_count)
        self.assertEqual([self.spec.navigation.home_tab.target_id], actions.tapped)
        self.assertEqual([], actions.pressed)

    def test_launch_visual_popup_requires_marker_and_foreground_app(self):
        spec = douyin_spec()
        package = spec.identity.package_name
        close = "抖音拒绝无声进入设置"
        popup = {"抖音无声进入提示", close}
        for seen, foreground, expected in (
            (popup, package, [close]), ({close}, package, []), (popup, "other.app", []),
        ):
            with self.subTest(seen=seen, foreground=foreground):
                actions = StubActions([set(), seen, set(), set()],
                                      packages=[package, foreground, package, package])
                count = NavigationController(spec).dismiss_launch(_context(actions))
                self.assertEqual(expected, actions.tapped)
                self.assertEqual(len(expected), count)

    def test_launch_rejects_foreign_initial_frame_even_with_app_and_permission_labels(self):
        for package in ("other.app", "", "com.android.launcher3"):
            with self.subTest(package=package):
                actions = StubActions(
                    [{"快手启动关闭", "读取已安装应用提示", "拒绝非必要权限"}, set()],
                    packages=[package],
                )
                self.assertEqual(0, self.navigation.dismiss_launch(_context(actions)))
                self.assertEqual([], actions.tapped)

    def test_launch_system_permission_cannot_use_a_different_activity_or_app(self):
        system = "com.android.permissioncontroller"
        for package in (system, "other.app"):
            with self.subTest(package=package):
                actions = StubActions(
                    [set(), {"拒绝非必要权限"}, set()],
                    packages=[system, package], activities=["GrantPermissionsActivity", "OtherActivity"],
                )
                self.assertEqual(0, self.navigation.dismiss_launch(_context(actions)))
                self.assertEqual([], actions.tapped)

    def test_launch_launcher_accepts_only_shortcut_cancel(self):
        actions = StubActions(
            [{"添加主屏幕提示", "取消添加主屏幕", "快手启动关闭"}, set()],
            packages=["com.android.launcher3", self.spec.identity.package_name],
        )
        self.assertEqual(1, self.navigation.dismiss_launch(_context(actions)))
        self.assertEqual(["取消添加主屏幕"], actions.tapped)

    def test_launch_visual_evidence_stops_at_activity_change(self):
        spec = douyin_spec()
        actions = StubActions(
            [set(), {"抖音无声进入提示", "抖音拒绝无声进入设置"}, set(), set()],
            packages=[spec.identity.package_name] * 4,
            activities=["SplashActivity", "OtherActivity"],
        )
        self.assertEqual(0, NavigationController(spec).dismiss_launch(_context(actions)))
        self.assertEqual([], actions.tapped)

    def test_launch_denies_installed_apps_permission_from_same_observation(self):
        actions = StubActions(
            [
                {"读取已安装应用提示", "拒绝非必要权限"},
                set(),
            ]
        )

        closed = self.navigation.dismiss_launch(_context(actions))

        self.assertEqual(1, closed)
        self.assertEqual(["拒绝非必要权限"], actions.tapped)
        self.assertEqual(2, actions.observation_count)

    def test_system_permission_dialog_uses_native_tree_only_when_visible(self):
        actions = StubActions(
            [set(), {"拒绝非必要权限"}, set()],
            packages=[
                "com.android.permissioncontroller",
                "com.android.permissioncontroller",
                self.spec.identity.package_name,
            ],
        )

        closed = self.navigation.dismiss_launch(_context(actions))

        self.assertEqual(1, closed)
        self.assertEqual(["拒绝非必要权限"], actions.tapped)
        self.assertEqual(3, actions.observation_count)

    def test_douyin_does_not_reselect_home_tab_on_video_feed(self):
        spec = douyin_spec()
        actions = StubActions(
            [
                {
                    *(target.target_id for target in spec.navigation.home_page.markers),
                    spec.navigation.home_tab.target_id,
                }
            ],
            packages=[spec.identity.package_name],
            activities=["SplashActivity"],
        )

        self.assertTrue(NavigationController(spec).go_home(_context(actions), select_tab=True))

        self.assertEqual(1, actions.observation_count)
        self.assertEqual([], actions.tapped)
        self.assertEqual([], actions.pressed)

    def test_douyin_task_page_is_not_treated_as_home_or_video(self):
        spec = douyin_spec()
        package = spec.identity.package_name
        home = {
            *(target.target_id for target in spec.navigation.home_page.markers),
            spec.navigation.home_tab.target_id,
        }
        actions = StubActions(
            [
                {*home, spec.navigation.task_marker.target_id},
                home,
            ],
            packages=[package, package],
            activities=["SplashActivity", "SplashActivity"],
        )

        self.assertTrue(NavigationController(spec).go_home(_context(actions), select_tab=True))

        self.assertEqual([spec.navigation.home_tab.target_id], actions.tapped)
        self.assertEqual([], actions.pressed)

        video = VideoContentTask(spec.identity, spec.video, NavigationController(spec))
        actions = StubActions(
            [
                home,
                {spec.video.feed_marker.target_id, spec.navigation.task_marker.target_id},
                home,
                {spec.video.feed_marker.target_id},
            ],
            packages=[package, package, package, package],
            activities=["SplashActivity", "SplashActivity", "SplashActivity", "SplashActivity"],
        )
        context = _context(actions)
        base_option = context.option
        context.option = lambda key, default: (
            2 if key in {"content_count_min", "content_count_max"} else base_option(key, default)
        )

        outcome = video.run(context)

        self.assertEqual(WorkflowStatus.PARTIAL, outcome.status)
        self.assertEqual(1, outcome.outputs["viewed"])
        self.assertEqual(0, outcome.outputs["normal"])
        self.assertEqual(2, actions.swipe_count)

    def test_douyin_accepts_selected_home_tab_when_dynamic_video_feed_is_missing(self):
        spec = douyin_spec()
        actions = StubActions(
            [
                {spec.navigation.home_tab.target_id},
                {
                    *(target.target_id for target in spec.navigation.home_page.markers),
                    spec.navigation.home_tab.target_id,
                },
            ],
            packages=[spec.identity.package_name, spec.identity.package_name],
            activities=["SplashActivity", "SplashActivity"],
        )

        self.assertTrue(NavigationController(spec).go_home(_context(actions), select_tab=True))

        self.assertEqual(2, actions.observation_count)
        self.assertEqual([spec.navigation.home_tab.target_id], actions.tapped)
        self.assertEqual([], actions.pressed)

    def test_douyin_update_overlay_blocks_home_until_dismissed(self):
        spec = douyin_spec()
        popup = spec.navigation.home_intercepts[0]
        home = {item.target_id for item in spec.navigation.home_page.markers}
        actions = StubActions(
            [home | {popup.marker.target_id, popup.close_target.target_id}, home],
            packages=[spec.identity.package_name] * 2,
            activities=["SplashActivity"] * 2,
        )

        self.assertTrue(NavigationController(spec).go_home(_context(actions)))

        self.assertEqual([popup.close_target.target_id], actions.tapped)
        self.assertEqual(2, actions.observation_count)
        self.assertEqual([], actions.pressed)

    def test_failed_home_tree_uses_one_visual_observation_before_any_back_press(self):
        spec = douyin_spec()
        marker = spec.navigation.home_page.markers[0]

        class FailedHomeTreeActions(StubActions):
            def match_page(self, page, *, observation=None, **kwargs):
                if observation is None:
                    return PageMatchResult(page.page_id, PageMatchStatus.OBSERVATION_FAILED)
                return super().match_page(page, observation=observation, **kwargs)

            def observe(self, **kwargs):
                self.requests.append(kwargs)
                observation = super().observe(**kwargs)
                return replace(observation, screenshot=ImageFrame(1, 1, b"\x00\x00\x00"))

        actions = FailedHomeTreeActions(
            [{item.target_id for item in spec.navigation.home_page.markers}],
            packages=[spec.identity.package_name], activities=["SplashActivity"],
            visual_match=marker.target_id,
        )
        actions.requests = []

        self.assertTrue(NavigationController(spec).go_home(_context(actions)))
        self.assertEqual(1, actions.observation_count)
        self.assertTrue(actions.requests[0]["include_screenshot"])
        self.assertFalse(actions.requests[0]["include_ui_tree"])
        self.assertEqual([], actions.pressed)

    def test_douyin_detail_viewpager_without_bottom_bar_recovers_before_task_navigation(self):
        spec = douyin_spec()
        actions = StubActions(
            [
                {spec.navigation.home_marker.target_id},
                {spec.navigation.home_marker.target_id, spec.navigation.home_tab.target_id},
            ],
            packages=[spec.identity.package_name] * 2,
            activities=["SplashActivity"] * 2,
        )

        self.assertTrue(NavigationController(spec).go_home(_context(actions)))

        self.assertEqual([SystemKey.BACK], actions.pressed)
        self.assertEqual([], actions.tapped)

    def test_douyin_task_page_matches_webview_descriptions_without_ocr(self):
        spec = douyin_spec()
        locator = HybridLocator(DeterministicRandom())
        for description in (
            "金币收益",
            "现金收益",
            "今日签到立即领10金币，做任务最高领35921金币",
        ):
            with self.subTest(description=description):
                observation = Observation(
                    "device-1",
                    ActivityInfo(spec.identity.package_name, "SplashActivity"),
                    ui_nodes=(UiNode(
                        "task-label",
                        None,
                        description=description,
                        bounds=Rect(0.1, 0.18, 0.7, 0.25),
                    ),),
                )

                self.assertTrue(locator.resolve(spec.navigation.task_marker, observation).found)

    def test_douyin_wallet_entry_recognizes_daily_signin_task_description(self):
        spec = douyin_spec()
        stage = next(item for item in spec.check_in.stages if item.stage_id == "打开钱包签到页")
        observation = Observation(
            "device-1",
            ActivityInfo(spec.identity.package_name, "SplashActivity"),
            ui_nodes=(UiNode(
                "daily-signin-task", None,
                description="今日签到立即领10金币，做任务最高领35921金币",
                bounds=Rect(0.15, 0.68, 0.68, 0.73),
            ),),
        )

        locator = HybridLocator(DeterministicRandom())
        self.assertTrue(locator.resolve(stage.state_markers[0], observation).found)
        self.assertFalse(stage.commit_action)

    def test_kuaishou_cash_invite_overlay_is_dismissed_before_accepting_home(self):
        spec = kuaishou_spec()
        popup = next(
            item for item in spec.navigation.home_intercepts
            if item.marker is not None and item.marker.target_id == "快手限时邀请现金弹窗"
        )
        home = {item.target_id for item in spec.navigation.home_page.markers}
        actions = StubActions([home | {popup.marker.target_id, popup.close_target.target_id}, home])

        self.assertTrue(NavigationController(spec).go_home(_context(actions)))
        self.assertEqual([popup.close_target.target_id], actions.tapped)

        observation = Observation(
            "device-1",
            ActivityInfo(spec.identity.package_name, "HomeActivity"),
            ui_nodes=(UiNode(
                "invite-title", None, text="限时邀1位好友立得现金",
                bounds=Rect(0.2, 0.39, 0.8, 0.43),
            ),),
        )
        locator = HybridLocator(DeterministicRandom())
        self.assertTrue(locator.resolve(popup.marker, observation).found)
        close = locator.resolve(popup.close_target, observation)
        self.assertEqual(Point(0.91, 0.268), close.target.point)

    def test_video_dismisses_late_update_instead_of_counting_background_feed(self):
        spec = douyin_spec()
        popup = spec.navigation.home_intercepts[0]
        home = {item.target_id for item in spec.navigation.home_page.markers}
        actions = StubActions(
            [
                home,
                {spec.video.feed_marker.target_id, popup.marker.target_id, popup.close_target.target_id},
                {spec.video.feed_marker.target_id},
            ],
            packages=[spec.identity.package_name] * 3,
            activities=["SplashActivity"] * 3,
        )
        context = _context(actions)
        base_option = context.option
        context.option = lambda key, default: (
            2 if key in {"content_count_min", "content_count_max"} else base_option(key, default)
        )

        outcome = VideoContentTask(spec.identity, spec.video, NavigationController(spec)).run(context)

        self.assertEqual(1, outcome.outputs["viewed"])
        self.assertEqual([popup.close_target.target_id], actions.tapped)
        self.assertEqual(3, actions.observation_count)

    def test_bottom_bar_without_home_tab_is_recovered_with_back(self):
        actions = StubActions(
            [
                {self.spec.navigation.home_marker.target_id},
                {self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id},
            ]
        )

        self.assertTrue(self.navigation.go_home(_context(actions), select_tab=True))

        self.assertEqual(2, actions.observation_count)
        self.assertEqual([self.spec.navigation.home_tab.target_id], actions.tapped)
        self.assertEqual([SystemKey.BACK], actions.pressed)

    def test_popup_is_checked_only_after_home_is_missing(self):
        close_target = next(p.close_target for p in self.spec.navigation.home_intercepts
                            if p.close_target.target_id == "快手确认离开")
        actions = StubActions(
            [
                {close_target.target_id},
                {
                    self.spec.navigation.home_marker.target_id,
                    self.spec.navigation.home_tab.target_id,
                },
            ]
        )

        self.assertTrue(self.navigation.go_home(_context(actions)))

        self.assertEqual(2, actions.observation_count)
        self.assertEqual([close_target.target_id], actions.tapped)
        self.assertEqual([], actions.pressed)

    def test_product_card_above_home_is_closed_before_background_navigation(self):
        popup = next(p for p in self.spec.navigation.home_intercepts
                     if p.close_target.target_id == "快手关闭商品详情推广")
        home = {target.target_id for target in self.spec.navigation.home_page.markers}
        actions = StubActions([home | {popup.marker.target_id, popup.close_target.target_id}, home])

        self.assertTrue(self.navigation.go_home(_context(actions)))

        self.assertEqual([popup.close_target.target_id], actions.tapped)
        self.assertEqual(2, actions.observation_count)  # 关闭后必须取得新的无弹窗首页。
        self.assertEqual([], actions.pressed)

    def test_task_page_uses_visible_home_tab_before_back(self):
        actions = StubActions(
            [
                {self.spec.navigation.task_marker.target_id, self.spec.navigation.home_tab.target_id},
                {self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id},
            ]
        )

        self.assertTrue(self.navigation.go_home(_context(actions)))

        self.assertEqual(2, actions.observation_count)
        self.assertEqual([self.spec.navigation.home_tab.target_id], actions.tapped)
        self.assertEqual([], actions.pressed)

    def test_task_page_can_enter_without_selecting_content_tab(self):
        spec = baidu_lite_spec()
        observation = Observation(
            "device-1",
            ActivityInfo(spec.identity.package_name, "MainActivity"),
        )
        actions = SimpleNamespace(
            match_page=Mock(
                side_effect=(
                    PageMatchResult(
                        "baidu_lite.task",
                        PageMatchStatus.NOT_MATCHED,
                        observation,
                    ),
                    PageMatchResult(
                        "baidu_lite.task",
                        PageMatchStatus.MATCHED,
                        observation,
                    ),
                )
            ),
            tap_target=Mock(return_value=True),
            tap_first=Mock(return_value=None),
            resolve_in=Mock(return_value=ResolveResult(ResolveStatus.NOT_FOUND)),
            needs_screenshot=lambda targets: False,
        )
        context = _context(actions)
        navigation = NavigationController(spec)

        with patch.object(NavigationController, "go_home", return_value=True) as go_home:
            self.assertTrue(navigation.go_task_page(context))

        go_home.assert_called_once_with(context, select_tab=False)
        actions.tap_target.assert_called_once_with(spec.navigation.task_entry, timeout=2.0)

    def test_ready_task_page_does_not_pay_fixed_device_page_wait(self):
        spec = baidu_lite_spec()
        observation = Observation(
            "device-1",
            ActivityInfo(spec.identity.package_name, "MainActivity"),
        )
        actions = SimpleNamespace(
            match_page=Mock(
                side_effect=(
                    PageMatchResult("baidu_lite.task", PageMatchStatus.NOT_MATCHED, observation),
                    PageMatchResult("baidu_lite.task", PageMatchStatus.MATCHED, observation),
                )
            ),
            tap_target=Mock(return_value=True),
            tap_first=Mock(return_value=None),
            resolve_in=Mock(return_value=ResolveResult(ResolveStatus.NOT_FOUND)),
            needs_screenshot=lambda targets: False,
        )
        context = _context(actions)
        context.option = lambda key, default: 5.0 if key == "page_wait_seconds" else default

        with patch.object(NavigationController, "go_home", return_value=True):
            self.assertTrue(NavigationController(spec).go_task_page(context))

        self.assertEqual([], context.timing.waits)

    def test_task_page_rechecks_immediately_after_unknown_overlay_back(self):
        spec = baidu_lite_spec()
        package = spec.identity.package_name
        actions = StubActions(
            [
                set(),
                {spec.navigation.task_entry.target_id},
                set(),
                {spec.navigation.task_marker.target_id},
            ],
            packages=[package] * 4,
            activities=["MainActivity"] * 4,
        )
        context = _context(actions)
        context.option = lambda key, default: 0.0 if key == "page_ready_timeout_seconds" else default

        with patch.object(NavigationController, "go_home", return_value=True):
            self.assertTrue(NavigationController(spec).go_task_page(context))

        self.assertEqual([SystemKey.BACK], actions.pressed)
        self.assertEqual(4, actions.observation_count)
        self.assertTrue(
            any(event[0][0] == "navigation.page.recovered" for event in context.events)
        )

    def test_task_page_retries_entry_before_back_when_still_on_home(self):
        spec = baidu_lite_spec()
        package = spec.identity.package_name
        home = {spec.navigation.home_marker.target_id}
        actions = StubActions(
            [
                set(),
                {spec.navigation.task_entry.target_id},
                home,
                {spec.navigation.task_entry.target_id},
                {spec.navigation.task_marker.target_id},
            ],
            packages=[package] * 5,
            activities=["MainActivity"] * 5,
        )
        context = _context(actions)
        context.option = lambda key, default: 0.0 if key == "page_ready_timeout_seconds" else default

        with patch.object(NavigationController, "go_home", return_value=True) as go_home:
            self.assertTrue(NavigationController(spec).go_task_page(context))

        self.assertEqual(2, go_home.call_count)
        self.assertEqual([], actions.pressed)
        self.assertEqual(
            [spec.navigation.task_entry.target_id] * 2,
            actions.tapped,
        )

    def test_task_page_prefers_known_dismiss_target_over_back(self):
        base_spec = baidu_lite_spec()
        close_target = base_spec.navigation.home_tab
        spec = replace(
            base_spec,
            navigation=replace(
                base_spec.navigation,
                task_dismiss=(close_target,),
            ),
        )
        package = spec.identity.package_name
        actions = StubActions(
            [
                set(),
                {spec.navigation.task_entry.target_id},
                {close_target.target_id},
                {spec.navigation.task_marker.target_id},
            ],
            packages=[package] * 4,
            activities=["MainActivity"] * 4,
        )

        with patch.object(NavigationController, "go_home", return_value=True):
            self.assertTrue(NavigationController(spec).go_task_page(_context(actions)))

        self.assertEqual(
            [spec.navigation.task_entry.target_id, close_target.target_id],
            actions.tapped,
        )
        self.assertEqual([], actions.pressed)

    def test_task_page_unknown_recovery_stops_at_configured_back_limit(self):
        spec = baidu_lite_spec()
        package = spec.identity.package_name
        observation_count = spec.navigation.task_recovery_back_attempts + 3
        actions = StubActions(
            (
                set(),
                {spec.navigation.task_entry.target_id},
            )
            + (set(),) * (spec.navigation.task_recovery_back_attempts + 1),
            packages=[package] * observation_count,
            activities=["MainActivity"] * observation_count,
        )

        context = _context(actions)
        context.option = lambda key, default: 0.0 if key == "page_ready_timeout_seconds" else default
        with patch.object(NavigationController, "go_home", return_value=True):
            self.assertFalse(NavigationController(spec).go_task_page(context))

        self.assertEqual(
            [SystemKey.BACK] * spec.navigation.task_recovery_back_attempts,
            actions.pressed,
        )
        self.assertEqual(observation_count, actions.observation_count)

    def test_baidu_closes_continuous_watch_popup_after_entering_video(self):
        plugin = create_baidu_lite_plugin()
        navigation = plugin.workflow.navigation
        self.assertIsInstance(navigation, BaiduLiteNavigationController)
        popup = navigation.video_popups[0]
        actions = StubActions(
            [
                set(),  # 只读 Activity，提前识别全屏剧集来源页。
                set(),  # 浏览前补视觉检查，尚未进入视频流。
                {
                    plugin.spec.navigation.home_marker.target_id,
                    plugin.spec.navigation.home_tab.target_id,
                },
                {popup.marker.target_id, popup.close_target.target_id},
                {plugin.spec.video.feed_marker.target_id},
            ],
            packages=[plugin.spec.identity.package_name] * 5,
            activities=["MainActivity", "MainActivity", "MainActivity", "VideoTabActivity", "MainActivity"],
        )

        self.assertTrue(navigation.go_home(_context(actions), select_tab=True))

        self.assertEqual(
            [plugin.spec.navigation.home_tab.target_id, popup.close_target.target_id],
            actions.tapped,
        )
        self.assertEqual([], actions.pressed)

    def test_baidu_retries_video_tab_when_first_click_stays_on_discovery_feed(self):
        plugin = create_baidu_lite_plugin()
        navigation = plugin.workflow.navigation
        actions = SimpleNamespace(
            observe=Mock(return_value=None),
            observe_for=Mock(return_value=None),
            needs_screenshot=Mock(return_value=False),
            wait_until=Mock(side_effect=(None, object())),
            tap_target=Mock(return_value=True),
        )
        context = _context(actions)

        with patch.object(NavigationController, "go_home", return_value=True):
            self.assertTrue(navigation.go_home(context, select_tab=True))

        actions.tap_target.assert_called_once()
        visible_tab = actions.tap_target.call_args.args[0]
        self.assertEqual(plugin.spec.navigation.home_tab.target_id, visible_tab.target_id)
        self.assertTrue(all(locator.kind is not LocatorKind.COORDINATE for locator in visible_tab.locators))
        self.assertEqual(2.0, actions.tap_target.call_args.kwargs['timeout'])

    def test_home_relaunches_once_when_foreground_left_app(self):
        actions = StubActions(
            [
                set(),
                {
                    self.spec.navigation.home_marker.target_id,
                    self.spec.navigation.home_tab.target_id,
                },
            ],
            packages=["com.miui.home", "com.kuaishou.nebula"],
        )
        context = _context(actions)

        self.assertTrue(self.navigation.go_home(context))

        self.assertEqual(["com.kuaishou.nebula"], context.session.starts)
        self.assertEqual([SystemKey.HOME], actions.pressed)

    def test_known_startup_activity_waits_without_restarting(self):
        spec = ximalaya_spec()
        actions = StubActions(
            [set(), {target.target_id for target in spec.navigation.home_page.markers}],
            packages=[spec.identity.package_name, spec.identity.package_name],
            activities=[
                "com.ximalaya.ting.android.host.activity.WelComeActivity",
                "com.ximalaya.ting.android.host.activity.MainActivity",
            ],
        )
        context = _context(actions)

        self.assertTrue(NavigationController(spec).go_home(context))

        self.assertEqual([], actions.pressed)
        self.assertEqual([], context.session.starts)

    def test_audio_playback_accepts_already_playing_state(self):
        spec = ximalaya_spec()
        audio = spec.content
        actions = StubActions(
            [{audio.session_marker.target_id, audio.playing_target.target_id}],
            packages=[spec.identity.package_name],
        )
        context = _context(actions)

        self.assertTrue(DefaultAudioPlayback().ensure_playing(context, audio))

        self.assertEqual(1, actions.observation_count)
        self.assertEqual([], actions.tapped)

    def test_audio_playback_taps_resume_from_same_observation(self):
        spec = ximalaya_spec()
        audio = spec.content
        actions = StubActions(
            [{audio.session_marker.target_id, audio.resume_target.target_id}],
            packages=[spec.identity.package_name],
        )
        context = _context(actions)

        self.assertTrue(DefaultAudioPlayback().ensure_playing(context, audio))

        self.assertEqual(1, actions.observation_count)
        self.assertEqual([audio.resume_target.target_id], actions.tapped)
        self.assertEqual(1, context.timing.operation_delays)

    def test_ximalaya_retries_once_when_playbar_loads_after_home(self):
        spec = ximalaya_spec()
        audio = spec.content
        actions = StubActions(
            [set(), {audio.session_marker.target_id, audio.resume_target.target_id}],
            packages=[spec.identity.package_name, spec.identity.package_name],
        )
        context = _context(actions)

        self.assertTrue(
            XimalayaPlayback(DefaultAudioPlayback()).ensure_playing(context, audio)
        )

        self.assertEqual(2, actions.observation_count)
        self.assertEqual([audio.resume_target.target_id], actions.tapped)
        self.assertEqual(2, context.timing.operation_delays)

    def test_fanqie_audio_task_page_playbar_does_not_count_as_home(self):
        spec = fanqie_audio_spec()
        home_selected, home_marker = spec.navigation.home_page.markers
        actions = StubActions(
            [
                {
                    home_marker.target_id,
                    spec.navigation.home_tab.target_id,
                    spec.navigation.task_marker.target_id,
                },
                {
                    home_selected.target_id,
                    home_marker.target_id,
                    spec.navigation.home_tab.target_id,
                },
            ],
            packages=[spec.identity.package_name, spec.identity.package_name],
        )
        context = _context(actions)

        self.assertTrue(NavigationController(spec).go_home(context, select_tab=True))

        self.assertEqual([spec.navigation.home_tab.target_id], actions.tapped)
        self.assertEqual(2, actions.observation_count)

    def test_fanqie_audio_accepts_confirmed_playing_state(self):
        spec = fanqie_audio_spec()
        audio = spec.content
        actions = StubActions(
            [{audio.session_marker.target_id, audio.playing_target.target_id}],
            packages=[spec.identity.package_name],
        )
        context = _context(actions)

        self.assertTrue(FanqieAudioPlayback().ensure_playing(context, audio))

        self.assertEqual([], actions.tapped)
        self.assertEqual(1, actions.observation_count)

    def test_fanqie_audio_accepts_system_playing_state_without_ui(self):
        spec = fanqie_audio_spec()
        audio = spec.content
        actions = StubActions([])
        context = _context(actions)
        context.session.media_playback_state = lambda package_name: 3

        self.assertTrue(FanqieAudioPlayback().ensure_playing(context, audio))

        self.assertEqual([], actions.tapped)
        self.assertEqual(0, actions.observation_count)

    def test_fanqie_audio_resumes_paused_session_once(self):
        spec = fanqie_audio_spec()
        audio = spec.content
        actions = StubActions(
            [{audio.resume_target.target_id}],
            packages=[spec.identity.package_name],
        )
        context = _context(actions)
        states = iter((2, 3))
        context.session.media_playback_state = lambda package_name: next(states)

        self.assertTrue(FanqieAudioPlayback().ensure_playing(context, audio))

        self.assertEqual([audio.resume_target.target_id], actions.tapped)
        self.assertEqual(1, actions.observation_count)

    def test_qutoutiao_retries_task_navigation_after_handling_ad(self):
        spec = qutoutiao_spec()
        navigation = NavigationController(spec)
        navigator = QutoutiaoTaskPageNavigator(spec, navigation)
        context = _context(StubActions([]))

        with patch.object(
            QutoutiaoTaskPageNavigator,
            "_recover_ad",
            side_effect=[False, True],
        ) as recover_ad, patch.object(
            NavigationController,
            "go_task_page",
            side_effect=[False, True],
        ) as go_task_page:
            self.assertTrue(navigator(context))

        self.assertEqual(2, recover_ad.call_count)
        self.assertEqual(2, go_task_page.call_count)

    def test_douyin_sign_in_ocr_accepts_observed_confidence(self):
        stage = next(
            stage
            for stage in douyin_spec().check_in.stages
            if stage.stage_id == "领取今日签到金币"
        )
        target_spec = stage.action_targets[0]
        thresholds = {locator.strategy_id: locator.min_confidence for locator in target_spec.locators
                      if locator.kind is LocatorKind.OCR_TEXT and locator.query == "领取"}
        self.assertEqual(0.45, thresholds["钱包今日领取OCR"])
        self.assertEqual(0.65, thresholds["钱包今日领取局部OCR"])

    def test_douyin_duration_reward_accepts_observed_popup_title(self):
        target_spec = douyin_spec().duration_reward.success_target
        queries = {locator.query for locator in target_spec.locators}

        self.assertIn("开宝箱奖励已到账", queries)
        self.assertIn("获得开宝箱奖励", queries)

    def test_kuaishou_navigation_uses_application_tree(self):
        targets = (
            self.spec.navigation.home_marker,
            self.spec.navigation.home_tab,
            self.spec.navigation.task_entry,
            self.spec.navigation.task_marker,
        )

        self.assertTrue(
            all(
                target.metadata.get("ui_tree_source") is UiTreeSource.APPLICATION
                for target in targets
            )
        )

    def test_kuaishou_reward_ad_can_be_recognized_by_activity(self):
        activity_target = self.spec.ad.start_markers[0]
        locator = activity_target.locators[0]

        self.assertEqual("快手激励广告页面", activity_target.target_id)
        self.assertEqual(LocatorKind.ACTIVITY, locator.kind)
        self.assertEqual("com.kuaishou.nebula", locator.options["package_name"])

    def test_check_in_keeps_current_and_legacy_locators_in_one_stage(self):
        action_target = self.spec.check_in.stages[0].action_targets[0]
        kinds = {locator.kind for locator in action_target.locators}

        self.assertEqual(
            {LocatorKind.UI_TEXT, LocatorKind.OCR_TEXT, LocatorKind.IMAGE},
            kinds,
        )
        self.assertTrue(
            all(
                locator.query == "立即签到"
                for locator in action_target.locators
                if locator.kind is not LocatorKind.IMAGE
            )
        )

    def test_unclassified_video_reuses_observation_without_interaction(self):
        actions = StubActions(
            [
                {self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id},
                {self.spec.video.feed_marker.target_id},
            ]
        )

        outcome = self.video.run(_context(actions))

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual(0, outcome.outputs["normal"])
        self.assertEqual(2, actions.observation_count)
        self.assertEqual(1, actions.swipe_count)

    def test_unclassified_video_can_be_treated_as_suspected_ad(self):
        actions = StubActions(
            [
                {self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id},
                {self.spec.video.feed_marker.target_id},
            ]
        )
        context = _context(actions)
        original_option = context.option
        context.option = lambda key, default: (
            True if key == "treat_unclassified_as_suspected_ad" else original_option(key, default)
        )

        with patch.object(VideoContentTask, "_run_interactions") as interactions:
            outcome = self.video.run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertAlmostEqual(1.0, context.timing.elapsed)
        self.assertEqual(0, outcome.outputs["normal"])
        interactions.assert_not_called()
        suspected_event = next(
            item for item in context.events if item[0][0] == "content.ad.suspected"
        )
        self.assertEqual(
            "suspected_ad",
            suspected_event[1]["data"]["classification_kind"],
        )
        self.assertEqual(
            "关键分类标记未命中",
            suspected_event[1]["data"]["classification_reason"],
        )

    def test_classified_normal_video_can_run_interactions(self):
        normal_marker = self.spec.video.normal_markers[0]
        actions = StubActions(
            [
                {self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id},
                {self.spec.video.feed_marker.target_id, normal_marker.target_id},
            ]
        )
        context = _context(actions)

        with patch.object(VideoContentTask, "_run_interactions") as interactions:
            outcome = self.video.run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual(1, outcome.outputs["normal"])
        self.assertGreaterEqual(context.timing.elapsed, 10.0)
        interactions.assert_called_once()

    def test_normal_video_can_use_long_full_watch_attempt(self):
        normal_marker = self.spec.video.normal_markers[0]
        actions = StubActions(
            [
                {self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id},
                {self.spec.video.feed_marker.target_id, normal_marker.target_id},
            ]
        )
        context = _context(actions)
        context.random.random = lambda: 0.1

        with patch.object(VideoContentTask, "_run_interactions"):
            outcome = self.video.run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertGreaterEqual(context.timing.elapsed, 25.0)

    def test_uninterested_video_skips_interactions(self):
        normal_marker = self.spec.video.normal_markers[0]
        actions = StubActions(
            [
                {self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id},
                {self.spec.video.feed_marker.target_id, normal_marker.target_id},
            ]
        )
        context = _context(actions)
        context.random.random = lambda: 0.0

        with patch.object(VideoContentTask, "_run_interactions") as interactions:
            outcome = self.video.run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertGreaterEqual(context.timing.elapsed, 3.0)
        interactions.assert_not_called()

    def test_video_ad_only_waits_briefly_without_interactions(self):
        ad_marker = self.spec.video.ad_markers[0]
        actions = StubActions(
            [
                {self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id},
                {self.spec.video.feed_marker.target_id, ad_marker.target_id},
            ]
        )
        context = _context(actions)

        with patch.object(VideoContentTask, "_run_interactions") as interactions:
            outcome = self.video.run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual(0, outcome.outputs["normal"])
        self.assertAlmostEqual(0.5, context.timing.elapsed)
        interactions.assert_not_called()

    def test_visual_ad_overrides_normal_marker(self):
        normal_marker = self.spec.video.normal_markers[0]
        visual_ad = next(
            target for target in self.spec.video.ad_markers if target.target_id == "快手推广文案"
        )
        actions = StubActions(
            [
                {self.spec.navigation.home_marker.target_id, self.spec.navigation.home_tab.target_id},
                {self.spec.video.feed_marker.target_id, normal_marker.target_id},
            ],
            visual_match=visual_ad.target_id,
        )

        with patch.object(VideoContentTask, "_run_interactions") as interactions:
            outcome = self.video.run(_context(actions))

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual(0, outcome.outputs["normal"])
        interactions.assert_not_called()
        self.assertFalse(actions.resolve_many_calls[0]["include_ui_tree"])

    def test_video_resume_does_not_repeat_completed_item(self):
        normal_marker = self.spec.video.normal_markers[0]
        home = {
            self.spec.navigation.home_marker.target_id,
            self.spec.navigation.home_tab.target_id,
        }
        feed = {self.spec.video.feed_marker.target_id, normal_marker.target_id}
        actions = StubActions([home, feed, home, feed])
        context = _context(actions)
        context.option = lambda key, default: (
            2 if key in {"content_count_min", "content_count_max"} else default
        )
        paused = False

        def pause_once(checkpoint, **data):
            nonlocal paused
            if not paused:
                paused = True
                raise WorkflowYield(
                    InterruptionRequest(InterruptionKind.APP_SWITCH, checkpoint, data)
                )

        context.reach_safe_point = pause_once
        with patch.object(VideoContentTask, "_run_interactions") as interactions:
            with self.assertRaises(WorkflowYield):
                self.video.run(context)
            context.reach_safe_point = lambda checkpoint, **data: None
            outcome = self.video.run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual(2, outcome.outputs["requested"])
        self.assertEqual(2, outcome.outputs["viewed"])
        self.assertEqual(2, actions.swipe_count)
        self.assertEqual(2, interactions.call_count)


if __name__ == "__main__":
    unittest.main()
