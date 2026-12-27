#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自动焐热 openId（服务器微信版 · 最终版）

流程：
  1. 已有公众号会话窗口 → 直接用；否则搜索并逐行试探打开（只点鼠标，不用方向键/回车）
  2. 规范化窗口几何 → 连点 校园卡→校园卡服务 触发微信 OAuth
  3. 从 webview 缓存抓新鲜 code → 自己调 weChatPartner 完成交换（绕过前端JS）
  4. 服务端 openId 缓存焐热；若响应带 openId 且与配置不同，自动改写 订餐配置.json
  5. 铸 token 由主程序 自动抢面.py 的 120 秒机会主义试铸接住

用法： python3 焐热openId.py --once   单次焐热（调试）
       python3 焐热openId.py --loop   常驻循环（systemd）
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "订餐配置.json")
LOG_PATH = os.path.join(HERE, "焐热日志.txt")
PROFILES = "/home/wx/.xwechat/radium/web/profiles"
OA_NAME = ""   # 公众号名称，留空则读 订餐配置.json 里的 "oa_name"
WARM_INTERVAL = 2400  # 40分钟

ENV = dict(os.environ, DISPLAY=":99", LANG="C.UTF-8")

MENU_PAIRS = [
    ((746, 699), (742, 604)),   # 校准首选
    ((715, 672), (705, 587)),   # 备选
]
SEARCH_ROWS = [374, 400, 348, 424, 448, 472, 324]  # 搜索下拉试探行


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def sh(cmd, t=12):
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           env=ENV, timeout=t)
        return (r.stdout or "").strip()
    except subprocess.TimeoutExpired:
        return ""


def load_cfg():
    with open(CFG_PATH, encoding="utf-8") as f:
        return json.load(f)


def wins_by_name(name):
    out = sh(f"xdotool search --name '{name}' 2>/dev/null")
    return [x for x in out.split() if x.isdigit()]


def window_area(wid):
    g = sh(f"xdotool getwindowgeometry --shell {wid}")
    try:
        d = dict(l.split("=", 1) for l in g.splitlines() if "=" in l)
        return int(d.get("WIDTH", 0)) * int(d.get("HEIGHT", 0))
    except (ValueError, KeyError):
        return 0


def biggest(ids):
    best, area = None, 0
    for w in ids:
        a = window_area(w)
        if a > area:
            best, area = w, a
    return best, area


def norm(wid, x, y, w, h):
    sh(f"wmctrl -i -r {wid} -e 0,{x},{y},{w},{h}", 8)
    time.sleep(0.5)
    sh(f"xdotool windowactivate {wid}", 8)
    time.sleep(0.7)


def all_win_ids():
    out = sh("wmctrl -l | awk '{print $1}'")
    return set(x for x in out.split() if x.startswith("0x"))


def oa_window():
    wid, area = biggest(wins_by_name(OA_NAME))
    if wid and area > 100000:
        return wid
    return None


def main_window():
    wid, area = biggest(wins_by_name("^微信$"))
    if not wid:
        wid, area = biggest(wins_by_name("微信"))
    if wid and area > 400000:   # 登录小窗约292x396，主窗>900x660
        return wid
    return None


def paste_text(text):
    sh("pkill -x xclip", 5)
    subprocess.Popen(
        f"printf '%s' '{text}' | xclip -selection clipboard",
        shell=True, env=ENV, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    time.sleep(0.6)


def open_oa():
    """自适应打开公众号会话：搜索后逐行试点，每点一次验证窗口标题，错了就关掉重开"""
    main = main_window()
    if not main:
        log("!! 找不到微信主窗口（未登录？），放弃本轮")
        return None
    norm(main, 0, 0, 1024, 720)
    for y in SEARCH_ROWS:
        before = all_win_ids()
        sh("xdotool key --clearmodifiers ctrl+f")
        time.sleep(0.8)
        sh("xdotool key --clearmodifiers ctrl+a")
        time.sleep(0.2)
        sh("xdotool key --clearmodifiers Delete")
        time.sleep(0.2)
        paste_text(OA_NAME)
        sh("xdotool key --clearmodifiers ctrl+v")
        time.sleep(2.2)
        sh(f"xdotool mousemove 208 {y} click 1", 8)
        time.sleep(3)
        oa = oa_window()
        if oa:
            log(f"公众号窗口已打开（搜索行 y={y}）")
            return oa
        # 点错开出的多余窗口→关闭；Escape 收起搜索
        for w in all_win_ids() - before:
            sh(f"wmctrl -i -c {w}", 5)
        time.sleep(0.6)
        sh("xdotool key --clearmodifiers Escape")
        time.sleep(0.4)
    log("!! 搜索逐行试探均未能打开公众号窗口")
    return None


CODE_PAT = re.compile(rb"oauth\?code=([A-Za-z0-9]+)&state=wlsy(?![A-Za-z])")


def find_new_codes(seen, max_age=240):
    """返回缓存里出现的、本次未见过的 code 列表（缓存写入有约1-2分钟延迟）"""
    out = []
    now = time.time()
    for root, _, files in os.walk(PROFILES):
        for fn in files:
            f = os.path.join(root, fn)
            try:
                if now - os.path.getmtime(f) > max_age or os.path.getsize(f) > 2 * 1024 * 1024:
                    continue
                data = open(f, "rb").read()
                for m in CODE_PAT.finditer(data):
                    c = m.group(1).decode()
                    if c not in seen:
                        seen.add(c)
                        out.append(c)
            except OSError:
                continue
    return out


def partner_exchange(cfg, code, state="wlsy"):
    url = (f"{cfg['baseUrl'].rstrip('/')}/m_login/oauth/weChatPartner"
           f"?code={code}&state={state}&key=")
    req = urllib.request.Request(url, headers={
        "clientId": cfg["clientId"],
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) MicroMessenger/8.0",
        "Referer": "https://weixin.zn-yun.com/"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        return {"msg": f"请求异常 {type(e).__name__}: {e}"}


def mint_probe(cfg, open_id):
    payload = {"clientId": cfg["clientId"], "grantType": "OpenId",
               "clientType": 3, "openId": open_id, "stuId": cfg["employeeid"]}
    req = urllib.request.Request(
        cfg["baseUrl"].rstrip("/") + "/m_login/oauth/login",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "clientId": cfg["clientId"],
                 "User-Agent": "Mozilla/5.0 (Linux; Android 13) MicroMessenger/8.0",
                 "Referer": "https://weixin.zn-yun.com/"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        return {"msg": f"请求异常 {type(e).__name__}: {e}"}


def update_cfg_openid(new_id):
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("openId") == new_id:
            return
        data["openId_backup"] = data.get("openId", "")
        data["openId"] = new_id
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        log(f"已把配置 openId 更新为 {new_id}")
    except OSError as e:
        log(f"!! 写配置失败：{e}")


def click_menu_click(oa, pair):
    sh(f"xdotool windowactivate {oa}", 8)
    time.sleep(0.6)
    (mx, my), (ix, iy) = pair
    sh(f"xdotool mousemove {mx} {my} click 1", 8)
    time.sleep(1.2)
    sh(f"xdotool mousemove {ix} {iy} click 1", 8)


def warm_once(cfg):
    global OA_NAME
    OA_NAME = OA_NAME or cfg.get("oa_name", "")
    if not OA_NAME:
        log("配置里缺 oa_name（公众号名称），无法定位会话，跳过")
        return False
    oa = oa_window()
    if not oa:
        oa = open_oa()
    if not oa:
        return False
    norm(oa, 300, 50, 623, 667)
    seen = set()
    find_new_codes(seen, max_age=7200)  # 基线：先把缓存里旧code全部排除
    log(f"基线旧code数={len(seen)}")
    base_wins = all_win_ids()
    try:
        for pair in MENU_PAIRS:
            # 关掉此前点出的残留 webview（会盖住 OA 挡点击）
            for w in all_win_ids() - base_wins - {oa}:
                sh(f"wmctrl -i -c {w}", 5)
            time.sleep(0.5)
            click_menu_click(oa, pair)
            log(f"已点菜单 {pair}，轮询新code（缓存写入有延迟，最多150秒）…")
            t0 = time.time()
            got = None
            while time.time() - t0 < 150:
                time.sleep(15)
                news = find_new_codes(seen, max_age=240)
                if news:
                    got = news[0]
                    break
            if not got:
                log("本轮没等到新code，换下一组坐标")
                continue
            r = partner_exchange(cfg, got)
            msg = str(r.get("msg", ""))[:120]
            data = r.get("data") or {}
            oid = ""
            if isinstance(data, dict):
                oid = data.get("openId") or data.get("openid") or ""
            log(f"code={got[:10]}… weChatPartner: code={r.get('code')} msg={msg} "
                f"data_keys={list(data) if isinstance(data, dict) else data}")
            if r.get("code") == 0:
                if oid:
                    update_cfg_openid(oid)
                log("焐热成功（openId缓存已热）")
                mint_and_save(cfg)
                return True
            # 交换报"授权失败"多半是 webview 前端JS已消费code（缓存即已热）→ 直接试铸验证
            if mint_and_save(cfg):
                log("（code已被前端JS消费，缓存已由JS焐热，铸token接管成功）")
                return True
            # 首枚失败（可能已消费）→ 把轮询期捞到的其余新码也试一遍
            for extra in find_new_codes(seen, max_age=240):
                r2 = partner_exchange(cfg, extra)
                if r2.get("code") == 0:
                    log(f"备用码 {extra[:10]}… 交换成功")
                    data2 = r2.get("data") or {}
                    oid2 = (data2.get("openId") or data2.get("openid") or "") if isinstance(data2, dict) else ""
                    if oid2:
                        update_cfg_openid(oid2)
                    mint_and_save(cfg)
                    return True
        log("本轮焐热失败")
        return False
    finally:
        # 收尾：关闭本轮点出的 webview 窗口，防止标签页越积越多
        time.sleep(1)
        for w in all_win_ids() - base_wins - {oa}:
            sh(f"wmctrl -i -c {w}", 5)


def mint_and_save(cfg):
    """立即用 openId 铸 token 并写回配置（走主程序 --mint，热重载接管）"""
    r = sh(f"cd {HERE} && timeout 60 python3 -u 自动抢面.py --mint", 70)
    ok = "成功" in r or "已自动铸出" in r
    log(f"焐热后立即铸token: {'成功' if ok else r[-120:] if r else '无输出'}")
    return ok


def loop():
    log(f"===== 焐热守护启动：每 {WARM_INTERVAL // 60} 分钟一次 =====")
    time.sleep(20)
    fail_streak = 0
    while True:
        try:
            cfg = load_cfg()
            if warm_once(cfg):
                fail_streak = 0
            else:
                fail_streak += 1
                if fail_streak == 3:
                    log("!! 连续3轮失败。可能微信掉登录/弹窗阻挡，需人工看 noVNC")
                if fail_streak >= 5:
                    log("连续5轮失败，重启 wechat-session 再试")
                    sh("systemctl restart wechat-session", 30)
                    fail_streak = 0
                    time.sleep(60)
        except Exception as e:  # noqa: BLE001
            log(f"!! 本轮异常：{type(e).__name__}: {e}")
        time.sleep(WARM_INTERVAL)


if __name__ == "__main__":
    if "--loop" in sys.argv:
        loop()
    else:
        cfg = load_cfg()
        ok = warm_once(cfg)
        print("RESULT:", "OK" if ok else "FAIL")