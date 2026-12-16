<p align="right"><a href="README.md">English</a> | <a href="README.zh-CN.md">简体中文</a></p>

# Buckshot Roulette Tracker

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-lightgrey)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![Tests](https://img.shields.io/badge/tests-260%20passing-brightgreen)
[![Release](https://img.shields.io/github/v/release/lorlike/buckshot-tracker)](https://github.com/lorlike/buckshot-tracker/releases)

一个面向《恶魔轮盘》（**Buckshot Roulette**）单机模式的只读记牌悬浮窗。它从运行中的游戏进程读取
剩余弹序，显示剩余子弹、下一发概率、当前阶段和事件日志 —— 不注入游戏，也不修改任何游戏文件。

## 概述

Buckshot Roulette Tracker 是一个常驻游戏之上的小型 Tkinter 悬浮窗。后台线程只用 `PROCESS_VM_READ`
打开游戏进程，在 Godot 内存中定位 `ShellSpawner` 节点，然后把最新的状态快照交给界面。整个过程不向游戏
进程写入任何东西、不注入 DLL、不生成中间文件、也不起第二个进程：关闭记牌器后不留任何残留。

它同时也是一个**手动记牌本**。游戏没在运行、或游戏更新导致内存布局变化时，悬浮窗会自动退回手动模式，
你用鼠标或热键自己标注即可。

## 功能

- **自动模式** —— 实时从游戏读取剩余子弹、数量、下一发概率、回合号和阶段（默认采样 50 Hz，界面刷新 10 Hz）。
- **手动模式** —— 不开游戏也能用同一个悬浮窗：手动标注击发、啤酒、逆变器、放大镜和手机结果。两种模式共用
  同一套状态机，切换时保留你的标记。
- **弹序条** —— 弹膛里每一发对应一格。左键标为**实弹**，右键标为**空包弹**，再点同一个键取消标记。实弹红色、
  空包弹蓝色、未知灰色，下一发带金色边框。标记只表示你**已知**的信息，不会改变剩余数量。
- **自动标记** —— 放大镜和手机的结果会自动帮你标好（自动模式同样生效）。子弹出膛后已知标记整体前移；
  使用逆变器时，枪膛位置的已知标记同步翻转。
- **事件日志** —— 连接变化、新回合、击发、啤酒、逆变器、放大镜、手机、道具和重新装填各记一行。逆变器只
  记录「翻转了枪膛」，即使打开透视也不泄露弹种。
- **自动模式保护** —— 正在采样对局时，手动击发/道具按钮和撤销不可用；数据过期（`stale_seconds` + 1.5 秒）
  后回到手动模式并重新启用，同时保留所有标记。
- **全局热键** —— 每个操作都绑定了按键，被其它程序占用时会自动回退到备用键。
- **悬浮窗体验** —— 置顶、可调不透明度、可折叠日志与高级面板、鼠标穿透模式，不挡住游戏。
- **透视开关** —— 默认关闭。打开后显示完整弹膛顺序（不只是下一发）。
- **诊断** —— `--diagnose` 打印连接阶段、PID、定位地址、原始采样与推导出的状态，并带明确的退出码。
- **无第三方依赖** —— 只用标准库（含 `tkinter`）。

## 工作原理

1. 后台线程按进程名精确匹配 `Buckshot Roulette` 找 PID，只读打开，确认是原生 64 位进程（拒绝 WOW64），
   然后扫描定位 `ShellSpawner` 这个 GDScript 对象及其成员槽位。PID 变化会自动重连。
2. 每次采样读取 `sequenceArray`（剩余弹序）、`tempSequence`（整轮初始弹序）、`RoundManager.currentRound`
   与道具数组、`DealerIntelligence` 的标志字段，以及用于解析手机结果的 `dialogueUI` 标签文本。
3. 连续两次采样一致才采用（去抖），再由 `ShellTracker` 推导出回合、事件和阶段。任何时候 attach ——
   开局、中局、装填动画中或重连后 —— 都能直接从内存得到完整快照：`initial` 来自 `tempSequence`，
   `remaining` 来自 `sequenceArray`，`round_id` 来自 `currentRound`。
4. 连接阶段显式跟踪：*未连接（手动）*、*已连接，等待进入对局*、*已连接*。每次采样都会轻量校验已读字段，
   连续失败则判定定位失效并重新扫描（指数退避，1.5 秒起、上限 6 秒）。进程退出后立即关闭句柄并降级为手动模式。
5. 界面线程轮询最新快照，与你的手动标记合并后重绘。超过 `stale_seconds`（默认 3 秒，另有 1.5 秒宽限期）的
   数据视为过期：退回手动模式并保留全部标记。

进程句柄只申请了 `PROCESS_VM_READ | PROCESS_QUERY_INFORMATION` —— 没有写权限，也不能创建远程线程，
因此从设计上就无法修改游戏。偏移量与校验细节见 `app/memory.py` 顶部注释。

### 状态模型

- `ShellState`：`ts / seq / in_game / round_id / initial / remaining / chamber / current / phase / event`。
- `event.type`：`round_start`，`shot` / `beer`（`sequenceArray` 长度减一），`inverter`
  （长度不变、只有 `chamber[0]` 翻转），`magnifier`，`phone`，`item`，`reload`。
- `phase`：`player`、`dealer`、`item`、`idle`、`unknown`。
- 透视关闭时 `chamber` 为空、`current` 为 `None`、`inverter` 事件不带值：不泄露弹序。数量、阶段和事件不受影响。

**标记生命周期。** 真正的新一轮（新的 `round_id`、新的 `round_start` 事件且 `in_game`）会清空上一回合的
全部手动标记。同一回合内的间隙（短暂 `in_game = false`、弹膛为空）、重连、重新 attach 以及子弹出膛都会保留
标记，并按新位置前移。

## 环境要求

- Windows 10 或 11，64 位。
- Python 3.10+ 且带 `tkinter`（仅标准库，无需 `pip install`）—— 或直接使用
  [Releases](https://github.com/lorlike/buckshot-tracker/releases) 里的 `BuckshotTracker.exe`。
- 自动模式需要《恶魔轮盘》**v2.2.0.6**（Godot 4.1.1，64 位）。
- 记牌器需与游戏使用同一个 Windows 用户运行，权限不低于游戏。游戏以管理员身份运行时，记牌器也需要管理员
  权限，否则 `OpenProcess` 会失败。
- 请使用窗口化或无边框模式；独占全屏游戏可能会盖住悬浮窗。

## 用法

从源码运行：

```powershell
pythonw -m app                         # 启动悬浮窗（无控制台窗口）
python -m app                          # 启动悬浮窗（带控制台，方便看报错）
python -m app --diagnose               # 只做诊断：进程、定位、采样、状态
python -m app --diagnose --pid 12345   # 指定进程号
python -m app --config path\to\config.json
```

运行打包版：

```powershell
BuckshotTracker.exe                    # 等价于 pythonw -m app
BuckshotTracker.exe --diagnose         # 在 exe 同目录写出 diagnose.txt（窗口子系统无控制台）
```

游戏先开或后开都可以。状态栏始终显示三种连接阶段之一：

| 阶段 | 含义 |
| --- | --- |
| 未连接（手动模式） | 未找到游戏进程，所有操作都是手动的。 |
| 已连接（等待进入对局） | 进程已打开，但 `ShellSpawner` 还不存在（菜单、商店、结算画面），按退避策略重新扫描。 |
| 已连接 | 正在采样对局，悬浮窗处于自动模式。 |

`--diagnose` 输出连接阶段、PID、是否定位成功、可执行文件路径与版本、原始采样以及推导出的状态。退出码：
`0` 已连接并在采样，`1` 未找到进程 / 打不开 / 不支持，`2` 定位失败或尚未采到样本。

退出时会把窗口位置、鼠标穿透、热键等写入 `config.json`；删除它即可恢复默认值。打包版运行时，`config.json`
和 `diagnose.txt` 都写在 exe 同目录，不会落到临时解包目录里。

## 热键

所有热键都是全局的，可在 `config.json` 的 `hotkeys` 里修改（空字符串表示不绑定）。

| 热键 | 配置键 | 作用 |
| --- | --- | --- |
| F1 / F2 | `live` / `blank` | 当前一发已击发，是实弹 / 空包弹 |
| F3 | `beer` | 啤酒：退出当前一发 |
| F4 | `inverter` | 逆变器：翻转枪膛内这一发 |
| F5 / F6 | `magnifier_live` / `magnifier_blank` | 放大镜：当前是实弹 / 空包弹 |
| F7 | `phone` | 手机：打开位置输入框 |
| F8 | `undo` | 撤销上一步 |
| F9 | `click_through` | 切换鼠标穿透 |
| F10 | `toggle_visible` | 显示 / 隐藏窗口 |
| F11 | `esp` | 切换透视（每次启动默认关闭） |
| F12 | `quit` | 退出并保存 `config.json` |
| — | `new_round` | 新回合装填（默认不绑定） |

如果热键已被其它程序占用，会自动回退（F11 → `Ctrl+Alt+E`；F9、F10、F12 → `Ctrl+Alt+*`；退出还可回退
`Ctrl+Q`）。实际生效的按键会显示在按钮、底栏和日志里。开启鼠标穿透后窗口会忽略鼠标操作，只能靠 F9、F10、
F11、F12 控制。

## 配置

`config.json` 是普通 JSON；缺失或无效的项会回退到默认值：

```jsonc
{
  "hotkeys": { "live": "F1", "blank": "F2", "...": "见上表" },
  "window": {
    "x": 60, "y": 60, "width": 360, "height": 570,
    "log_expanded": true, "advanced_expanded": false,
    "click_through": false, "alpha": 0.94
  },
  "poll_hz": 10,          // 界面刷新频率
  "stale_seconds": 3.0    // 数据超过该秒数视为过期
}
```

## 打包

发布的 exe 是用 PyInstaller 打出的单文件、无控制台程序。在装有 Python 3.12–3.14 且 `tkinter` 可用的
开发机上：

```powershell
python -m pip install pyinstaller
python -m PyInstaller --onefile --windowed --name BuckshotTracker `
    --icon assets\BuckshotTracker.ico buckshot_tracker.py
```

产物为 `dist\BuckshotTracker.exe`（约 10–12 MB，已用 Python 3.14 + PyInstaller 6.22 验证）。`dist/`、
`build/`、`*.spec`、`.build-venv/`、`diagnose.txt` 已在 `.gitignore` 中忽略。推送 `v*` tag 会触发
release 工作流，在 `windows-latest` 上构建 exe 并挂到对应的 GitHub Release。

PyInstaller 的已知注意点：单文件 exe 有时会被杀毒软件误报（可加白名单）；首次启动会解包到 `%TEMP%`，
比从源码运行慢 1–2 秒；exe 同样受上面提到的权限要求限制。

## 开发

```
app/
  __main__.py       # 入口：python -m app [--diagnose] [--config PATH] [--pid N]
  memory.py         # Win32 只读内存访问、Godot 布局、定位、采样线程
  tracker.py        # 纯逻辑：标记状态机、概率、事件描述
  overlay.py        # Tkinter 悬浮窗、config.json、全局热键、鼠标穿透、DPI
tests/
  test_logic.py     # 状态机与会话行为
  test_memory.py    # 基于合成内存镜像的布局/定位/采样
  test_ui.py        # 无桌面会话下的悬浮窗行为
  fakes.py          # 测试用的假游戏内存
buckshot_tracker.py # PyInstaller 入口（等价于 python -m app）
assets/             # 应用图标
```

运行测试（标准库 `unittest`，无依赖）：

```powershell
python -m unittest discover -s tests   # 260 项；无桌面会话时 GUI 测试会跳过
python -m compileall -q app tests
```

## 限制

- **对版本敏感。** 偏移量和槽位基于《恶魔轮盘》v2.2.0.6（Godot 4.1.1 stable，64 位）实测。游戏更新后可能
  失效，此时 `--diagnose` 会报告定位失败，悬浮窗停留在手动模式。仅支持 64 位。
- **仅单机。** 不支持联机模式。
- `ShellSpawner` 只在对局过程中存在，因此在菜单或结算画面无法定位。这是正常现象 —— 悬浮窗会显示「已连接
  （等待进入对局）」并按退避重扫。进入对局后即可 attach 当前进度，不需要从回合开始就开着记牌器。
- **事件由采样差异推断。** `magnifier` 取 `chamber[0]`，`phone` 解析对话框文本，`shot`/`beer` 由庄家 AI
  标志与道具阶段推断，极端时序下可能有轻微偏差。
- **手机结果**依赖对话框文本。若文本没变化、出现太晚、不在内置翻译表（v2.2.0.6 的 17 种语言）内，或只剩
  一发子弹，记牌器会提示你手动标记，而不是猜测。
- **同名道具。** 游戏会在 `playerCurrentTurnItemArray` 里去重同名道具，因此同一回合使用两次相同道具只会在
  第一次被检测到。
- **悬浮窗可见性。** 独占全屏游戏可能盖住窗口，请使用窗口化或无边框模式。
- **只读。** 记牌器从不修改游戏及其文件；退出后无残留。旧版本留下的 `shell_state.json`、`esp_flag.txt`
  可以删除。

## 许可

基于 [MIT License](LICENSE) 发布。Copyright (c) 2025 lorlike。

本项目是非官方粉丝工具，与《恶魔轮盘》的开发方无关，也未获其认可。
