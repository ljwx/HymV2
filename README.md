# HymV2

面向 Android 内容应用的可扩展自动任务运行器。当前内置 15 个奖励 App，覆盖短视频、新闻、小说、短剧、漫剧和长时音频。

## 阅读路线

1. [使用指南](docs/hym-guide.md) 从离线预览到单设备运行，解释执行结果与排障顺序。
2. [架构分析与源码导读](docs/hym-design.md) 跟着一次签到理解各模块的职责，包含六维评估和状态图。
3. [App 改版与公共操作复用手册](docs/hym-maintenance.md) 按实际案例修改定位、插入步骤、保护单次提交和替换任务。
4. [提交保护、回执与停止条件](docs/architecture-decisions-2026-12-21.md) 记录本次复评的判断、回归用例和真机验证缺口。

## 快速开始

调整运行顺序、停用低收益步骤和修改时间预算，直接编辑 [`config/app-flows.json`](config/app-flows.json)，操作示例见 [自己修改 App 运行流程](docs/edit-app-flows.md)。支持公共流程和单台设备覆盖。

```bash
# 只校验配置，不连接设备
.venv/bin/python -m hym --check-config

# 离线预览实际执行顺序和预算；支持 --device、--app 筛选
.venv/bin/python -m hym --show-flows --app kuaishou

# 查看已注册插件
.venv/bin/python -m hym --list-apps

# 每个启用的 App 执行一轮
.venv/bin/python -m hym --once

# PyCharm 可直接运行根目录 main.py；调试单轮时添加参数 --once --direct

# 手工操作新流程，并记录每一步前后的页面证据
.venv/bin/python -m hym --record-flow "新奖励流程" --record-app kuaishou
```

项目边界和验收标准见 [项目目的与要求](docs/project-requirements.md)，运行参数、调速方式和故障材料位置见 [使用说明](docs/usage.md)，分层与扩展方式见 [架构说明](docs/architecture.md)，补充 App 标记和流程见 [App 业务规格维护说明](hym/apps/app_specs/README.md)。新架构入口统一为 `python -m hym`，旧的 `launch/AppLaunch.py` 仅保留作行为参考。

微信朋友圈、零钱记录和指定好友聊天使用独立入口：

```bash
./wechat_automation/run_wechat.sh --check-config
./wechat_automation/run_wechat.sh
```

聊天默认不会真实发送，配置方式和隐私边界见 [微信操作说明](wechat_automation/README.md)。
