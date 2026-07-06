#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抄底模拟盘 — 检测GMGN上热过但大跌的币，模拟抄底"""
from __future__ import annotations
import json, subprocess, datetime, pathlib, math, threading, time, random, concurrent.futures, uuid
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ========== 格式化工具（GMGN风格）==========
def fmt_qty(q):
    """数量：650556 → 650.6k, 1128965 → 1.1m"""
    if q >= 1_000_000:
        return f'{q/1_000_000:.1f}m'
    elif q >= 1_000:
        return f'{q/1_000:.1f}k'
    else:
        return str(round(q, 1))

def fmt_price(p):
    """价格：0.00015371 → 0.000154, 0.00005627 → 0.0[4]5627"""
    if p == 0:
        return '0'
    if p >= 1:
        return f'{p:.4f}'
    if p >= 0.01:
        return f'{p:.4f}'
    if p >= 0.0001:
        return f'{p:.6f}'
    s = f'{p:.12f}'
    dec = s.split('.')[1]
    zc = 0
    for c in dec:
        if c == '0': zc += 1
        else: break
    sig = dec[zc:zc+4]
    return f'0.0[{zc}]{sig}'
# ==========

# ========== 交易费用模拟（SOL链）==========
GAS_FEE_USD = 0.01       # 每笔Gas费 ≈ $0.01
TRADE_FEE_RATE = 0.005    # 交易手续费 0.5%（GMGN费率）
# ==========

HERE = pathlib.Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"
DATA_DIR = HERE / "data"
SIGNALS_PATH = DATA_DIR / "signals.json"
PORTFOLIO_PATH = DATA_DIR / "portfolio.json"
HISTORY_PATH = DATA_DIR / "history.json"
TOKEN_CACHE_PATH = DATA_DIR / "token_cache.json"
TOKEN_CACHE_TTL = 300  # 5分钟缓存（原来60秒）
STRATEGIES_PATH = DATA_DIR / "strategies.json"
CLASSIC_IP_SUPPORT_PATH = DATA_DIR / "classic_ip_support.json"
CLASSIC_IP_TOKENS_PATH = DATA_DIR / "classic_ip_tokens.json"
PLANNED_BUYS_PATH = DATA_DIR / "planned_buys.json"

NODE_BIN = r"C:\Users\AI\node-v22.14.0-win-x64\node.exe"
GMGN_JS = r"C:\Users\AI\AppData\Roaming\npm\node_modules\gmgn-cli\dist\index.js"

DATA_DIR.mkdir(parents=True, exist_ok=True)

# 默认策略模板
DEFAULT_STRATEGIES = {
    "保守-分步止盈": {"sl_pct": -10, "sl_ratio": 1.0, "tp1_pct": 50, "tp1_ratio": 0.3, "tp2_pct": 100, "tp2_ratio": 0.3, "tp3_pct": 200, "tp3_ratio": 0.4},
    "均衡-中线持有": {"sl_pct": -15, "sl_ratio": 1.0, "tp1_pct": 100, "tp1_ratio": 0.3, "tp2_pct": 200, "tp2_ratio": 0.3, "tp3_pct": 500, "tp3_ratio": 0.4},
    "激进-博高倍": {"sl_pct": -25, "sl_ratio": 1.0, "tp1_pct": 200, "tp1_ratio": 0.2, "tp2_pct": 500, "tp2_ratio": 0.3, "tp3_pct": 1000, "tp3_ratio": 0.5},
    "只止损-不止盈": {"sl_pct": -20, "sl_ratio": 1.0, "tp1_pct": 99999, "tp1_ratio": 0, "tp2_pct": 0, "tp2_ratio": 0, "tp3_pct": 0, "tp3_ratio": 0},
}

def load_strategies():
    if STRATEGIES_PATH.exists():
        return json.loads(STRATEGIES_PATH.read_text(encoding="utf-8"))
    # 首次创建默认策略
    save_json(STRATEGIES_PATH, DEFAULT_STRATEGIES)
    return dict(DEFAULT_STRATEGIES)

def save_strategies(s):
    save_json(STRATEGIES_PATH, s)

app = FastAPI(title="抄底模拟盘")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ========== 工具函数 ==========

def load_json(path, default=None):
    if path.exists():
        try: return json.loads(path.read_text(encoding="utf-8"))
        except: pass
    return default or {}


def save_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def load_token_cache():
    return load_json(TOKEN_CACHE_PATH, {})


def save_token_cache(cache):
    save_json(TOKEN_CACHE_PATH, cache)


def load_portfolio():
    p = load_json(PORTFOLIO_PATH, {"initial_cash": 10000, "positions": [], "total_invested": 0, "total_value": 0, "cash_balance": 10000})
    # 旧数据迁移：没有cash_balance时，从交易记录算累计盈亏
    if "cash_balance" not in p:
        history = load_history()
        realized_pnl = sum(t.get("pnl", 0) for t in history.get("trades", []) if t.get("type") == "sell")
        p["cash_balance"] = 10000 - p.get("total_invested", 0) + realized_pnl
        save_portfolio(p)
    return p


def save_portfolio(p):
    record_equity_snapshot(p)
    save_json(PORTFOLIO_PATH, p)


def load_signals():
    return load_json(SIGNALS_PATH, {"signals": [], "last_scan": None})


def save_signals(s):
    save_json(SIGNALS_PATH, s)


def load_history():
    return load_json(HISTORY_PATH, {"trades": []})


def save_history(h):
    save_json(HISTORY_PATH, h)


def load_classic_ip_support():
    return load_json(CLASSIC_IP_SUPPORT_PATH, {"supports": {}})


def save_classic_ip_support(data):
    save_json(CLASSIC_IP_SUPPORT_PATH, data)


def load_classic_ip_tokens():
    return load_json(CLASSIC_IP_TOKENS_PATH, {"tokens": {}})


def save_classic_ip_tokens(data):
    save_json(CLASSIC_IP_TOKENS_PATH, data)


_gmgn_lock = threading.Lock()

def run_gmgn(*args):
    cmd = [NODE_BIN, GMGN_JS] + list(args) + ["--raw"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        stdout, stderr = proc.communicate(timeout=30)
        if proc.returncode != 0:
            return {"error": (stderr or "").strip() or "cli error"}
        return json.loads(stdout)
    except subprocess.TimeoutExpired:
        proc.kill()
        return {"error": "timeout"}
    except Exception as e:
        return {"error": str(e)}


def get_token_info(addr, chain="sol", force_refresh=False):
    """获取代币信息（带60秒缓存）"""
    now = datetime.datetime.now().timestamp()
    cache = load_token_cache()
    key = f"{chain}:{addr}"
    cached = cache.get(key)
    if not force_refresh and cached and (now - cached.get("_cached_at", 0)) < TOKEN_CACHE_TTL:
        return cached

    resp = run_gmgn("token", "info", "--address", addr, "--chain", chain)
    if "error" in resp:
        if cached:
            return cached
        return {}

    data = resp.get("data", resp)
    po = data.get("price", {})
    if isinstance(po, dict):
        cur_price = float(po.get("price", 0) or 0)
        p24h = float(po.get("price_24h", 0) or 0)
        p6h = float(po.get("price_6h", 0) or 0)
        p1h = float(po.get("price_1h", 0) or 0)
        data["_price_raw"] = cur_price
        data["_volume_24h"] = float(po.get("volume_24h", 0) or 0)
        data["_volume_1h"] = float(po.get("volume_1h", 0) or 0)
        data["_swaps_24h"] = int(po.get("swaps_24h", 0) or 0)
        data["_buys_24h"] = int(po.get("buys_24h", 0) or 0)
        data["_sells_24h"] = int(po.get("sells_24h", 0) or 0)

        if p24h > 0 and cur_price > 0:
            data["price_change_percent24h"] = round((cur_price - p24h) / p24h * 100, 2)
        else:
            data["price_change_percent24h"] = 0
        if p6h > 0 and cur_price > 0:
            data["price_change_percent6h"] = round((cur_price - p6h) / p6h * 100, 2)
        else:
            data["price_change_percent6h"] = 0
        if p1h > 0 and cur_price > 0:
            data["price_change_percent1h"] = round((cur_price - p1h) / p1h * 100, 2)
        else:
            data["price_change_percent1h"] = 0
    else:
        data["_price_raw"] = float(po or 0)
        data["_volume_24h"] = 0
        data["price_change_percent24h"] = 0
        data["price_change_percent6h"] = 0
        data["price_change_percent1h"] = 0

    # 计算市值
    circ = float(data.get("circulating_supply", 0) or 0)
    if circ > 0 and data["_price_raw"] > 0:
        data["market_cap"] = circ * data["_price_raw"]
    elif data.get("market_cap") is None:
        data["market_cap"] = 0
    # ATH市值 — 从ATH价格 × 流通量算
    ath_price = float(data.get("ath_price", 0) or 0)
    if ath_price > 0 and circ > 0:
        data["ath_mc"] = ath_price * circ

    for k in ["liquidity", "holders", "holder_count"]:
        if data.get(k) is None:
            data[k] = 0

    data["_cached_at"] = datetime.datetime.now().timestamp()
    cache[key] = data
    save_token_cache(cache)
    return data


# ========== 核心策略 ==========

def scan_hot_dipped_tokens(chain="sol", min_volume=20000, min_ath=500000, min_kol=0, min_fee=0,
                           min_ch1h=0, min_ath_drop=0):
    """
    SOL 24h热门榜大跌捡漏（专业版）：
    - 24h热门榜=GMGN网站同款榜单
    - 过滤洗盘交易(not_wash_trading)
    - 按成交量排序（高成交量=真实热度）
    - 排除极新垃圾币
    """
    signals = []
    seen = set()

    # 用1h热门榜，volume直接就是1h成交量
    resp = run_gmgn("market", "trending", "--chain", "sol", "--interval", "1h",
                     "--limit", "500", "--filter", "not_wash_trading",
                     "--order-by", "volume", "--direction", "desc", "--raw")
    if "error" in resp:
        return signals

    tokens = resp.get("data", {}).get("rank", [])
    for t in tokens:
        addr = t.get("address", "")
        symbol = t.get("symbol", "")
        if not addr or addr in seen:
            continue
        seen.add(addr)

        mc = float(t.get("market_cap", 0) or 0)
        vol = float(t.get("volume", 0) or 0)
        liq = float(t.get("liquidity", 0) or 0)
        swaps = int(t.get("swaps", 0) or 0)
        holders = int(t.get("holder_count", 0) or 0)
        ch1h = float(t.get("price_change_percent1h", 0) or 0)
        ch_total = float(t.get("price_change_percent", 0) or 0)
        top10_rate = float(t.get("top_10_holder_rate", 0) or 0)
        hot_level = int(t.get("hot_level", 0) or 0)
        has_twitter = bool(t.get("twitter_username"))
        has_website = bool(t.get("website"))
        creator_closed = t.get("creator_close", False)
        ath_mc = float(t.get("history_highest_market_cap", 0) or 0)

        # ====== 基础质量过滤 ======
        if vol < min_volume:
            continue
        if swaps < 100:
            continue
        if holders < 50:
            continue
        if liq < 5000:
            continue
        if top10_rate > 0.4:
            continue
        # ATH必须高于门槛（证明曾经热过）
        if ath_mc < min_ath:
            continue

        # ====== 基础大跌筛选（仅1h，其他跌幅在二次筛选做）=====
        # 1h跌幅限制（默认0=不限）
        if min_ch1h < 0 and ch1h > min_ch1h:
            continue
        # ATH跌幅（默认0=不限）
        if min_ath_drop > 0:
            ath_drop_pct = round((ath_mc - mc) / ath_mc * 100, 1) if ath_mc > 0 else 0
            if ath_drop_pct < min_ath_drop:
                continue

        # 计算评分
        score = 0
        drop_score = min(max(abs(ch1h), abs(ch_total)), 80) * 0.35
        score += drop_score
        vol_score = min(math.log10(max(1, vol)) * 12, 35)
        score += vol_score
        mc_score = max(0, (1 - mc / min_ath) * 15) if mc < min_ath else 0
        score += mc_score
        liq_score = min(math.log10(max(1, liq)) * 5, 15)
        score += liq_score
        score = round(score, 1)

        # 叙事标签 — 扩关键词库 + 可选Pump.fun描述补充
        narr_tags = []
        text = (symbol + " " + (t.get("name", "") or "")).lower()
        # 也加入GMGN返回的中文别名
        trans_name = (t.get("trans_name_zhcn", "") or "").lower()
        text_cn = text + " " + trans_name
        narr_map = {
            "musk":["elon","musk","tesla","spacex","doge","grok","xai","neuralink","rocket","mars","twitter","x.com","doge"],
            "trump":["trump","maga","donald","melania","barron","republican","president","47"],
            "ai":["ai","gpt","chatgpt","gemini","claude","anthropic","llm","agent","smart","intelligence",
                  "grok","deepseek","openai","llama","mistral","copilot","bard","sora","midjourney",
                  "stablediffusion","diffusion","transformer","neural","compute","inference",
                  "agi","asi","robot","bot","autonomous"],
            "meme":["pepe","doge","shib","wojak","chad","gigachad","cat","dog","frog","panda","dragon",
                    "hippo","ponke","mew","mog","billy","pig","horse","bird","duck","rat","mouse",
                    "banana","apple","water","fire","moon","sun","cloud","rain","snow","ice",
                    "biden","harris","kamala","obama","putin","xi",
                    "woof","meow","quack","moo","coin","inu","sama","kabosu","neiro",
                    "mfer","based","chad","gigachad","ladys","right","funny","lol","lmao",
                    "baby","father","mother","bro","daddy","mommy",
                    "red","blue","green","purple","pink","pixel","retro","vibes"],
            "defi":["defi","swap","farm","stake","yield","liquidity","dao","protocol",
                    "lend","borrow","pool","vault","perp","future","option",
                    "dex","amm","orderbook","bridge","crosschain"],
            "space":["space","mars","moon","star","galaxy","cosmos","nova","satellite","orbit","asteroid",
                     "planet","rocket","nasa","astronaut","comet","solar","lunar","eclipse"],
            "gaming":["game","gaming","gamefi","play","rpg","metaverse","p2e","playtoearn",
                      "nft","guild","esport","arcade","pixel","roblox","fortnite","minecraft",
                      "rage","quit","win","lose","level","xp","quest"],
            "rwa":["rwa","realworld","tokenized","asset","treasury","bond","fund","etf",
                   "commodity","gold","silver","oil","realestate"],
            "meme ai":["truth_terminal","terminal","truth","goat","ai16z","aiagent","aiagent"],
            "degen":["degen","ape","yolo","wagmi","ngmi","fomo","fud","ser","wen","gm","gn",
                     "brrr","mint","print","lfg","ngmi","wagmi"]
        }
        for cat, kws in narr_map.items():
            for kw in kws:
                if kw in text or kw in text_cn:
                    narr_tags.append(cat)
                    break
        narr_tags = list(set(narr_tags))
        
        # DNF买入检测
        try:
            import json as _j
            _p = r"C:\Users\AI\AppData\Local\hermes\wallet_monitor_state.json"
            if __import__("os").path.exists(_p):
                _s = _j.load(open(_p))
                _dnf = _s.get("wallets", {}).get("dnf", {})
                if addr in _dnf.get("seen_tokens", {}):
                    narr_tags.append("dnf")
        except:
            pass

        signals.append({
            "address": addr,
            "symbol": symbol,
            "name": t.get("name", ""),
            "logo": t.get("logo", "") or "",
            "chain": "sol",
            "price": float(t.get("price", 0) or 0),
            "market_cap": mc,
            "ath_mc": ath_mc,
            "ath_drop_pct": round((ath_mc - mc) / ath_mc * 100, 1) if ath_mc > 0 else 0,
            "volume_1h": vol,
            "swaps_24h": swaps,
            "holders": holders,
            "liquidity": liq,
            "change_1h": round(ch1h, 1),
            "change_6h": round(ch_total, 1),
            "change_24h": round(ch_total, 1),
            "price_change_6h": round(ch_total, 1),
            "price_change_24h": round(ch_total, 1),
            "heat_level": hot_level,
            "creation_timestamp": t.get("creation_timestamp", t.get("open_timestamp", 0)),
            "has_twitter": has_twitter,
            "has_website": has_website,
            "top10_rate": round(top10_rate, 3),
            "creator_closed": creator_closed,
            "source": "sol_1h_trending_v2",
            "detected_at": datetime.datetime.now().isoformat(),
            "kol_count": 0,
            "total_fee": 0,
            "narrative_tags": narr_tags,
            "score": score,
        })

    signals.sort(key=lambda x: x["score"], reverse=True)
    # 按1h成交量排序
    signals.sort(key=lambda x: x.get("volume_1h", 0) or 0, reverse=True)
    
    # 补充精确的6h/24h涨跌幅 + 1h成交量（前100个）— 并发获取
    def _fetch_token_info(s):
        time.sleep(0.1)  # 限流保护：每请求间隔100ms
        tok = get_token_info(s["address"], "sol")
        if tok:
            v1h = float(tok.get("_volume_1h", 0) or 0)
            if v1h > 0: s["volume_1h"] = v1h
            p6 = float(tok.get("price_change_percent6h", 0) or 0)
            p24 = float(tok.get("price_change_percent24h", 0) or 0)
            if p6: s["price_change_6h"] = p6
            if p24: s["price_change_24h"] = p24
        return s

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(_fetch_token_info, signals[:100]))
    # 重新按1h成交量排序
    signals.sort(key=lambda x: x.get("volume_1h", 0) or 0, reverse=True)
    return signals


# ========== 叙事查询（调用彩票流8001叙事数据库）=========

def query_narrative_from_lottery(address, chain="sol"):
    """从彩票流系统查询叙事数据库"""
    import urllib.request, json as j
    try:
        url = f"http://127.0.0.1:8001/api/narratives/{address}?chain={chain}"
        req = urllib.request.Request(url)
        resp = urllib.request.urlopen(req, timeout=5)
        data = j.loads(resp.read().decode("utf-8"))
        return data.get("narrative", {})
    except Exception:
        return {}


@app.get("/api/narrative/query")
async def narrative_query(address: str, chain: str = "sol"):
    """查询代币社交链接 + 基本信息"""
    import urllib.request
    tok = get_token_info(address, chain, force_refresh=True)
    if not tok:
        return {"success": False, "narrative": "", "error": "未找到代币"}
    symbol = tok.get("symbol", "?")
    name = tok.get("name", "")
    mc = float(tok.get("market_cap", 0) or 0)
    liq = float(tok.get("liquidity", 0) or 0)
    holders = int(tok.get("holder_count", 0) or 0)
    link = tok.get("link", {}) or {}
    twitter = link.get("twitter_username", "") or ""
    website = link.get("website", "") or ""
    telegram = link.get("telegram", "") or ""
    description = link.get("description", "") or ""
    twitter_url = f"https://x.com/{twitter}" if twitter else ""
    
    # ====== Pump.fun 描述抓取 ======
    pump_desc = ""
    try:
        import concurrent.futures
        from pump_scraper import scrape_sync
        with concurrent.futures.ThreadPoolExecutor() as pool:
            fut = pool.submit(scrape_sync, address)
            pump_desc = fut.result(timeout=25)
    except:
        pass
    description = pump_desc or description
    
    # ====== 清理前缀 ======
    if description:
        import re as _re
        description = _re.sub(r'^About\s+\$\w+\s*\n?(AI-generated\s*\n?\d+[mhd]\s*ago\s*\n?)?', '', description).strip()[:500]
        # 也去掉纯数字开头行和特殊符号
        description = _re.sub(r'^[\d\W]+\n', '', description).strip()
    
    # ====== 翻译成中文 ======
    cn_desc = ""
    if description:
        try:
            from googletrans import Translator
            t = Translator()
            cn_desc = t.translate(description, dest='zh-cn').text
        except:
            cn_desc = description
    description = cn_desc or description
    
    gmgn_url = f"https://gmgn.ai/sol/token/{address}"
    pump_url = f"https://pump.fun/coin/{address}" if "pump" in str(link).lower() else ""
    parts = [f"【{symbol}】{name}", ""]
    if description:
        parts.append(f"📝 简介: {description[:300]}")
        parts.append("")
    social_items = []
    if twitter_url: social_items.append(f"🐦 X: {twitter_url}")
    if website: social_items.append(f"🌐 官网: {website}")
    if telegram: social_items.append(f"💬 TG: {telegram}")
    social_items.append(f"📊 GMGN: {gmgn_url}")
    if pump_url: social_items.append(f"🎯 Pump: {pump_url}")
    for item in social_items:
        label, url = item.split(": ", 1)
        parts.append(f"{label}: {url}")
    parts.append("")
    parts.append(f"📊 市值: ${mc:,.0f} | 流动性: ${liq:,.0f} | 持币: {holders:,}人")
    narrative = "\n".join(parts)
    return {"success": True, "narrative": narrative, "twitter_url": twitter_url, "website": website, "telegram": telegram, "symbol": symbol, "name": name, "gmgn_url": gmgn_url, "pump_url": pump_url, "description": description[:500] if description else "",}


@app.post("/api/watchlist/save-narrative")
async def save_watchlist_narrative(address: str, description: str = "", chain: str = "sol"):
    """保存自选代币的叙事描述到本地"""
    path = DATA_DIR / "narratives.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    else:
        data = {}
    data[address] = {"description": description[:200], "updated_at": datetime.datetime.now().isoformat()}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return {"success": True}


@app.get("/api/watchlist/narratives")
async def get_watchlist_narratives():
    """获取所有已保存的自选叙事描述"""
    path = DATA_DIR / "narratives.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}



@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))

@app.get("/test")
async def test():
    return FileResponse(str(STATIC_DIR / "test.html"))


@app.get("/api/token-info")
async def token_info(address: str, chain: str = "sol"):
    """查询任意代币信息（通过CA地址）"""
    tok = get_token_info(address, chain)
    if not tok or not tok.get("_price_raw"):
        raise HTTPException(404, f"未找到代币 {address}")
    return {
        "symbol": tok.get("symbol", "?"),
        "name": tok.get("name", ""),
        "logo": tok.get("logo", "") or "",
        "chain": chain,
        "address": address,
        "price": tok.get("_price_raw", 0),
        "market_cap": tok.get("market_cap", 0),
        "liquidity": tok.get("liquidity", 0),
        "price_change_1h": tok.get("price_change_percent1h", 0),
        "price_change_6h": tok.get("price_change_percent6h", 0),
        "price_change_24h": tok.get("price_change_percent24h", 0),
        "volume_24h": tok.get("_volume_24h", 0),
        "swaps_24h": tok.get("_swaps_24h", 0),
        "ath_mc": tok.get("ath_mc", 0),
        "holders": tok.get("holder_count", 0),
    }


# ========== 自选表（手动CA收藏）==========
WATCHLIST_PATH = DATA_DIR / "watchlist.json"
_watchlist_cache = {"data": None, "ts": 0}
WATCHLIST_CACHE_TTL = 60  # 自选缓存60秒，不用每次都查GMGN

def load_watchlist():
    return load_json(WATCHLIST_PATH, {"tokens": [], "updated_at": None})

def save_watchlist(w):
    w["updated_at"] = datetime.datetime.now().isoformat()
    save_json(WATCHLIST_PATH, w)


@app.get("/api/watchlist")
async def get_watchlist():
    """获取自选表（含实时数据，带缓存）"""
    now = time.time()
    if _watchlist_cache["data"] and (now - _watchlist_cache["ts"]) < WATCHLIST_CACHE_TTL:
        return _watchlist_cache["data"]
    wl = load_watchlist()
    entries = wl.get("tokens", [])
    results = []
    for entry in entries:
        tok = get_token_info(entry["address"], entry.get("chain", "sol"))
        if tok and tok.get("_price_raw"):
            results.append({
                "symbol": tok.get("symbol", "?"),
                "name": tok.get("name", ""),
                "logo": tok.get("logo", "") or "",
                "chain": entry.get("chain", "sol"),
                "address": entry["address"],
                "price": tok.get("_price_raw", 0),
                "market_cap": tok.get("market_cap", 0),
                "ath_mc": tok.get("ath_mc", 0),
                "ath_drop_pct": round((1 - (tok.get("market_cap", 0) or 0) / max(tok.get("ath_mc", 1), 1)) * 100, 1) if tok.get("ath_mc") else 0,
                "liquidity": tok.get("liquidity", 0),
                "change_1h": tok.get("price_change_percent1h", 0),
                "price_change_6h": tok.get("price_change_percent6h", 0),
                "price_change_24h": tok.get("price_change_percent24h", 0),
                "volume_24h": tok.get("_volume_24h", 0),
                "volume_1h": float(tok.get("_volume_1h", 0) or 0),
                "creation_timestamp": tok.get("creation_timestamp", tok.get("open_timestamp", 0)),
                "swaps_24h": tok.get("_swaps_24h", 0),
                "holders": tok.get("holder_count", 0),
                "score": _calc_score(tok),
                "added_at": entry.get("added_at", ""),
                "narrative_tags": [],
                "narrative_summary": "",
            })
    result = {"tokens": results, "count": len(results)}
    _watchlist_cache["data"] = result
    _watchlist_cache["ts"] = time.time()
    return result

def _clear_watchlist_cache():
    _watchlist_cache["data"] = None
    _watchlist_cache["ts"] = 0
@app.post("/api/watchlist/add")
async def add_watchlist(address: str, chain: str = "sol"):
    """添加代币到自选表"""
    tok = get_token_info(address, chain)
    if not tok or not tok.get("_price_raw"):
        raise HTTPException(404, f"未找到代币 {address}")
    wl = load_watchlist()
    for e in wl.get("tokens", []):
        if e["address"] == address:
            return {"success": True, "message": "已在自选中"}
    wl.setdefault("tokens", []).append({
        "address": address,
        "chain": chain,
        "added_at": datetime.datetime.now().isoformat(),
    })
    save_watchlist(wl)
    _clear_watchlist_cache()
    return {"success": True, "symbol": tok.get("symbol", "?"), "count": len(wl["tokens"])}


@app.delete("/api/watchlist/remove")
async def remove_watchlist(address: str):
    """从自选表移除代币"""
    wl = load_watchlist()
    wl["tokens"] = [e for e in wl.get("tokens", []) if e["address"] != address]
    save_watchlist(wl)
    _clear_watchlist_cache()
    return {"success": True, "count": len(wl["tokens"])}


@app.post("/api/watchlist/research-narratives")
async def research_watchlist_narratives():
    """查询自选表所有代币的叙事（从彩票流8001）"""
    wl = load_watchlist()
    entries = wl.get("tokens", [])
    total = len(entries)
    found = 0
    new_found = 0
    for entry in entries:
        addr = entry["address"]
        chain = entry.get("chain", "sol")
        narr = query_narrative_from_lottery(addr, chain)
        if narr and narr.get("auto_tags"):
            found += 1
    _clear_watchlist_cache()
    return {"success": True, "total": total, "found": found}


@app.get("/api/watchlist/refresh-narratives")
async def refresh_watchlist_narratives():
    """刷新自选表并携带叙事数据（清缓存后重新获取）"""
    _clear_watchlist_cache()
    wl = load_watchlist()
    entries = wl.get("tokens", [])
    results = []
    for entry in entries:
        tok = get_token_info(entry["address"], entry.get("chain", "sol"))
        if tok and tok.get("_price_raw"):
            narr = query_narrative_from_lottery(entry["address"], entry.get("chain", "sol"))
            tags = narr.get("auto_tags", []) if narr else []
            summary = ""
            if narr:
                gi = narr.get("gmgn_info", {}) or {}
                desc = gi.get("description", "") or ""
                summary = desc[:200] if desc else ""
            results.append({
                "symbol": tok.get("symbol", "?"),
                "name": tok.get("name", ""),
                "logo": tok.get("logo", "") or "",
                "chain": entry.get("chain", "sol"),
                "address": entry["address"],
                "price": tok.get("_price_raw", 0),
                "market_cap": tok.get("market_cap", 0),
                "ath_mc": tok.get("ath_mc", 0),
                "ath_drop_pct": round((1 - (tok.get("market_cap", 0) or 0) / max(tok.get("ath_mc", 1), 1)) * 100, 1) if tok.get("ath_mc") else 0,
                "liquidity": tok.get("liquidity", 0),
                "change_1h": tok.get("price_change_percent1h", 0),
                "price_change_6h": tok.get("price_change_percent6h", 0),
                "price_change_24h": tok.get("price_change_percent24h", 0),
                "volume_24h": tok.get("_volume_24h", 0),
                "volume_1h": float(tok.get("_volume_1h", 0) or 0),
                "creation_timestamp": tok.get("creation_timestamp", tok.get("open_timestamp", 0)),
                "swaps_24h": tok.get("_swaps_24h", 0),
                "holders": tok.get("holder_count", 0),
                "score": _calc_score(tok),
                "added_at": entry.get("added_at", ""),
                "narrative_tags": tags,
                "narrative_summary": summary,
            })
    return {"tokens": results, "count": len(results)}


def _calc_score(tok):
    """简易评分"""
    mc = float(tok.get("market_cap", 0) or 0)
    liq = float(tok.get("liquidity", 0) or 0)
    swaps = int(tok.get("_swaps_24h", 0) or 0)
    holders = int(tok.get("holder_count", 0) or 0)
    score = 0
    if mc > 0 and mc < 500000: score += 20
    elif mc < 2000000: score += 15
    elif mc < 10000000: score += 10
    if liq > 30000: score += 15
    elif liq > 10000: score += 10
    if swaps > 500: score += 15
    elif swaps > 100: score += 10
    if holders > 500: score += 15
    elif holders > 100: score += 10
    return min(score, 100)


@app.get("/api/clear-cache")
async def clear_cache():
    """清除所有后端缓存，下次请求强制拉取最新数据"""
    # 清除 token 缓存文件
    if TOKEN_CACHE_PATH.exists():
        save_json(TOKEN_CACHE_PATH, {})
    # 清除 watchlist 内存缓存
    _clear_watchlist_cache()
    return {"success": True, "message": "缓存已清除"}


# 后台扫描状态
_scan_in_progress = False
_scan_thread = None

def _background_scan(chain, min_vol, min_ath, min_kol=0, min_fee=0):
    global _scan_in_progress
    try:
        signals = scan_hot_dipped_tokens(chain, min_vol, min_ath, min_kol, min_fee)
        data = load_signals()
        data["signals"] = signals
        data["last_scan"] = datetime.datetime.now().isoformat()
        data["chain"] = chain
        save_signals(data)
    except Exception as e:
        print(f"[scan error] {e}")
    finally:
        _scan_in_progress = False


@app.get("/api/scan")
async def scan(min_vol: float = 20000, min_ath: float = 500000):
    """异步扫描SOL 24h热门榜"""
    global _scan_in_progress, _scan_thread
    if _scan_in_progress:
        return {"status": "scanning", "message": "已有扫描任务进行中"}

    _scan_in_progress = True
    _scan_thread = threading.Thread(target=_background_scan,
                                     args=("sol", min_vol, min_ath), daemon=True)
    _scan_thread.start()
    return {"status": "started", "message": "正在扫描SOL 24h热门榜..."}


@app.get("/api/scan-status")
async def scan_status():
    """查询扫描状态"""
    return {
        "scanning": _scan_in_progress,
        "last_scan": load_signals().get("last_scan"),
    }

@app.post("/api/scan-reset")
async def scan_reset():
    """重置卡住的扫描状态"""
    global _scan_in_progress
    _scan_in_progress = False
    return {"status": "ok", "message": "扫描标志已重置"}


@app.get("/api/narrative")
async def token_narrative(address: str):
    """查询单个代币的叙事（彩票流数据库优先 + 关键词补充）"""
    tok = get_token_info(address, "sol")
    if not tok:
        raise HTTPException(404, "未找到代币")
    symbol = tok.get("symbol", "?")
    name = tok.get("name", "")
    
    # 先从彩票流叙事数据库查（有X搜索等深度数据）
    lot = query_narrative_from_lottery(address)
    auto_tags = lot.get("auto_tags", [])
    enriched = lot.get("enriched", [])
    gmgn_info = lot.get("gmgn_info", {})
    
    # 关键词检测补充
    text = (symbol + " " + name).lower()
    kw_tags = []
    narr_map = {
        "musk":["elon","musk","tesla","spacex","doge","grok","xai","neuralink","rocket","mars","twitter"],
        "trump":["trump","maga","donald","melania","barron","republican","president","47"],
        "ai":["ai","gpt","chatgpt","gemini","claude","anthropic","llm","agent","smart","intelligence",
              "grok","deepseek","openai","llama","mistral","copilot","bard","sora","midjourney",
              "stablediffusion","diffusion","transformer","neural","compute","inference",
              "agi","asi","robot","bot","autonomous"],
        "meme":["pepe","doge","shib","wojak","chad","gigachad","cat","dog","frog","panda","dragon",
                "hippo","ponke","mew","mog","billy","pig","horse","bird","duck","rat","mouse",
                "banana","apple","water","fire","moon","sun","cloud","rain","snow","ice",
                "biden","harris","kamala","obama","putin","xi",
                "woof","meow","quack","moo","coin","inu","sama","kabosu","neiro",
                "mfer","based","chad","gigachad","funny","lol","lmao",
                "baby","father","mother","bro","daddy","mommy",
                "red","blue","green","purple","pink","pixel","vibes"],
        "defi":["defi","swap","farm","stake","yield","liquidity","dao","protocol",
                "lend","borrow","pool","vault","perp","future","option",
                "dex","amm","orderbook","bridge","crosschain"],
        "space":["space","mars","moon","star","galaxy","cosmos","nova","satellite","orbit","asteroid"],
        "gaming":["game","gaming","gamefi","play","rpg","metaverse","p2e","playtoearn",
                  "nft","guild","esport","arcade","pixel","roblox","fortnite","minecraft",
                  "rage","quit","win","lose","level","xp","quest"],
        "rwa":["rwa","realworld","tokenized","asset","treasury","bond","fund","etf",
               "commodity","gold","silver","oil","realestate"],
        "degen":["degen","ape","yolo","wagmi","ngmi","fomo","fud","ser","wen","gm","gn",
                 "brrr","mint","print","lfg","ngmi","wagmi"]
    }
    for cat, kws in narr_map.items():
        for kw in kws:
            if kw in text:
                kw_tags.append(cat)
                break
    kw_tags = list(set(kw_tags))
    
    # 合并：彩票流数据库标签优先，关键词补充
    all_tags = list(set(auto_tags + kw_tags))
    
    return {
        "symbol": symbol,
        "name": name,
        "address": address,
        "narrative_tags": all_tags,
        "auto_tags": auto_tags,
        "kw_tags": kw_tags,
        "enriched": enriched[:3] if enriched else [],
        "gmgn_info": gmgn_info,
        "lottery_source": bool(auto_tags or enriched),
    }


# ========== 策略管理 ==========
STRATEGIES_PATH = HERE / "strategies_default.json"


def load_strategies():
    d = load_json(STRATEGIES_PATH, {"strategies": {}})
    return d.get("strategies", {})


def save_strategies(s):
    data = {"strategies": s}
    save_json(STRATEGIES_PATH, data)


@app.get("/api/strategies")
async def get_strategies():
    """获取所有策略模板"""
    return {"strategies": load_strategies()}


@app.post("/api/strategies")
async def save_strategy(name: str, sl_pct: float = -15, tp1_pct: float = 20, tp2_pct: float = 50, tp3_pct: float = 100,
                        tp1_ratio: float = 0.3, tp2_ratio: float = 0.3, tp3_ratio: float = 0.4, new_name: str = ""):
    """创建或更新策略"""
    s = load_strategies()
    # 如果有新名称，先删除旧的
    if new_name and new_name != name and name in s:
        del s[name]
        name = new_name
    s[name] = {"sl_pct": sl_pct, "tp1_pct": tp1_pct, "tp2_pct": tp2_pct, "tp3_pct": tp3_pct,
               "tp1_ratio": tp1_ratio, "tp2_ratio": tp2_ratio, "tp3_ratio": tp3_ratio}
    save_strategies(s)
    return {"success": True, "name": name, "strategy": s[name]}


@app.delete("/api/strategies/{name}")
async def delete_strategy(name: str):
    """删除策略"""
    s = load_strategies()
    if name in s:
        del s[name]
        save_strategies(s)
    return {"success": True}


@app.post("/api/positions/update-params")
async def update_position_params(position_id: str,
                                 sl_pct: float = None, tp1_pct: float = None, tp2_pct: float = None, tp3_pct: float = None,
                                 tp1_ratio: float = None, tp2_ratio: float = None, tp3_ratio: float = None):
    """修改持仓的止损止盈参数（手动调参）"""
    portfolio = load_portfolio()
    for p in portfolio["positions"]:
        if p["id"] == position_id:
            if sl_pct is not None: p["stop_loss_pct"] = sl_pct
            if tp1_pct is not None: p["tp1_pct"] = tp1_pct
            if tp2_pct is not None: p["tp2_pct"] = tp2_pct
            if tp3_pct is not None: p["tp3_pct"] = tp3_pct
            if tp1_ratio is not None: p["tp1_ratio"] = tp1_ratio
            if tp2_ratio is not None: p["tp2_ratio"] = tp2_ratio
            if tp3_ratio is not None: p["tp3_ratio"] = tp3_ratio
            p["sl_triggered"] = False
            p["tp1_triggered"] = False
            p["tp2_triggered"] = False
            p["tp3_triggered"] = False
            p["last_updated"] = datetime.datetime.now().isoformat()
            save_portfolio(portfolio)
            return {"success": True, "position_id": position_id,
                    "levels": {"sl": sl_pct, "tp1": tp1_pct, "tp2": tp2_pct, "tp3": tp3_pct,
                               "tp1_ratio": tp1_ratio, "tp2_ratio": tp2_ratio, "tp3_ratio": tp3_ratio}}
    raise HTTPException(400, "未找到该持仓")


@app.post("/api/positions/set-strategy")
async def set_position_strategy(position_id: str, strategy_name: str):
    """修改持仓的卖出策略"""
    portfolio = load_portfolio()
    strategies = load_strategies()
    if strategy_name not in strategies:
        raise HTTPException(400, f"策略 '{strategy_name}' 不存在")
    st = strategies[strategy_name]
    for p in portfolio["positions"]:
        if p["id"] == position_id:
            p["strategy_name"] = strategy_name
            p.update({"stop_loss_pct": st["sl_pct"], "tp1_pct": st["tp1_pct"], "tp2_pct": st["tp2_pct"], "tp3_pct": st["tp3_pct"],
                      "tp1_ratio": st["tp1_ratio"], "tp2_ratio": st["tp2_ratio"], "tp3_ratio": st["tp3_ratio"],
                      "sl_triggered": False, "tp1_triggered": False, "tp2_triggered": False, "tp3_triggered": False})
            p["last_updated"] = datetime.datetime.now().isoformat()
            save_portfolio(portfolio)
            return {"success": True, "strategy": strategy_name, "levels": st}
    raise HTTPException(400, "未找到该持仓")


@app.get("/api/signals")
async def get_signals():
    """获取当前信号列表"""
    data = load_signals()
    return {"signals": data.get("signals", []), "last_scan": data.get("last_scan")}

@app.get("/api/classic-ip")
async def get_classic_ip():
    """经典IP: 永久列表，创建>2月 + ATH>$5M的代币"""
    # 加载永久经典IP列表
    cip_data = load_classic_ip_tokens()
    cip_tokens = cip_data.get("tokens", {})
    
    # 从当前signals中筛选新符合条件的代币
    data = load_signals()
    signals = data.get("signals", [])
    new_count = 0
    for s in signals:
        addr = s.get("address", "")
        if not addr or addr in cip_tokens:
            continue
        # 创建时间
        created = s.get("open_timestamp") or s.get("creation_timestamp", 0)
        if isinstance(created, str):
            try: created = datetime.datetime.fromisoformat(created).timestamp()
            except: continue
        if created > 0:
            age_days = (datetime.datetime.now().timestamp() - created) / 86400
        else:
            age_days = 0
        # ATH市值
        ath_mc = float(s.get("ath_mc", 0) or s.get("history_highest_market_cap", 0) or 0)
        if age_days >= 60 and ath_mc >= 5000000:
            s["age_days"] = round(age_days)
            s["ath_mc_display"] = ath_mc
            s["added_at"] = datetime.datetime.now().isoformat()
            cip_tokens[addr] = s
            new_count += 1
    
    if new_count > 0:
        save_classic_ip_tokens({"tokens": cip_tokens})
    
    # 加载屏蔽列表
    blocked = load_json(DATA_DIR / "blocked.json", {}).get("blocked", {})
    
    # 加载支撑位数据
    support_data = load_classic_ip_support()
    supports = support_data.get("supports", {})
    
    # 组装结果，过滤掉被屏蔽的
    result = []
    for addr, s in cip_tokens.items():
        if addr in blocked:
            continue
        # 更新数据（价格等从最新signals取）
        found_in_signals = False
        for sig in signals:
            if sig.get("address") == addr:
                s["market_cap"] = sig.get("market_cap", 0)
                s["price"] = sig.get("price", 0)
                s["volume_1h"] = sig.get("volume_1h", 0)
                s["change_1h"] = sig.get("change_1h", 0)
                s["price_change_6h"] = sig.get("price_change_6h", 0)
                s["price_change_24h"] = sig.get("price_change_24h", 0)
                s["ath_drop_pct"] = sig.get("ath_drop_pct", 0)
                found_in_signals = True
                break
        # 如果不在当前signals里，单独查询最新数据
        if not found_in_signals:
            try:
                tok = get_token_info(addr, s.get("chain", "sol"))
                if tok:
                    s["market_cap"] = float(tok.get("market_cap", 0) or 0)
                    s["price"] = float(tok.get("price", 0) or tok.get("_price_raw", 0) or 0)
                    s["volume_1h"] = float(tok.get("volume_1h", 0) or 0)
                    s["change_1h"] = float(tok.get("change_1h", 0) or 0)
                    s["price_change_6h"] = float(tok.get("price_change_6h", 0) or 0)
                    s["price_change_24h"] = float(tok.get("price_change_24h", 0) or 0)
            except:
                pass
        # 更新age_days
        created = s.get("open_timestamp") or s.get("creation_timestamp", 0)
        if isinstance(created, str):
            try: created = datetime.datetime.fromisoformat(created).timestamp()
            except: created = 0
        if created > 0:
            s["age_days"] = round((datetime.datetime.now().timestamp() - created) / 86400)
        s["support"] = supports.get(addr, {"low": 0, "high": 0})
        result.append(s)
    
    result.sort(key=lambda x: x.get("volume_1h", 0) or 0, reverse=True)
    return {"signals": result, "total": len(result)}


@app.get("/api/classic-ip/support")
async def get_classic_ip_support():
    """获取所有经典IP支撑位"""
    return load_classic_ip_support()


@app.post("/api/classic-ip/support")
async def save_classic_ip_support_api(address: str, support_low: float = 0, support_high: float = 0):
    """保存经典IP支撑位区间"""
    data = load_classic_ip_support()
    supports = data.get("supports", {})
    if support_low > 0 and support_high > 0:
        supports[address] = {"low": support_low, "high": support_high}
    else:
        supports.pop(address, None)
    data["supports"] = supports
    save_classic_ip_support(data)
    return {"success": True}


@app.post("/api/buy")
async def buy_signal(address: str, chain: str = "sol", amount: float = 100,
                     notes: str = "",
                     strategy: str = "保守-分步止盈",
                     sl_pct: float = None, tp1_pct: float = None, tp2_pct: float = None, tp3_pct: float = None,
                     tp1_ratio: float = None, tp2_ratio: float = None, tp3_ratio: float = None):
    """模拟买入（选策略或自定义参数）"""
    # 如果指定了策略名，从策略模板加载参数
    strats = load_strategies()
    if strategy in strats:
        s = strats[strategy]
        sl_pct = sl_pct if sl_pct is not None else s["sl_pct"]
        tp1_pct = tp1_pct if tp1_pct is not None else s["tp1_pct"]
        tp2_pct = tp2_pct if tp2_pct is not None else s["tp2_pct"]
        tp3_pct = tp3_pct if tp3_pct is not None else s["tp3_pct"]
        tp1_ratio = tp1_ratio if tp1_ratio is not None else s["tp1_ratio"]
        tp2_ratio = tp2_ratio if tp2_ratio is not None else s["tp2_ratio"]
        tp3_ratio = tp3_ratio if tp3_ratio is not None else s["tp3_ratio"]
    else:
        sl_pct = sl_pct if sl_pct is not None else -15
        tp1_pct = tp1_pct if tp1_pct is not None else 20
        tp2_pct = tp2_pct if tp2_pct is not None else 50
        tp3_pct = tp3_pct if tp3_pct is not None else 100
        tp1_ratio = tp1_ratio if tp1_ratio is not None else 0.3
        tp2_ratio = tp2_ratio if tp2_ratio is not None else 0.3
        tp3_ratio = tp3_ratio if tp3_ratio is not None else 0.3

    # 查找代币信息（强制刷新价格，不读缓存）
    tok = get_token_info(address, chain, force_refresh=True)
    if not tok:
        raise HTTPException(400, f"未找到代币 {address}")

    price = float(tok.get("_price_raw", 0) or 0)
    mc = float(tok.get("market_cap", 0) or 0)
    symbol = tok.get("symbol", "?")
    name = tok.get("name", "")
    portfolio = load_portfolio()
    position_id = f"pos_{int(time.time())}_{len(portfolio['positions'])}"
    portfolio["positions"].append({
        "id": position_id, "address": address, "symbol": symbol, "name": name, "chain": chain,
        "quantity": amount / price, "avg_cost": round(price, 12), "total_cost": amount,
        "current_price": price, "current_mc": mc, "entry_mc": mc,
        "logo": tok.get("logo", "") or "",
        "added_at": datetime.datetime.now().isoformat(),
        "last_updated": datetime.datetime.now().isoformat(),
        "stop_loss_pct": sl_pct, "tp1_pct": tp1_pct, "tp2_pct": tp2_pct, "tp3_pct": tp3_pct,
        "tp1_ratio": tp1_ratio, "tp2_ratio": tp2_ratio, "tp3_ratio": tp3_ratio,
        "tp1_triggered": False, "tp2_triggered": False, "tp3_triggered": False, "sl_triggered": False,
    })

    portfolio["total_invested"] += amount
    portfolio.setdefault("cash_balance", 10000)
    fee = amount * TRADE_FEE_RATE + GAS_FEE_USD
    total_cost = amount + fee
    if portfolio["cash_balance"] < total_cost:
        raise HTTPException(400, f"USDC余额不足: ${portfolio['cash_balance']:.2f} < ${total_cost:.2f}")
    portfolio["cash_balance"] -= total_cost
    _recalc_portfolio(portfolio)
    save_portfolio(portfolio)

    history = load_history()
    qty = amount / price if price > 0 else 0
    fee = amount * TRADE_FEE_RATE + GAS_FEE_USD
    history["trades"].append({
        "id": f"trade_{int(time.time())}", "type": "buy", "position_id": position_id,
        "address": address, "symbol": symbol, "chain": chain, "amount": amount,
        "quantity": round(qty, 6), "price": price, "mc": mc,
        "fee": round(fee, 4), "notes": notes,
        "timestamp": datetime.datetime.now().isoformat(),
    })
    save_history(history)

    return {"success": True, "position_id": position_id, "symbol": symbol, "price": price,
            "quantity": amount / price, "total_cost": amount,
            "sl": f"{sl_pct}%", "tp1": f"+{tp1_pct}%", "tp2": f"+{tp2_pct}%", "tp3": f"+{tp3_pct}%"}


@app.get("/api/portfolio")
async def get_portfolio():
    """获取模拟盘持仓+自动检查止盈止损"""
    portfolio = load_portfolio()
    history = load_history()
    changed = False

    for p in portfolio["positions"]:
        tok = get_token_info(p["address"], p.get("chain", "sol"))
        if tok:
            p["current_price"] = float(tok.get("_price_raw", 0) or 0)
            p["current_mc"] = float(tok.get("market_cap", 0) or 0)

        cost = p["avg_cost"]
        cur = p["current_price"]
        gain_pct = round((cur / cost - 1) * 100, 2) if cost > 0 else 0

        # 止损检查
        sl_pct = p.get("stop_loss_pct", -15)
        if not p.get("sl_triggered") and sl_pct < 0 and gain_pct <= sl_pct:
            p["sl_triggered"] = True
            _auto_sell(p, 1.0, f"止损({sl_pct}%)", history, portfolio)
            changed = True

        # P1/P2/P3止盈检查
        tp_configs = [
            ("tp1", "tp1_ratio", "tp1_pct", "tp1_triggered"),
            ("tp2", "tp2_ratio", "tp2_pct", "tp2_triggered"),
            ("tp3", "tp3_ratio", "tp3_pct", "tp3_triggered"),
        ]
        for tp_key, ratio_key, pct_key, triggered_key in tp_configs:
            tp_pct = p.get(pct_key, 0)
            tp_ratio = p.get(ratio_key, 0.33)
            if not p.get(triggered_key) and tp_pct > 0 and gain_pct >= tp_pct:
                p[triggered_key] = True
                _auto_sell(p, tp_ratio, f"止盈{tp_key}(+{tp_pct}%)", history, portfolio)
                changed = True

        pnl = (cur - cost) * p["quantity"]
        p["pnl"] = round(pnl, 2)
        p["pnl_pct"] = gain_pct
        p["current_value"] = round(cur * p["quantity"], 2)

    if changed:
        # 移除已清空的仓位
        portfolio["positions"] = [p for p in portfolio["positions"] if not p.pop("_zero", False)]
        save_portfolio(portfolio)
        save_history(history)

    # 检查计划买入订单
    check_planned_buys(portfolio, history)

    total_value = sum(p.get("current_value", 0) for p in portfolio["positions"])
    portfolio["total_value"] = round(total_value, 2)
    record_equity_snapshot(portfolio)
    return portfolio


def _auto_sell(position, ratio, reason, history, portfolio=None):
    """自动执行止盈/止损卖出"""
    qty = position["quantity"] * ratio
    sell_value = qty * position["current_price"]
    cost_basis = qty * position["avg_cost"]
    pnl = sell_value - cost_basis

    position["quantity"] -= qty
    position["total_cost"] -= cost_basis

    if position["quantity"] <= 0:
        position["quantity"] = 0
        # 通知调用方移除该仓位（通过标记）
        position["_zero"] = True

    sell_fee = sell_value * TRADE_FEE_RATE + GAS_FEE_USD
    if portfolio is None:
        # 兼容旧调用（兜底）
        portfolio = load_portfolio()
        portfolio.setdefault("cash_balance", 10000)
        portfolio["cash_balance"] += (sell_value - sell_fee)
        save_portfolio(portfolio)
    else:
        portfolio.setdefault("cash_balance", 10000)
        portfolio["cash_balance"] += (sell_value - sell_fee)
        # 减去已卖出部分的成本
        portfolio["total_invested"] = portfolio.get("total_invested", 0) - cost_basis

    history["trades"].append({
        "id": f"auto_{int(time.time())}_{len(history['trades'])}",
        "type": "sell", "position_id": position["id"],
        "address": position["address"], "symbol": position["symbol"],
        "chain": position.get("chain", "sol"),
        "quantity": qty, "price": position["current_price"],
        "mc": position["current_mc"], "pnl": round(pnl, 2),
        "fee": round(sell_fee, 4),
        "amount": round(sell_value, 2),
        "reason": reason,
        "notes": reason,
        "timestamp": datetime.datetime.now().isoformat(),
    })


def _recalc_portfolio(portfolio):
    """重新计算所有持仓"""
    total_value = 0
    for p in portfolio["positions"]:
        tok = get_token_info(p["address"], p.get("chain", "sol"))
        if tok:
            p["current_price"] = float(tok.get("_price_raw", 0) or 0)
            p["current_mc"] = float(tok.get("market_cap", 0) or 0)
            if tok.get("logo"): p["logo"] = tok["logo"]
        pnl = (p["current_price"] - p["avg_cost"]) * p["quantity"]
        p["pnl"] = round(pnl, 2)
        p["pnl_pct"] = round((p["current_price"] / p["avg_cost"] - 1) * 100, 2) if p["avg_cost"] > 0 else 0
        p["current_value"] = round(p["current_price"] * p["quantity"], 2)
        total_value += p["current_value"]
    portfolio["total_value"] = round(total_value, 2)


@app.post("/api/sell")
async def sell_position(position_id: str, ratio: float = 1.0):
    """模拟卖出（按position_id精确指定某笔仓位）"""
    portfolio = load_portfolio()
    history = load_history()

    position = None
    for p in portfolio["positions"]:
        if p["id"] == position_id:
            position = p
            break

    if not position:
        raise HTTPException(400, "未找到该持仓")
    chain = position.get("chain", "sol")
    address = position["address"]

    tok = get_token_info(address, chain, force_refresh=True)
    if not tok:
        raise HTTPException(400, "无法获取当前价格")

    price = float(tok.get("_price_raw", 0) or 0)
    mc = float(tok.get("market_cap", 0) or 0)

    sell_qty = position["quantity"] * ratio
    sell_value = sell_qty * price
    cost_basis = sell_qty * position["avg_cost"]
    pnl = sell_value - cost_basis

    position["quantity"] -= sell_qty
    position["total_cost"] -= cost_basis
    position["last_updated"] = datetime.datetime.now().isoformat()

    if position["quantity"] <= 0:
        portfolio["positions"].remove(position)

    portfolio["total_invested"] -= cost_basis
    portfolio.setdefault("cash_balance", 10000)
    sell_fee = sell_value * TRADE_FEE_RATE + GAS_FEE_USD
    portfolio["cash_balance"] += (sell_value - sell_fee)

    # 计算总市值
    total_value = 0
    for p in portfolio["positions"]:
        t = get_token_info(p["address"], p.get("chain", "eth"))
        if t:
            p["current_price"] = float(t.get("_price_raw", 0) or 0)
        pnl_calc = (p["current_price"] - p["avg_cost"]) * p["quantity"]
        p["pnl"] = round(pnl_calc, 2)
        p["pnl_pct"] = round((p["current_price"] / p["avg_cost"] - 1) * 100, 2) if p["avg_cost"] > 0 else 0
        p["current_value"] = round(p["current_price"] * p["quantity"], 2)
        total_value += p["current_value"]

    portfolio["total_value"] = round(total_value, 2)
    save_portfolio(portfolio)

    history["trades"].append({
        "id": f"trade_{int(time.time())}",
        "type": "sell",
        "position_id": position["id"],
        "address": address,
        "symbol": position["symbol"],
        "chain": chain,
        "quantity": sell_qty,
        "price": price,
        "mc": mc,
        "pnl": round(pnl, 2),
        "fee": round(sell_fee, 4),
        "timestamp": datetime.datetime.now().isoformat(),
        "amount": round(sell_value, 2),
    })
    save_history(history)

    return {
        "success": True,
        "symbol": position["symbol"],
        "sell_value": round(sell_value, 2),
        "pnl": round(pnl, 2),
        "pnl_pct": round((price / position["avg_cost"] - 1) * 100, 2),
    }


# ========== 计划买入 ==========
def load_planned_buys() -> dict:
    if PLANNED_BUYS_PATH.exists():
        return json.loads(PLANNED_BUYS_PATH.read_text(encoding="utf-8"))
    return {"orders": []}

def save_planned_buys(data: dict):
    PLANNED_BUYS_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

@app.get("/api/planned-buys")
async def get_planned_buys():
    """查看所有计划订单"""
    data = load_planned_buys()
    return {"orders": data.get("orders", [])}

@app.post("/api/planned-buy")
async def create_planned_buy(
    address: str, chain: str = "sol", symbol: str = "", logo: str = "",
    target_mc: float = 0, amount: float = 100,
    strategy: str = "均衡",
    sl_pct: float = -15, tp1_pct: float = 50, tp2_pct: float = 100, tp3_pct: float = 200,
    tp1_ratio: float = 0.3, tp2_ratio: float = 0.3, tp3_ratio: float = 0.4,
    notes: str = "", name: str = ""
):
    """创建计划买入订单"""
    if target_mc <= 0:
        raise HTTPException(400, "目标MC必须大于0")
    if amount <= 0:
        raise HTTPException(400, "投入金额必须大于0")

    data = load_planned_buys()
    order = {
        "id": str(uuid.uuid4())[:8],
        "address": address,
        "chain": chain,
        "symbol": symbol,
        "name": name,
        "logo": logo,
        "target_mc": target_mc,
        "amount": amount,
        "strategy": strategy,
        "sl_pct": sl_pct,
        "tp1_pct": tp1_pct,
        "tp2_pct": tp2_pct,
        "tp3_pct": tp3_pct,
        "tp1_ratio": tp1_ratio,
        "tp2_ratio": tp2_ratio,
        "tp3_ratio": tp3_ratio,
        "notes": notes,
        "created_at": datetime.datetime.now().isoformat(),
        "status": "pending",
    }
    data["orders"].append(order)
    save_planned_buys(data)
    return {"success": True, "order": order}

@app.delete("/api/planned-buys/{order_id}")
async def cancel_planned_buy(order_id: str):
    """取消计划订单"""
    data = load_planned_buys()
    for o in data["orders"]:
        if o["id"] == order_id and o["status"] == "pending":
            o["status"] = "cancelled"
            save_planned_buys(data)
            return {"success": True}
    raise HTTPException(404, "未找到该计划订单")

@app.put("/api/planned-buys/{order_id}")
async def update_planned_buy(
    order_id: str,
    target_mc: float = 0, amount: float = 0,
    strategy: str = "",
    sl_pct: float = 0, tp1_pct: float = 0, tp2_pct: float = 0, tp3_pct: float = 0,
):
    """更新计划订单参数"""
    data = load_planned_buys()
    for o in data["orders"]:
        if o["id"] == order_id and o["status"] == "pending":
            if target_mc > 0: o["target_mc"] = target_mc
            if amount > 0: o["amount"] = amount
            if strategy: o["strategy"] = strategy
            if sl_pct != 0: o["sl_pct"] = sl_pct
            if tp1_pct > 0: o["tp1_pct"] = tp1_pct
            if tp2_pct > 0: o["tp2_pct"] = tp2_pct
            if tp3_pct > 0: o["tp3_pct"] = tp3_pct
            save_planned_buys(data)
            return {"success": True, "order": o}
    raise HTTPException(404, "未找到该计划订单")

def check_planned_buys(portfolio: dict, history: dict):
    """检查计划订单，MC到位自动买入（接收外部portfolio和history）"""
    data = load_planned_buys()
    changed = False

    for order in data["orders"]:
        if order["status"] != "pending":
            continue
        tok = get_token_info(order["address"], order.get("chain", "sol"))
        if not tok:
            continue
        current_mc = float(tok.get("market_cap", 0) or 0)
        if current_mc <= 0:
            continue
        if current_mc > order["target_mc"]:
            continue

        # MC到了目标，执行买入
        price = float(tok.get("_price_raw", 0) or 0)
        if price <= 0:
            continue
        amount = order["amount"]
        fee = amount * TRADE_FEE_RATE + GAS_FEE_USD
        net = amount - fee
        if net <= 0:
            continue
        portfolio.setdefault("cash_balance", 10000)
        if portfolio["cash_balance"] < amount:
            order["status"] = "failed"
            order["fail_reason"] = "余额不足"
            changed = True
            continue
        quantity = net / price
        portfolio["cash_balance"] -= amount
        pos_id = f"plan_{order['id']}"
        portfolio["positions"].append({
            "id": pos_id,
            "address": order["address"],
            "chain": order.get("chain", "sol"),
            "symbol": order["symbol"],
            "quantity": quantity,
            "avg_cost": price,
            "current_price": price,
            "current_mc": current_mc,
            "stop_loss_pct": order.get("sl_pct", -15),
            "tp1_pct": order.get("tp1_pct", 50),
            "tp1_ratio": order.get("tp1_ratio", 0.3),
            "tp2_pct": order.get("tp2_pct", 100),
            "tp2_ratio": order.get("tp2_ratio", 0.3),
            "tp3_pct": order.get("tp3_pct", 200),
            "tp3_ratio": order.get("tp3_ratio", 0.4),
            "strategy": order.get("strategy", "均衡"),
            "notes": order.get("notes", ""),
            "buy_time": datetime.datetime.now().isoformat(),
        })
        portfolio["total_invested"] = portfolio.get("total_invested", 0) + amount
        history["trades"].append({
            "id": f"trade_{int(time.time())}",
            "type": "buy",
            "position_id": pos_id,
            "address": order["address"],
            "symbol": order["symbol"],
            "chain": order.get("chain", "sol"),
            "quantity": quantity,
            "price": price,
            "mc": current_mc,
            "amount": amount,
            "fee": round(fee, 4),
            "timestamp": datetime.datetime.now().isoformat(),
            "notes": f"计划买入触发(MC目标:{order['target_mc']/1e6:.1f}M,实际:{current_mc/1e6:.1f}M)",
            "strategy": order.get("strategy", "均衡"),
        })
        order["status"] = "filled"
        order["filled_at"] = datetime.datetime.now().isoformat()
        order["fill_price"] = price
        order["fill_mc"] = current_mc
        changed = True

    if changed:
        save_planned_buys(data)


@app.get("/api/history")
async def get_history():
    h = load_history()
    h["trades"] = list(reversed(h["trades"]))
    return h


@app.post("/api/history/notes")
async def update_history_notes(trade_id: str, notes: str = ""):
    """更新某笔交易的备注"""
    h = load_history()
    for t in h.get("trades", []):
        if t.get("id") == trade_id:
            t["notes"] = notes
            break
    else:
        raise HTTPException(404, "未找到该交易")
    save_history(h)
    return {"success": True}


@app.post("/api/refresh")
async def refresh_prices():
    portfolio = load_portfolio()
    history = load_history()
    changed = False

    for p in portfolio["positions"]:
        cache = load_token_cache()
        key = f"{p.get('chain', 'sol')}:{p['address']}"
        cache.pop(key, None)
        save_token_cache(cache)
        tok = get_token_info(p["address"], p.get("chain", "sol"))
        if tok:
            p["current_price"] = float(tok.get("_price_raw", 0) or 0)
            p["current_mc"] = float(tok.get("market_cap", 0) or 0)

        cost = p["avg_cost"]
        cur = p["current_price"]
        gain_pct = round((cur / cost - 1) * 100, 2) if cost > 0 else 0

        # 止损检查
        sl_pct = p.get("stop_loss_pct", -15)
        if not p.get("sl_triggered") and sl_pct < 0 and gain_pct <= sl_pct:
            p["sl_triggered"] = True
            _auto_sell(p, 1.0, f"止损({sl_pct}%)", history, portfolio)
            changed = True

        # TP1/TP2/TP3止盈检查
        tp_configs = [
            ("tp1", "tp1_ratio", "tp1_pct", "tp1_triggered"),
            ("tp2", "tp2_ratio", "tp2_pct", "tp2_triggered"),
            ("tp3", "tp3_ratio", "tp3_pct", "tp3_triggered"),
        ]
        for tp_key, ratio_key, pct_key, triggered_key in tp_configs:
            tp_pct = p.get(pct_key, 0)
            tp_ratio = p.get(ratio_key, 0.33)
            if not p.get(triggered_key) and tp_pct > 0 and gain_pct >= tp_pct:
                p[triggered_key] = True
                _auto_sell(p, tp_ratio, f"止盈{tp_key}(+{tp_pct}%)", history, portfolio)
                changed = True

        pnl = (cur - cost) * p["quantity"]
        p["pnl"] = round(pnl, 2)
        p["pnl_pct"] = gain_pct
        p["current_value"] = round(cur * p["quantity"], 2)

    if changed:
        # 移除已清空的仓位
        portfolio["positions"] = [p for p in portfolio["positions"] if not p.pop("_zero", False)]
        save_portfolio(portfolio)
        save_history(history)

    total_value = sum(p.get("current_value", 0) for p in portfolio["positions"])
    portfolio["total_value"] = round(total_value, 2)
    save_portfolio(portfolio)
    return portfolio


# ========== 云端屏蔽列表（跨设备共享）==========
BLOCKED_PATH = DATA_DIR / "blocked.json"

def load_blocked():
    if BLOCKED_PATH.exists():
        try: return json.loads(BLOCKED_PATH.read_text(encoding="utf-8"))
        except: pass
    return {"addresses": []}

def save_blocked(b):
    BLOCKED_PATH.write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")

@app.get("/api/blocked")
async def get_blocked():
    """获取屏蔽列表"""
    b = load_blocked()
    return b

@app.post("/api/blocked/toggle")
async def toggle_blocked(address: str):
    """切换屏蔽状态"""
    b = load_blocked()
    addrs = b.get("addresses", [])
    if address in addrs:
        addrs.remove(address)
        msg = "已取消屏蔽"
    else:
        addrs.append(address)
        msg = "已屏蔽"
    b["addresses"] = addrs
    save_blocked(b)
    return {"success": True, "blocked": address in addrs, "message": msg, "count": len(addrs)}

@app.post("/api/blocked/clear")
async def clear_blocked():
    """清空屏蔽列表"""
    save_blocked({"addresses": []})
    return {"success": True, "message": "已清空"}


# ========== 资产曲线 ==========
EQUITY_PATH = DATA_DIR / "equity.json"

def load_equity():
    if EQUITY_PATH.exists():
        try: return json.loads(EQUITY_PATH.read_text(encoding="utf-8"))
        except: pass
    return {"snapshots": []}

def save_equity(e):
    EQUITY_PATH.write_text(json.dumps(e, ensure_ascii=False), encoding="utf-8")

def record_equity_snapshot(portfolio):
    """记录当前总资产快照"""
    eq = load_equity()
    cash = portfolio.get("cash_balance", 1000)
    pos_val = portfolio.get("total_value", 0)
    total = round(cash + pos_val, 2)
    eq["snapshots"].append({
        "ts": datetime.datetime.now().isoformat(),
        "cash": round(cash, 2),
        "positions": round(pos_val, 2),
        "total": total,
    })
    # 最多保留2000条
    if len(eq["snapshots"]) > 2000:
        eq["snapshots"] = eq["snapshots"][-2000:]
    save_equity(eq)

@app.get("/api/equity")
async def get_equity():
    """获取资产曲线数据"""
    return load_equity()


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
