# 自动抢面 (Auto-Mian)

学校食堂微信订餐系统的**限量菜品自动抢购**工具。针对"面"这类限量、放出即秒光的菜品，
7×24 自动监控并在出现余量时立即下单；含无头服务器上运行 Linux 版微信、自动维持登录态
（openId 缓存焐热 + 自铸 token）的完整方案。

> ⚠️ 仅供学习与个人自用。**只操作你自己的账号**，遵守目标站点频率与规则，不要用于批量/滥用，
> 不要横向访问他人数据。使用者需自行评估合规与账号风控风险。

---

## 目录结构

```
自动抢面.py            主程序：轮询菜单、命中限量菜、(先退后抢+失败回滚)下单、自铸token
守护进程.py            进程看门狗（用 /proc 扫描，规避 ps 中文乱码）
焐热openId.py          无头服务器核心：操作微信GUI触发公众号OAuth → 焐热服务端openId缓存 → 自铸token
订餐配置.example.json  配置模板（复制为 订餐配置.json 并填写）
systemd/               服务单元 + 微信桌面会话脚本
docs/                  机制说明
```

## 工作原理（三个进程协同）

1. **抢面主程序**（qiangmian.service）：常驻轮询菜单，发现限量目标菜有余量 → 若学校规则要求先退餐，
   则精确退当天那一份 → 抢 → 失败自动订回（回滚走同一已验证下单函数）。
2. **微信桌面会话**（wechat-session.service）：在 Xvfb 虚拟显示里以**普通用户**运行 Linux 版微信，
   用 x11vnc + noVNC 暴露网页端，供人工扫码登录一次。
3. **焐热守护**（warm-openid.service）：每 40 分钟自动操作微信——搜索公众号 → 打开会话 → 点自定义菜单
   （如"校园卡 → 校园卡服务"）触发微信 OAuth。服务端由此焐热 openId 缓存，主程序即可用 openId
   自铸全新 token，实现**无需手机、无人值守**的登录态维持。

## 关键约束（实测得出，决定架构）

- **token 是绝对生命周期**（约 1 小时，持续调用不续期），且同账号新登录会挤掉旧 token。
- **openId 缓存只活约 5 分钟，且必须由真实微信客户端走公众号菜单授权焐热**，铸 token 不给缓存续期。
  → 这就是为什么需要"定时用微信开一次页面"，而不是单纯刷接口。
- 因此"完全无载体"不成立；本方案把载体从手机换成了**服务器上的 Linux 微信**，从而做到全自动。

## 部署（Debian/Armbian 服务器）

```bash
# 1) 依赖
apt update
apt install -y xvfb x11vnc xdotool openbox scrot imagemagick fonts-noto-cjk \
              websockify novnc wmctrl x11-utils xclip \
              libnss3 libnspr4 libpulse0 libegl1 libgl1 libgles2 libglx-mesa0 \
              libgtk-3-0 libasound2 libgbm1
# 微信：从官方下载对应架构(arm64/x86_64)的 .deb 安装；缺库用 apt 补齐

# 2) 代码
mkdir -p /opt/qiangmian && cp 自动抢面.py 守护进程.py 焐热openId.py /opt/qiangmian/
cp 订餐配置.example.json /opt/qiangmian/订餐配置.json   # 然后填写

# 3) 微信会话（普通用户 wx）
useradd -m wx
cp systemd/session.sh /home/wx/session.sh && chown -R wx:wx /home/wx/session.sh && chmod +x /home/wx/session.sh
chown -R wx:wx /opt/wechat   # 微信安装目录，供 WMPF 内核可写

# 4) systemd
cp systemd/*.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now wechat-session qiangmian warm-openid

# 5) 扫码登录一次（浏览器打开 http://服务器IP:6080/vnc.html → Connect → 手机微信扫码并确认）
```

之后全链路自动：微信登录态由 warm-openid 每 40 分钟续命，抢面由 qiangmian 常驻。

## 调试

```bash
python3 自动抢面.py --token-test      # token 是否有效
python3 自动抢面.py --check           # 只读扫菜单，不下单
python3 自动抢面.py --mint            # 立即用 openId 试铸 token
python3 焐热openId.py --once          # 手动跑一轮焐热（含铸token）
tail -f /opt/qiangmian/焐热日志.txt    # 看焐热循环
```

## GUI 自动化注意事项（踩过的坑）

- 微信 Linux **必须以普通用户运行**：root 下 WeChatAppEx(Chromium 内核)沙箱会失败变僵尸，公众号网页打不开。
- 登录页/切号页渲染易 SEGV，需 `--disable-gpu`。
- `xdotool` 输中文会丢字，用 `xclip` 走剪贴板粘贴；`xclip` 要脱离终端（`setsid ... &`）否则挂住 SSH。
- 所有 `xdotool` 调用加 `timeout`，避免 `--sync` 在负载下卡死。
- **只用校准过的鼠标坐标点击，不要用方向键/回车导航**（曾误触发"退出登录"确认框）。
- 无头服务器磁盘小、内存紧张时，务必留足空间并加 swap，否则微信报"存储空间不足"弹窗会阻断一切操作。

## 许可

MIT