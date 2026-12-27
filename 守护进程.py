#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抢面守护进程：每 60 秒检查常驻抢面脚本是否存活，死了就拉起。
只守护 自动抢面.py（常驻）；TTL 监视器和缓存探针是一次性实验，正常结束不复活。
重启节流：两次拉起至少间隔 5 分钟，防止配置损坏导致的崩溃循环。
"""
import os
import subprocess
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "守护日志.txt")
TARGET = "自动抢面.py"
CHECK_INTERVAL = 60
RESTART_COOLDOWN = 300


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def alive():
    """用 /proc 扫描判断主程序是否存活。
    注意：本环境 ps 输出中文进程名会乱码成 ????，绝不能用 ps+字符串匹配（曾导致守护反复误判、重复拉起）。"""
    target = TARGET.encode("utf-8")
    me = os.getpid()
    try:
        pids = os.listdir("/proc")
    except OSError:
        return True  # 查不到状态时宁可不动作
    for pid in pids:
        if not pid.isdigit() or int(pid) == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read()
        except OSError:
            continue
        # 只认真正的 python 主进程：cmdline 以 python 开头且含目标脚本与 --run
        if cmd.startswith(b"python3") and target in cmd and b"--run" in cmd:
            return True
    return False


def start():
    subprocess.Popen(
        ["setsid", "nohup", "python3", os.path.join(HERE, TARGET), "--run", "--keep-going"],
        cwd=HERE,
        stdout=open(os.path.join(HERE, "抢面运行.log"), "a"),
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def main():
    log("===== 守护进程启动（每60秒检查，重启冷却5分钟）=====")
    last_restart = 0.0
    while True:
        if not alive():
            if time.time() - last_restart >= RESTART_COOLDOWN:
                log(f"× {TARGET} 不在运行，拉起…")
                try:
                    start()
                    last_restart = time.time()
                    time.sleep(8)
                    log("✓ 已拉起" if alive() else "!! 拉起后仍未检测到进程，请查 抢面运行.log")
                except Exception as e:  # noqa: BLE001
                    log(f"!! 拉起失败：{e}")
            else:
                log("进程缺失但处于重启冷却期，跳过本轮")
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
