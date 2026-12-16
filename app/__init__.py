"""恶魔轮盘记牌器（Buckshot Roulette Tracker，单进程直读内存版）。

- app.memory     Win32 只读进程内存 + Godot 4.1.1 槽位布局/定位/采样 + 状态机 + 后台采样线程
- app.tracker    纯逻辑：手动记牌状态机、概率、事件描述、自动/手动整合
- app.overlay    tkinter 悬浮窗 + config.json + 全局热键 + 鼠标穿透/DPI
- app.__main__   入口：python -m app [--diagnose] [--config PATH] [--pid N]
"""

__version__ = "0.3.0"
