# 🎣 抄底模拟盘 dip-bot

SOL 24h热门榜大跌检测 + 模拟抄底交易系统

## 功能

- **📡 信号扫描** — 自动抓取SOL 24h热门榜，二次筛选大跌代币
- **💰 模拟交易** — 市价买入/卖出，支持止损止盈自动执行
- **📋 计划买入** — 挂单功能，MC降到目标价自动买入
- **🏛️ 经典IP** — 检测创建>2月、ATH>$5M的老牌代币，支撑位分析
- **⭐ 自选/屏蔽** — 收藏关注代币，屏蔽不想看的
- **📈 资产曲线** — 实时追踪总资产变化
- **🎯 策略管理** — 保守/激进/中立三档预设，支持自定义
- **🌙 暗色/亮色主题** — 一键切换

## 技术栈

- **后端**: Python + FastAPI + uvicorn
- **前端**: 纯HTML/CSS/JS（无框架）
- **数据源**: GMGN API（gmgn-cli）

## 快速开始

```bash
# 安装依赖
pip install fastapi uvicorn

# 启动服务
cd dip-bot
python -m uvicorn app:app --host 0.0.0.0 --port 8002

# 访问
open http://127.0.0.1:8002
```

## 目录结构

```
dip-bot/
├── app.py                  # 后端API
├── static/
│   ├── index.html          # 前端页面
│   └── favicon.svg         # 图标
├── strategies_default.json # 默认策略配置
└── data/                   # 运行时数据（已gitignore）
    ├── portfolio.json      # 持仓数据
    ├── signals.json        # 信号数据
    └── planned_buys.json   # 计划订单
```

## 默认策略

| 策略 | 止损 | P1 | P2 | P3 |
|------|------|----|----|-----|
| 保守 | -20% | +40% | +60% | +100% |
| 中立 | -30% | +50% | +90% | +180% |
| 激进 | -40% | +100% | +200% | +400% |

## License

MIT
