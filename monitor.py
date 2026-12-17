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

import datetime
import json
import os
import sys
import time
import urllib.request
import urllib.error

# 北京时间时区（UTC+8），GitHub Actions 默认 UTC，这里显式用北京时区显示时间
TZ_CN = datetime.timezone(datetime.timedelta(hours=8))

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

# 永续持仓量（szi）变化的最小阈值：变化幅度低于该值视为浮点抖动/数据噪音，不判定为加/减仓。
PERP_CHANGE_MIN_SZI = 1e-6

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
            "leverage": _get_leverage(pos),
        }
    return result


def _get_leverage(pos: dict) -> float:
    """从 position 里提取杠杆倍数（leverage.value）。"""
    lev = pos.get("leverage")
    if isinstance(lev, dict):
        try:
            return float(lev.get("value", 0) or 0)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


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
        # 稳定币（USDC 等）余额会因资金费/手续费结算频繁微调，
        # 不属于持仓信号，且会导致 snapshot 每次变化产生空 commit，故直接剔除不记录。
        if coin in STABLECOINS:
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
    """对比新旧快照，返回结构化事件列表。

    每个事件为 dict：
      - kind: 事件类型（开仓/平仓/加仓/减仓/方向反转/现货买入/现货卖出/现货清仓）
      - direction: "多" / "空" / "" （现货为 ""）
      - text: 人类可读的描述文本
    """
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
            events.append({
                "kind": "开仓",
                "direction": direction,
                "text": f"{coin} {direction} {abs(n['szi']):.4g} 名义 ${n['positionValue']:,.0f}",
            })
        elif o is not None and n is None:
            # 平仓
            direction = "多" if o["szi"] > 0 else "空"
            events.append({
                "kind": "平仓",
                "direction": direction,
                "text": f"{coin} {direction} {abs(o['szi']):.4g}",
            })
        else:
            # 持仓仍在，判断 加仓 / 减仓 / 方向反转
            o_szi, n_szi = o["szi"], n["szi"]
            o_dir = 1 if o_szi > 0 else (-1 if o_szi < 0 else 0)
            n_dir = 1 if n_szi > 0 else (-1 if n_szi < 0 else 0)
            if o_dir * n_dir < 0:
                # 方向反转（多转空 / 空转多）
                events.append({
                    "kind": "方向反转",
                    "direction": "多" if n_szi > 0 else "空",
                    "text": f"{coin} {'多' if o_szi > 0 else '空'}→{'多' if n_szi > 0 else '空'} {o_szi:.4g}→{n_szi:.4g}",
                })
            elif n_dir != 0 and abs(n_szi - o_szi) >= PERP_CHANGE_MIN_SZI:
                if abs(n_szi) > abs(o_szi):
                    events.append({
                        "kind": "加仓",
                        "direction": "多" if n_szi > 0 else "空",
                        "text": f"{coin} {'多' if n_szi > 0 else '空'} {abs(o_szi):.4g}→{abs(n_szi):.4g}",
                    })
                else:
                    events.append({
                        "kind": "减仓",
                        "direction": "多" if n_szi > 0 else "空",
                        "text": f"{coin} {'多' if n_szi > 0 else '空'} {abs(o_szi):.4g}→{abs(n_szi):.4g}",
                    })

    all_spots = set(old_spots) | set(new_spots)
    for coin in sorted(all_spots):
        # 稳定币余额变化非交易信号，直接跳过
        if coin in STABLECOINS:
            continue
        o = old_spots.get(coin)
        n = new_spots.get(coin)
        if o is None and n is not None:
            events.append({
                "kind": "现货买入",
                "direction": "",
                "text": f"{coin} {n['total']:.4g}",
            })
        elif o is not None and n is None:
            events.append({
                "kind": "现货清仓",
                "direction": "",
                "text": f"{coin} {o['total']:.4g}",
            })
        elif o is not None and n is not None and o["total"] != n["total"]:
            delta = n["total"] - o["total"]
            # 用美元等值变化过滤尘埃噪音（entryNtl 为持仓美元成本口径，近似）
            o_usd = abs(o.get("entryNtl", 0) or 0)
            n_usd = abs(n.get("entryNtl", 0) or 0)
            usd_delta = n_usd - o_usd
            if abs(usd_delta) < SPOT_CHANGE_MIN_USD:
                continue
            if delta > 0:
                events.append({
                    "kind": "现货买入",
                    "direction": "",
                    "text": f"{coin} {o['total']:.4g}→{n['total']:.4g} (Δ{delta:+.4g})",
                })
            else:
                events.append({
                    "kind": "现货卖出",
                    "direction": "",
                    "text": f"{coin} {o['total']:.4g}→{n['total']:.4g} (Δ{delta:+.4g})",
                })

    return events


# ---------------------------------------------------------------------------
# 飞书推送
# ---------------------------------------------------------------------------

# 事件类型 -> 标签颜色（飞书 lark_md 支持的颜色枚举）
# 方向着色：多 -> 绿，空 -> 红（绿涨红跌）；中性 -> 灰/蓝
KIND_COLOR = {
    "开仓": "green",
    "平仓": "grey",
    "加仓": "green",
    "减仓": "red",
    "方向反转": "orange",
    "现货买入": "green",
    "现货卖出": "red",
    "现货清仓": "grey",
}


def _event_line(ev: dict) -> str:
    """把单个事件渲染成一行 lark_md 文本，方向用彩色标签标注。"""
    kind = ev.get("kind", "")
    direction = ev.get("direction", "")
    text = ev.get("text", "")

    if direction == "多":
        color = "green"
    elif direction == "空":
        color = "red"
    else:
        color = KIND_COLOR.get(kind, "grey")

    label = kind if not direction else f"{kind}·{direction}"
    # lark_md 内联彩色文本
    tag_md = f"<font color={color}>{label}</font>"
    return f"{tag_md}  {text}"


def _fmt_pnl(pnl: float) -> str:
    """格式化浮动盈亏，带正负号和颜色（盈绿亏红）。"""
    if pnl > 0:
        return f"<font color=green>+${pnl:,.2f}</font>"
    if pnl < 0:
        return f"<font color=red>-${abs(pnl):,.2f}</font>"
    return "$0.00"


def _num(v: float) -> str:
    """紧凑数值格式化：整数不带小数，浮点保留有效位。"""
    if v == 0:
        return "0"
    a = abs(v)
    if a >= 1000:
        return f"{v:,.0f}"
    if a >= 100:
        return f"{v:,.2f}"
    if a >= 1:
        return f"{v:,.3g}"
    return f"{v:,.4g}"


def _position_row(coin: str, pos: dict) -> dict:
    """渲染一行永续持仓，返回一个 column_set 元素（方向+币种 / 持仓量 / 浮盈亏 三列对齐）。"""
    szi = pos.get("szi", 0)
    pnl = pos.get("unrealizedPnl", 0)
    entry_px = pos.get("entryPx", 0)
    liq_px = pos.get("liquidationPx", 0)
    lev = pos.get("leverage", 0)

    direction = "多" if szi > 0 else "空"
    dcolor = "green" if szi > 0 else "red"
    qty = _num(abs(szi))

    lev_str = f"{lev:g}x" if lev > 0 else "-"

    # 第一列：方向标签 + 币种（宽）
    col1 = (
        f"<font color={dcolor}>{direction}</font> **{coin}**\n"
        f"<font color=grey>开 {_num(entry_px)} · 强平 {_num(liq_px)} · {lev_str}</font>"
    )

    # 第二列：持仓量
    col2 = f"<font color=grey>持仓</font>\n**{qty}**"

    # 第三列：浮盈亏（右对齐）
    col3 = f"<font color=grey>浮盈亏</font>\n{_fmt_pnl(pnl)}"

    return {
        "tag": "column_set",
        "flex_mode": "none",
        "background_style": "default",
        "horizontal_spacing": "8px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 3,
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": col1}}],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": col2, "text_align": "right"}}],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 2,
                "vertical_align": "top",
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": col3, "text_align": "right"}}],
            },
        ],
    }


def _spot_row(coin: str, bal: dict) -> dict:
    """渲染一行现货持仓：币种 + 数量（右对齐）。"""
    total = bal.get("total", 0)
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "background_style": "default",
        "horizontal_spacing": "8px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 3,
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": f"<font color=grey>现货</font> **{coin}**"}},
                ],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 3,
                "vertical_align": "top",
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": f"**{_num(total)}**", "text_align": "right"}},
                ],
            },
        ],
    }


def _addr_heading(label: str) -> dict:
    """地址分区标题：带背景色块，增强模块感。"""
    return {
        "tag": "div",
        "text": {
            "tag": "lark_md",
            "content": f"**{label}**",
        },
    }


def build_card(events_by_addr: dict, current_states: dict) -> dict:
    """组装飞书卡片消息体（JSON 1.0 结构）。

    结构：
      - 顶部：本次变化（每地址一段，事件带彩色标签）
      - 下方：当前全量持仓（每地址一个分区，永续用三列对齐表格，现货单列）
    """
    now = datetime.datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S")
    total = sum(len(v) for v in events_by_addr.values())

    elements = []

    # --- 第一部分：本次变化 ---
    elements.append({
        "tag": "div",
        "text": {"tag": "lark_md", "content": f"**⚡ 本次变化 · {total} 项**"},
    })
    if total == 0:
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": "<font color=grey>本周期无仓位变化</font>"},
        })
    for label, evts in events_by_addr.items():
        if not evts:
            continue
        elements.append(_addr_heading(label))
        for ev in evts:
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": _event_line(ev)},
            })

    # --- 第二部分：当前全量持仓 ---
    elements.append({"tag": "hr"})
    elements.append({
        "tag": "div",
        "text": {"tag": "lark_md", "content": "**📋 当前持仓**"},
    })

    for label, addr in ADDRESSES.items():
        state = current_states.get(addr)
        if not state:
            continue

        perps = state.get("perps", {})
        spots = state.get("spots", {})

        elements.append(_addr_heading(label))

        # 永续持仓：三列对齐表格
        if perps:
            # 表头
            elements.append({
                "tag": "column_set",
                "flex_mode": "none",
                "background_style": "default",
                "horizontal_spacing": "8px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 3,
                        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "<font color=grey>标的</font>"}}],
                    },
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "<font color=grey>持仓</font>", "text_align": "right"}}],
                    },
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 2,
                        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "<font color=grey>浮盈亏</font>", "text_align": "right"}}],
                    },
                ],
            })
            for coin in sorted(perps.keys()):
                elements.append(_position_row(coin, perps[coin]))
        else:
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": "<font color=grey>· 永续：无持仓</font>"},
            })

        # 现货持仓（过滤稳定币）
        non_stable_spots = {k: v for k, v in spots.items() if k not in STABLECOINS}
        if non_stable_spots:
            for coin in sorted(non_stable_spots.keys()):
                elements.append(_spot_row(coin, non_stable_spots[coin]))

    card = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "red",
                "title": {
                    "tag": "plain_text",
                    "content": f"📡 Hyperliquid 持仓异动 · {now}",
                },
            },
            "elements": [
                *elements,
                {"tag": "hr"},
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": "多=绿 · 空=红 · 浮盈绿/浮亏红 · 开仓价/强平价/杠杆见标的行",
                        }
                    ],
                },
            ],
        },
    }
    return card


def send_feishu(card: dict) -> None:
    """向飞书群推送一张卡片消息。"""
    if not FEISHU_WEBHOOK:
        print("[warn] 未配置 FEISHU_WEBHOOK，跳过推送", file=sys.stderr)
        return
    req = urllib.request.Request(
        FEISHU_WEBHOOK,
        data=json.dumps(card).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError(f"飞书返回错误 code={data.get('code')}: {data.get('msg', '')}")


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
    events_by_addr = {}  # { 标签: [事件dict, ...] }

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
            if events:
                events_by_addr[label] = events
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

    if not events_by_addr:
        print("无变化，静默退出。")
        return

    # 打印检测到的变化
    print("检测到变化：")
    for label, evts in events_by_addr.items():
        for ev in evts:
            direction = ev["direction"] or ""
            print(f"  - 【{label}】{ev['kind']} {direction} {ev['text']}")

    try:
        card = build_card(events_by_addr, new_snap)
        send_feishu(card)
        print("已推送到飞书群。")
    except Exception as e:
        print(f"[error] 飞书推送失败: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
