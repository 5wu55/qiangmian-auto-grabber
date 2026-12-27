#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
学校食堂自动抢面脚本（zn-yun 类订餐系统）
适配安卓 Termux 24 小时运行。

用法：
    python3 自动抢面.py --check              # 只查看菜单，不下单（安全）
    python3 自动抢面.py --run                # 常驻抢面，抢到自动退出
    python3 自动抢面.py --run --burst 55     # 冲刺模式：高频扫 55 秒后退出（供 cron 每分钟拉起）
    python3 自动抢面.py --orders             # 查看已有订单
    python3 自动抢面.py --token-test         # 只验证 token 是否有效
 python3 自动抢面.py --pay-pending        # 列出并自动支付未支付订单

依赖：仅 Python3 标准库。
"""

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "订餐配置.json")
STATE_PATH = os.path.join(HERE, "抢面状态.json")
LOG_PATH = os.path.join(HERE, "抢面日志.txt")
MAX_LOG_BYTES = 2 * 1024 * 1024  # 超过 2MB 自动轮转，防止撑满手机存储

PERIOD_KEYS = {0: "breakfastlist", 1: "lunchlist", 2: "supperlist", 3: "nightlist"}
PERIOD_NAMES = {0: "早餐", 1: "午餐", 2: "晚餐", 3: "夜宵"}


class TokenExpired(Exception):
    """token 失效。24 小时无人值守时不退出，等配置被更新后自动恢复。"""


# ---------------------------------------------------------------- 基础工具


def rotate_log():
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > MAX_LOG_BYTES:
            bak = LOG_PATH + ".1"
            if os.path.exists(bak):
                os.remove(bak)
            os.rename(LOG_PATH, bak)
    except OSError:
        pass


def log(msg, also_print=True):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    if also_print:
        print(line, flush=True)
    try:
        rotate_log()
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def notify(title, content):
    """抢到面时推手机通知。没装 termux-api 就静默降级为只写日志。"""
    log(f"★ {title}：{content}")
    if shutil.which("termux-notification"):
        try:
            subprocess.run(
                [
                    "termux-notification",
                    "--title", title,
                    "--content", content,
                    "--priority", "high",
                    "--id", "qiangmian",
                ],
                timeout=15,
                check=False,
            )
        except Exception:  # noqa: BLE001
            pass


def die(msg):
    log(f"[致命] {msg}")
    sys.exit(1)


# ---------------------------------------------------------------- token 自动接管


def looks_like_token(s):
    """校验一串文本是否为本系统的 JWT，是则返回纯 token，否则 None"""
    s = (s or "").strip()
    if s.lower().startswith("bearer "):
        s = s[7:].strip()
    parts = s.split(".")
    if len(parts) != 3 or len(s) < 60:
        return None
    try:
        import base64

        p = parts[1]
        p += "=" * (-len(p) % 4)
        d = json.loads(base64.urlsafe_b64decode(p))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(d, dict) or "loginId" not in d:
        return None
    return s


def read_clipboard():
    """读安卓剪贴板，需要 Termux:API"""
    if not shutil.which("termux-clipboard-get"):
        return None
    try:
        r = subprocess.run(
            ["termux-clipboard-get"], capture_output=True, text=True, timeout=10, check=False
        )
        return (r.stdout or "").strip() or None
    except Exception:  # noqa: BLE001
        return None


def save_token_to_config(token):
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        data["token"] = token
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:  # noqa: BLE001
        log(f"[写回配置文件失败] {e}")
        return False


def try_token_from_clipboard(cfg, api, announce=True):
    """从剪贴板自动接管新 token：你在微信 vConsole 里复制，脚本自己收。"""
    tok = looks_like_token(read_clipboard())
    if not tok:
        return False
    if tok == cfg.get("token"):
        return False
    cfg["token"] = tok
    api.refresh_token(tok)
    try:
        r = api._call("/m_login/authInfo", method="GET")
    except Exception as e:  # noqa: BLE001
        log(f"[剪贴板 token 校验失败，已丢弃] {e}")
        return False
    if r.get("code") != 0:
        log(f"[剪贴板 token 无效，已丢弃] {r.get('msg')}")
        return False
    save_token_to_config(tok)
    if announce:
        notify("token 已自动更新", f"已从剪贴板接管并写入配置，{r['data'].get('centerName')} 抢面恢复运行。")
    else:
        log(f"✓ 已从剪贴板接管 token（{r['data'].get('centerName')}）并写入配置。")
    return True


def load_config():
    if not os.path.exists(CONFIG_PATH):
        die(f"找不到配置文件：{CONFIG_PATH}")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("token", "clientId", "baseUrl", "centerId", "marketid", "employeeid"):
        if not cfg.get(key):
            die(f"配置项 {key} 为空，请先填写 {CONFIG_PATH}")
    cfg.setdefault("keywords", ["面"])
    cfg.setdefault("exclude_keywords", ["方便面", "面包", "面粉", "面筋"])
    # ---- 扫描窗口：学校可能一次放出 2 周、也可能只放几天，所以动态探测 ----
    cfg.setdefault("scan_max_days", 35)          # 最远探到起始日后 35 天
    cfg.setdefault("scan_stop_after_empty", 6)   # 连续 6 个自然日无菜就认定"后面还没放"
    cfg.setdefault("reprobe_interval", 600)      # 每 10 分钟重新探一次窗口，捕获新放的菜
    cfg.setdefault("poll_interval", 30)
    cfg.setdefault("hot_interval", 3)
    cfg.setdefault("ordertype", 1)  # 0早餐 1午餐 2晚餐 3夜宵
    cfg.setdefault("auto_refund", False)
    # 外部自动化工具（AutoX.js 等）写入 token 的文件路径，留空则不启用
    cfg.setdefault("token_file", "")
    # ---- openId 自动铸 token：微信里打开过订餐页后，服务端会缓存 openId，
    #      缓存有效期内脚本可自行换取全新 token，无需任何人工动作 ----
    cfg.setdefault("openId", "")
    cfg.setdefault("auto_mint", True)
    cfg.setdefault("mint_retry_interval", 300)   # 两次尝试的最小间隔（秒）
    cfg.setdefault("mint_refresh_hours", 1.6)    # 实测 expire_in=7199秒(2小时)，取80%主动换新
    # ---- 周四提速：全局每秒 5 个请求，并发扫描 + 前沿探测新放菜 ----
    cfg.setdefault("thursday_boost", True)
    cfg.setdefault("thursday_rps", 5)             # 周四总请求率上限（次/秒）
    cfg.setdefault("thursday_reprobe_interval", 30)  # 周四窗口重探间隔（秒）
    cfg.setdefault("thursday_cold_interval", 10)  # 周四无面日期的扫描间隔（秒）
    # 机会主义续期：token 还健康时也定期试铸，趁缓存热把有效期续满
    # （实测 openId 缓存仅活 3~13 分钟，token TTL 2 小时，必须抓住每个热窗口）
    cfg.setdefault("opportunistic_mint_interval", 600)
    return cfg


# ---------------------------------------------------------------- 状态持久化
# cron 冲刺模式下进程每分钟重启，铸 token 的节流状态必须落盘


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


# ---------------------------------------------------------------- openId 铸 token


def mint_token_raw(cfg, open_id, stu_id):
    """不带旧 Authorization，模拟未登录状态调 oauth/login（与前端首次登录一致）"""
    payload = {
        "clientId": cfg["clientId"],
        "grantType": "OpenId",
        "clientType": 3,
        "openId": open_id,
        "stuId": stu_id,
    }
    req = urllib.request.Request(
        cfg["baseUrl"].rstrip("/") + "/m_login/oauth/login",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "clientId": cfg["clientId"],
            "User-Agent": "Mozilla/5.0 (Linux; Android 13) MicroMessenger/8.0",
            "Referer": "https://weixin.zn-yun.com/",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def try_mint(cfg, api, state, force=False, announce=True):
    """尝试用 openId 铸新 token。成功返回 True 并已写入配置。

    服务端行为（实测）：微信里每次打开订餐页 → weChatPartner 把 openId 写入缓存；
    缓存存在时 oauth/login 直接签发新 token；缓存不存在返回
    "openId缓存不存在,请重新进入公众号"。缓存时长未知，脚本会持续记录冷热供观测。
    """
    open_id = (cfg.get("openId") or "").strip()
    if not open_id or not cfg.get("auto_mint", True):
        return False
    now = time.time()
    if not force and now - state.get("last_mint", 0) < float(cfg["mint_retry_interval"]):
        return False
    state["last_mint"] = now

    # 先带 stuId（与前端家长端第二次登录一致，token 绑定学生），失败再试 null
    for stu in (cfg.get("employeeid"), None):
        try:
            r = mint_token_raw(cfg, open_id, stu)
        except Exception as e:  # noqa: BLE001
            log(f"[铸token] 请求异常：{type(e).__name__}: {e}")
            save_state(state)
            return False
        if r.get("code") == 0 and (r.get("data") or {}).get("access_token"):
            tok = r["data"]["access_token"]
            cfg["token"] = tok
            api.refresh_token(tok)
            save_token_to_config(tok)
            state["token_issued_at"] = now
            state["mint_ok_count"] = state.get("mint_ok_count", 0) + 1
            save_state(state)
            msg = f"openId 缓存是热的，已自动铸出新 token（第 {state['mint_ok_count']} 次，stuId={stu}）"
            if announce:
                notify("token 已自动续期", msg)
            else:
                log("✓ " + msg)
            return True
        msg = r.get("msg") or ""
        if "缓存不存在" in msg:
            state["mint_cold_count"] = state.get("mint_cold_count", 0) + 1
            log(f"[铸token] 缓存冷（{msg}）——你在微信里打开一次订餐页即可焐热")
        else:
            log(f"[铸token] 失败：{msg}")
    save_state(state)
    return False



# ---------------------------------------------------------------- 周四提速


def boost_active(cfg):
    """周四全天提速；--boost-now 可强制开启用于验证"""
    if cfg.get("_force_boost"):
        return True
    return bool(cfg.get("thursday_boost", True)) and datetime.now().weekday() == 3


# ---------------------------------------------------------------- HTTP


class Api:
    def __init__(self, cfg):
        self.cfg = cfg
        self.base = cfg["baseUrl"].rstrip("/")
        self.headers = {
            "Authorization": "Bearer " + cfg["token"],
            "clientId": cfg["clientId"],
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Linux; Android 13) MicroMessenger/8.0",
            "Referer": "https://weixin.zn-yun.com/",
        }
        # 周四限速器（令牌桶）：全局每秒 N 个请求，跨线程共享
        self._rl_lock = threading.Lock()
        self._rl_tokens = float(cfg.get("thursday_rps", 5))
        self._rl_last = time.time()

    def _throttle(self):
        """仅在周四提速模式下限速，保证总请求率不超过 thursday_rps"""
        if not boost_active(self.cfg):
            return
        rps = max(1.0, float(self.cfg.get("thursday_rps", 5)))
        with self._rl_lock:
            now = time.time()
            self._rl_tokens = min(rps, self._rl_tokens + (now - self._rl_last) * rps)
            self._rl_last = now
            if self._rl_tokens < 1.0:
                wait = (1.0 - self._rl_tokens) / rps
                time.sleep(wait)
                self._rl_tokens = 0.0
                self._rl_last = time.time()
            else:
                self._rl_tokens -= 1.0

    def refresh_token(self, token):
        """热更新 token，无需重启进程"""
        self.cfg["token"] = token
        self.headers["Authorization"] = "Bearer " + token

    def _call(self, path, payload=None, method="POST", retry=2):
        url = self.base + path
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last = None
        for attempt in range(retry + 1):
            try:
                self._throttle()
                req = urllib.request.Request(url, data=data, headers=self.headers, method=method)
                with urllib.request.urlopen(req, timeout=25) as resp:
                    body = resp.read().decode("utf-8", "replace")
                obj = json.loads(body)
                # 部分接口用 200 包裹业务错误码，token 失效常表现为 code=401
                if isinstance(obj, dict) and str(obj.get("code")) in ("401", "403"):
                    raise TokenExpired(obj.get("msg") or "服务端返回鉴权失败")
                return obj
            except TokenExpired:
                raise
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")
                if e.code in (401, 403):
                    raise TokenExpired(f"HTTP {e.code} {body[:120]}")
                last = f"HTTP {e.code}: {body[:200]}"
            except Exception as e:  # noqa: BLE001
                last = f"{type(e).__name__}: {e}"
            if attempt < retry:
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"请求 {path} 失败：{last}")

    # ---- 业务接口（均从前端代码逆向确认） ----

    def start_day(self, cfg):
        r = self._call(
            "/orderFood/getStartDay",
            {"centerId": cfg["centerId"], "marketid": cfg["marketid"], "employeeid": cfg["employeeid"]},
        )
        if r.get("code") != 0:
            raise RuntimeError(f"getStartDay: {r.get('msg')}")
        return r["data"]

    def menu(self, cfg, orderdate):
        r = self._call(
            "/orderFood/getXdMenuBookList",
            {
                "marketid": cfg["marketid"],
                "centerId": cfg["centerId"],
                "employeeid": cfg["employeeid"],
                "orderdate": orderdate,
            },
        )
        if r.get("code") != 0:
            return None, r.get("msg")
        return r.get("data") or {}, None

    def orders(self, cfg, current=1, size=10):
        r = self._call(
            "/orderFood/getOrderMobileList",
            {
                "centerId": cfg["centerId"],
                "marketid": cfg["marketid"],
                "employeeid": cfg["employeeid"],
                "current": current,
                "size": size,
            },
        )
        return (r.get("data") or {}).get("records") or []

    def order_menus(self, cfg, size=60):
        """按菜品粒度的已订记录，含 orderdate / id / menuid / dishesname"""
        r = self._call(
            "/orderFood/getOrderMenuMobileList",
            {
                "centerId": cfg["centerId"],
                "marketid": cfg["marketid"],
                "employeeid": cfg["employeeid"],
                "current": 1,
                "size": size,
            },
        )
        return (r.get("data") or {}).get("records") or []

    def refund_menu(self, cfg, record_ids):
        """精确退掉指定的某几条已订菜品（对应前端 orderBackMenu）"""
        return self._call(
            "/orderFood/orderBackMenu",
            {
                "tctype": 0,
                "id": record_ids,
                "centerId": cfg["centerId"],
                "operator": cfg.get("studentNo", ""),
                "employeeId": cfg["employeeid"],
            },
        )

    def submit(self, cfg, items, total_amount):
        return self._call(
            "/orderFood/saveOrderList",
            {
                "centerId": cfg["centerId"],
                "employeeid": cfg["employeeid"],
                "totalamount": total_amount,
                "ydtype": 0,
                "orderlist": items,
                "marketid": cfg["marketid"],
            },
        )

    def pay_order(self, cfg, orderno, online=False):
        """支付订单。online=False 走免密/余额通道；True 会返回微信JSAPI参数（需真实付款）"""
        payload = {
            "centerId": cfg["centerId"],
            "emplyeeid": cfg["employeeid"],  # 前端原始字段名就少个 l，照抄
            "orderno": orderno,
            "openid": cfg.get("openId", ""),
        }
        if online:
            payload["payType"] = 1
            payload["weChatCode"] = "ID_Deposit"
        return self._call("/orderFood/payOrderList", payload)


# ---------------------------------------------------------------- 业务逻辑


def match_keyword(name, cfg):
    """命中关键词且不在排除词里，才算'面'"""
    if any(x in name for x in cfg["exclude_keywords"]):
        return False
    return any(k in name for k in cfg["keywords"])


def available_count(dish):
    """可订份数，照抄前端算法：min(kdcount, zdcount - ydcount)"""
    try:
        kd = int(dish.get("kdcount") or 0)
    except (TypeError, ValueError):
        kd = 1  # 前端逻辑：kdcount 为空时按 1 处理
    try:
        remain = int(dish.get("zdcount") or 0) - int(dish.get("ydcount") or 0)
    except (TypeError, ValueError):
        remain = 0
    return max(0, min(kd, remain))


def build_order_item(dish, ordertype):
    """提交时前端会删掉 menuprice / menuAmount / menuName，这里直接不带上"""
    return {
        "menuid": dish["id"],
        "ordertype": ordertype,
        "ordernumber": 1,
        "orderdate": dish["orderdate"],
        "cptype": dish.get("cptype"),
        "zdcount": dish.get("zdcount"),
        "ydcount": dish.get("ydcount"),
        "ordercount": dish.get("ordercount"),
        "kdcount": dish.get("kdcount"),
    }


def _tag(d):
    """菜品状态标签：可订份数 / 抢完(已订/限量) / 本人已订"""
    if int(d.get("ordercount") or 0) > 0:
        return "本人已订"
    av = available_count(d)
    if av > 0:
        return f"可订{av}"
    return f"抢完{d.get('ydcount')}/{d.get('zdcount')}"


def scan_day(api, cfg, day, quiet=False):
    """返回 (可下单的命中菜品, 该时段全部菜品, 错误信息, 是否出现过'抢完的面')"""
    data, err = api.menu(cfg, day)
    if err:
        return [], [], err, False
    if data is None:
        return [], [], "无数据", False
    dishes = data.get(PERIOD_KEYS[cfg["ordertype"]]) or []
    hits = []
    sold_out_hit = False
    for d in dishes:
        name = d.get("dishesname") or ""
        if not match_keyword(name, cfg):
            continue
        if int(d.get("ordercount") or 0) > 0:
            if not quiet:
                log(f"  {day} 「{name}」本人已订过，跳过")
            continue
        if available_count(d) <= 0:
            sold_out_hit = True  # 面出现但抢光 —— 有人退餐就会放出来，必须高频盯
            if not quiet:
                log(f"  {day} 「{name}」已售罄，持续盯守中（有人退订即抢）")
            continue
        hits.append(d)
    return hits, dishes, None, sold_out_hit


def already_ordered_this_period(dishes):
    """部分学校规则：同一时段已订过任意菜品，必须先退餐才能改订（由配置 refund_before_grab 控制）"""
    return [d for d in dishes if int(d.get("ordercount") or 0) > 0]


def find_my_order_record(api, cfg, day):
    """找到本人在该日期该时段已订的那条记录（用于精确退餐/回滚）"""
    want = str(cfg["ordertype"])
    for r in api.order_menus(cfg):
        if r.get("orderdate") != day:
            continue
        if str(r.get("ordertype")) != want:
            continue
        if str(r.get("orderstatus")) not in ("0", "None", ""):
            continue
        return r
    return None


def pay_pending_orders(api, cfg, reason=""):
    """把"未支付"订单尝试自动支付掉（0元/余额单服务端直接标记；
    若接口回 JSAPI 参数说明要真实微信付款，只能告警人工）。返回处理成功数。"""
    try:
        recs = api.order_menus(cfg, size=30)
        orders = api.orders(cfg, size=20)
    except TokenExpired:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"[支付] 查询订单失败：{e}")
        return 0
    on = {o.get("id"): o.get("orderno") for o in orders if o.get("id")}
    pend = {}
    for r in recs:
        if str(r.get("payflag")) == "1":
            continue
        if str(r.get("orderstatus")) not in ("0", "None", ""):
            continue
        od = on.get(r.get("orderid"))
        if od:
            pend[od] = r.get("dishesname") or ""
    if not pend:
        return 0
    done = 0
    for od, nm in pend.items():
        for online in (False, True):
            try:
                pr = api.pay_order(cfg, od, online=online)
            except TokenExpired:
                raise
            except Exception as e:  # noqa: BLE001
                log(f"[支付] payOrderList {od} 异常：{e}")
                break
            data = pr.get("data")
            if pr.get("code") == 0 and isinstance(data, dict) and (data.get("appId") or data.get("package")):
                log(f"[支付] 订单 {od}「{nm}」需要真实微信支付，脚本无法代付")
                notify("订单需手动付款", f"「{nm}」订单 {od} 需实际支付，请尽快到微信订餐页付款，否则可能被取消")
                break
            if pr.get("code") == 0:
                done += 1
                log(f"[支付] ✅ 订单 {od}「{nm}」已支付（{reason}）")
                break
            log(f"[支付] {od} {'在线' if online else '免密'}通道回：{pr.get('msg')}"
                + ("，改试在线支付" if not online else "，放弃"))
    return done


def check_new_order_paid(api, cfg, orderno, day, name):
    """下单成功后复核支付状态；未支付则自动补付，仍不行就告警"""
    try:
        orders = api.orders(cfg, size=5)
        oid = next((o.get("id") for o in orders if o.get("orderno") == orderno), "")
        if not oid:
            return
        recs = api.order_menus(cfg, size=15)
        mine = [x for x in recs if x.get("orderid") == oid]
        if mine and any(str(x.get("payflag")) != "1" for x in mine):
            log("⚠ 新订单处于未支付状态，尝试自动支付…")
            pay_pending_orders(api, cfg, "新单补付")
            recs2 = api.order_menus(cfg, size=15)
            still = [x for x in recs2 if x.get("orderid") == oid and str(x.get("payflag")) != "1"]
            if still:
                notify("订单未支付", f"{day}「{name}」订单 {orderno} 仍待支付，请到微信订餐页手动付款！")
    except TokenExpired:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"⚠ 支付状态复核失败（不影响下单结果）：{e}")


def do_order(api, cfg, day, dish, restore=None):
    """下单。restore 非空时，失败会自动把原来那份订回去。"""
    name = dish.get("dishesname")
    price = float(dish.get("dishprice") or 0)
    item = build_order_item(dish, cfg["ordertype"])
    log(f"→ 正在下单：{day} {PERIOD_NAMES[cfg['ordertype']]} 「{name}」 ￥{price:.2f}")
    try:
        r = api.submit(cfg, [item], round(price, 2))
    except TokenExpired:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"× 下单异常：{e}")
        rollback(api, cfg, day, restore)
        return False
    if r.get("code") == 0:
        orderno = (r.get("data") or {}).get("orderno", "")
        check_new_order_paid(api, cfg, orderno, day, name)
        notify("抢面成功", f"{day} {PERIOD_NAMES[cfg['ordertype']]}「{name}」订单号 {orderno}")
        return True
    msg = r.get("msg") or ""
    log(f"× 下单失败：{msg}")
    if "未支付订单" in msg:
        log("  存在未支付订单挡路，尝试自动支付清障…")
        if pay_pending_orders(api, cfg, "清障"):
            log("  清障成功，重试下单…")
            try:
                r = api.submit(cfg, [item], round(price, 2))
                if r.get("code") == 0:
                    orderno = (r.get("data") or {}).get("orderno", "")
                    check_new_order_paid(api, cfg, orderno, day, name)
                    notify("抢面成功", f"{day} {PERIOD_NAMES[cfg['ordertype']]}「{name}」订单号 {orderno}（清障后补单）")
                    return True
                log(f"× 清障后重试仍失败：{r.get('msg')}")
            except TokenExpired:
                raise
            except Exception as e:  # noqa: BLE001
                log(f"× 清障后重试异常：{e}")
        else:
            log("  未支付订单无法自动处理，需要人工到订餐页付款。")
            notify("下单被未支付订单挡住", f"{day}「{name}」：{msg}")
    rollback(api, cfg, day, restore)
    return False


def rollback(api, cfg, day, restore):
    """抢面失败后，把之前退掉的那份原样订回来"""
    if not restore:
        return
    log(f"↩ 正在回滚：把 {day}「{restore.get('dishesname')}」订回去…")
    dish = {
        "id": restore.get("menuid"),
        "orderdate": day,
        "dishprice": float(restore.get("dishprice") or 0),
        "cptype": restore.get("cptype"),
        "zdcount": restore.get("zdcount"),
        "ydcount": restore.get("ydcount"),
        "ordercount": 0,
        "kdcount": restore.get("kdcount") or "1",
    }
    item = build_order_item(dish, cfg["ordertype"])
    try:
        r = api.submit(cfg, [item], round(float(dish["dishprice"]), 2))
        if r.get("code") == 0:
            log(f"✓ 回滚成功，{day} 已恢复为「{restore.get('dishesname')}」")
        else:
            notify("!! 回滚失败", f"{day} 原菜品未能订回，请立刻手动去订餐页补订一餐！")
    except TokenExpired:
        raise
    except Exception as e:  # noqa: BLE001
        notify("!! 回滚异常", f"{day} {e} 请立刻手动去订餐页补订一餐！")


def handle_refund_block(api, cfg, day, dishes):
    """命中'当前时段已预订菜品'限制时的处理。
    返回 (是否放行, 需要回滚的原订单记录)"""
    blocked = already_ordered_this_period(dishes)
    if not blocked:
        return True, None
    names = "、".join(b.get("dishesname", "?") for b in blocked)
    if not cfg["auto_refund"]:
        log(f"! {day} {PERIOD_NAMES[cfg['ordertype']]}已订「{names}」，本校规则要求先退餐才能改订。")
        log("  未开启自动退餐（auto_refund=false），本轮跳过。")
        return False, None

    rec = find_my_order_record(api, cfg, day)
    if not rec:
        log(f"! {day} 检测到已订「{names}」，但查不到对应订单明细，为安全起见不退餐，跳过。")
        return False, None

    log(f"! {day} 已订「{rec.get('dishesname')}」，先精确退掉这一份再抢面（失败会自动订回）。")
    try:
        r = api.refund_menu(cfg, [rec["id"]])
    except TokenExpired:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"  退餐异常：{e}，跳过本日")
        return False, None
    if r.get("code") != 0:
        log(f"  退餐失败：{r.get('msg')}，跳过本日")
        return False, None
    log(f"  已退 {day}「{rec.get('dishesname')}」")
    time.sleep(0.4)
    return True, rec


_PROBE = {"days": [], "at": 0.0, "start": None}


def probe_window(api, cfg, quiet=False):
    """动态探测开放订餐的日期窗口。

    学校可能一次放出两周、也可能只放三五天，所以不能写死天数：
    从 getStartDay 的 startdate 起逐日往后探，遇到连续 scan_stop_after_empty
    个自然日都没菜，就认定"更后面的还没放出来"，停止探测。
    结果缓存 reprobe_interval 秒，避免每轮都白发几十个请求。
    """
    now = time.time()
    cache_ttl = float(cfg["thursday_reprobe_interval"] if boost_active(cfg) else cfg["reprobe_interval"])
    if _PROBE["days"] and now - _PROBE["at"] < cache_ttl:
        return _PROBE["days"]

    sd = api.start_day(cfg)
    start = sd.get("startdate")
    cancel = sd.get("cancledate")
    if not start:
        log("拿不到可订起始日期")
        _PROBE["at"] = now
        return _PROBE["days"]
    try:
        d0 = datetime.strptime(start, "%Y-%m-%d").date()
    except ValueError:
        log(f"起始日期格式异常：{start}")
        _PROBE["at"] = now
        return _PROBE["days"]

    max_days = int(cfg["scan_max_days"])
    stop_after = int(cfg["scan_stop_after_empty"])
    active, empty_run, probed = [], 0, 0
    for i in range(max_days):
        day = (d0 + timedelta(days=i)).isoformat()
        data, err = api.menu(cfg, day)
        probed += 1
        if err:
            # "非可订餐日期" 属于正常边界，不算异常
            if not quiet and "非可订餐" not in str(err):
                log(f"  探测 {day} 失败（{err}）")
            empty_run += 1
        elif not (data.get(PERIOD_KEYS[cfg["ordertype"]]) or []):
            empty_run += 1
        else:
            active.append(day)
            empty_run = 0
        if empty_run >= stop_after and active:
            break
        if empty_run >= stop_after + 4 and not active:
            break

    _PROBE.update({"days": active, "at": now, "start": start})
    if not quiet:
        span = f"{active[0]} ~ {active[-1]}" if active else "（暂无任何一天放菜）"
        log(
            f"开放窗口探测：起始日 {start}，退餐截止 {cancel}，"
            f"探了 {probed} 天，已放菜 {len(active)} 天 {span}"
        )
        if len(active) >= 10:
            log("  （本次放菜 ≥10 天，符合'一次放两周'的情况）")
    return active


_DAY_STATE = {}  # day -> {"sold_noodle": bool, "last": 扫描时间}


def _frontier_check(api, cfg, days):
    """周四：探测窗口边缘的下一天。一旦放出新菜，立即重探整个窗口。
    这样新日期放菜的发现延迟从'缓存10分钟'降到'一轮之内'。"""
    try:
        last = datetime.strptime(max(days), "%Y-%m-%d").date()
    except ValueError:
        return
    nxt = (last + timedelta(days=1)).isoformat()
    data, err = api.menu(cfg, nxt)
    if not err and (data.get(PERIOD_KEYS[cfg["ordertype"]]) or []):
        log(f"  [前沿] {nxt} 放出新菜！立即重探窗口")
        _PROBE["at"] = 0.0


def run_once(api, cfg, quiet=False, force_reprobe=False):
    """扫一轮。返回 'ordered' / 'hot'(面出现但被抢完) / 'cold'(没面)"""
    if force_reprobe:
        _PROBE["at"] = 0.0
    days = probe_window(api, cfg, quiet=quiet)
    if not days:
        return "cold"

    boost = boost_active(cfg)
    if boost:
        # 周四：并发扫描 + 预算优先给有面的日期 + 前沿探测新放菜
        _frontier_check(api, cfg, days)
        days = probe_window(api, cfg, quiet=True)
        now = time.time()
        cold_gap = float(cfg["thursday_cold_interval"])
        scan_days = [
            d for d in days
            if _DAY_STATE.get(d, {}).get("sold_noodle", True)
            or now - _DAY_STATE.get(d, {}).get("last", 0) >= cold_gap
        ]
        if not scan_days:
            scan_days = days[:1]
        with ThreadPoolExecutor(max_workers=min(8, len(scan_days))) as ex:
            results = list(ex.map(lambda d: (d, scan_day(api, cfg, d, quiet=True)), scan_days))
    else:
        results = [(d, scan_day(api, cfg, d)) for d in days]

    hot = False
    for day, (hits, dishes, err, sold_out_hit) in results:
        st = _DAY_STATE.setdefault(day, {})
        st["last"] = time.time()
        st["sold_noodle"] = sold_out_hit
        if err:
            if not quiet:
                log(f"  {day} 跳过（{err}）")
            continue
        if not dishes:
            # 窗口内忽然变空（可能整批被撤），标记下轮重探
            _PROBE["at"] = 0.0
            if not quiet:
                log(f"  {day} 菜品被撤空，下轮重新探测窗口")
            continue
        if sold_out_hit:
            hot = True
        if not quiet:
            summary = "、".join(f"{d.get('dishesname')}[{_tag(d)}]" for d in dishes)
            log(f"  {day} {PERIOD_NAMES[cfg['ordertype']]}：{summary}")
        if not hits:
            continue
        restore = None
        if cfg.get("refund_before_grab", False):
            ok, restore = handle_refund_block(api, cfg, day, dishes)
            if not ok:
                continue
        for dish in hits:
            if do_order(api, cfg, day, dish, restore=restore):
                return "ordered"
            restore = None  # 已回滚过，后续重试不再重复退餐
    return "hot" if hot else "cold"


# ---------------------------------------------------------------- 主循环


_TOKEN_FILE_STATE = {"mtime": 0.0}


def ingest_token_file(cfg, api):
    """从外部 token 文件接管新 token（供 AutoX.js 等自动化工具写入）。

    文件内容可以是纯 token，也可以是 `Bearer xxx`，允许带首尾空白。
    只有 mtime 变化时才读，避免每轮都做磁盘 IO。
    """
    path = (cfg.get("token_file") or "").strip()
    if not path:
        return False
    path = os.path.expanduser(path)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False
    if mtime == _TOKEN_FILE_STATE["mtime"]:
        return False
    _TOKEN_FILE_STATE["mtime"] = mtime
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except OSError as e:
        log(f"[token 文件读取失败] {e}")
        return False

    tok = looks_like_token(raw)
    if not tok:
        log(f"[token 文件内容不是合法 JWT，已忽略] {path}")
        return False
    if tok == cfg.get("token"):
        return False

    cfg["token"] = tok
    api.refresh_token(tok)
    try:
        r = api._call("/m_login/authInfo", method="GET")
    except TokenExpired:
        log("[token 文件里的 token 已失效，已丢弃]")
        return False
    except Exception as e:  # noqa: BLE001
        log(f"[token 文件校验异常] {e}")
        return False
    if r.get("code") != 0:
        log(f"[token 文件里的 token 无效，已丢弃] {r.get('msg')}")
        return False

    save_token_to_config(tok)
    notify("token 已自动更新", f"从 token 文件接管成功，{r['data'].get('centerName')} 抢面恢复运行。")
    return True


def hot_reload(api, cfg, last_mtime, token_broken):
    """检测配置文件变化，热更新 token（24h 无人值守的关键）"""
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        return cfg, last_mtime, token_broken
    if mtime == last_mtime:
        return cfg, last_mtime, token_broken
    try:
        new = load_config()
    except Exception as e:  # noqa: BLE001
        log(f"[配置热重载失败，沿用旧配置] {e}")
        return cfg, mtime, token_broken
    api.refresh_token(new["token"])
    api.base = new["baseUrl"].rstrip("/")
    if token_broken:
        log("[配置已更新] 检测到新 token，恢复抢面。")
    else:
        log("[配置已热重载] 关键词/间隔等设置已生效。")
    return new, mtime, False


def main():
    ap = argparse.ArgumentParser(description="学校食堂自动抢面")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="只看菜单，不下单")
    g.add_argument("--run", action="store_true", help="轮询抢面")
    g.add_argument("--orders", action="store_true", help="查看最近订单")
    g.add_argument("--token-test", action="store_true", help="只验证 token 是否有效")
    g.add_argument("--grab-token", action="store_true", help="从剪贴板读取 token 并写入配置")
    g.add_argument("--mint", action="store_true", help="立即尝试用 openId 铸新 token（探测缓存冷热）")
    g.add_argument("--pay-pending", action="store_true", help="列出并尝试自动支付未支付订单")
    ap.add_argument("--burst", type=float, default=0, help="冲刺秒数：高频扫这么久就退出（cron 模式用）")
    ap.add_argument("--once", action="store_true", help="配合 --run，只扫一轮就退出")
    ap.add_argument("--days", type=int, help="覆盖 scan_max_days（最远探测天数）")
    ap.add_argument("--reprobe", action="store_true", help="强制重新探测开放窗口，不用缓存")
    ap.add_argument("--interval", type=float, help="覆盖配置里的轮询秒数")
    ap.add_argument("--keyword", action="append", help="追加匹配关键词，可多次")
    ap.add_argument("--verbose", action="store_true", help="每轮都打印完整菜单")
    ap.add_argument("--keep-going", action="store_true", help="抢到后不退出，继续盯其余日期（云端常驻用）")
    ap.add_argument("--boost-now", action="store_true", help="立即启用周四提速模式（验证用，不限周四）")
    args = ap.parse_args()

    cfg = load_config()
    if args.days:
        cfg["scan_max_days"] = args.days
    if args.interval:
        cfg["poll_interval"] = args.interval
    if args.keyword:
        cfg["keywords"] = list(dict.fromkeys(cfg["keywords"] + args.keyword))
    if args.boost_now:
        cfg["_force_boost"] = True

    api = Api(cfg)

    if args.pay_pending:
        n = pay_pending_orders(api, cfg, "手动")
        log(f"--pay-pending 完成：处理掉 {n} 笔未支付订单" if n else "--pay-pending：当前没有需要支付的未支付订单")
        return

    if args.mint:
        st = load_state()
        if not cfg.get("openId"):
            die("配置里没有 openId，无法铸 token")
        log("立即尝试用 openId 铸新 token…")
        if try_mint(cfg, api, st, force=True, announce=False):
            log("✓ 成功！openId 缓存是热的，新 token 已写入配置。跑 --token-test 可复核。")
        else:
            log("× 本次未铸出。若日志显示'缓存冷'，在微信里打开一次订餐页后马上再跑本命令。")
        return

    if args.grab_token:
        if not shutil.which("termux-clipboard-get"):
            die("需要 Termux:API 才能读剪贴板，请先执行：pkg install -y termux-api")
        log("请在微信 vConsole 里复制 token，10 秒后开始读取剪贴板…")
        time.sleep(10)
        if try_token_from_clipboard(cfg, api, announce=False):
            log("✓ 完成，已写入配置文件。")
        else:
            log("× 剪贴板里没有识别到有效 token（需为三段式 JWT 且含 loginId）。")
        return

    if args.token_test:
        try:
            r = api._call("/m_login/authInfo", method="GET")
            if r.get("code") == 0:
                d = r["data"]
                log(f"✓ token 有效　{d.get('centerName')}　{d.get('nickName')}　clientType={d.get('clientType')}")
            else:
                log(f"× token 无效：{r.get('msg')}")
        except TokenExpired as e:
            log(f"× token 已过期：{e}")
        except Exception as e:  # noqa: BLE001
            log(f"× 校验失败：{e}")
        return

    if args.orders:
        try:
            rows = api.orders(cfg, size=15)
        except TokenExpired:
            die("token 已过期。请先取新 token：微信里打开订餐页 → 连点标题10次开 vConsole → "
                "Console 里执行 copy(sessionStorage.token) → 回来跑 --grab-token")
        for o in rows:
            log(
                f"{o.get('ordertime')}  {o.get('name')}  ￥{o.get('ordertotalamount')}  "
                f"状态{o.get('orderstate')}  {o.get('orderno')}"
            )
        return

    if args.check:
        log("=== 只读检查模式（不会下单）===")
        try:
            run_once(api, cfg, force_reprobe=True)
        except TokenExpired as e:
            log(f"[token 失效] {e}")
            die("token 已过期。请先取新 token：微信里打开订餐页 → 连点标题10次开 vConsole → "
                "Console 里执行 copy(sessionStorage.token) → 回来跑 --grab-token")
        log("检查结束。确认无误后用 --run 开抢。")
        return

    hot_interval = float(cfg.get("hot_interval", 3))
    mode = f"冲刺 {args.burst:.0f} 秒" if args.burst else "常驻"
    log(f"=== 开始抢面（{mode}） 关键词={cfg['keywords']} 排除={cfg['exclude_keywords']} auto_refund={cfg['auto_refund']} ===")
    log(f"轮询：无面 {cfg['poll_interval']} 秒 / 有面但抢完 {hot_interval} 秒")
    if cfg.get("thursday_boost", True):
        log(f"周四提速：全天 {cfg['thursday_rps']} 次/秒（并发扫描+前沿探测），窗口重探 {cfg['thursday_reprobe_interval']} 秒")
    if boost_active(cfg):
        log("★ 当前处于周四提速模式")

    last_mtime = os.path.getmtime(CONFIG_PATH)
    token_broken = False
    token_wait_until = 0.0
    deadline = time.time() + args.burst if args.burst else None
    rounds = 0
    state = load_state()
    state.setdefault("token_issued_at", time.time())  # 首次运行以当前时间为基准

    while True:
        rounds += 1
        cfg, last_mtime, token_broken = hot_reload(api, cfg, last_mtime, token_broken)

        # 外部自动化工具（AutoX.js 等）写入的 token 文件，优先级最高
        try:
            if ingest_token_file(cfg, api):
                token_broken = False
                state["token_issued_at"] = time.time()
                save_state(state)
                log("[token 已从文件自动接管] 继续抢面。")
        except Exception as e:  # noqa: BLE001
            log(f"[token 文件接管异常] {type(e).__name__}: {e}")

        # openId 自动铸 token：token 已失效，或使用时长接近 TTL 时主动换新
        age_h = (time.time() - state.get("token_issued_at", 0)) / 3600
        if token_broken or age_h >= float(cfg["mint_refresh_hours"]):
            if try_mint(cfg, api, state):
                token_broken = False
                log(f"[铸token] 成功，token 已自动换新（上一枚用了 {age_h:.1f} 小时）。")
                continue

        # 机会主义续期：token 健康时也每 10 分钟试铸一次，抓住任何缓存热窗口
        if not token_broken and time.time() - state.get("last_opportunistic", 0) >= float(cfg["opportunistic_mint_interval"]):
            state["last_opportunistic"] = time.time()
            save_state(state)
            if try_mint(cfg, api, state):
                log("[铸token] 机会主义续期成功，已趁缓存热把有效期续满。")

        # token 失效：不退出。依次尝试 token 文件 / 剪贴板，再降频等配置被更新
        if token_broken:
            if cfg.get("clipboard_token", True) and try_token_from_clipboard(cfg, api):
                token_broken = False
                log("[token 已自动恢复] 继续抢面。")
                continue
            if time.time() < token_wait_until:
                time.sleep(10)
            else:
                token_wait_until = time.time() + 300
                log("  仍无有效 token。复制新 token 到剪贴板即可被自动接管，或改配置文件。")
            if deadline and time.time() >= deadline:
                log("冲刺时间到（token 仍失效），退出。")
                return
            continue

        status = "cold"
        try:
            quiet = rounds > 1 and not args.verbose and not args.burst
            status = run_once(api, cfg, quiet=quiet, force_reprobe=args.reprobe)
            if status == "ordered":
                if args.keep_going:
                    log("★ 已抢到一份面，继续盯其余日期（已订的会自动跳过）。")
                else:
                    log("★ 已抢到面，任务完成，脚本退出。")
                    return
        except TokenExpired as e:
            log(f"[token 失效] {e}")
            if try_mint(cfg, api, state, force=True):
                log("[token 已自动恢复] openId 铸 token 成功，继续抢面。")
                continue
            if cfg.get("clipboard_token", True) and try_token_from_clipboard(cfg, api):
                state["token_issued_at"] = time.time()
                save_state(state)
                log("[token 已自动恢复] 从剪贴板接管成功，继续抢面。")
                continue
            token_broken = True
            token_wait_until = time.time() + 300
            notify(
                "!! token 已过期",
                "抢面已暂停。在微信 vConsole 里复制新 token，脚本会自动从剪贴板接管；"
                "或手动改配置文件。",
            )
            log("  不退出：持续尝试从剪贴板接管新 token，并每 5 分钟检查配置文件。")
            continue
        except RuntimeError as e:
            log(f"[网络/接口异常] {e}")
        except Exception as e:  # noqa: BLE001
            log(f"[未预期异常] {type(e).__name__}: {e}")

        if args.once:
            log(f"--once 指定，单轮结束退出（结果：{status}）。")
            return
        if deadline and time.time() >= deadline:
            log(f"冲刺时间到，退出（结果：{status}）。cron 下一分钟会再拉起。")
            return

        if boost_active(cfg):
            # 周四提速：不靠 sleep 控速，由 Api 内的令牌桶全局限速到 thursday_rps
            gap = 0.05
            jitter = random.uniform(0, 0.05)
        else:
            gap = hot_interval if status == "hot" else cfg["poll_interval"]
            jitter = random.uniform(0, 1.0)
        if deadline:
            gap = min(gap, max(0.05, deadline - time.time()))
        time.sleep(gap + jitter)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("手动停止。")
