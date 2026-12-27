#!/bin/bash
# session.sh 放到 /home/wx/session.sh —— 由 wechat-session.service 调用
# 拉起虚拟显示 + 窗口管理器 + VNC + noVNC + 微信（普通用户，根治 Chromium 内核 root 崩溃）
export DISPLAY=:99
export XDG_RUNTIME_DIR=/run/wxrun
export HOME=/home/wx
export QT_QUICK_BACKEND=software
export LIBGL_ALWAYS_SOFTWARE=1

pgrep -f 'Xvfb :99' >/dev/null || { Xvfb :99 -screen 0 1280x800x24 -ac -nolisten tcp & sleep 2; }
pgrep -x openbox  >/dev/null || { openbox & sleep 1; }
pgrep -x x11vnc   >/dev/null || x11vnc -display :99 -forever -shared -nopw -rfbport 5900 -noxdamage -bg >/dev/null 2>&1
pgrep -f 'websockify.*6080' >/dev/null || websockify --web=/usr/share/novnc 6080 127.0.0.1:5900 >/dev/null 2>&1 &
sleep 1
# 依赖：apt install xvfb x11vnc xdotool openbox scrot imagemagick fonts-noto-cjk websockify novnc wmctrl x11-utils xclip
# 微信依赖：libnss3 libnspr4 libpulse0 mesa/EGL(gtk3) 等；微信本体用官方 arm64/x86_64 .deb 安装
exec /usr/bin/wechat --no-sandbox --disable-gpu --disable-gpu-compositing