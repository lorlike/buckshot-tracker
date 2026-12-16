# Buckshot Roulette Tracker

[English](README.md) | [简体中文](README.zh-CN.md)

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-lightgrey)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![Tests](https://img.shields.io/badge/tests-203%20passing-brightgreen)
[![Release](https://img.shields.io/github/v/release/lorlike/buckshot-tracker)](https://github.com/lorlike/buckshot-tracker/releases)

面向《恶魔轮盘》（**Buckshot Roulette**）单机模式的只读记牌悬浮窗。它从运行中的游戏进程读取弹序，
显示剩余子弹、下一发概率、当前阶段和事件日志 —— 不注入游戏，也不修改任何游戏文件。

## 原理

```mermaid
flowchart LR
    A["Buckshot Roulette<br/>只读进程内存"] --> B["后台采样线程<br/>定位 ShellSpawner · 50Hz · 去抖"]
    B --> C["状态机<br/>回合 · 事件 · 阶段"]
    C --> D["悬浮窗<br/>剩余数量 · 下一发概率 · 弹序条 · 日志"]
```

- 进程句柄只申请 `PROCESS_VM_READ | PROCESS_QUERY_INFORMATION`：无法写入游戏、不注入 DLL、不起子进程；
  连续两次采样一致才采用新状态，任何时候接入（开局、中局、装填、重连）都能直接从内存得到完整快照。

## 功能

- **数量与概率** —— 剩余实弹/空包弹、回合号与阶段，以及下一发概率
  （`实弹 / 总数`；枪膛这一发已知时直接是 100% / 0%）。
- **弹序条** —— 每发子弹一格。左键标为*实弹*，右键标为*空包弹*，再点同一键取消。红色=实弹、
  蓝色=空包弹、灰色=未知、金框=下一发。标记只记录你已知的信息，不改变剩余数量。
- **自动标记** —— 放大镜和手机的结果会自动标好；子弹出膛后标记整体前移，遇到逆变器翻转，新回合清空。
- **事件日志** —— 连接变化、新回合、击发、啤酒、逆变器、放大镜、手机与道具各记一行。逆变器只记
  「翻转了当前枪膛」，不泄露弹种。
- **悬浮窗** —— 置顶、可调不透明度、可折叠日志、鼠标穿透、带自动回退的全局热键，以及每次启动
  默认关闭的**透视开关**（打开后显示完整弹膛顺序）。

## 环境要求

- Windows 10 或 11，64 位。
- Python 3.10+ 且带 `tkinter` —— 或直接使用
  [Releases](https://github.com/lorlike/buckshot-tracker/releases) 里的 `BuckshotTracker.exe`。
- 《恶魔轮盘》**v2.2.0.6**（Godot 4.1.1，64 位）。
- 记牌器需与游戏使用同一个 Windows 用户运行，权限不低于游戏；请使用窗口化或无边框模式，
  独占全屏游戏可能会盖住悬浮窗。

## 用法

```powershell
pythonw -m app                        # 启动悬浮窗（无控制台）
python -m app                         # 同上，带控制台方便看报错
python -m app --diagnose              # 诊断：进程、定位、采样、状态
python -m app --diagnose --pid 12345  # 指定进程号
BuckshotTracker.exe                   # 预构建版本，等价于 pythonw -m app
BuckshotTracker.exe --diagnose        # 在 exe 同目录写出 diagnose.txt
```

游戏先开或后开都可以。状态栏显示三种阶段之一：*未连接*、*已连接（等待进入对局）*（`ShellSpawner`
还不存在，按退避策略重扫）、*已连接*。`--diagnose` 退出码：`0` 已连接并在采样，`1` 未找到 /
打不开 / 不支持该进程，`2` 定位失败或尚未采到样本。

退出时会把窗口位置、鼠标穿透、热键等写入 `config.json`；删除它即可恢复默认值。预构建 exe 的
`config.json` 与 `diagnose.txt` 都写在 exe 同目录。

## 热键

所有热键都是全局的，可在 `config.json` 中修改（空字符串表示不绑定）。

| 热键 | 配置键 | 作用 |
| --- | --- | --- |
| F9 | `click_through` | 切换鼠标穿透 |
| F10 | `toggle_visible` | 显示 / 隐藏窗口 |
| F11 | `esp` | 切换透视（每次启动默认关闭） |
| F12 | `quit` | 退出并保存 `config.json` |

热键被其它程序占用时会自动回退：F11 → `Ctrl+Alt+E`，F9/F10/F12 → `Ctrl+Alt+*`，退出还可回退
`Ctrl+Q`。实际生效的按键会显示在底栏和日志里。开启鼠标穿透后窗口会忽略鼠标操作，只能靠热键控制。

## 配置

`config.json` 是普通 JSON；缺失或无效的项会回退到默认值：

```jsonc
{
  "hotkeys": { "click_through": "F9", "toggle_visible": "F10", "esp": "F11", "quit": "F12" },
  "window": { "x": 60, "y": 60, "width": 360, "height": 570, "log_expanded": true, "click_through": false, "alpha": 0.94 },
  "poll_hz": 10, "stale_seconds": 3.0   // 界面刷新频率 / 过期阈值
}
```

## 限制

- **仅单机。** 事件由采样差异推断 —— `shot`/`beer` 取自庄家 AI 标志与道具阶段，`phone` 取自
  对话文本；极端时序下可能有轻微偏差。
- **手机结果**依赖对话文本。若文本没变化、出现太晚、不在内置翻译表内，或只剩一发子弹，日志会提示
  你自己标记，而不是猜测。
- **同名道具** —— 游戏会在 `playerCurrentTurnItemArray` 里去重同名道具，因此同一回合重复使用
  只会在第一次被检测到。

## 许可

基于 [MIT License](LICENSE) 发布。Copyright (c) 2025 lorlike。

本项目是非官方粉丝工具，与《恶魔轮盘》的开发方无关，也未获其认可。
