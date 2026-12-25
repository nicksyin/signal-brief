/**
 * Signal Brief Real-Time Multi-Asset Market Quotes, Search & History Worker (Cloudflare Edge Cache).
 *
 * Endpoints:
 *   GET /health                           -> Service status
 *   GET /quotes[?extra=AMD,PDD,...]       -> Live 45-asset quotes (+ up to 15 custom tickers) + sparklines + macro pulse (60s edge cache)
 *   GET /search?q=<query>                 -> Search global stocks/ETFs/indices/crypto with curated Chinese + live Yahoo fusion (10m edge cache)
 *   GET /detail?symbol=<SYM>              -> 1Y daily close series + 52W range + YTD/1W/1M/3M/6M/1Y returns + MA20/50/200 + RSI(14) + MACD + Vol20d (5m edge cache)
 *   GET /history?symbol=<SYM>&range=3y|5y|max -> Long-horizon weekly/monthly series for 3Y / 5Y / MAX charts (30m edge cache)
 */

const CACHE_TTL_SEC = 60;
const DETAIL_TTL_SEC = 300;
const HISTORY_TTL_SEC = 1800;
const SEARCH_TTL_SEC = 600;

// Built-in 33 core assets: [symbol, label, kind, decimals, news_query, on_tape]
const SYMBOLS = [
  // 1. Global Indices (5)
  ["^GSPC", "标普500", "index", 1, "美股", true],
  ["^IXIC", "纳斯达克", "index", 1, "纳斯达克", true],
  ["^DJI", "道琼斯", "index", 0, "道琼斯", false],
  ["^N225", "日经225", "index", 0, "日本", true],
  ["^GDAXI", "德国DAX", "index", 0, "欧盟欧洲", false],
  // 2. AI & Global Tech Bellwethers (10)
  ["NVDA", "英伟达", "tech", 2, "英伟达", true],
  ["AAPL", "苹果", "tech", 2, "苹果", false],
  ["MSFT", "微软", "tech", 2, "微软", false],
  ["GOOGL", "谷歌", "tech", 2, "谷歌", false],
  ["AMZN", "亚马逊", "tech", 2, "亚马逊", false],
  ["META", "Meta", "tech", 2, "Meta", false],
  ["TSLA", "特斯拉", "tech", 2, "特斯拉", false],
  ["TSM", "台积电", "tech", 2, "台积电", false],
  ["SOXX", "半导体ETF", "tech", 2, "AI芯片", false],
  ["KWEB", "中概互联ETF", "tech", 2, "中概", false],
  // 3. Macro Rates, Volatility & Dollar (6)
  ["^TNX", "美债10Y(%)", "rates", 3, "美联储", true],
  ["^TYX", "美债30Y(%)", "rates", 3, "美债", false],
  ["^FVX", "美债5Y(%)", "rates", 3, "美债", false],
  ["^IRX", "美债3M(%)", "rates", 3, "美联储", false],
  ["^VIX", "VIX恐慌", "rates", 2, "美股", true],
  ["DX-Y.NYB", "美元指数DXY", "rates", 2, "美元", false],
  // 5. Commodities & FX (8)
  ["GC=F", "COMEX黄金", "cmdty", 1, "黄金", true],
  ["SI=F", "COMEX白银", "cmdty", 2, "白银", false],
  ["BZ=F", "布伦特原油", "cmdty", 2, "原油", true],
  ["CL=F", "WTI原油", "cmdty", 2, "原油", false],
  ["HG=F", "COMEX铜", "cmdty", 3, "铜", false],
  ["CNH=X", "美元/离岸RMB", "fx", 4, "人民币", true],
  ["JPY=X", "美元/日元", "fx", 2, "日元", false],
  ["EURUSD=X", "欧元/美元", "fx", 4, "欧元", false],
  // 6. Crypto & Proxies (4)
  ["BTC-USD", "比特币 BTC", "crypto", 0, "比特币", true],
  ["ETH-USD", "以太坊 ETH", "crypto", 0, "以太坊", false],
  ["SOL-USD", "Solana SOL", "crypto", 2, "Solana", false],
  ["MSTR", "Strategy", "crypto", 2, "比特币", false],
];

// Curated popular global/CN/HK stocks & ETFs for instant Chinese/English search: [symbol, zh_name, exchange, type, aliases]
const POPULAR_SEARCH = [
  ["AMD", "超威半导体 AMD", "NASDAQ", "股票", "amd 超威 芯片 半导体"],
  ["AVGO", "博通 Broadcom", "NASDAQ", "股票", "avgo 博通 broadcom ai芯片"],
  ["ASML", "阿斯麦 ASML", "NASDAQ", "股票", "asml 阿斯麦 光刻机"],
  ["INTC", "英特尔 Intel", "NASDAQ", "股票", "intc 英特尔 intel"],
  ["QCOM", "高通 Qualcomm", "NASDAQ", "股票", "qcom 高通 qualcomm"],
  ["ARM", "Arm Holdings", "NASDAQ", "股票", "arm 芯片"],
  ["MU", "美光科技 Micron", "NASDAQ", "股票", "mu 美光 micron 存储"],
  ["ORCL", "甲骨文 Oracle", "NYSE", "股票", "orcl 甲骨文 oracle"],
  ["NFLX", "奈飞 Netflix", "NASDAQ", "股票", "nflx 奈飞 netflix"],
  ["PLTR", "Palantir", "NASDAQ", "股票", "pltr palantir 帕兰提尔 ai"],
  ["CRM", "赛富时 Salesforce", "NYSE", "股票", "crm 赛富时 salesforce"],
  ["COIN", "Coinbase", "NASDAQ", "股票", "coin coinbase 加密"],
  ["HOOD", "Robinhood", "NASDAQ", "股票", "hood robinhood 券商"],
  ["UBER", "优步 Uber", "NYSE", "股票", "uber 优步"],
  ["DIS", "迪士尼 Disney", "NYSE", "股票", "dis 迪士尼 disney"],
  ["LLY", "礼来 Eli Lilly", "NYSE", "股票", "lly 礼来 减肥药 医药"],
  ["NVO", "诺和诺德 Novo Nordisk", "NYSE", "股票", "nvo 诺和诺德 减肥药"],
  ["BRK-B", "伯克希尔 B", "NYSE", "股票", "brk 伯克希尔 巴菲特 berkshire"],
  ["JPM", "摩根大通 JPMorgan", "NYSE", "股票", "jpm 摩根大通 银行"],
  ["GS", "高盛 Goldman Sachs", "NYSE", "股票", "gs 高盛 goldman"],
  ["V", "Visa", "NYSE", "股票", "visa 支付"],
  ["COST", "好市多 Costco", "NASDAQ", "股票", "cost 好市多 costco"],
  ["WMT", "沃尔玛 Walmart", "NYSE", "股票", "wmt 沃尔玛 walmart"],
  ["KO", "可口可乐 Coca-Cola", "NYSE", "股票", "ko 可口可乐 coca"],
  ["XOM", "埃克森美孚 Exxon", "NYSE", "股票", "xom 埃克森 石油"],
  ["BA", "波音 Boeing", "NYSE", "股票", "ba 波音 boeing"],
  ["SPY", "标普500 ETF (SPY)", "NYSEArca", "ETF", "spy 标普 etf 美股"],
  ["QQQ", "纳指100 ETF (QQQ)", "NASDAQ", "ETF", "qqq 纳指 纳斯达克 etf"],
  ["IWM", "罗素2000 ETF", "NYSEArca", "ETF", "iwm 罗素 小盘 etf"],
  ["TLT", "20年美债 ETF", "NASDAQ", "ETF", "tlt 美债 长债 etf"],
  ["GLD", "黄金 ETF (GLD)", "NYSEArca", "ETF", "gld 黄金 etf"],
  ["SMH", "半导体 ETF (SMH)", "NASDAQ", "ETF", "smh 半导体 芯片 etf"],
  ["ARKK", "方舟创新 ETF", "NYSEArca", "ETF", "arkk 木头姐 方舟 etf"],
  ["IBIT", "贝莱德比特币 ETF", "NASDAQ", "ETF", "ibit 比特币 贝莱德 etf"],
  ["PDD", "拼多多", "NASDAQ", "中概", "pdd 拼多多 temu"],
  ["BABA", "阿里巴巴 (美股)", "NYSE", "中概", "baba 阿里 阿里巴巴"],
  ["JD", "京东 (美股)", "NASDAQ", "中概", "jd 京东"],
  ["BIDU", "百度 (美股)", "NASDAQ", "中概", "bidu 百度"],
  ["NIO", "蔚来", "NYSE", "中概", "nio 蔚来 电动车"],
  ["LI", "理想汽车", "NASDAQ", "中概", "li 理想 理想汽车"],
  ["XPEV", "小鹏汽车", "NYSE", "中概", "xpev 小鹏 小鹏汽车"],
  ["TCOM", "携程", "NASDAQ", "中概", "tcom 携程 旅游"],
  ["BILI", "哔哩哔哩 B站", "NASDAQ", "中概", "bili 哔哩哔哩 b站"],
  ["FUTU", "富途控股", "NASDAQ", "中概", "futu 富途 牛牛"],
  ["LKNCY", "瑞幸咖啡", "OTC", "中概", "lkncy 瑞幸 咖啡"],
  ["DOGE-USD", "狗狗币 DOGE", "CRYPTO", "加密", "doge 狗狗币 dogecoin"],
  ["XRP-USD", "瑞波币 XRP", "CRYPTO", "加密", "xrp 瑞波币 ripple"],
  ["BNB-USD", "币安币 BNB", "CRYPTO", "加密", "bnb 币安币 binance"],
];

const SYMBOL_MAP = new Map(SYMBOLS.map((s) => [s[0], s]));
const POPULAR_MAP = new Map(POPULAR_SEARCH.map((p) => [p[0], p]));

const FNG_ZH = {
  "Extreme Fear": "极度恐慌",
  Fear: "恐慌",
  Neutral: "中性",
  Greed: "贪婪",
  "Extreme Greed": "极度贪婪",
};

const TYPE_ZH = {
  EQUITY: "股票",
  ETF: "ETF",
  INDEX: "指数",
  CRYPTOCURRENCY: "加密",
  FUTURE: "期货",
  CURRENCY: "外汇",
  MUTUALFUND: "基金",
};

const UA_HDR = {
  "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
  Accept: "application/json",
};

const VALID_SYM_RE = /^[A-Z0-9^][A-Z0-9.\-=^]{0,19}$/;

function normalizeSymbol(raw) {
  return String(raw || "").trim().toUpperCase();
}

function isValidSymbol(sym) {
  return VALID_SYM_RE.test(sym);
}

function inferDecimals(sym, price) {
  const cfg = SYMBOL_MAP.get(sym);
  if (cfg) return cfg[3];
  const p = Number(price || 0);
  if (sym.endsWith("-USD") && p >= 1000) return 0;
  if (p >= 1000) return 1;
  if (p >= 10) return 2;
  if (p >= 1) return 3;
  return 4;
}

function inferKind(sym, quoteType) {
  const cfg = SYMBOL_MAP.get(sym);
  if (cfg) return cfg[2];
  if (sym.endsWith(".HK") || sym.endsWith(".SS") || sym.endsWith(".SZ")) return "cn_hk";
  if (sym.endsWith("-USD") || quoteType === "CRYPTOCURRENCY") return "crypto";
  if (sym.startsWith("^") || quoteType === "INDEX") return "index";
  if (sym.endsWith("=F") || quoteType === "FUTURE") return "cmdty";
  if (sym.endsWith("=X") || quoteType === "CURRENCY") return "fx";
  return "custom";
}

function roundNum(val, dec) {
  const f = Math.pow(10, dec);
  return Math.round(val * f) / f;
}

function downsample(closes, dec) {
  if (!Array.isArray(closes) || closes.length < 2) return [];
  const tail = closes.slice(-24);
  const n = Math.min(14, tail.length);
  const d = Math.max(dec, 2);
  if (n === tail.length) return tail.map((v) => roundNum(v, d));
  const step = (tail.length - 1) / (n - 1);
  const out = [];
  for (let i = 0; i < n; i++) out.push(roundNum(tail[Math.round(i * step)], d));
  return out;
}

function getCorsHeaders(request, env) {
  const origin = request.headers.get("Origin") || "";
  const allowed = new Set([
    (env.SITE_BASE_URL || "https://signal-brief-e8i.pages.dev").replace(/\/+$/, ""),
    "https://signal-brief-e8i.pages.dev",
    "https://chengtang1205.github.io",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
  ]);
  for (const extra of (env.EXTRA_ALLOWED_ORIGINS || "").split(",")) {
    const clean = extra.trim().replace(/\/+$/, "");
    if (clean) allowed.add(clean);
  }
  const allowOrigin = !origin || allowed.has(origin) ? (origin || "*") : "https://signal-brief-e8i.pages.dev";
  return {
    "Access-Control-Allow-Origin": allowOrigin,
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    Vary: "Origin",
  };
}

// Technical Indicators
function calcSMA(arr, period) {
  if (arr.length < period) return null;
  let sum = 0;
  for (let i = arr.length - period; i < arr.length; i++) sum += arr[i];
  return sum / period;
}

function calcEMASeries(arr, period) {
  if (arr.length < period) return [];
  const k = 2 / (period + 1);
  let ema = 0;
  for (let i = 0; i < period; i++) ema += arr[i];
  ema /= period;
  const out = [ema];
  for (let i = period; i < arr.length; i++) {
    ema = arr[i] * k + ema * (1 - k);
    out.push(ema);
  }
  return out;
}

function calcRSI14(arr) {
  if (arr.length < 15) return null;
  let gain = 0;
  let loss = 0;
  for (let i = 1; i <= 14; i++) {
    const diff = arr[i] - arr[i - 1];
    if (diff >= 0) gain += diff;
    else loss -= diff;
  }
  let avgG = gain / 14;
  let avgL = loss / 14;
  for (let i = 15; i < arr.length; i++) {
    const diff = arr[i] - arr[i - 1];
    const g = diff > 0 ? diff : 0;
    const l = diff < 0 ? -diff : 0;
    avgG = (avgG * 13 + g) / 14;
    avgL = (avgL * 13 + l) / 14;
  }
  if (avgL === 0) return 100;
  const rs = avgG / avgL;
  return 100 - 100 / (1 + rs);
}

function calcMACD(arr) {
  if (arr.length < 35) return null;
  const e12 = calcEMASeries(arr, 12);
  const e26 = calcEMASeries(arr, 26);
  const offset = e12.length - e26.length;
  const macdLine = [];
  for (let i = 0; i < e26.length; i++) macdLine.push(e12[i + offset] - e26[i]);
  const sigLine = calcEMASeries(macdLine, 9);
  if (!sigLine.length) return null;
  const macd = macdLine[macdLine.length - 1];
  const signal = sigLine[sigLine.length - 1];
  return { macd, signal, hist: macd - signal };
}

function calcVol20d(arr) {
  if (arr.length < 21) return null;
  const rets = [];
  for (let i = arr.length - 20; i < arr.length; i++) {
    if (arr[i - 1] > 0) rets.push(Math.log(arr[i] / arr[i - 1]));
  }
  if (rets.length < 10) return null;
  const mean = rets.reduce((a, b) => a + b, 0) / rets.length;
  const variance = rets.reduce((a, b) => a + (b - mean) * (b - mean), 0) / (rets.length - 1);
  return Math.sqrt(variance * 252) * 100;
}

async function fetchYahooChart(sym, range, interval) {
  const url = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(sym)}?range=${encodeURIComponent(range)}&interval=${encodeURIComponent(interval)}`;
  const resp = await fetch(url, { headers: UA_HDR, signal: AbortSignal.timeout(8000) });
  if (!resp.ok) return null;
  const json = await resp.json();
  return json?.chart?.result?.[0] || null;
}

async function buildDetailPayload(sym) {
  const r0 = await fetchYahooChart(sym, "1y", "1d");
  if (!r0) return null;

  const cfg = SYMBOL_MAP.get(sym);
  const pop = POPULAR_MAP.get(sym);
  const meta = r0.meta || {};
  const tsArr = r0.timestamp || [];
  const q0 = r0.indicators?.quote?.[0] || {};
  const closeArr = q0.close || [];
  const highArr = q0.high || [];
  const lowArr = q0.low || [];

  const rawPrice = Number(meta.regularMarketPrice || 0);
  const dec = inferDecimals(sym, rawPrice || closeArr[closeArr.length - 1] || 100);
  const label = (cfg && cfg[1]) || (pop && pop[1]) || meta.shortName || meta.longName || sym;
  const kind = inferKind(sym, meta.instrumentType);
  const newsQ = (cfg && cfg[4]) || (pop && pop[1].split(" ")[0]) || sym;

  const series = [];
  const closes = [];
  let calcHigh52 = 0;
  let calcLow52 = Infinity;
  for (let i = 0; i < tsArr.length; i++) {
    const c = Number(closeArr[i]);
    if (!Number.isFinite(c) || c <= 0) continue;
    const h = Number(highArr[i]);
    const l = Number(lowArr[i]);
    if (Number.isFinite(h) && h > calcHigh52) calcHigh52 = h;
    if (Number.isFinite(l) && l > 0 && l < calcLow52) calcLow52 = l;
    if (c > calcHigh52) calcHigh52 = c;
    if (c < calcLow52) calcLow52 = c;
    closes.push(c);
    series.push({ t: Number(tsArr[i]), c: roundNum(c, Math.max(dec, 2)) });
  }
  if (!closes.length && !(rawPrice > 0)) return null;

  const price = rawPrice > 0 ? rawPrice : closes[closes.length - 1];
  let prev = Number(meta.previousClose || 0);
  if (!(prev > 0) && closes.length >= 2) {
    const lastTs = series[series.length - 1].t;
    const mktTs = Number(meta.regularMarketTime || lastTs);
    const sameBar = Math.abs(mktTs - lastTs) < 18 * 3600 || Math.abs(closes[closes.length - 1] - price) / Math.max(price, 1e-6) < 0.0005;
    prev = sameBar ? closes[closes.length - 2] : closes[closes.length - 1];
  }
  if (!(prev > 0)) prev = price;
  const pct = prev > 0 ? ((price - prev) / prev) * 100 : 0;

  const high52w = Number(meta.fiftyTwoWeekHigh || (calcHigh52 > 0 ? calcHigh52 : price));
  const low52w = Number(meta.fiftyTwoWeekLow || (Number.isFinite(calcLow52) ? calcLow52 : price));
  const pos52w = high52w > low52w ? Math.max(0, Math.min(100, ((price - low52w) / (high52w - low52w)) * 100)) : 50;

  const retN = (days) => {
    if (closes.length <= days) return null;
    const base = closes[closes.length - 1 - days];
    return base > 0 ? roundNum(((price - base) / base) * 100, 2) : null;
  };
  const ret1y = closes.length >= 2 && closes[0] > 0 ? roundNum(((price - closes[0]) / closes[0]) * 100, 2) : null;

  // Compute YTD return vs last trading day of previous calendar year (or first bar of current year)
  let retYtd = null;
  if (series.length >= 2) {
    const latestYear = new Date(series[series.length - 1].t * 1000).getUTCFullYear();
    const jan1Ts = Date.UTC(latestYear, 0, 1) / 1000;
    let firstCurrIdx = series.findIndex((p) => p.t >= jan1Ts);
    if (firstCurrIdx === -1) firstCurrIdx = 0;
    const ytdBase = firstCurrIdx > 0 ? series[firstCurrIdx - 1].c : series[firstCurrIdx].c;
    if (ytdBase > 0) retYtd = roundNum(((price - ytdBase) / ytdBase) * 100, 2);
  }

  const ma20 = calcSMA(closes, 20);
  const ma50 = calcSMA(closes, 50);
  const ma200 = calcSMA(closes, 200);
  const rsi14 = calcRSI14(closes);
  const macdObj = calcMACD(closes);
  const vol20d = calcVol20d(closes);

  let score = 0;
  let signalsCount = 0;
  if (ma20 !== null) { signalsCount++; score += price >= ma20 ? 1 : -1; }
  if (ma50 !== null) { signalsCount++; score += price >= ma50 ? 1 : -1; }
  if (ma200 !== null) { signalsCount++; score += price >= ma200 ? 1 : -1; }
  if (macdObj !== null) { signalsCount++; score += macdObj.hist >= 0 ? 1 : -1; }
  if (rsi14 !== null) {
    signalsCount++;
    if (rsi14 >= 55 && rsi14 <= 72) score += 1;
    else if (rsi14 <= 45 && rsi14 >= 28) score -= 1;
  }

  let verdict = "震荡中性";
  let verdictTone = "neutral";
  if (score >= 4) { verdict = "强势多头"; verdictTone = "bull"; }
  else if (score >= 2) { verdict = "偏多趋势"; verdictTone = "bull"; }
  else if (score <= -4) { verdict = "弱势偏空"; verdictTone = "bear"; }
  else if (score <= -2) { verdict = "短期承压"; verdictTone = "bear"; }
  if (rsi14 !== null && rsi14 < 28) { verdict = "短线超卖"; verdictTone = "warn"; }
  else if (rsi14 !== null && rsi14 > 75) { verdict = "高位超买"; verdictTone = "warn"; }

  const pctDist = (ma) => (ma && ma > 0 ? roundNum(((price - ma) / ma) * 100, 2) : null);

  return {
    ok: true,
    symbol: sym,
    label,
    long_name: meta.longName || meta.shortName || label,
    exchange: meta.fullExchangeName || meta.exchangeName || "",
    currency: meta.currency || "",
    kind,
    decimals: dec,
    q: newsQ,
    price: roundNum(price, dec),
    pct: roundNum(pct, 2),
    day_high: meta.regularMarketDayHigh ? roundNum(Number(meta.regularMarketDayHigh), dec) : null,
    day_low: meta.regularMarketDayLow ? roundNum(Number(meta.regularMarketDayLow), dec) : null,
    volume: meta.regularMarketVolume ? Number(meta.regularMarketVolume) : null,
    high_52w: roundNum(high52w, dec),
    low_52w: roundNum(low52w, dec),
    pos_52w: roundNum(pos52w, 1),
    returns: {
      w1: retN(5),
      m1: retN(21),
      m3: retN(63),
      m6: retN(126),
      ytd: retYtd,
      y1: ret1y,
    },
    technicals: {
      verdict,
      tone: verdictTone,
      score,
      signals_count: signalsCount,
      ma20: ma20 !== null ? roundNum(ma20, dec) : null,
      ma20_dist: pctDist(ma20),
      ma50: ma50 !== null ? roundNum(ma50, dec) : null,
      ma50_dist: pctDist(ma50),
      ma200: ma200 !== null ? roundNum(ma200, dec) : null,
      ma200_dist: pctDist(ma200),
      rsi14: rsi14 !== null ? roundNum(rsi14, 1) : null,
      rsi_label: rsi14 === null ? "—" : rsi14 > 70 ? "超买区" : rsi14 < 30 ? "超卖区" : "中性区",
      macd: macdObj ? roundNum(macdObj.macd, Math.max(dec, 2)) : null,
      macd_signal: macdObj ? roundNum(macdObj.signal, Math.max(dec, 2)) : null,
      macd_hist: macdObj ? roundNum(macdObj.hist, Math.max(dec, 2)) : null,
      vol20d: vol20d !== null ? roundNum(vol20d, 1) : null,
    },
    series,
  };
}

async function buildHistoryPayload(sym, range) {
  const initialIv = range === "max" ? "1mo" : "1wk";
  let r0 = await fetchYahooChart(sym, range, initialIv);
  if (!r0) return null;

  let interval = initialIv;
  const extractSeries = (res) => {
    const tsArr = res.timestamp || [];
    const closeArr = res.indicators?.quote?.[0]?.close || [];
    const rawPrice = Number(res.meta?.regularMarketPrice || 0);
    const dec = inferDecimals(sym, rawPrice || closeArr[closeArr.length - 1] || 100);
    const out = [];
    for (let i = 0; i < tsArr.length; i++) {
      const c = Number(closeArr[i]);
      if (!Number.isFinite(c) || c <= 0) continue;
      out.push({ t: Number(tsArr[i]), c: roundNum(c, Math.max(dec, 2)) });
    }
    return { series: out, dec };
  };

  let { series, dec } = extractSeries(r0);
  // For recent IPOs where max/1mo has < 36 monthly points, upgrade cleanly to weekly bars!
  if (range === "max" && series.length < 36) {
    const wkRes = await fetchYahooChart(sym, "max", "1wk");
    if (wkRes) {
      const wk = extractSeries(wkRes);
      if (wk.series.length > series.length) {
        series = wk.series;
        dec = wk.dec;
        interval = "1wk";
      }
    }
  }
  if (series.length < 2) return null;

  const first = series[0].c;
  const last = series[series.length - 1].c;
  const pct = first > 0 ? roundNum(((last - first) / first) * 100, 2) : 0;

  return {
    ok: true,
    symbol: sym,
    range,
    interval,
    decimals: dec,
    pct,
    count: series.length,
    series,
  };
}

async function searchSymbols(rawQuery) {
  const q = String(rawQuery || "").trim();
  if (!q) return [];
  const qLow = q.toLowerCase();
  const qUp = q.toUpperCase();

  const results = [];
  const seen = new Set();
  const pushItem = (it) => {
    const s = normalizeSymbol(it.symbol);
    if (!s || !isValidSymbol(s) || seen.has(s)) return;
    seen.add(s);
    results.push({ ...it, symbol: s });
  };

  // 1. Built-in 45 core assets match
  for (const [sym, label, kind, , newsQ] of SYMBOLS) {
    if (sym.toLowerCase().includes(qLow) || label.toLowerCase().includes(qLow) || (newsQ && newsQ.toLowerCase().includes(qLow))) {
      pushItem({
        symbol: sym,
        label,
        long_name: sym,
        exchange: kind === "cn_hk" ? "中港" : kind === "crypto" ? "CRYPTO" : "核心行情",
        type: "已内置",
        builtin: true,
      });
    }
  }

  // 2. Curated Chinese/Global popular dictionary match
  for (const [sym, label, exch, type, aliases] of POPULAR_SEARCH) {
    if (sym.toLowerCase().includes(qLow) || label.toLowerCase().includes(qLow) || aliases.includes(qLow)) {
      pushItem({
        symbol: sym,
        label,
        long_name: label,
        exchange: exch,
        type,
        builtin: false,
      });
    }
  }

  // 3. Smart A-share / HK numeric code expansion (e.g. "601318" -> "601318.SS", "9992" -> "9992.HK")
  let yahooQuery = q;
  if (/^\d{6}$/.test(q)) {
    yahooQuery = q.startsWith("6") || q.startsWith("5") ? `${q}.SS` : `${q}.SZ`;
  } else if (/^\d{4}$/.test(q)) {
    yahooQuery = `${q}.HK`;
  }

  // 4. Live Yahoo Finance global symbol search
  try {
    const url = `https://query1.finance.yahoo.com/v1/finance/search?q=${encodeURIComponent(yahooQuery)}&quotesCount=10&newsCount=0&enableFuzzyQuery=true`;
    const resp = await fetch(url, { headers: UA_HDR, signal: AbortSignal.timeout(5500) });
    if (resp.ok) {
      const json = await resp.json();
      const allowedTypes = new Set(["EQUITY", "ETF", "INDEX", "CRYPTOCURRENCY", "FUTURE", "CURRENCY", "MUTUALFUND"]);
      for (const row of json?.quotes || []) {
        const sym = normalizeSymbol(row.symbol);
        if (!sym || !isValidSymbol(sym)) continue;
        if (row.quoteType && !allowedTypes.has(row.quoteType)) continue;
        const builtinCfg = SYMBOL_MAP.get(sym);
        const popCfg = POPULAR_MAP.get(sym);
        pushItem({
          symbol: sym,
          label: (builtinCfg && builtinCfg[1]) || (popCfg && popCfg[1]) || row.shortname || row.longname || sym,
          long_name: row.longname || row.shortname || sym,
          exchange: row.exchDisp || row.exchange || "",
          type: TYPE_ZH[row.quoteType] || row.quoteType || "标的",
          builtin: Boolean(builtinCfg),
        });
      }
    }
  } catch {
    // Graceful fallback to curated + direct probe below
  }

  // 5. Direct ticker validation fallback if exact ticker typed (e.g. CRWD, 688041.SS, 9992.HK)
  const probeSym = normalizeSymbol(yahooQuery);
  if (isValidSymbol(probeSym) && !seen.has(probeSym) && results.length < 3 && /^[A-Z0-9^]/.test(probeSym)) {
    try {
      const r0 = await fetchYahooChart(probeSym, "5d", "1d");
      if (r0 && r0.meta && Number(r0.meta.regularMarketPrice) > 0) {
        const m = r0.meta;
        pushItem({
          symbol: probeSym,
          label: m.shortName || m.longName || probeSym,
          long_name: m.longName || m.shortName || probeSym,
          exchange: m.fullExchangeName || m.exchangeName || "",
          type: TYPE_ZH[m.instrumentType] || "标的",
          builtin: false,
        });
      }
    } catch {}
  }

  // Exact ticker match floats to #1
  results.sort((a, b) => {
    const aEx = a.symbol === qUp || a.symbol === probeSym ? 0 : 1;
    const bEx = b.symbol === qUp || b.symbol === probeSym ? 0 : 1;
    return aEx - bEx;
  });
  return results.slice(0, 10);
}

async function fetchSparkSymbols(symList) {
  if (!symList.length) return {};
  const syms = encodeURIComponent(symList.join(","));
  const url = `https://query1.finance.yahoo.com/v8/finance/spark?symbols=${syms}&range=2d&interval=1h`;
  const resp = await fetch(url, { headers: UA_HDR, signal: AbortSignal.timeout(7000) });
  if (!resp.ok) return {};
  return resp.json();
}

async function fetchCryptoFng() {
  try {
    const resp = await fetch("https://api.alternative.me/fng/?limit=1", {
      headers: { "User-Agent": "Mozilla/5.0 DailySignalBrief/2.0" },
      signal: AbortSignal.timeout(4500),
    });
    if (!resp.ok) return null;
    const j = await resp.json();
    const d0 = j?.data?.[0];
    if (!d0) return null;
    const cls = String(d0.value_classification || "");
    return { value: Number(d0.value || 0), label: FNG_ZH[cls] || cls };
  } catch {
    return null;
  }
}

function parseSparkRow(sym, row, label, kind, dec, newsQ, onTape) {
  if (!row) return null;
  const closes = (Array.isArray(row.close) ? row.close : []).map(Number).filter((n) => Number.isFinite(n) && n > 0);
  const price = Number(row.fulldayPrice || (closes.length ? closes[closes.length - 1] : 0));
  const prev = Number(row.previousClose || row.chartPreviousClose || 0);
  if (!Number.isFinite(price) || price <= 0) return null;
  const d = dec !== null ? dec : inferDecimals(sym, price);
  const pct = prev > 0 ? ((price - prev) / prev) * 100 : Number(row.fulldayChangePercent || 0);
  return {
    symbol: sym,
    label,
    kind,
    price: roundNum(price, d),
    decimals: d,
    pct: roundNum(pct, 2),
    spark: downsample(closes, d),
    q: newsQ,
    tape: Boolean(onTape),
  };
}

async function buildLivePayload() {
  const batches = [];
  for (let i = 0; i < SYMBOLS.length; i += 15) batches.push(SYMBOLS.slice(i, i + 15).map((s) => s[0]));
  const [batchResults, cryptoFng] = await Promise.all([
    Promise.allSettled(batches.map(fetchSparkSymbols)),
    fetchCryptoFng(),
  ]);
  const rawMap = {};
  for (const r of batchResults) {
    if (r.status === "fulfilled" && r.value && typeof r.value === "object") Object.assign(rawMap, r.value);
  }
  const quotes = [];
  const bySym = {};
  for (const [sym, label, kind, dec, newsQ, onTape] of SYMBOLS) {
    const item = parseSparkRow(sym, rawMap[sym], label, kind, dec, newsQ, onTape);
    if (!item) continue;
    quotes.push(item);
    bySym[sym] = item;
  }
  const pulse = {};
  if (bySym["^TNX"] && bySym["^IRX"]) {
    const spreadBp = roundNum((bySym["^TNX"].price - bySym["^IRX"].price) * 100, 1);
    pulse.spread_10y_3m_bp = spreadBp;
    pulse.inverted = spreadBp < 0;
  }
  if (bySym["^VIX"]) { pulse.vix = bySym["^VIX"].price; pulse.vix_pct = bySym["^VIX"].pct; }
  if (bySym["DX-Y.NYB"]) { pulse.dxy = bySym["DX-Y.NYB"].price; }
  if (cryptoFng) { pulse.crypto_fng = cryptoFng; }
  const now = new Date();
  const sh = new Date(now.getTime() + 8 * 3600 * 1000);
  const hh = String(sh.getUTCHours()).padStart(2, "0");
  const mm = String(sh.getUTCMinutes()).padStart(2, "0");
  return { ok: true, updated_ts: Math.floor(now.getTime() / 1000), updated_hhmm: `${hh}:${mm}`, count: quotes.length, quotes, pulse };
}

async function buildExtraQuotes(extraSyms) {
  const rawMap = await fetchSparkSymbols(extraSyms);
  const out = [];
  for (const sym of extraSyms) {
    const pop = POPULAR_MAP.get(sym);
    const label = (pop && pop[1]) || sym;
    const newsQ = (pop && pop[1].split(" ")[0]) || sym;
    const item = parseSparkRow(sym, rawMap[sym], label, inferKind(sym, ""), null, newsQ, false);
    if (item) out.push(item);
  }
  return out;
}

export default {
  async fetch(request, env, ctx) {
    const cors = getCorsHeaders(request, env);
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });
    const url = new URL(request.url);
    const cache = caches.default;

    if (url.pathname === "/health" || url.pathname === "/") {
      return new Response(
        JSON.stringify({
          ok: true,
          service: "signal-brief-quotes",
          symbols: SYMBOLS.length,
          endpoints: ["/quotes", "/search?q=<Q>", "/detail?symbol=<SYM>", "/history?symbol=<SYM>&range=3y|5y|max"],
        }),
        { status: 200, headers: { "Content-Type": "application/json; charset=utf-8", ...cors } }
      );
    }

    if (url.pathname === "/search") {
      const q = (url.searchParams.get("q") || "").trim().slice(0, 48);
      if (!q) {
        return new Response(JSON.stringify({ ok: true, query: "", results: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json; charset=utf-8", ...cors },
        });
      }
      const sKey = new Request(`https://signal-brief-quotes.internal/search-v1/${encodeURIComponent(q.toLowerCase())}`, { method: "GET" });
      const cached = await cache.match(sKey);
      if (cached) {
        const hh = new Headers(cached.headers);
        Object.entries(cors).forEach(([k, v]) => hh.set(k, v));
        hh.set("X-Search-Cache", "HIT");
        return new Response(cached.body, { status: cached.status, headers: hh });
      }
      const results = await searchSymbols(q);
      const body = JSON.stringify({ ok: true, query: q, count: results.length, results });
      const cacheResp = new Response(body, {
        status: 200,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": `public, max-age=${SEARCH_TTL_SEC}, s-maxage=${SEARCH_TTL_SEC}`,
        },
      });
      ctx.waitUntil(cache.put(sKey, cacheResp.clone()));
      const outH = new Headers(cacheResp.headers);
      Object.entries(cors).forEach(([k, v]) => outH.set(k, v));
      outH.set("X-Search-Cache", "MISS");
      return new Response(body, { status: 200, headers: outH });
    }

    if (url.pathname === "/history") {
      const sym = normalizeSymbol(url.searchParams.get("symbol"));
      const range = (url.searchParams.get("range") || "").trim().toLowerCase();
      if (!isValidSymbol(sym)) {
        return new Response(JSON.stringify({ error: "Invalid symbol" }), { status: 400, headers: { "Content-Type": "application/json", ...cors } });
      }
      if (!["3y", "5y", "max"].includes(range)) {
        return new Response(JSON.stringify({ error: "Unsupported range (use 3y, 5y, or max)" }), { status: 400, headers: { "Content-Type": "application/json", ...cors } });
      }
      const hKey = new Request(`https://signal-brief-quotes.internal/history-v1/${encodeURIComponent(sym)}/${range}`, { method: "GET" });
      const cached = await cache.match(hKey);
      if (cached) {
        const hh = new Headers(cached.headers);
        Object.entries(cors).forEach(([k, v]) => hh.set(k, v));
        hh.set("X-History-Cache", "HIT");
        return new Response(cached.body, { status: cached.status, headers: hh });
      }
      const hist = await buildHistoryPayload(sym, range);
      if (!hist) {
        return new Response(JSON.stringify({ error: "Failed to fetch history" }), { status: 502, headers: { "Content-Type": "application/json", ...cors } });
      }
      const body = JSON.stringify(hist);
      const cacheResp = new Response(body, {
        status: 200,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": `public, max-age=${HISTORY_TTL_SEC}, s-maxage=${HISTORY_TTL_SEC}`,
        },
      });
      ctx.waitUntil(cache.put(hKey, cacheResp.clone()));
      const outH = new Headers(cacheResp.headers);
      Object.entries(cors).forEach(([k, v]) => outH.set(k, v));
      outH.set("X-History-Cache", "MISS");
      return new Response(body, { status: 200, headers: outH });
    }

    if (url.pathname === "/detail") {
      const sym = normalizeSymbol(url.searchParams.get("symbol"));
      if (!isValidSymbol(sym)) {
        return new Response(JSON.stringify({ error: "Invalid symbol" }), {
          status: 400,
          headers: { "Content-Type": "application/json", ...cors },
        });
      }
      const dKey = new Request(`https://signal-brief-quotes.internal/detail-v3/${encodeURIComponent(sym)}`, { method: "GET" });
      const cached = await cache.match(dKey);
      if (cached) {
        const hh = new Headers(cached.headers);
        Object.entries(cors).forEach(([k, v]) => hh.set(k, v));
        hh.set("X-Detail-Cache", "HIT");
        return new Response(cached.body, { status: cached.status, headers: hh });
      }
      const t0 = Date.now();
      const detail = await buildDetailPayload(sym);
      console.log(JSON.stringify({ event: "detail_refresh", symbol: sym, ok: Boolean(detail), ms: Date.now() - t0 }));
      if (!detail) {
        return new Response(JSON.stringify({ error: "Symbol not found or history unavailable" }), {
          status: 404,
          headers: { "Content-Type": "application/json", ...cors },
        });
      }
      const body = JSON.stringify(detail);
      const cacheResp = new Response(body, {
        status: 200,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": `public, max-age=${DETAIL_TTL_SEC}, s-maxage=${DETAIL_TTL_SEC}`,
        },
      });
      ctx.waitUntil(cache.put(dKey, cacheResp.clone()));
      const outH = new Headers(cacheResp.headers);
      Object.entries(cors).forEach(([k, v]) => outH.set(k, v));
      outH.set("X-Detail-Cache", "MISS");
      return new Response(body, { status: 200, headers: outH });
    }

    if (url.pathname !== "/quotes") {
      return new Response(JSON.stringify({ error: "Not Found" }), { status: 404, headers: { "Content-Type": "application/json", ...cors } });
    }

    const forceFresh = url.searchParams.get("force") === "1";
    const extraRaw = (url.searchParams.get("extra") || "").trim();
    const extraSyms = [...new Set(extraRaw.split(",").map(normalizeSymbol).filter((s) => isValidSymbol(s) && !SYMBOL_MAP.has(s)))].slice(0, 15);

    const cacheKey = new Request("https://signal-brief-quotes.internal/quotes-v1", { method: "GET" });
    let basePayload = null;
    let cacheState = "MISS";
    if (!forceFresh) {
      const cached = await cache.match(cacheKey);
      if (cached) {
        basePayload = await cached.json();
        cacheState = "HIT";
      }
    }
    if (!basePayload) {
      const t0 = Date.now();
      basePayload = await buildLivePayload();
      console.log(JSON.stringify({ event: "quotes_refresh", count: basePayload.count, ms: Date.now() - t0 }));
      if (basePayload.count > 0) {
        const cacheResp = new Response(JSON.stringify(basePayload), {
          status: 200,
          headers: {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": `public, max-age=${CACHE_TTL_SEC}, s-maxage=${CACHE_TTL_SEC}`,
          },
        });
        ctx.waitUntil(cache.put(cacheKey, cacheResp));
      }
    }

    let extraQuotes = [];
    if (extraSyms.length) {
      const exKey = new Request(`https://signal-brief-quotes.internal/extra-v1/${encodeURIComponent([...extraSyms].sort().join(","))}`, { method: "GET" });
      let hit = !forceFresh ? await cache.match(exKey) : null;
      if (hit) {
        extraQuotes = await hit.json();
      } else {
        extraQuotes = await buildExtraQuotes(extraSyms);
        if (extraQuotes.length) {
          ctx.waitUntil(cache.put(exKey, new Response(JSON.stringify(extraQuotes), {
            status: 200,
            headers: {
              "Content-Type": "application/json; charset=utf-8",
              "Cache-Control": `public, max-age=${CACHE_TTL_SEC}, s-maxage=${CACHE_TTL_SEC}`,
            },
          })));
        }
      }
    }

    const finalPayload = extraQuotes.length ? { ...basePayload, extra_quotes: extraQuotes } : basePayload;
    return new Response(JSON.stringify(finalPayload), {
      status: basePayload.count > 0 ? 200 : 502,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": basePayload.count > 0 ? `public, max-age=${CACHE_TTL_SEC}, s-maxage=${CACHE_TTL_SEC}` : "no-store",
        "X-Quotes-Cache": cacheState,
        ...cors,
      },
    });
  },
};
