# Hyperliquid 三地址开平仓监控（飞书推送）

监控以下三个地址在 Hyperliquid 全部市场（主 DEX + xyz + io + 现货）的持仓变化，
检测到开仓 / 平仓 / 加仓 / 减仓 / 方向反转 / 现货买卖时，自动推送到飞书群。

| 标签 | 地址 |
|---|---|
| A1 · 长跑波段王 | `0x3e6805e8694bb2b717a828c1bfa32df5d6580cc9` |
| A8 · 生态套利手 | `0x1e5cf44f64a66dae56104ed91bf15f6147200ac1` |
| S0 · 跨市场猎手 | `0x5db22b067c3ec6a8435ec37555abeab44cd58a21` |

## 文件说明

- `monitor.py` — 监控主程序（纯标准库，无需 pip 安装任何依赖）
- `.github/workflows/monitor.yml` — GitHub Actions 定时任务配置

## 部署步骤（约 5 分钟）

### 1. 新建 GitHub 仓库

1. GitHub → New repository，仓库名随意（如 `hl-monitor`），可见性建议 **Public**；
2. 把本目录里这两个文件上传进去：
   - `monitor.py`
   - `.github/workflows/monitor.yml`

### 2. 配置飞书群机器人（拿 Webhook）

1. 打开要接收推送的飞书群 → 右上角「设置」→「群机器人」→「添加机器人」→「自定义机器人」；
2. 起个名字（如 `Hyperliquid 监控`）；
3. **安全设置**：勾选「自定义关键词」，填入 `持仓`（消息里必然包含该词，见下）；
4. 点「完成」，复制弹出来的 **Webhook 地址**（形如
   `https://open.feishu.cn/open-apis/bot/v2/hook/xxxx-xxxx-...`），**只显示一次，立即保存**。

### 3. 把 Webhook 配成 GitHub Secret

进入仓库 → Settings → Secrets and variables → Actions → **New repository secret**：

- **Name**：`FEISHU_WEBHOOK`（必须一字不差）
- **Secret**：粘贴上一步复制的 Webhook 地址

保存即可。

### 4. 首次运行验证

进入 Actions 页 → 选择 `Hyperliquid 三地址监控` → **Run workflow** 手动触发一次。

- 首次运行会**建立基线快照**（`snapshot.json` 自动生成并提交回仓库），此时**不会推送**；
- 之后每 5 分钟自动运行，仅在检测到开平仓变化时推送飞书。

### 5. 本地快速测试（可选）

```bash
# 先测试 Webhook 是否通（飞书群应收到这条消息）
curl -X POST "你的Webhook地址" \
  -H "Content-Type: application/json" \
  -d '{"msg_type":"text","content":{"text":"测试持仓推送"}}'

# 再本地跑一次脚本（首次会建基线，不推送）
python monitor.py
```

## 飞书安全设置与关键词

脚本推送的消息标题固定为 `📡 Hyperliquid 持仓异动提醒（...）`，正文每条变化都以
`• ...` 开头。因此：

- 若飞书机器人安全设置选了「**自定义关键词**」，建议填 `持仓`（标题里必有）；
- 若选了「**签名校验**」，则需在 `monitor.py` 里额外实现签名逻辑，本项目未内置，
  **推荐直接用「自定义关键词」**。

## 费用说明（重要）

- **Public 仓库**：`cron` 为 `*/5 * * * *`（每 5 分钟），在 GitHub Actions 免费额度内；
- **Private 仓库**：请把 `monitor.yml` 里的 cron 改为 `*/30 * * * *`（每 30 分钟，
  约 960 分钟/月，额度内）。

## 工作原理

1. 每次运行：扫描三地址当前持仓 → 读取仓库内 `snapshot.json`（上次状态）→ 对比；
2. 有变化 → 推送飞书 + 更新 `snapshot.json` 并提交回仓库；
3. 无变化 → 静默，不产生任何 commit。

## 数据来源

- 永续持仓：Hyperliquid Info API `type=clearinghouseState`（主 DEX + `perpDexs` 动态枚举 xyz/io 等）
- 现货余额：Hyperliquid Info API `type=spotClearinghouseState`
