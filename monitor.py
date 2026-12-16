#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Hyperliquid 三地址开平仓监控（飞书推送）

监控以下三个地址在 Hyperliquid 全部市场（主 DEX + xyz + io + 现货）的持仓变化，
检测到 开仓 / 平仓 / 加仓 / 减仓 / 方向反转 / 现货买卖 时，自动推送到飞书群。

由 GitHub Actions 定时运行：
  - 每次运行：扫描三个地址当前持仓 -> 读取 snapshot.json（上次状态）-> 对比
  - 有变化 -> 推送飞书 + 更新 snapshot.json 并提交回仓库
  - 无变化 -> 静默，不产生任何 commit
"""

import json
import os
import sys
import time
import urllib.request
import urllib.error

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

# 飞书群自定义机器人 Webhook（通过 GitHub Secret FEISHU_WEBHOOK 传入）
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK", "")

# 被监控的三个地址（标签 -> 地址）
ADDRESSES = {
    "A1 · 长跑波段王": "0x3e6805e8694bb2b717a828c1bfa32df5d6580cc9",
    "A8 · 生态套利手": "0x1e5cf44f64a66dae56104ed91bf15f6147200ac1",
    "S0 · 跨市场猎手": "0x5db22b067c3ec6a8435ec37555abeab44cd58a21",
}

# Hyperliquid Info API
INFO_URL = "https://api.hyperliquid.xyz/info"

# 快照文件路径（运行目录下）
SNAPSHOT_FILE = "snapshot.json"

# 稳定币列表：这些币种的现货余额会因资金费/手续费结算频繁微调，
# 不属于交易信号，忽略其现货余额变化（但永续持仓仍正常监控）。
STABLECOINS = {"USDC", "USDT", "USDE", "DAI", "FRAX", "PYUSD", "FDUSD", "TUSD", "USDX"}

# 现货余额变化的最小阈值（美元等值）：变化幅度低于该值视为噪音，不推送。
# 注意：现货 coin 的 total 是数量，这里用 entryNtl 或粗略判断。
SPOT_CHANGE_MIN_USD = 1.0

# ---------------------------------------------------------------------------
# Hyperliquid API 封装
# ---------------------------------------------------------------------------


def _post(body: dict) -> dict:
    """向 Hyperliquid Info API 发送 POST 请求并返回 JSON。"""
    req = urllib.request.Request(
        INFO_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')}") from e


def list_perp_dexes() -> list:
    """列出所有 perp dex 名称。返回列表，第一个元素为 ''（默认主 DEX）。"""
    data = _post({"type": "perpDexs"})
    dexes = [""]  # 主 DEX（第一个 perp dex）
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item.get("name"):
                dexes.append(item["name"])
    return dexes


def get_perp_positions(user: str, dex: str = "") -> dict:
    """获取某地址在指定 dex 上的永续持仓。

    返回: { coin: {"szi": float, "entryPx": float, "positionValue": float, ...} }
    """
    body = {"type": "clearinghouseState", "user": user}
    if dex:
        body["dex"] = dex
    data = _post(body)

    result = {}
    for ap in data.get("assetPositions", []):
        pos = ap.get("position", {})
        coin = pos.get("coin")
        if not coin:
            continue
        # Hyperliquid 返回的 coin 已自带 dex 前缀（如 "xyz:NVDA"、"io:OAI"），
        # 主 DEX 的 coin 无前缀，直接用即可，无需再手动加 dex 前缀。
        result[coin] = {
            "szi": float(pos.get("szi", "0") or 0),
            "entryPx": float(pos.get("entryPx", "0") or 0),
            "positionValue": float(pos.get("positionValue", "0") or 0),
            "unrealizedPnl": float(pos.get("unrealizedPnl", "0") or 0),
            "liquidationPx": float(pos.get("liquidationPx", "0") or 0),
        }
    return result


def get_spot_balances(user: str) -> dict:
    """获取某地址的现货余额。

    返回: { coin: {"total": float, "entryNtl": float} }
    """
    data = _post({"type": "spotClearinghouseState", "user": user})
    result = {}
    for bal in data.get("balances", []):
        coin = bal.get("coin")
        if not coin:
            continue
        total = float(bal.get("total", "0") or 0)
        # 过滤掉尘埃余额（< 0.01 的忽略，避免噪音）
        if abs(total) < 0.01:
            continue
        result[coin] = {
            "total": total,
            "entryNtl": float(bal.get("entryNtl", "0") or 0),
        }
    return result


def scan_address(user: str) -> dict:
    """扫描单个地址的全部持仓（永续 + 现货）。"""
    dexes = list_perp_dexes()
    perps = {}
    for dex in dexes:
        try:
            perps.update(get_perp_positions(user, dex))
        except Exception as e:
            print(f"  [warn] dex '{dex}' 查询失败: {e}", file=sys.stderr)
    spots = get_spot_balances(user)
    return {"perps": perps, "spots": spots}


# ---------------------------------------------------------------------------
# 变化检测
# ---------------------------------------------------------------------------


def compare(old: dict, new: dict) -> list:
    """对比新旧快照，返回变化描述列表（每条为一句话）。"""
    events = []

    old_perps = old.get("perps", {})
    new_perps = new.get("perps", {})
    old_spots = old.get("spots", {})
    new_spots = new.get("spots", {})

    all_coins = set(old_perps) | set(new_perps)
    for coin in sorted(all_coins):
        o = old_perps.get(coin)
        n = new_perps.get(coin)
        if o is None and n is not None:
            # 开仓
            direction = "多" if n["szi"] > 0 else "空"
            events.append(f"开仓 {coin} 方向:{direction} 数量:{abs(n['szi']):.4g} 名义:${n['positionValue']:,.2f}")
        elif o is not None and n is None:
            # 平仓
            direction = "多" if o["szi"] > 0 else "空"
            events.append(f"平仓 {coin} 方向:{direction} 数量:{abs(o['szi']):.4g}")
        else:
            # 持仓仍在，判断 加仓 / 减仓 / 方向反转
            o_szi, n_szi = o["szi"], n["szi"]
            o_dir = 1 if o_szi > 0 else (-1 if o_szi < 0 else 0)
            n_dir = 1 if n_szi > 0 else (-1 if n_szi < 0 else 0)
            if o_dir * n_dir < 0:
                # 方向反转（多转空 / 空转多）
                events.append(
                    f"方向反转 {coin} "
                    f"{'多' if o_szi > 0 else '空'}->{'多' if n_szi > 0 else '空'} "
                    f"数量:{o_szi:.4g}->{n_szi:.4g}"
                )
            elif n_dir != 0 and abs(n_szi) != abs(o_szi):
                if abs(n_szi) > abs(o_szi):
                    events.append(
                        f"加仓 {coin} 方向:{'多' if n_szi > 0 else '空'} "
                        f"数量:{abs(o_szi):.4g}->{abs(n_szi):.4g}"
                    )
                else:
                    events.append(
                        f"减仓 {coin} 方向:{'多' if n_szi > 0 else '空'} "
                        f"数量:{abs(o_szi):.4g}->{abs(n_szi):.4g}"
                    )

    all_spots = set(old_spots) | set(new_spots)
    for coin in sorted(all_spots):
        # 稳定币余额变化非交易信号，直接跳过
        if coin in STABLECOINS:
            continue
        o = old_spots.get(coin)
        n = new_spots.get(coin)
        if o is None and n is not None:
            events.append(f"现货买入 {coin} 数量:{n['total']:.4g}")
        elif o is not None and n is None:
            events.append(f"现货清仓 {coin} 数量:{o['total']:.4g}")
        elif o is not None and n is not None and o["total"] != n["total"]:
            delta = n["total"] - o["total"]
            # 用美元等值变化过滤尘埃噪音（entryNtl 为持仓美元成本口径，近似）
            o_usd = abs(o.get("entryNtl", 0) or 0)
            n_usd = abs(n.get("entryNtl", 0) or 0)
            usd_delta = n_usd - o_usd
            if abs(usd_delta) < SPOT_CHANGE_MIN_USD:
                continue
            action = "买入" if delta > 0 else "卖出"
            events.append(f"现货{action} {coin} 数量:{o['total']:.4g}->{n['total']:.4g} (Δ{delta:+.4g})")

    return events


# ---------------------------------------------------------------------------
# 飞书推送
# ---------------------------------------------------------------------------


def send_feishu(text: str) -> None:
    """向飞书群推送一条文本消息。"""
    if not FEISHU_WEBHOOK:
        print("[warn] 未配置 FEISHU_WEBHOOK，跳过推送", file=sys.stderr)
        return
    payload = {
        "msg_type": "text",
        "content": {"text": text},
    }
    req = urllib.request.Request(
        FEISHU_WEBHOOK,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def load_snapshot() -> dict:
    if os.path.exists(SNAPSHOT_FILE):
        with open(SNAPSHOT_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_snapshot(snap: dict) -> None:
    with open(SNAPSHOT_FILE, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)


def main() -> None:
    old_snap = load_snapshot()
    new_snap = {}
    all_events = []

    for label, addr in ADDRESSES.items():
        print(f"扫描 {label} ({addr}) ...")
        try:
            state = scan_address(addr)
        except Exception as e:
            print(f"  [error] 扫描失败: {e}", file=sys.stderr)
            continue
        new_snap[addr] = state

        old_state = old_snap.get(addr)
        if old_state:
            events = compare(old_state, state)
            for ev in events:
                all_events.append(f"【{label}】{ev}")
        else:
            # 首次扫描该地址，仅建基线，不推送
            print(f"  [info] 首次扫描，建立基线")

    # 判断是否为首次运行（旧快照为空）
    first_run = not old_snap

    # 保存新快照
    save_snapshot(new_snap)

    if first_run:
        print("首次运行：已建立基线快照 snapshot.json，本次不推送。")
        return

    if not all_events:
        print("无变化，静默退出。")
        return

    # 组装推送消息
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    header = f"📡 Hyperliquid 持仓异动提醒（{now}）\n" + "=" * 24 + "\n"
    body = "\n".join(f"• {ev}" for ev in all_events)
    text = header + body

    print("检测到变化：")
    for ev in all_events:
        print(f"  - {ev}")

    try:
        send_feishu(text)
        print("已推送到飞书群。")
    except Exception as e:
        print(f"[error] 飞书推送失败: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
