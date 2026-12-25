"""Modular enhancements for Daily Signal Brief:
- Traditional -> Simplified Chinese normalization (for HK/TW feeds like BBC中文)
- Smart representative headline selection (avoids clickbait/soft-feature prefixes)
- Incremental translation cache + DeepSeek API (deepseek-chat) with 1-line impact insight
- Post-translation cross-lingual deduplication (merges CN + EN coverage of same event)
- Standalone Chinese PWA App bundle writer (index.html, manifest.json, sw.js, icon.svg,
  7-day JSON archive, dates.json, rss.xml) ready for Cloudflare Pages & GitHub Pages
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import html
import json
import math
import os
import re
import shutil
import struct
import subprocess
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from brief_seo import get_site_base_url, write_seo_static_bundle
from brief_project import english_reader
from brief_events import write_event_pages
from brief_tools import COMPARE
from publisher_stats import rank_coverage, story_order
from news_dedup_engine import _conflicting_subjects, _headline_subject, _TOPIC_PHRASES
from site_config import inject_page_services, service_urls
from translation_guard import guard_translation
from chinese_text import _T2S_TABLE, _tw2sp, feed_title_and_identity, trad_to_simp

# Migrate pre-fix prose on read. Leave keys, links, IDs and timestamps intact.
_ZH_CACHE_VERSION = "__zh_script_v2__"
_LEGACY_ZH = json.loads(Path(__file__).with_name("legacy_zh.json").read_text(encoding="utf-8"))
_LEGACY_WORDS = re.compile("|".join(map(re.escape, _LEGACY_ZH)))
_ME_PAIR = re.compile(r"要幺(?![幺妹弟儿兒鸡雞蛾女叔字])([^，,。！？\n]{1,60}[，,]\s*)要幺(?![幺妹弟儿兒鸡雞蛾女叔字])")


def _repair_legacy_text(text, *, repair_me=True):
    if not isinstance(text, str):
        return text
    # Old output is lossy. Only restore unambiguous fragments, never globally
    # reverse e.g. 内核/进程/布尔 or apply this migration to new source text.
    text = _LEGACY_WORDS.sub(lambda m: _LEGACY_ZH[m.group()], text)
    if repair_me and "幺" in text:
        text = _ME_PAIR.sub(r"要么\1要么", text)
        text = re.sub(r"([什甚怎这這那多])幺(?![幺妹弟儿兒鸡雞蛾女叔字])", r"\1么", text)
    return text


def _load_chinese_cache(cache_path: Path) -> dict:
    data = json.loads(cache_path.read_text(encoding="utf-8"))
    previous = data.pop("__preserve_me_v1__", False)
    if data.pop(_ZH_CACHE_VERSION, False):
        return data

    def repair(value):
        return _repair_legacy_text(value, repair_me=not previous)

    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        items = entry.get("items")
        rows = [entry, *items] if isinstance(items, list) else [entry]
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key in ("title", "text", "snippet", "impact", "t", "s", "i", "headline", "summary"):
                if key in row:
                    row[key] = repair(row[key])
            for key in ("b", "themes"):
                if isinstance(row.get(key), list):
                    row[key] = [repair(v) for v in row[key]]
            if isinstance(row.get("channels"), dict):
                row["channels"] = {k: repair(v) for k, v in row["channels"].items()}
    return data


def load_feed_cache(cache_path: Path, ttl_hours: int = 24) -> dict[str, dict]:
    if not cache_path.exists():
        return {}
    try:
        data = _load_chinese_cache(cache_path)
        cutoff = time.time() - ttl_hours * 3600
        return {k: v for k, v in data.items() if isinstance(v, dict) and float(v.get("ts", 0)) >= cutoff}
    except Exception:
        return {}


def save_feed_cache(cache_path: Path, cache: dict[str, dict]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({**cache, _ZH_CACHE_VERSION: True}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


_SOFT_PREFIX_RE = re.compile(
    r"(?i)^(?:"
    r"here\s+(?:are|is)\s+\d+\s+things|"
    r"\d+\s+things\s+to\s+know|"
    r"what\s+to\s+know|"
    r"morning\s+minute\s*:|"
    r"live\s+updates?\s*:|"
    r"watch\s*:|"
    r"video\s*:|"
    r"podcast\s*:|"
    r"opinion\s*:|"
    r"analysis\s*:|"
    r"explainer\s*:|"
    r"q&a\s*:|"
    r"quiz\s*:"
    r")"
)


def pick_best_representative(members: list[dict], fallback: dict) -> dict:
    """Pick the clearest factual headline as cluster representative (penalize soft/clickbait prefixes)."""
    if len(members) <= 1:
        return fallback

    def _score(m: dict) -> tuple[float, float]:
        t = m["title"].strip()
        s = float(m.get("feed_weight", 1.0)) * 2.0
        if _SOFT_PREFIX_RE.search(t):
            s -= 4.5
        if "?" in t and len(t) < 70:
            s -= 0.8
        # Prefer informative headline length (35..110 chars)
        ln = len(t)
        if 28 <= ln <= 115:
            s += 1.0
        elif ln < 18:
            s -= 1.2
        # Slight bonus for having a non-duplicate informative snippet
        if m.get("snippet") and m["snippet"] != t and len(m["snippet"]) > 40:
            s += 0.6
        return (s, float(m.get("published_ts", 0.0)))

    return max(members, key=_score)


_CT2_POST_FIXES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"龙卷风现金|旋风现金"), "Tornado Cash"),
    (re.compile(r"未释放的模型"), "未发布的模型"),
    (re.compile(r"在巴基斯坦地雷|巴基斯坦地雷"), "巴基斯坦矿山"),
    (re.compile(r"滑动"), "下挫"),
    (re.compile(r"联邦储备局"), "美联储"),
    (re.compile(r"Ethereum基金会"), "以太坊基金会"),
    (re.compile(r"Nvidia首席执行官Jensen Huang|Nvidia CEO\s*Jensen Huang"), "英伟达 CEO 黄仁勋"),
    (re.compile(r"Jensen Huang"), "黄仁勋"),
    (re.compile(r"\bNasdaq\b"), "纳斯达克"),
    (re.compile(r"^元断电"), "Meta 宕机"),
    (re.compile(r"^元(?=公司|推出|发布|计划|收购|股价|裁员|AI|将|称|正)"), "Meta "),
    (re.compile(r"黑色的星期五"), "黑色星期五"),
    (re.compile(r"\b(iOS|iPadOS|macOS|watchOS|Android|Windows)\s*([0-9][0-9.]*)\s*地物"), r"\1 \2 新特性"),
    (re.compile(r"[:：]\s*iOS中的新事物"), "：iOS 更新亮点"),
]


def _log_llm_err(provider: str, stage: str, exc: Exception) -> None:
    """Log LLM API failures without exposing credentials."""
    tag = provider or "llm"
    if isinstance(exc, urllib.error.HTTPError):
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="ignore").replace("\n", " ").strip()[:180]
        except Exception:
            detail = str(exc.reason or "")
        print(f"[{tag}] {stage} failed: HTTP {exc.code} {detail}")
    else:
        print(f"[{tag}] {stage} failed: {type(exc).__name__}: {str(exc)[:180]}")


def _log_deepseek_err(stage: str, exc: Exception) -> None:
    _log_llm_err("deepseek", stage, exc)


def _resolve_llm_config(api_key: str | None = None) -> tuple[str, str, str, str]:
    """Resolve (api_key, base_url, model, provider_name). Prefers free GEMINI_API_KEY when set."""
    if api_key is not None and api_key.strip():
        return (
            api_key.strip(),
            os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip() or "https://api.deepseek.com",
            os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat",
            "deepseek",
        )
    gem_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if gem_key:
        return (
            gem_key,
            os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").strip()
            or "https://generativelanguage.googleapis.com/v1beta/openai",
            os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
            "gemini",
        )
    ds_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if ds_key:
        return (
            ds_key,
            os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip() or "https://api.deepseek.com",
            os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat",
            "deepseek",
        )
    return ("", "https://api.deepseek.com", "deepseek-chat", "none")


def _parse_llm_json(content: str) -> dict:
    txt = (content or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    parsed = json.loads(txt)
    return parsed if isinstance(parsed, dict) else {}


def _llm_chat_json(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict],
    *,
    temperature: float = 0.25,
    timeout: int = 40,
    stage: str = "chat",
    provider: str = "deepseek",
) -> dict:
    """Call OpenAI-compatible chat/completions in JSON mode with gentle 429/503 retry."""
    req_body = json.dumps(
        {
            "model": model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": messages,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "DailySignalBrief/2.0",
    }
    for attempt in range(2):
        req = urllib.request.Request(url, data=req_body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            return _parse_llm_json(content)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503) and attempt == 0:
                time.sleep(4.0)
                continue
            _log_llm_err(provider, stage, exc)
            return {}
        except Exception as exc:
            _log_llm_err(provider, stage, exc)
            return {}
    return {}


def post_polish_ct2_zh(zh: str) -> str:
    s = zh
    for pat, repl in _CT2_POST_FIXES:
        s = pat.sub(repl, s)
    return s


def _cache_key(title: str, snippet: str = "") -> str:
    raw = f"{title.strip()}|{snippet.strip()[:220]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def load_trans_cache(cache_path: Path, ttl_days: int = 7) -> dict[str, dict]:
    if not cache_path.exists():
        return {}
    try:
        data = _load_chinese_cache(cache_path)
        cutoff = time.time() - ttl_days * 86400
        return {k: v for k, v in data.items() if isinstance(v, dict) and float(v.get("ts", 0)) >= cutoff}
    except Exception:
        return {}


def save_trans_cache(cache_path: Path, cache: dict[str, dict], max_entries: int = 5500) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if len(cache) > max_entries:
            items = sorted(cache.items(), key=lambda kv: float(kv[1].get("ts", 0)), reverse=True)[:max_entries]
            cache = dict(items)
        cache_path.write_text(json.dumps({**cache, _ZH_CACHE_VERSION: True}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _deepseek_translate_batch(
    batch: list[dict],
    api_key: str,
    base_url: str = "https://api.deepseek.com",
    model: str = "deepseek-chat",
    timeout: int = 40,
    provider: str = "deepseek",
) -> dict[str, dict]:
    """Call OpenAI-compatible LLM in JSON mode for editorial-grade Chinese translation + impact + bullets."""
    sys_prompt = (
        "你是资深中文财经、科技与国际新闻主编。请将输入的英文新闻列表精准翻译为自然、专业、简洁的简体中文。\n"
        "严格要求：\n"
        "1. 标题(t)要像财联社/华尔街见闻的中文新闻标题，杜绝机翻味（如 mine 在矿业语境译作“矿山”，"
        "flags 译作“警示/发现”，保留 Tornado Cash、OpenAI、ETF、FDA、BN254、F-35 等通用术语；"
        "Nvidia 译“英伟达”、Jensen Huang 译“黄仁勋”、Fed 译“美联储”、Ethereum 译“以太坊”）。\n"
        "2. 摘要(s)流畅凝练；若输入未提供摘要则输出空字符串。\n"
        "3. 核心影响(i)：仅当 need_impact=true 时，用1句不超过42字的简体中文点明此事对市场、行业或读者的关键影响；否则输出空字符串。\n"
        "4. 要点速读(b)：仅当 need_bullets=true 时，结合标题和摘要提炼2~3条简明中文事实要点（数组，每条≤32字）；否则输出空数组 []。\n"
        '5. 市场情绪(m)：仅对金融/宏观/加密/商业公司事件评估影响方向，取 "bullish"(明确利好)、"bearish"(明确利空)、"risk"(风险警示) 或 "neutral"(纯资讯/科研/开源工具/不确定一律给 neutral，宁缺毋滥)。\n'
        '6. 只返回合法 JSON 对象：{"items": [{"id": "...", "t": "中文标题", "s": "中文摘要", "i": "核心影响", "b": ["要点1"], "m": "neutral"}]}，保持每个 id 与输入完全一致。'
    )
    user_payload = json.dumps({"items": batch}, ensure_ascii=False)
    parsed = _llm_chat_json(
        base_url,
        api_key,
        model,
        [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_payload},
        ],
        temperature=0.2,
        timeout=timeout,
        stage="translate_batch",
        provider=provider,
    )
    out: dict[str, dict] = {}
    for item in parsed.get("items", []):
        iid = str(item.get("id", ""))
        if iid:
            raw_b = item.get("b") or []
            bullets = [trad_to_simp(str(x).strip()) for x in raw_b if str(x).strip()][:3]
            raw_m = str(item.get("m", "")).strip().lower()
            mood = raw_m if raw_m in ("bullish", "bearish", "risk", "neutral") else ""
            out[iid] = {
                "t": trad_to_simp(str(item.get("t", "")).strip()),
                "s": trad_to_simp(str(item.get("s", "")).strip()),
                "i": trad_to_simp(str(item.get("i", "")).strip()),
                "b": bullets,
                "m": mood,
            }
    return out


def _deepseek_cn_impacts_and_digest(
    events: list[dict],
    cache: dict[str, dict],
    api_key: str,
    base_url: str = "https://api.deepseek.com",
    model: str = "deepseek-chat",
    provider: str = "deepseek",
) -> dict:
    """Generate (1) 💡 核心影响 for top 12 native CN events (cached) and (2) 🧠 60s Global Editor's Digest."""
    now = time.time()

    # Part A: Incremental 💡 核心影响 + 📖 30秒要点速读 for top 20 native Chinese events
    cn_candidates = [ev for ev in events if ev.get("lang") == "zh"][:20]
    cn_misses: list[dict] = []
    for ev in cn_candidates:
        snip = (ev.get("snippet") or "").strip()
        need_b = bool(snip and snip != ev["title"] and len(snip) >= 45)
        ck = "cnimp2_" + _cache_key(ev["title"], "")
        hit = cache.get(ck)
        if hit and hit.get("i") and (not need_b or "b" in hit):
            ev["impact_zh"] = trad_to_simp(hit["i"])
            if hit.get("b"):
                ev["bullets_zh"] = [trad_to_simp(x) for x in hit["b"]][:3]
            hit["ts"] = now
        elif api_key:
            cn_misses.append({"id": ck, "title": ev["title"], "snippet": snip[:220], "need_b": need_b})
        else:
            old_hit = cache.get("cnimp_" + _cache_key(ev["title"], ""))
            if old_hit and old_hit.get("i"):
                ev["impact_zh"] = trad_to_simp(old_hit["i"])

    if api_key and cn_misses:
        sys_p = (
            "你是资深中文财经与科技主编。请为以下每条中文热点新闻：\n"
            "1. 写1句不超过42字的简体中文「核心影响」(i)，指出其对行业、市场或读者的实质意义。\n"
            "2. 当 need_b=true 时，结合标题与摘要提炼2~3条简明中文事实要点(b数组，每条≤32字)；否则输出 []。\n"
            '只返回合法JSON：{"items":[{"id":"...","i":"核心影响","b":["要点1","要点2"]}]}。'
        )
        parsed = _llm_chat_json(
            base_url,
            api_key,
            model,
            [
                {"role": "system", "content": sys_p},
                {"role": "user", "content": json.dumps({"items": cn_misses}, ensure_ascii=False)},
            ],
            temperature=0.25,
            timeout=35,
            stage="cn_impacts",
            provider=provider,
        )
        for it in parsed.get("items", []):
            ck = str(it.get("id", ""))
            imp = trad_to_simp(str(it.get("i", "")).strip())
            raw_b = it.get("b") or []
            bullets = [trad_to_simp(str(x).strip()) for x in raw_b if str(x).strip()][:3]
            if ck and imp:
                cache[ck] = {"i": imp, "b": bullets, "ts": now}
        for ev in cn_candidates:
            hit = cache.get("cnimp2_" + _cache_key(ev["title"], ""))
            if hit and hit.get("i"):
                ev["impact_zh"] = hit["i"]
                if hit.get("b"):
                    ev["bullets_zh"] = hit["b"]

    # Part B: Global 60-second Editor's Digest + All 13 Channel-Specific Briefings (cached together by Top-10 fp)
    all_channels = (
        "finance", "ai_tech", "world", "science", "crypto", "cn",
        "ev_auto", "dev_sec", "startup", "gadgets", "gaming", "health", "sports",
    )
    top15 = events[:15]
    fp_raw = "|".join((ev.get("title_zh") or ev.get("title", ""))[:36] for ev in top15[:10])
    d_key = "digestv8_" + hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:14]
    cached_digest = cache.get(d_key)
    if cached_digest and cached_digest.get("summary"):
        cached_digest["ts"] = now
        cached_src = str(cached_digest.get("provider") or provider or "deepseek")
        return {
            "headline": cached_digest.get("headline", ""),
            "summary": cached_digest.get("summary", ""),
            "themes": cached_digest.get("themes", []),
            "channels": cached_digest.get("channels", {}),
            "source": f"{cached_src}-cached",
        }

    if api_key and top15:
        lines = [
            f"{idx}. [{ev.get('category')}] {ev.get('title_zh') or ev.get('title')}"
            + (f"（影响：{ev['impact_zh']}）" if ev.get("impact_zh") else "")
            for idx, ev in enumerate(top15, 1)
        ]
        # Add top 3 per channel so all 13 channel briefs are rich and domain-specific
        per_ch_lines = []
        for ch_id in all_channels:
            ch_evs = [e for e in events if e.get("category") == ch_id][:3]
            if ch_evs:
                per_ch_lines.append(
                    f"[{ch_id}] " + " / ".join((e.get("title_zh") or e.get("title", ""))[:40] for e in ch_evs)
                )
        sys_d = (
            "你是《信号早报》首席主编。请根据今日高信号热点，生成「全局60秒总览」以及 13 个垂直频道各自的1~2句极简精要。\n"
            "严格返回合法 JSON：\n"
            '{"headline":"18字内今日核心主题","summary":"120~160字全局脉络总览（有因果洞察，勿简单罗列）",'
            '"themes":["主线1(≤8字)","主线2","主线3"],'
            '"channels":{"finance":"金融宏观(≤65字)","ai_tech":"AI科技(≤65字)","world":"全球要闻(≤65字)",'
            '"science":"科学医药(≤65字)","crypto":"Web3加密(≤65字)","cn":"中文商业(≤65字)",'
            '"ev_auto":"新能源智驾(≤65字)","dev_sec":"开发安全(≤65字)","startup":"创投出海(≤65字)",'
            '"gadgets":"数码效率(≤65字)","gaming":"游戏影音(≤65字)","health":"健康长寿(≤65字)","sports":"体育焦点(≤65字)"}}'
        )
        user_msg = "【全局 Top 15】\n" + "\n".join(lines) + "\n\n【13 频道焦点】\n" + "\n".join(per_ch_lines)
        parsed = _llm_chat_json(
            base_url,
            api_key,
            model,
            [
                {"role": "system", "content": sys_d},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.3,
            timeout=45,
            stage="daily_digest",
            provider=provider,
        )
        raw_ch = parsed.get("channels") or {}
        clean_ch = {
            k: trad_to_simp(str(v).strip())
            for k, v in raw_ch.items()
            if k in all_channels and str(v).strip()
        }
        dig = {
            "headline": trad_to_simp(str(parsed.get("headline", "")).strip()),
            "summary": trad_to_simp(str(parsed.get("summary", "")).strip()),
            "themes": [trad_to_simp(str(x).strip()) for x in (parsed.get("themes") or []) if str(x).strip()][:4],
            "channels": clean_ch,
            "provider": provider,
            "ts": now,
        }
        if dig["summary"]:
            cache[d_key] = dig
            return {**dig, "source": provider}

    # Local translation and cross-language ranking have not run yet.
    return {"source": "rule-fallback"}


_ENGLISH_SENTENCE = re.compile(r"(?:[A-Za-z][A-Za-z0-9'’-]*[ \t]+){6}[A-Za-z]")


def _chinese_copy(text: str | None) -> str:
    """Retain mixed brand names, but reject missing or echoed English translations."""
    value = (text or "").strip()
    return value if _CJK_ONLY_RE.search(value) and not _ENGLISH_SENTENCE.search(value) else ""


def _chinese_headline(event: dict) -> str:
    return _chinese_copy(event.get("title_zh")) or _chinese_copy(event.get("title"))


def _headline_summary(titles: list[str], prefix: str, limit: int) -> str:
    if not titles:
        return "本期中文摘要暂不可用，可查看原文。"
    parts = []
    for title in titles:
        part = title[:limit].rstrip(" ，,。；;：:")
        parts.append(part + "…" if len(title) > limit else part)
    suffix = "" if parts[-1].endswith(("！", "？", "!", "?", "…")) else "。"
    return prefix + "；".join(parts) + suffix


def finalize_chinese_digest(events: list[dict], digest: dict) -> dict:
    """Fill missing editorial copy from the final, translated and ranked event list."""
    headlines = []
    by_channel: dict[str, list[str]] = {}
    for event in events:
        channel = event.get("category")
        if channel in _CHANNEL_RSS_META:
            by_channel.setdefault(channel, [])
        title = _chinese_headline(event)
        if not title:
            continue
        if len(headlines) < 3:
            headlines.append(title)
        if channel in by_channel and len(by_channel[channel]) < 2:
            by_channel[channel].append(title)

    editorial = digest.get("source") in ("deepseek", "deepseek-cached", "gemini", "gemini-cached")
    channels = dict(digest.get("channels") or {}) if editorial else {}
    for channel, titles in by_channel.items():
        if not _chinese_copy(channels.get(channel)):
            channels[channel] = _headline_summary(titles, "重点关注：", 34)
    if editorial and _chinese_copy(digest.get("summary")):
        return {**digest, "channels": channels}

    return {
        "headline": "今日全球多主题核心焦点速览",
        "summary": _headline_summary(headlines, "今日重点关注：", 38),
        "themes": ["跨源共振热点", "全球市场动态", "AI与前沿科技"],
        "channels": channels,
        "source": "rule-fallback",
        "calendar": digest.get("calendar"),
    }


_CAL_TRIGGER_RE = re.compile(
    r"(?:本周|明日|明天|下周|将于|即将|倒计时|议息|利率决议|点阵图|投票|发布会|开播|上线|下架|财报|(?<![a-z])(?:fomc|cpi|pce|fed decision|earnings|keynote|launch|vote|summit|grand prix)(?![a-z]))",
    re.I,
)
_CAL_DATE_RE = re.compile(r"(\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}/\d{1,2}|本周[一二三四五六日天]?|明日|明天|下周[一二三四五六日天]?|今晚)")


def build_rule_calendar(events: list[dict], *, chinese_only: bool = False) -> list[dict]:
    """Deterministic fallback extracting real forward-looking catalysts from current events."""
    out: list[dict] = []
    seen: set[str] = set()
    cat_tag = {
        "finance": "宏观", "ai_tech": "AI", "crypto": "加密", "world": "地缘",
        "ev_auto": "智驾", "gaming": "影音", "sports": "体育", "science": "科研", "cn": "商业",
    }
    for ev in events[:120]:
        t = _chinese_headline(ev) if chinese_only else (ev.get("title_zh") or ev.get("title") or "").strip()
        if not t or not _CAL_TRIGGER_RE.search(f"{t} {ev.get('title', '')}"):
            continue
        key = t[:16]
        if key in seen:
            continue
        seen.add(key)
        dm = _CAL_DATE_RE.search(t)
        when = dm.group(1).replace(" ", "") if dm else "近期关注"
        impact = _chinese_copy(ev.get("impact_zh")) if chinese_only else ev.get("impact_zh")
        out.append(
            {
                "date": when,
                "tag": cat_tag.get(ev.get("category", ""), "焦点"),
                "title": t[:36] + ("…" if len(t) > 36 else ""),
                "impact": (impact or f"来源：{ev.get('source', '')}")[:42],
                "importance": "high" if ev.get("category") in ("finance", "world", "ai_tech") or ev.get("unique_sources", 1) >= 2 else "med",
                "event_id": ev.get("id", ""),
            }
        )
        if len(out) >= 6:
            break
    return out


# Verified official global central bank & macro release schedule (federalreserve.gov, bls.gov, ecb.europa.eu, boj.or.jp)
# Tuple: (iso_date, tag, title, impact, symbols, keywords)
_OFFICIAL_MACRO_CALENDAR: list[tuple[str, str, str, str, list[str], list[str]]] = [
    ("2026-12-09", "宏观", "美联储 FOMC 12 月议息决议与点阵图", "决定美股、美债收益率与美元年末定价方向（美东 14:00）", ["^TNX", "^GSPC", "DX-Y.NYB", "GC=F"], ["美联储", "美债", "降息", "标普"]),
    ("2026-12-10", "宏观", "美国 11 月 CPI 通胀数据（BLS）", "检验通胀黏性与 2027 年利率路径（美东 08:30 / 北京 21:30）", ["^GSPC", "^IXIC", "^TNX", "GC=F"], ["通胀", "CPI", "美联储", "美股"]),
    ("2026-12-17", "宏观", "欧洲央行 (ECB) 12 月利率决议", "欧元区货币政策与欧元汇率关键节点（CET 14:15）", ["^GDAXI", "EURUSD=X"], ["欧洲央行", "欧元", "欧洲"]),
    ("2026-12-18", "宏观", "日本央行 (BOJ) 12 月货币政策决议", "全球套息交易、美元/日元与日经 225 核心催化", ["^N225", "JPY=X"], ["日本央行", "日元", "日经"]),
    ("2027-01-08", "宏观", "美国 12 月非农就业报告 (NFP)", "2027 开年首份重磅就业数据，牵动降息预期（美东 08:30）", ["^GSPC", "^TNX", "DX-Y.NYB"], ["非农", "就业", "美联储", "美股"]),
    ("2027-01-13", "宏观", "美国 12 月 CPI 通胀数据（BLS）", "检验 2026 年底通胀收官与核心物价走势", ["^GSPC", "^IXIC", "^TNX"], ["通胀", "CPI", "美联储"]),
    ("2027-01-22", "宏观", "日本央行 (BOJ) 1 月议息与季度展望", "含季度经济与通胀展望报告，日元波动率窗口", ["^N225", "JPY=X"], ["日本央行", "日元", "日本"]),
    ("2027-01-27", "宏观", "美联储 FOMC 1 月议息决议", "2027 年首场美联储议息会议（美东 14:00）", ["^TNX", "^GSPC", "GC=F"], ["美联储", "美债", "降息"]),
    ("2027-02-04", "宏观", "欧洲央行 (ECB) 2 月利率决议", "2027 年欧洲央行首场货币政策会议", ["^GDAXI", "EURUSD=X"], ["欧洲央行", "欧元"]),
    ("2027-02-05", "宏观", "美国 1 月非农就业报告 (NFP)", "检验年初美国劳动力市场冷暖（美东 08:30）", ["^GSPC", "^TNX"], ["非农", "就业", "美股"]),
    ("2027-02-11", "宏观", "美国 1 月 CPI 通胀数据（BLS）", "年初通胀口径更新与核心服务价格焦点", ["^GSPC", "^TNX", "GC=F"], ["通胀", "CPI", "美联储"]),
    ("2027-03-05", "宏观", "美国 2 月非农就业报告 (NFP)", "3 月 FOMC 议息前最关键就业指标", ["^GSPC", "^TNX"], ["非农", "就业", "美联储"]),
    ("2027-03-10", "宏观", "美国 2 月 CPI 通胀数据（BLS）", "3 月点阵图前最后一份 CPI 数据", ["^GSPC", "^IXIC", "^TNX"], ["通胀", "CPI", "美联储"]),
    ("2027-03-17", "宏观", "美联储 FOMC 3 月议息决议与点阵图", "更新全年经济预测与利率点阵图（SEP）", ["^TNX", "^GSPC", "DX-Y.NYB", "GC=F"], ["美联储", "点阵图", "降息"]),
    ("2027-04-28", "宏观", "美联储 FOMC 4 月议息决议", "二季度货币政策定调（美东 14:00）", ["^TNX", "^GSPC"], ["美联储", "美债"]),
    ("2027-06-09", "宏观", "美联储 FOMC 6 月议息决议与点阵图", "年中货币政策与 SEP 经济预测更新", ["^TNX", "^GSPC", "GC=F"], ["美联储", "点阵图"]),
    ("2027-07-28", "宏观", "美联储 FOMC 7 月议息决议", "下半年首场美联储议息会议", ["^TNX", "^GSPC"], ["美联储", "美债"]),
    ("2027-09-15", "宏观", "美联储 FOMC 9 月议息决议与点阵图", "三季度关键利率与 SEP 点阵图更新", ["^TNX", "^GSPC"], ["美联储", "点阵图"]),
    ("2027-11-17", "宏观", "美联储 FOMC 11 月议息决议", "年末利率路径关键会议", ["^TNX", "^GSPC"], ["美联储", "美债"]),
]


def _month_end_iso(year: int, month: int) -> str:
    import calendar as _cal_mod
    last_day = _cal_mod.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-{last_day:02d}"


def merge_structured_calendar(today_iso: str, news_cal: list[dict] | None) -> list[dict]:
    """Merge verified upcoming official global macro dates with fresh news-extracted catalysts."""
    try:
        today_dt = datetime.strptime(today_iso[:10], "%Y-%m-%d").date()
    except Exception:
        today_dt = datetime.now().date()

    # Build evergreen monthly China NBS Official PMI for current & next month (published month-end)
    dynamic_macro = list(_OFFICIAL_MACRO_CALENDAR)
    for offset in (0, 1):
        m = today_dt.month + offset
        y = today_dt.year + (m - 1) // 12
        m = ((m - 1) % 12) + 1
        pmi_iso = _month_end_iso(y, m)
        dynamic_macro.append((
            pmi_iso,
            "宏观",
            f"中国 {m} 月官方制造业 PMI（统计局）",
            "检验 A 股、港股与人民币汇率基本面景气度（北京 09:30）",
            ["000001.SS", "^HSI", "CNH=X"],
            ["A股", "港股", "人民币", "中国"],
        ))

    macro_items: list[dict] = []
    seen_macro: set[str] = set()
    for iso_d, tag, title, impact, syms, kws in dynamic_macro:
        try:
            ev_dt = datetime.strptime(iso_d, "%Y-%m-%d").date()
        except Exception:
            continue
        delta = (ev_dt - today_dt).days
        if delta < 0 or delta > 45:
            continue
        if iso_d + title[:8] in seen_macro:
            continue
        seen_macro.add(iso_d + title[:8])
        macro_items.append({
            "date": f"{ev_dt.month:02d}-{ev_dt.day:02d}",
            "iso_date": iso_d,
            "days_until": delta,
            "tag": tag,
            "title": title,
            "impact": impact,
            "importance": "high",
            "source_kind": "macro",
            "symbols": syms,
            "keywords": kws,
            "event_id": "",
        })
    macro_items.sort(key=lambda x: (x["days_until"], x["title"]))
    chosen = macro_items[:5]

    # Strict deterministic filter so past/concluded headlines never sneak into upcoming catalysts
    past_re = re.compile(
        r"(胜出|当选|落幕|已公布|公布后|加息后|升息后|降息后|重挫|暴跌|大跌|暴涨|收涨|收跌|"
        r"被控|遇袭|袭击|身亡|辞职|变天|已落地|落地后|创下|创出|宣布裁员|达成协议|完成收购|获批|已通过|清仓)"
    )
    future_re = re.compile(
        r"(财报|业绩|决议|议息|听证|投票|大会|峰会|上市|IPO|生效|截止|下架|解锁|公布|数据|发布会|"
        r"将发布|将公布|将举行|即将|前瞻|窗口|earnings|summit|keynote|launch|release|vote|decision|fomc|cpi|nfp|pmi)",
        re.I,
    )
    explicit_date_re = re.compile(r"(\d{1,2}[-/月]\d{1,2}|明日|明天|下周|本周[一二三四五六日]|周[一二三四五六日]|月底|年底|Q[1-4])")

    # Merge up to 2 high-confidence non-duplicate forward-looking breaking catalysts
    macro_titles_low = " ".join(m["title"].lower() for m in chosen)
    news_added = 0
    for item in (news_cal or []):
        if not isinstance(item, dict) or not item.get("title"):
            continue
        title_str = str(item.get("title", "")).strip()
        date_str = str(item.get("date", "")).strip()
        t_low = title_str.lower()
        if past_re.search(title_str):
            continue
        if not (future_re.search(title_str) or explicit_date_re.search(date_str)):
            continue
        if any(k in t_low and k in macro_titles_low for k in ("fomc", "美联储", "cpi", "非农", "欧洲央行", "日本央行", "pmi")):
            continue
        chosen.append(item)
        news_added += 1
        if news_added >= 2 or len(chosen) >= 7:
            break
    return chosen


def _enrich_angles_and_calendar(
    events: list[dict],
    cache: dict[str, dict],
    api_key: str,
    base_url: str,
    model: str,
    provider: str = "deepseek",
) -> list[dict]:
    """Build the calendar. Compare final report membership locally after merging."""
    now = time.time()
    today_str = datetime.now().strftime("%Y-%m-%d")
    # Prior release cached opinions by lead + source count, which cannot bind
    # a claim to a particular article. Never use these in subsequent editions.
    for key in list(cache):
        if key.startswith("angle_"):
            del cache[key]

    fwd_pool = [
        ev for ev in events[:140]
        if _CAL_TRIGGER_RE.search(f"{ev.get('title_zh') or ev.get('title', '')} {ev.get('title', '')}")
    ][:18]
    cal_fp = hashlib.sha256((today_str + "|" + "|".join(e["id"] for e in fwd_pool[:8])).encode("utf-8")).hexdigest()[:12]
    cal_key = f"calv2_{today_str}_{cal_fp}"
    c_hit = cache.get(cal_key)
    if c_hit and isinstance(c_hit.get("items"), list) and c_hit["items"]:
        c_hit["ts"] = now
        return c_hit["items"]

    if api_key and fwd_pool:
        lines = [
            f"- [{ev['id']}] ({ev.get('category')}) {ev.get('title_zh') or ev.get('title', '')}"
            + (f"｜{ev['impact_zh']}" if ev.get("impact_zh") else "")
            for ev in fwd_pool
        ]
        sys_c = (
            f"今天是 {today_str}。你是金融与科技日程编辑。请从以下新闻中仅提炼「尚未发生、即将到来的明确催化事件」（如即将举行的议息、财报发布、重要数据公布、产品发布会、投票、代币解锁/下架），严格排除已经发生或已有结果的新闻（如大选胜出、加息落地、暴跌重挫），严禁编造新闻里没提到的日期；若无明确未来事件可返回空数组。\n"
            '只返回合法 JSON：{"items":[{"date":"如 12-15/明日/下周/本周五","tag":"宏观|AI|加密|地缘|科技|体育","title":"≤24字未来事件名","impact":"≤32字前瞻看点","importance":"high|med","event_id":"对应方括号内的id"}]}。'
        )
        parsed = _llm_chat_json(
            base_url,
            api_key,
            model,
            [
                {"role": "system", "content": sys_c},
                {"role": "user", "content": "\n".join(lines)},
            ],
            temperature=0.2,
            timeout=30,
            stage="calendar",
            provider=provider,
        )
        valid_ids = {e["id"] for e in fwd_pool}
        clean_cal = []
        for it in (parsed.get("items") or [])[:6]:
            t = trad_to_simp(str(it.get("title", "")).strip())
            if not t:
                continue
            eid = str(it.get("event_id", "")).strip()
            clean_cal.append(
                {
                    "date": trad_to_simp(str(it.get("date", "近期")).strip())[:12],
                    "tag": trad_to_simp(str(it.get("tag", "焦点")).strip())[:6],
                    "title": t[:36],
                    "impact": trad_to_simp(str(it.get("impact", "")).strip())[:48],
                    "importance": "high" if str(it.get("importance", "")).lower() == "high" else "med",
                    "event_id": eid if eid in valid_ids else "",
                }
            )
        if clean_cal:
            cache[cal_key] = {"items": clean_cal, "ts": now}
            return clean_cal

    # Resolve fallback titles and event IDs after the cross-language merge.
    return []


def translate_events_incremental_deepseek(
    events: list[dict],
    cache_path: Path,
    api_key: str | None = None,
) -> tuple[int, int, str, dict]:
    """Populate title_zh / snippet_zh / impact_zh / bullets_zh from cache + LLM (Gemini free tier / DeepSeek) + global 60s digest.

    Returns (cache_hits, llm_translated, engine_tag, daily_digest).
    """
    key, base_url, model, provider = _resolve_llm_config(api_key)
    cache = load_trans_cache(cache_path)
    now = time.time()
    cache_hits = 0
    llm_translated = 0

    # Cap LLM translation on free tiers to Top high-signal stories (saving ~75% quota; tail falls back to local CT2 + guard)
    default_cap = "90" if provider == "gemini" else "0"
    try:
        max_llm_en = max(0, int(os.environ.get("LLM_TRANSLATE_MAX_EVENTS", default_cap)))
    except ValueError:
        max_llm_en = 90 if provider == "gemini" else 0

    misses: list[tuple[str, dict, bool]] = []
    seen_keys: set[str] = set()
    en_rank = 0
    for rank, ev in enumerate(events):
        if ev.get("lang") == "en":
            en_rank += 1
            snip = ev["snippet"] if (ev.get("snippet") and ev["snippet"] != ev["title"]) else ""
            ck = _cache_key(ev["title"], snip)
            need_impact = rank < 45 or ev.get("unique_sources", 1) >= 2
            need_bullets = en_rank <= 30 and bool(snip)
            hit = cache.get(ck)
            has_needed_bullets = (not need_bullets) or ("b" in (hit or {}))
            within_tier = (max_llm_en == 0) or (en_rank <= max_llm_en) or (ev.get("unique_sources", 1) >= 2)
            if hit and hit.get("t") and (not need_impact or hit.get("i") is not None) and has_needed_bullets:
                ev["title_zh"] = hit["t"]
                if hit.get("s"):
                    ev["snippet_zh"] = hit["s"]
                if hit.get("i"):
                    ev["impact_zh"] = hit["i"]
                if hit.get("b"):
                    ev["bullets_zh"] = hit["b"]
                if hit.get("m"):
                    ev["sentiment"] = hit["m"]
                hit["ts"] = now
                cache_hits += 1
            elif key and within_tier and ck not in seen_keys:
                seen_keys.add(ck)
                misses.append(
                    (
                        ck,
                        {
                            "id": ck,
                            "title": ev["title"],
                            "snippet": snip[:240],
                            "need_impact": need_impact,
                            "need_bullets": need_bullets,
                        },
                        True,
                    )
                )
        for o in ev.get("others", []):
            if (o.get("lang") != "zh" and not o.get("title_zh")
                    and any("a" <= c.lower() <= "z" for c in o.get("title", ""))):
                ock = _cache_key(o["title"], "")
                ohit = cache.get(ock)
                if ohit and ohit.get("t"):
                    o["title_zh"] = ohit["t"]
                    ohit["ts"] = now
                    cache_hits += 1
                elif key and (max_llm_en == 0 or rank < 25) and ock not in seen_keys:
                    seen_keys.add(ock)
                    misses.append((ock, {"id": ock, "title": o["title"], "snippet": "", "need_impact": False, "need_bullets": False}, False))

    if key and misses:
        batch_size = 15 if provider == "gemini" else 12
        max_workers = 2 if provider == "gemini" else 6
        batches: list[list[dict]] = []
        cur: list[dict] = []
        for _, item, _ in misses:
            cur.append(item)
            if len(cur) >= batch_size:
                batches.append(cur)
                cur = []
        if cur:
            batches.append(cur)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
            futs = [ex.submit(_deepseek_translate_batch, b, key, base_url, model, provider=provider) for b in batches]
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                for ck, val in res.items():
                    if val.get("t"):
                        cache[ck] = {
                            "t": val["t"],
                            "s": val.get("s", ""),
                            "i": val.get("i", ""),
                            "b": val.get("b", []),
                            "m": val.get("m", ""),
                            "ts": now,
                        }
                        llm_translated += 1

        for ev in events:
            if ev.get("lang") == "en" and not ev.get("title_zh"):
                snip = ev["snippet"] if (ev.get("snippet") and ev["snippet"] != ev["title"]) else ""
                hit = cache.get(_cache_key(ev["title"], snip))
                if hit and hit.get("t"):
                    ev["title_zh"] = hit["t"]
                    if hit.get("s"):
                        ev["snippet_zh"] = hit["s"]
                    if hit.get("i"):
                        ev["impact_zh"] = hit["i"]
                    if hit.get("b"):
                        ev["bullets_zh"] = hit["b"]
                    if hit.get("m"):
                        ev["sentiment"] = hit["m"]
            for o in ev.get("others", []):
                if o.get("lang") != "zh" and not o.get("title_zh"):
                    ohit = cache.get(_cache_key(o["title"], ""))
                    if ohit and ohit.get("t"):
                        o["title_zh"] = ohit["t"]

    # Apply editorial corrections before the digest and before persisting any
    # cached or newly generated translation. Never reuse a reversed comparison.
    for ev in events:
        for article in [ev, *ev.get("others", [])]:
            before = article.get("title_zh"), article.get("snippet_zh")
            guard_translation(article)
            if before == (article.get("title_zh"), article.get("snippet_zh")):
                continue
            source = article["title"]
            # Non-lead translations were requested with the title-only key.
            snippet = (article.get("snippet") or "") if article is ev else ""
            ck = _cache_key(source, snippet if snippet != source else "")
            if not article.get("title_zh"):
                cache.pop(ck, None)
            elif ck in cache:
                cache[ck]["t"] = article["title_zh"]
                cache[ck]["s"] = article.get("snippet_zh", "")

    daily_digest = _deepseek_cn_impacts_and_digest(events, cache, key, base_url, model, provider=provider)
    daily_digest["calendar"] = _enrich_angles_and_calendar(events, cache, key, base_url, model, provider=provider)
    if key:
        save_trans_cache(cache_path, cache)
        return cache_hits, llm_translated, f"{provider}-cached", daily_digest
    return cache_hits, 0, ("cache-only" if cache_hits else "none"), daily_digest


_CJK_ONLY_RE = re.compile(r"[\u4e00-\u9fff]+")
_CROSS_NAMES = re.compile(r"[A-Za-z][A-Za-z0-9&+-]{1,24}")
_CROSS_STOP = frozenset("的是在了和与为对将把被让从到以就也")
_VENDOR_NAMES = {"google", "apple", "gemini", "openai", "meta", "microsoft", "anthropic"}
_GENERIC_NAMES = {"ai", "app", "agent", "agents", "api", "pro", "max", "the", "new", "and", "for", "web"}


def _zh_bigrams(text: str) -> set[str]:
    # Do not create spurious adjacent pairs by first deleting stop characters.
    return {chunk[i:i + 2] for chunk in _CJK_ONLY_RE.findall(_TOPIC_PHRASES.sub(" ", text))
            for i in range(len(chunk) - 1)
            if chunk[i] not in _CROSS_STOP and chunk[i+1] not in _CROSS_STOP}


def _group_constraints(event: dict) -> dict[str, str] | None:
    """Carry vetoes from every original and translation across the second pass."""
    result = {}
    for report in [event, *event.get("others", [])]:
        for title in (report.get("title"), report.get("title_zh")):
            if not title:
                continue
            subject = _headline_subject(title)
            if _conflicting_subjects(subject, result):
                return None
            result.update(subject)
    return result


def _translated_match(a: set[str], b: set[str], names_a: set[str], names_b: set[str]) -> bool:
    # Entity tags represent broad topics. Neither a tag, number nor a repeated
    # name counts as a second independent reason to join two stories.
    n = len(a & b)
    if n < 3:
        return False
    overlap = n / min(len(a), len(b))
    shared = names_a & names_b
    if names_a - shared and names_b - shared and shared <= _VENDOR_NAMES:
        return False
    return ((n >= 5 and overlap >= 0.48)
            or (n >= 3 and overlap >= 0.70)
            or (bool(shared) and overlap >= 0.38)
            or (len(shared) >= 2 and overlap >= 0.28))


def merge_cross_lingual(events: list[dict], now_ts: float) -> list[dict]:
    """Combine translated coverage, keeping conflicting and uncertain groups apart."""
    if len(events) < 2:
        return events

    # Compare in a single language. An English report without a verified
    # translation cannot be joined using its Chinese tags or snippet.
    texts = [(ev.get("title_zh") if ev.get("lang") == "en" else ev.get("title")) or "" for ev in events]
    texts = [t.translate(_T2S_TABLE) for t in texts]
    bigrams = [_zh_bigrams(t) for t in texts]
    names = [{w.lower() for w in _CROSS_NAMES.findall(_TOPIC_PHRASES.sub(" ", t))} - _GENERIC_NAMES for t in texts]
    constraints = [_group_constraints(ev) for ev in events]
    times = [[row["published_ts"] for row in [ev, *ev.get("others", [])]
              if (row.get("published_ts") or 0) > 0] for ev in events]

    merged_into: set[int] = set()
    for i, ei in enumerate(events):
        left = constraints[i]
        if i in merged_into or left is None or len(bigrams[i]) < 3:
            continue
        for j in range(i + 1, len(events)):
            if j in merged_into:
                continue
            ej = events[j]
            if ei.get("lang") == ej.get("lang") or len(bigrams[j]) < 3:
                continue
            if not _translated_match(bigrams[i], bigrams[j], names[i], names[j]):
                continue
            right = constraints[j]
            if right is None or _conflicting_subjects(left, right):
                continue
            if "report_period" in left or "report_period" in right:
                # A translated formula such as "net profit grew" is not an
                # issuer. Require a matching name or ticker in both groups.
                if not any(k in left and k in right for k in ("issuer_zh", "issuer_en", "ticker")):
                    continue
            timestamps = times[i] + times[j]
            if timestamps and max(timestamps) - min(timestamps) > 86400:
                continue
            times[i] = timestamps
            left.update(right)
            merged_into.add(j)
            seen = {report.get("url") for report in [ei, *ei["others"]]}
            secondary = {key: ej[key] for key in (
                "title", "title_zh", "title_en", "snippet", "snippet_zh", "snippet_en",
                "source", "lang", "url", "published_ts", "image_url", "translation_review"
            ) if key in ej}
            for report in [secondary, *ej.get("others", [])]:
                url = report.get("url")
                if url and url in seen:
                    continue
                seen.add(url)
                ei["others"].append(report)
            ei["topics"] = sorted(set(ei.get("topics", [])) | set(ej.get("topics", [])))
            ei["published_ts"] = max(ei.get("published_ts", 0), ej.get("published_ts", 0))
            if not ei.get("impact_zh") and ej.get("impact_zh"):
                ei["impact_zh"] = ej["impact_zh"]
            if not ei.get("bullets_zh") and ej.get("bullets_zh"):
                ei["bullets_zh"] = ej["bullets_zh"]
            if not ei.get("image_url") and ej.get("image_url"):
                ei["image_url"] = ej["image_url"]
            if "_weights" in ei and "_weights" in ej:
                for key, weight in ej["_weights"].items():
                    ei["_weights"][key] = max(ei["_weights"].get(key, 0), weight)
                ei["avg_weight"] = round(sum(ei["_weights"].values()) / len(ei["_weights"]), 3)
            ei["base_kw_hits"] = max(ei.get("base_kw_hits", 0), ej.get("base_kw_hits", 0))
            rank_coverage(ei, now_ts)
            ei["others"].sort(key=lambda o: (-o.get("published_ts", 0), o.get("source", "")))

    out = [ev for idx, ev in enumerate(events) if idx not in merged_into]
    out.sort(key=story_order)
    return out


_PWA_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs>
    <linearGradient id="g" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#0ea5e9"/>
      <stop offset="100%" stop-color="#6366f1"/>
    </linearGradient>
  </defs>
  <rect width="512" height="512" rx="112" fill="#080d1a"/>
  <rect x="28" y="28" width="456" height="456" rx="92" fill="url(#g)" opacity="0.16"/>
  <path d="M276 88L142 280h102l-26 144 152-206H264l12-130z" fill="url(#g)"/>
</svg>
"""

_PWA_MANIFEST = {
    "name": "信号早报 · 全球多主题实时中文智能早报",
    "short_name": "信号早报",
    "description": "每 30 分钟聚合 13 个领域的 120 路中英文信源，提供多源对读、双语早报与双人播客。",
    "start_url": "./index.html",
    "display": "standalone",
    "background_color": "#FFFFFF",
    "theme_color": "#0F4C81",
    "lang": "zh-CN",
    "icons": [
        {"src": "./icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"},
    ],
}

_PWA_SW_JS = r"""const CACHE = "signal-brief-shell-v5";
const SHELL = ["./", "./index.html", "./manifest.json", "./icon.svg", "./qrcode.js", "./pulse.js"];
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k.startsWith("signal-brief-shell-") && k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});

// Same validation at the network and rendering boundaries, including v5 cache hits.
function validEdition(data, partial) {
  if (!data || (data._partial ?? false) !== partial ||
      !Number.isFinite(data.generated_ts) || data.generated_ts <= 0 ||
      !/^\d{4}-\d{2}-\d{2}$/.test(data.date) ||
      typeof data.generated_at !== "string" || !data.generated_at.startsWith(data.date + " ") ||
      !Number.isFinite(Date.parse(data.generated_at.replace(" ", "T"))) ||
      !Number.isInteger(data.feeds_total) || data.feeds_total < 1 ||
      !Number.isInteger(data.feeds_ok) || data.feeds_ok < 0 || data.feeds_ok > data.feeds_total ||
      !Array.isArray(data.events) || !data.events.length) return false;
  for (const rows of [data.market_ticker, data.hot_entities, data.upcoming_calendar, data.archive_dates]) {
    if (rows != null && (!Array.isArray(rows) || rows.includes(null))) return false;
  }
  const total = data.stats?.unique_events;
  if (total != null && (!Number.isInteger(total) || total < data.events.length ||
      (!partial && total !== data.events.length))) return false;
  const ids = new Set();
  for (const item of data.events) {
    if (!item || ids.has(item.id) || ![item.id, item.title, item.source, item.url, item.category]
      .every(value => typeof value === "string" && value.trim())) return false;
    if (item.others != null && (!Array.isArray(item.others) ||
        item.others.some(row => !row || typeof row.title !== "string" || typeof row.url !== "string"))) return false;
    for (const labels of [item.entities, item.sources, item.publishers, item.topics]) {
      if (labels != null && !Array.isArray(labels)) return false;
    }
    ids.add(item.id);
  }
  return true;
}

// Serialize the compare-and-store step across tabs. A slow older request must
// never replace a newer one, even if network responses arrive out of order.
let writes = Promise.resolve();
async function snapshot(request, url) {
  const partial = url.pathname.endsWith("/latest-top.json");
  const key = url.origin + url.pathname;
  let response, data;
  try {
    const r = await fetch(request, {signal: globalThis.AbortSignal?.timeout?.(8000)});
    if (r.status === 200) {
      const body = await r.clone().json();
      if (validEdition(body, partial)) {
        response = r;
        data = body;
      }
    }
  } catch {} // Network, timeout or a non-JSON error page.
  const next = writes.then(async () => {
    let cached;
    try { cached = await (await caches.match(key))?.json(); } catch {}
    if (validEdition(cached, partial) && (!data || data.generated_ts < cached.generated_ts ||
        data.date < cached.date)) {
      return new Response(JSON.stringify(cached), {headers: {
        "Content-Type": "application/json", "X-SB-Edition-Cache": "1", "Cache-Control": "no-store"
      }});
    }
    if (!response) return Response.error();
    try { await (await caches.open(CACHE)).put(key, response.clone()); } catch {}
    return response;
  });
  writes = next.then(() => {}, () => {});
  return next;
}

self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.endsWith("/data/latest.json") || url.pathname.endsWith("/data/latest-top.json")) {
    e.respondWith(snapshot(e.request, url));
    return;
  }
  const cacheable = url.pathname.endsWith(".html") || url.pathname.endsWith("/icon.svg");
  e.respondWith((async () => {
    let res;
    try {
      res = await fetch(e.request);
    } catch {
      const cached = await caches.match(e.request, {ignoreSearch: e.request.mode === "navigate"});
      return cached || Response.error();
    }
    if (res.status >= 500 && e.request.mode === "navigate") {
      return (await caches.match(e.request, {ignoreSearch:true})) || res;
    }
    if (res.ok && cacheable) {
      try { await (await caches.open(CACHE)).put(e.request, res.clone()); } catch {}
    }
    return res;
  })());
});
"""


_CHANNEL_RSS_META: dict[str, str] = {
    "finance": "金融宏观",
    "ai_tech": "AI科技",
    "ev_auto": "新能源智驾",
    "dev_sec": "开发安全",
    "startup": "创投出海",
    "world": "全球要闻",
    "science": "科学医药",
    "crypto": "Web3加密",
    "cn": "中文商业",
    "gadgets": "数码效率",
    "gaming": "游戏影音",
    "health": "健康长寿",
    "sports": "体育焦点",
}


def write_rss_xml(
    path: Path,
    payload: dict,
    site_url: str = "",
    *,
    category: str | None = None,
    channel_label: str = "",
    featured_only: bool = False,
) -> None:
    evs = payload.get("events", [])
    if category:
        evs = [e for e in evs if e.get("category") == category]
    if featured_only:
        evs = [e for e in evs if int(e.get("unique_sources", 1) or 1) >= 2 or float(e.get("signal_score", 0) or 0) >= 4.5]
    items_xml = []
    for ev in evs[: (18 if featured_only else 25)]:
        title = ev.get("title_zh") or ev.get("title", "")
        snip = ev.get("snippet_zh") or ev.get("snippet", "")
        impact = ev.get("impact_zh", "")
        angle = ev.get("angles_zh", "")
        desc_parts = []
        if impact:
            desc_parts.append(f"【核心影响】{impact}")
        if angle:
            desc_parts.append(f"【多源视角】{angle}")
        if snip and snip != title and snip != ev.get("title"):
            desc_parts.append(snip)
        desc_parts.append(f"来源：{ev.get('source', '')} | 推荐分：{ev.get('signal_score', 0):.1f}")
        pub_dt = datetime.fromtimestamp(ev.get("published_ts") or time.time(), tz=timezone.utc)
        items_xml.append(
            "    <item>\n"
            f"      <title>{html.escape(title)}</title>\n"
            f"      <link>{html.escape(ev.get('url', ''))}</link>\n"
            f"      <guid isPermaLink=\"false\">{html.escape(ev.get('id', ''))}</guid>\n"
            f"      <pubDate>{format_datetime(pub_dt)}</pubDate>\n"
            f"      <description>{html.escape(' | '.join(desc_parts))}</description>\n"
            "    </item>"
        )
    if featured_only:
        ch_title = "信号早报 · 精选高信号 (Featured)"
        ch_link = site_url or "https://signal-brief-e8i.pages.dev/"
        ch_desc = "来自至少两家媒体或推荐分达到 4.5 的精选报道。"
    else:
        ch_title = f"信号早报 · {channel_label}" if channel_label else payload.get("title", "信号早报")
        ch_link = f"{site_url.rstrip('/')}/?cat={category}" if (site_url and category) else (site_url or "https://signal-brief-e8i.pages.dev/")
        ch_desc = (
            f"信号早报「{channel_label}」垂直频道实时中文精译 RSS（自动去重降噪 · 每30分钟更新）"
            if channel_label
            else f"全球 13 大领域实时中文高纯度早报（自动去重降噪 · {payload.get('feeds_total', 104)} 源双语）"
        )
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>{html.escape(ch_title)}</title>\n"
        f"    <link>{html.escape(ch_link)}</link>\n"
        f"    <description>{html.escape(ch_desc)}</description>\n"
        "    <language>zh-CN</language>\n"
        + "\n".join(items_xml)
        + "\n  </channel>\n</rss>\n"
    )
    path.write_text(rss, encoding="utf-8")


def _build_audio_broadcast_script(payload: dict) -> str:
    """Build a crisp ~2.5-minute natural radio anchor script for Microsoft Neural TTS."""
    gen_at = payload.get("generated_at", "")
    hm = gen_at.split(" ")[-1] if " " in gen_at else gen_at
    parts = [f"你好，欢迎收听信号早报，现在是北京时间 {hm}。"]

    mkt = payload.get("market_ticker") or []
    mkt_bits = []
    for sym in ("^GSPC", "^IXIC", "GC=F", "BTC-USD"):
        m = next((x for x in mkt if x.get("symbol") == sym), None)
        if m:
            d = "上涨" if float(m.get("pct", 0)) >= 0 else "下跌"
            mkt_bits.append(f"{m['label']}{d}百分之{abs(float(m['pct'])):.1f}")
    if mkt_bits:
        parts.append("先看全球行情脉搏：" + "，".join(mkt_bits) + "。")

    dig = payload.get("daily_digest") or {}
    if dig.get("summary"):
        hl = dig.get("headline", "")
        parts.append(f"今日核心主题：{hl}。{dig['summary']}")

    evs = payload.get("events") or []
    parts.append("接下来为你播报今日 6 条最高信号热点。")
    for idx, ev in enumerate(evs[:6], 1):
        t = (ev.get("title_zh") or ev.get("title", "")).strip()
        imp = (ev.get("impact_zh") or "").strip()
        line = f"第 {idx} 条，{t}。"
        if imp:
            line += f"核心影响：{imp}"
            if not line.endswith(("。", "！", "？")):
                line += "。"
        parts.append(line)

    parts.append("以上就是本期信号早报核心速览，感谢收听，祝你高效顺心。")
    return "\n".join(parts)


def _strip_mp3_tags(raw: bytes) -> bytes:
    """Strip leading ID3v2 and trailing ID3v1 tags so MPEG frames concatenate seamlessly."""
    data = raw
    if len(data) >= 10 and data[:3] == b"ID3":
        # Synchsafe 28-bit ID3v2 header size
        sz = ((data[6] & 0x7F) << 21) | ((data[7] & 0x7F) << 14) | ((data[8] & 0x7F) << 7) | (data[9] & 0x7F)
        data = data[10 + sz :]
    if len(data) >= 128 and data[-128:-125] == b"TAG":
        data = data[:-128]
    return data


def _build_dual_host_turns(payload: dict) -> list[tuple[str, str]]:
    """Build a lively 2-host conversational podcast script (Host A 女主播 晓晴 × Host B 男分析师 林远)."""
    date_str = str(payload.get("date") or datetime.now().strftime("%Y-%m-%d"))
    dig = payload.get("daily_digest") or {}
    hl = (dig.get("headline") or "今日全球高信号热点速览").strip()
    summary = (dig.get("summary") or "").strip()
    mkt = payload.get("market_ticker") or []
    evs = payload.get("events") or []
    rp = payload.get("risk_pulse") or {}
    cal = payload.get("upcoming_calendar") or []

    turns: list[tuple[str, str]] = []

    # Turn 1 (Host A): Crisp Opening + Market Snapshot
    open_a = f"欢迎收听信号早报双人对谈，我是晓晴。今天是 {date_str}，先来关注今日核心主题：{hl}。"
    mkt_bits = []
    for sym, spoken in (("^GSPC", "标普五百"), ("^IXIC", "纳斯达克"), ("GC=F", "现货黄金"), ("BTC-USD", "比特币")):
        hit = next((m for m in mkt if m.get("symbol") == sym), None)
        if hit:
            pct = float(hit.get("pct", 0.0))
            verb = "上涨" if pct >= 0 else "下跌"
            mkt_bits.append(f"{spoken}{verb}百分之{abs(pct):.2f}")
    if mkt_bits:
        open_a += "隔夜与实时行情方面，" + "，".join(mkt_bits[:3]) + "。"
    turns.append(("A", open_a))

    # Turn 2 (Host B): Overview + Global Risk Temperature
    open_b = "大家好，我是林远。"
    if summary:
        open_b += summary
        if not open_b.endswith(("。", "！", "？")):
            open_b += "。"
    if rp.get("label"):
        open_b += f"综合行情和舆情来看，今天全球风险温度指数处于{rp.get('score', 50)}分，整体偏向{rp['label']}。"
    turns.append(("B", open_b))

    # Turns 3..12: Top 5 High-Signal Stories in Conversational Back-and-Forth
    intros_a = [
        "我们先看今天全网热度最高的一条",
        "紧接着第二条同样很有分量",
        "再把视线转向第三条焦点",
        "第四条动态同样值得留意",
        "最后来看今天第五条重磅信号",
    ]
    connectors_b = [
        "没错，这条消息最核心的影响在于：",
        "值得特别留意的是，",
        "如果把脉络拆开来看，",
        "从市场和产业视角解读，",
        "这里面还有一个关键看点：",
    ]
    for idx, ev in enumerate(evs[:5]):
        t = (ev.get("title_zh") or ev.get("title", "")).strip()
        src = (ev.get("source") or "").strip()
        cnt = int(ev.get("unique_sources", 1) or 1)
        hot_note = f"，本组共有 {cnt} 家媒体报道" if cnt >= 2 else ""
        turns.append(("A", f"{intros_a[idx]}，来自{src}的消息：{t}{hot_note}。林远，这条你怎么看？"))

        imp = (ev.get("impact_zh") or "").strip()
        ang = (ev.get("angles_zh") or "").strip()
        snip = (ev.get("snippet_zh") or ev.get("snippet") or "").strip()
        b_parts = []
        if imp:
            b_parts.append(f"{connectors_b[idx]}{imp}")
        elif snip and snip != t:
            b_parts.append(f"{connectors_b[idx]}{snip[:85]}")
        if ang:
            b_parts.append(f"另外在媒体视角对比上，{ang}")
        if b_parts:
            text_b = "。".join(p.rstrip("。！？") for p in b_parts) + "。"
            turns.append(("B", text_b))

    # Closing Turn (A + B): Upcoming Catalysts + Sign-off
    if cal:
        c_names = "，以及".join(f"{c.get('date', '近期')}的{c.get('title', '')}" for c in cal[:2] if c.get("title"))
        if c_names:
            turns.append(("A", f"节目的最后也提醒大家，近期最值得盯紧的催化日程包括：{c_names}。"))
    turns.append(("B", "好的，以上就是本期信号早报双人对谈。打开网页版还可以直接向 AI 总编继续追问，感谢收听，我们下期见！"))
    return turns


_ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
_PODCAST_DIR = "data/archive/podcast"
ET.register_namespace("itunes", _ITUNES)


def _atomic_write(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        tmp = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            tmp.chmod(0o644)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _audio_name(date: str, audio: bytes) -> str:
    return f"{date}-{hashlib.sha256(audio).hexdigest()}.mp3"


def _podcast_media_url(enclosure_url: str) -> str:
    """Serve the same immutable file from an optional range-capable media mirror."""
    base = os.environ.get("PODCAST_MEDIA_BASE_URL", "").strip().rstrip("/")
    if not base:
        return enclosure_url
    name = Path(urllib.parse.urlsplit(enclosure_url).path).name
    return f"{base}/{_PODCAST_DIR}/{name}"


def _restore_podcast_archive(directory: Path, origin: str, site_url: str) -> None:
    """Recover previously published editions before replacing an entire Pages deployment."""
    origin = origin.rstrip("/")
    with urllib.request.urlopen(origin + "/podcast.xml", timeout=20) as response:
        items = ET.parse(response).findall("./channel/item")
    if not items:
        raise ValueError(f"Published podcast feed at {origin} contains no episodes")
    for item in items:
        guid = re.fullmatch(r"signal-brief-daily-(\d{4}-\d{2}-\d{2})", item.findtext("guid", ""))
        enclosure = item.find("enclosure")
        if not guid or enclosure is None:
            raise ValueError("Unrecognized published episode or missing audio enclosure")
        date = guid[1]
        url = enclosure.attrib["url"]
        length = int(enclosure.attrib["length"])
        parsed = urllib.parse.urlsplit(url)
        basename = parsed.path.rsplit("/", 1)[-1]
        dated = re.fullmatch(rf"{date}-[0-9a-f]{{64}}\.mp3", basename)
        if dated and parsed.path.endswith(f"/{_PODCAST_DIR}/{basename}"):
            source_url = f"{origin}/{_PODCAST_DIR}/{basename}"
        elif parsed.path.endswith("/data/daily_brief.mp3"):
            # Upgrade the one mutable enclosure from the old single-episode feed.
            source_url = f"{origin}/data/daily_brief.mp3?{parsed.query}"
        else:
            raise ValueError(f"Unexpected enclosure for {date}: {url}")
        audio_path = directory / basename
        if not dated or not audio_path.is_file() or _audio_name(date, audio_path.read_bytes()) != basename:
            with urllib.request.urlopen(source_url, timeout=30) as response:
                if not response.headers.get_content_type().startswith("audio/"):
                    raise ValueError(f"Expected published audio for {date}")
                audio = response.read()
            verified_name = _audio_name(date, audio)
            if len(audio) != length or length <= 0 or (dated and basename != verified_name):
                raise ValueError(f"Published audio does not match the enclosure for {date}")
            basename = verified_name
            _atomic_write(directory / basename, audio)
        if not dated:
            url = f"{site_url}/{_PODCAST_DIR}/{basename}"
        enclosure.set("url", _podcast_media_url(url))
        _atomic_write(directory / f"{date}.xml", ET.tostring(item, encoding="utf-8"))


def _synthesize_podcast_audio(payload: dict, voice_a: str, voice_b: str) -> tuple[bytes, str]:
    import edge_tts  # type: ignore

    async def synthesize() -> tuple[bytes, str]:
        sem = asyncio.Semaphore(3)

        async def speak(text: str, voice: str, rate: str) -> bytes:
            async with sem:
                comm = edge_tts.Communicate(text, voice=voice, rate=rate)
                chunks = [msg["data"] async for msg in comm.stream() if msg.get("type") == "audio" and msg.get("data")]
                audio = _strip_mp3_tags(b"".join(chunks))
                if not audio:
                    raise ValueError("TTS returned an empty turn")
                return audio

        try:
            turns = _build_dual_host_turns(payload)
            parts = await asyncio.wait_for(asyncio.gather(*(
                speak(text, voice_a if speaker == "A" else voice_b, "+6%" if speaker == "A" else "+4%")
                for speaker, text in turns
            )), timeout=50)
            audio = b"".join(parts)
            if len(audio) > 12000:
                return audio, "信号早报双人主播（晓晴 × 林远）"
        except Exception as exc:
            print(f"[podcast] Dual-host synthesis failed: {exc}")
        audio = await asyncio.wait_for(speak(_build_audio_broadcast_script(payload), voice_a, "+6%"), timeout=35)
        if len(audio) <= 10000:
            raise ValueError("TTS returned an incomplete episode")
        return audio, "信号早报 AI 主播"

    return asyncio.run(synthesize())


def _episode_item(payload: dict, site_url: str, name: str, length: int, voice: str) -> ET.Element:
    date = payload["date"]
    digest = payload.get("daily_digest") or {}
    top_lines = [
        f"{i}. {(event.get('title_zh') or event.get('title', '')).strip()}"
        for i, event in enumerate((payload.get("events") or [])[:5], 1)
    ]
    description = digest.get("summary") or "全球 13 大领域高信号实时中文双人 AI 语音早报。"
    if top_lines:
        description += "\n\n本期提要：\n" + "\n".join(top_lines)
    description += f"\n\n完整双语交互版、45 全球实时行情与站内 AI 追问：{site_url}/"
    url = _podcast_media_url(f"{site_url}/{_PODCAST_DIR}/{name}")
    item = ET.Element("item")
    ET.SubElement(item, "title").text = f"信号早报 {date} · {digest.get('headline') or '全球高信号双人对谈'}"
    ET.SubElement(item, "link").text = f"{site_url}/daily/{date}.html"
    ET.SubElement(item, "description").text = description
    ET.SubElement(item, f"{{{_ITUNES}}}summary").text = description
    ET.SubElement(item, "guid", isPermaLink="false").text = f"signal-brief-daily-{date}"
    published = datetime.fromtimestamp(payload["generated_ts"], tz=timezone.utc)
    ET.SubElement(item, "pubDate").text = format_datetime(published)
    ET.SubElement(item, "enclosure", url=url, length=str(length), type="audio/mpeg")
    duration = max(15, round(length / 6000))  # edge-tts uses 48 kbps MP3.
    ET.SubElement(item, f"{{{_ITUNES}}}duration").text = f"{duration // 60:02d}:{duration % 60:02d}"
    ET.SubElement(item, f"{{{_ITUNES}}}author").text = voice
    ET.SubElement(item, f"{{{_ITUNES}}}explicit").text = "false"
    ET.SubElement(item, f"{{{_ITUNES}}}episodeType").text = "full"
    return item


def generate_daily_audio_mp3(
    payload: dict,
    app_dir: Path,
    voice_a: str = "zh-CN-XiaoxiaoNeural",
    voice_b: str = "zh-CN-YunyangNeural",
) -> dict:
    """Publish one immutable morning edition per date and retain the latest-file alias."""
    directory = app_dir / _PODCAST_DIR
    directory.mkdir(parents=True, exist_ok=True)
    site_url = get_site_base_url().rstrip("/")
    origin = os.environ.get("PODCAST_ARCHIVE_ORIGIN", "").strip()
    if origin:
        _restore_podcast_archive(directory, origin, site_url)

    date = payload["date"]
    item_path = directory / f"{date}.xml"
    alias = app_dir / "data/daily_brief.mp3"
    local_time = datetime.fromtimestamp(payload["generated_ts"], tz=timezone(timedelta(hours=8)))
    morning_ready = local_time.date().isoformat() == date and local_time.hour >= 8 and payload.get("events")
    if not item_path.exists() and morning_ready:
        try:
            audio, voice = _synthesize_podcast_audio(payload, voice_a, voice_b)
        except Exception as exc:
            print(f"[podcast] No new audio for {date}: {exc}")
        else:
            name = _audio_name(date, audio)
            item = _episode_item(payload, site_url, name, len(audio), voice)
            _atomic_write(directory / name, audio)
            _atomic_write(item_path, ET.tostring(item, encoding="utf-8"))

    if not item_path.exists():
        item_path = max(directory.glob("????-??-??.xml"), default=None)
        if item_path is None:
            return {}
    item = ET.parse(item_path).getroot()
    enclosure = item.find("enclosure")
    name = Path(urllib.parse.urlsplit(enclosure.attrib["url"]).path).name
    audio_path = directory / name
    if audio_path.stat().st_size != int(enclosure.attrib["length"]):
        raise ValueError(f"Incomplete archived podcast for {date}")
    shutil.copyfile(audio_path, alias)
    seconds = 0
    for part in item.findtext(f"{{{_ITUNES}}}duration", "0").split(":"):
        seconds = seconds * 60 + int(part)
    return {
        "audio_mp3": f"./{_PODCAST_DIR}/{name}",
        "audio_url": _podcast_media_url(f"./{_PODCAST_DIR}/{name}"),
        "audio_date": item_path.stem,
        "audio_title": item.findtext("title"),
        "audio_bytes": audio_path.stat().st_size,
        "audio_duration_sec": seconds,
        "audio_voice": item.findtext(f"{{{_ITUNES}}}author") or "信号早报",
        "audio_hash": name[len(date) + 1:-4],
    }


def write_podcast_xml(path: Path, payload: dict, site_url: str = "https://signal-brief-e8i.pages.dev/") -> None:
    """Publish all archived episodes newest first, even when today's synthesis failed."""
    directory = path.parent / _PODCAST_DIR
    base = site_url.rstrip("/")
    daily_dir = path.parent / "daily"
    has_daily_index = (daily_dir / "index.html").is_file()
    items = []
    for episode in sorted(directory.glob("????-??-??.xml"), reverse=True):
        item = ET.parse(episode).getroot()
        enclosure = item.find("enclosure")
        media = directory / Path(urllib.parse.urlsplit(enclosure.attrib["url"]).path).name
        if media.stat().st_size != int(enclosure.attrib["length"]):
            raise ValueError(f"Incomplete archived podcast: {episode.name}")
        enclosure.set("url", _podcast_media_url(enclosure.attrib["url"]))
        if has_daily_index and not (daily_dir / f"{episode.stem}.html").is_file():
            link_el = item.find("link")
            if link_el is not None:
                link_el.text = f"{base}/daily/"
        items.append(ET.tostring(item, encoding="unicode"))
    if not items:
        return
    cover_url = f"{base}/podcast-cover.png"
    owner_email = os.environ.get("PODCAST_OWNER_EMAIL", "").strip() or "brief@signal-brief.dev"
    feeds_total = int(payload.get("feeds_total") or 116)
    show_title = "信号早报 · 每日双人 AI 财经科技播客"
    show_desc = (
        f"女主播晓晴 × 男分析师林远每日 4 分钟双人对谈：从全球 {feeds_total} 个中英文一手信源中去重降噪，"
        "带你快速听懂宏观金融、AI 科技、新能源智驾与全球商业趋势。"
    )
    xml_txt = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{html.escape(show_title)}</title>\n"
        f"    <link>{html.escape(base + '/')}</link>\n"
        f'    <atom:link href="{html.escape(base + "/podcast.xml")}" rel="self" type="application/rss+xml" />\n'
        "    <language>zh-cn</language>\n"
        f"    <copyright>© {datetime.now().year} 信号早报 Signal Brief</copyright>\n"
        f"    <description>{html.escape(show_desc)}</description>\n"
        "    <itunes:author>信号早报（晓晴 × 林远）</itunes:author>\n"
        f"    <itunes:subtitle>全球 {feeds_total} 源 13 板块 · 每日 4 分钟高信号中文双人语音早报</itunes:subtitle>\n"
        f"    <itunes:summary>{html.escape(show_desc)}</itunes:summary>\n"
        "    <itunes:type>episodic</itunes:type>\n"
        "    <itunes:explicit>false</itunes:explicit>\n"
        "    <itunes:owner>\n"
        "      <itunes:name>信号早报 Signal Brief</itunes:name>\n"
        f"      <itunes:email>{html.escape(owner_email)}</itunes:email>\n"
        "    </itunes:owner>\n"
        f'    <itunes:image href="{html.escape(cover_url)}" />\n'
        "    <image>\n"
        f"      <url>{html.escape(cover_url)}</url>\n"
        f"      <title>{html.escape(show_title)}</title>\n"
        f"      <link>{html.escape(base + '/')}</link>\n"
        "    </image>\n"
        '    <itunes:category text="Technology" />\n'
        '    <itunes:category text="Business">\n'
        '      <itunes:category text="Investing" />\n'
        "    </itunes:category>\n"
        + "\n".join(items) + "\n"
        + "  </channel>\n"
        "</rss>\n"
    )
    path.write_text(xml_txt, encoding="utf-8")


# Tuple: (symbol, label, kind, decimals, news_query, on_tape)
_MARKET_SYMBOLS: list[tuple[str, str, str, int, str, bool]] = [
    # 1. Global Indices (5)
    ("^GSPC", "标普500", "index", 1, "美股", True),
    ("^IXIC", "纳斯达克", "index", 1, "纳斯达克", True),
    ("^DJI", "道琼斯", "index", 0, "道琼斯", False),
    ("^N225", "日经225", "index", 0, "日本", True),
    ("^GDAXI", "德国DAX", "index", 0, "欧盟欧洲", False),
    # 2. AI & Global Tech Bellwethers (10)
    ("NVDA", "英伟达", "tech", 2, "英伟达", True),
    ("AAPL", "苹果", "tech", 2, "苹果", False),
    ("MSFT", "微软", "tech", 2, "微软", False),
    ("GOOGL", "谷歌", "tech", 2, "谷歌", False),
    ("AMZN", "亚马逊", "tech", 2, "亚马逊", False),
    ("META", "Meta", "tech", 2, "Meta", False),
    ("TSLA", "特斯拉", "tech", 2, "特斯拉", False),
    ("TSM", "台积电", "tech", 2, "台积电", False),
    ("SOXX", "半导体ETF", "tech", 2, "AI芯片", False),
    ("KWEB", "中概互联ETF", "tech", 2, "中概", False),
    # 3. Macro Rates, Volatility & Dollar (6)
    ("^TNX", "美债10Y(%)", "rates", 3, "美联储", True),
    ("^TYX", "美债30Y(%)", "rates", 3, "美债", False),
    ("^FVX", "美债5Y(%)", "rates", 3, "美债", False),
    ("^IRX", "美债3M(%)", "rates", 3, "美联储", False),
    ("^VIX", "VIX恐慌", "rates", 2, "美股", True),
    ("DX-Y.NYB", "美元指数DXY", "rates", 2, "美元", False),
    # 5. Commodities & FX (8)
    ("GC=F", "COMEX黄金", "cmdty", 1, "黄金", True),
    ("SI=F", "COMEX白银", "cmdty", 2, "白银", False),
    ("BZ=F", "布伦特原油", "cmdty", 2, "原油", True),
    ("CL=F", "WTI原油", "cmdty", 2, "原油", False),
    ("HG=F", "COMEX铜", "cmdty", 3, "铜", False),
    ("CNH=X", "美元/离岸RMB", "fx", 4, "人民币", True),
    ("JPY=X", "美元/日元", "fx", 2, "日元", False),
    ("EURUSD=X", "欧元/美元", "fx", 4, "欧元", False),
    # 6. Crypto & Proxies (4)
    ("BTC-USD", "比特币 BTC", "crypto", 0, "比特币", True),
    ("ETH-USD", "以太坊 ETH", "crypto", 0, "以太坊", False),
    ("SOL-USD", "Solana SOL", "crypto", 2, "Solana", False),
    ("MSTR", "Strategy", "crypto", 2, "比特币", False),
]

_FNG_ZH = {
    "Extreme Fear": "极度恐慌",
    "Fear": "恐慌",
    "Neutral": "中性",
    "Greed": "贪婪",
    "Extreme Greed": "极度贪婪",
}


def compute_market_pulse(market_ticker: list[dict]) -> dict:
    """Compute macro yield curve spread (10Y-3M bp), VIX, DXY, and live Crypto Fear & Greed index."""
    by_sym = {m.get("symbol"): m for m in market_ticker}
    tnx = by_sym.get("^TNX")
    irx = by_sym.get("^IRX")
    vix = by_sym.get("^VIX")
    dxy = by_sym.get("DX-Y.NYB")
    pulse: dict = {}
    if tnx and irx:
        spread_bp = round((float(tnx["price"]) - float(irx["price"])) * 100.0, 1)
        pulse["spread_10y_3m_bp"] = spread_bp
        pulse["inverted"] = spread_bp < 0
    if vix:
        pulse["vix"] = float(vix["price"])
        pulse["vix_pct"] = float(vix["pct"])
    if dxy:
        pulse["dxy"] = float(dxy["price"])
    try:
        raw = subprocess.check_output(
            ["curl", "-fsSL", "--max-time", "5", "-A", "Mozilla/5.0 DailySignalBrief/2.0", "https://api.alternative.me/fng/?limit=1"],
            stderr=subprocess.DEVNULL,
        )
        d0 = json.loads(raw)["data"][0]
        cls = str(d0.get("value_classification") or "")
        pulse["crypto_fng"] = {
            "value": int(d0.get("value") or 0),
            "label": _FNG_ZH.get(cls, cls),
        }
    except Exception:
        pass
    return pulse


def fetch_market_ticker(cache_path: Path | None = None) -> list[dict]:
    """Fetch 45 live global multi-asset quotes + intraday hourly sparklines from Yahoo Finance with 24h fallback."""
    cached: dict[str, dict] = {}
    if cache_path and cache_path.exists():
        try:
            raw_c = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw_c, dict):
                cached = raw_c
        except Exception:
            pass

    def _one(item: tuple[str, str, str, int, str, bool]) -> dict | None:
        sym, label, kind, dec, news_q, on_tape = item
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=2d&interval=1h"
        try:
            raw = subprocess.check_output(
                ["curl", "-fsSL", "--max-time", "6", "-A", "Mozilla/5.0 DailySignalBrief/2.0", url],
                stderr=subprocess.DEVNULL,
            )
            res0 = json.loads(raw)["chart"]["result"][0]
            m = res0["meta"]
            price = float(m.get("regularMarketPrice") or 0)
            prev = float(m.get("previousClose") or m.get("chartPreviousClose") or 0)
            if price <= 0:
                return None
            pct = ((price - prev) / prev * 100.0) if prev > 0 else 0.0
            closes = [
                float(x)
                for x in (res0.get("indicators", {}).get("quote", [{}])[0].get("close") or [])
                if x is not None and float(x) > 0
            ]
            spark: list[float] = []
            if len(closes) >= 2:
                tail = closes[-24:]
                n_pts = min(14, len(tail))
                if n_pts == len(tail):
                    spark = [round(v, max(dec, 2)) for v in tail]
                else:
                    step = (len(tail) - 1) / float(n_pts - 1)
                    spark = [round(tail[int(round(i * step))], max(dec, 2)) for i in range(n_pts)]
            return {
                "symbol": sym,
                "label": label,
                "kind": kind,
                "price": round(price, dec),
                "decimals": dec,
                "pct": round(pct, 2),
                "spark": spark,
                "q": news_q,
                "tape": on_tape,
            }
        except Exception:
            return None

    out: list[dict] = []
    now = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(_one, _MARKET_SYMBOLS))
    for item, res in zip(_MARKET_SYMBOLS, results):
        sym, label, kind, dec, news_q, on_tape = item
        if res is not None:
            out.append(res)
            cached[sym] = {**res, "ts": now}
        elif sym in cached and (now - float(cached[sym].get("ts", 0))) < 86400:
            c = dict(cached[sym])
            c.pop("ts", None)
            c.setdefault("q", news_q)
            c.setdefault("tape", on_tape)
            c["label"] = label
            c["kind"] = kind
            out.append(c)

    if cache_path and cached:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return out


_ENTITY_RULES: list[tuple[str, re.Pattern[str]]] = [
    # Global AI / Tech / Semiconductors
    ("英伟达", re.compile(r"(?<![a-z])nvidia(?![a-z])|英伟达|黄仁勋|jensen huang", re.I)),
    ("OpenAI", re.compile(r"\bopenai\b|chatgpt|sam altman|奥特曼", re.I)),
    ("Anthropic", re.compile(r"\banthropic\b|\bclaude\b", re.I)),
    ("谷歌", re.compile(r"\bgoogle\b|\balphabet\b|\bgemini\b|谷歌", re.I)),
    ("苹果", re.compile(r"\bapple\b|\biphone\b|\bipad\b|\bmacbook\b|\bios\b|\bmacos\b|苹果", re.I)),
    ("微软", re.compile(r"\bmicrosoft\b|\bwindows\b|\bazure\b|微软", re.I)),
    ("特斯拉", re.compile(r"\btesla\b|\bmusk\b|特斯拉|马斯克", re.I)),
    ("Meta", re.compile(r"(?<![a-z])meta(?![a-z])|扎克伯格|zuckerberg|\bwhatsapp\b|\binstagram\b", re.I)),
    ("亚马逊", re.compile(r"\bamazon\b|\baws\b|亚马逊", re.I)),
    ("AMD", re.compile(r"(?<![a-z])amd(?![a-z])|苏姿丰", re.I)),
    ("英特尔", re.compile(r"\bintel\b|英特尔", re.I)),
    ("高通", re.compile(r"\bqualcomm\b|高通|骁龙", re.I)),
    ("博通", re.compile(r"\bbroadcom\b|博通", re.I)),
    ("台积电", re.compile(r"\btsmc\b|台积电", re.I)),
    ("ASML", re.compile(r"\basml\b|阿斯麦|光刻机", re.I)),
    ("三星", re.compile(r"\bsamsung\b|三星", re.I)),
    ("甲骨文", re.compile(r"\boracle\b|甲骨文", re.I)),
    ("Palantir", re.compile(r"\bpalantir\b", re.I)),
    ("DeepSeek", re.compile(r"deepseek", re.I)),
    ("NBA", re.compile(r"\bNBA\b|湖人|勇士|凯尔特人|掘金|雷霆|马刺|尼克斯|詹姆斯|库里|约基奇|东契奇|文班亚马", re.I)),
    ("xAI", re.compile(r"(?<![a-z])xai(?![a-z])|\bgrok\b", re.I)),
    ("MiniMax", re.compile(r"minimax|稀宇", re.I)),
    ("AI大模型", re.compile(r"(?<![a-z])llm(?![a-z])|大模型|人工智能|生成式ai|智能体|(?<![a-z])ai\s*agent", re.I)),
    ("AI芯片", re.compile(r"\bgpu\b|semiconductor|(?<![a-z])chips?(?![a-z])|芯片|半导体|算力|存储芯片|光通信|hbm", re.I)),
    ("量子计算", re.compile(r"quantum|量子", re.I)),
    ("SpaceX太空", re.compile(r"\bspacex\b|\bnasa\b|星舰|航天|太空|卫星|火箭", re.I)),
    ("网络安全", re.compile(r"encryption|cryptography|zero-day|\bcve\b|ransomware|malware|phishing|hack|breach|teamviewer|cisa|漏洞|密码学|黑客|攻击|网安|勒索", re.I)),
    ("GitHub开源", re.compile(r"\bgithub\b|\blinux\b|\bopen\s*source\b|\brust\b|\bpython\b|\bdocker\b|\bkubernetes\b|开源|开发者", re.I)),
    ("Cloudflare", re.compile(r"cloudflare", re.I)),

    # China Tech / EV / Business
    ("华为", re.compile(r"\bhuawei\b|华为|鸿蒙|昇腾", re.I)),
    ("阿里巴巴", re.compile(r"\balibaba\b|阿里|淘宝|天猫|通义|阿里云", re.I)),
    ("腾讯", re.compile(r"\btencent\b|腾讯|微信|混元", re.I)),
    ("字节跳动", re.compile(r"bytedance|\btiktok\b|字节|抖音|豆包", re.I)),
    ("小米", re.compile(r"\bxiaomi\b|小米|雷军", re.I)),
    ("比亚迪", re.compile(r"\bbyd\b|比亚迪", re.I)),
    ("蔚来", re.compile(r"(?<![a-z])nio(?![a-z])|蔚来|李斌", re.I)),
    ("小鹏理想", re.compile(r"\bxpeng\b|li auto|小鹏|理想汽车", re.I)),
    ("宁德时代", re.compile(r"\bcatl\b|宁德时代|固态电池|动力电池", re.I)),
    ("中芯国际", re.compile(r"\bsmic\b|中芯国际", re.I)),
    ("蚂蚁集团", re.compile(r"ant group|蚂蚁集团|蚂蚁数科|支付宝", re.I)),
    ("拼多多京东", re.compile(r"\bpdd\b|\btemu\b|\bjd\.com\b|拼多多|京东|美团|百度", re.I)),
    ("鸿海富士康", re.compile(r"foxconn|鸿海|富士康|联发科|国巨", re.I)),
    ("跨境出海", re.compile(r"cross-border|\bshein\b|出海|跨境电商|独立站", re.I)),
    ("新能源车", re.compile(r"(?<![a-z])ev(?![a-z])|electric vehicle|电动车|新能源车|充电桩|大众|丰田|toyota|volkswagen|rivian|lucid", re.I)),
    ("自动驾驶", re.compile(r"robotaxi|\bwaymo\b|\bfsd\b|self-driving|autonomous driving|自动驾驶|智驾|无人驾驶", re.I)),
    ("机器人", re.compile(r"humanoid|robotics|(?<![a-z])robots?(?![a-z])|机器人|具身智能|宇树", re.I)),

    # Macro / Finance / Assets / Wall Street
    ("美联储", re.compile(r"(?<![a-z])fed(?![a-z])|federal reserve|\bfomc\b|\bpowell\b|美联储|鲍威尔|降息|加息", re.I)),
    ("美股", re.compile(r"wall street|\bs&p\b|\bnasdaq\b|\bdow\b|u\.s\. stocks|美股|纳斯达克|标普|科技股", re.I)),
    ("美债利率", re.compile(r"treasury|bond yield|美债|国债|收益率|债市|利率", re.I)),
    ("通胀CPI", re.compile(r"inflation|\bcpi\b|\bpce\b|nonfarm|非农|通胀|物价", re.I)),
    ("中国市场", re.compile(r"a股|港股|恒指|恒生|上证|科创50|创业板|央行|人民币|民营经济|中国经济", re.I)),
    ("黄金", re.compile(r"(?<![a-z])gold(?![a-z])|黄金|金价|现货黄金", re.I)),
    ("原油能源", re.compile(r"\bcrude\b|\bopec\b|(?<![a-z])oil(?![a-z])|natural gas|solar|nuclear|原油|石油|天然气|核电|储能|光伏", re.I)),
    ("关税贸易", re.compile(r"\btariffs?\b|trade war|export control|出口管制|关税|贸易战|制裁", re.I)),
    ("华尔街投行", re.compile(r"goldman|jpmorgan|morgan stanley|blackrock|deutsche bank|citigroup|berkshire|高盛|摩根|贝莱德|德意志银行|巴菲特|软银", re.I)),
    ("融资并购", re.compile(r"\bipo\b|acquisition|merger|series [a-d]|venture capital|融资|收购|并购|上市|独角兽|估值", re.I)),
    ("财报业绩", re.compile(r"earnings|quarterly revenue|财报|营收|利润|净利润|业绩", re.I)),

    # Crypto / Web3
    ("比特币", re.compile(r"\bbitcoin\b|(?<![a-z])btc(?![a-z])|比特币|中本聪", re.I)),
    ("以太坊", re.compile(r"\bethereum\b|(?<![a-z])eth(?![a-z])|以太坊", re.I)),
    ("Solana", re.compile(r"\bsolana\b|(?<![a-z])sol(?![a-z])", re.I)),
    ("稳定币", re.compile(r"stablecoin|\busdt\b|\busdc\b|tether|circle|稳定币", re.I)),
    ("币安", re.compile(r"\bbinance\b|币安|cz|赵长鹏", re.I)),
    ("Coinbase", re.compile(r"\bcoinbase\b|\bstripe\b|\bkraken\b|\bokx\b|\bkucoin\b", re.I)),
    ("加密市场", re.compile(r"\bcrypto\b|blockchain|\bdefi\b|web3|链上|交易所|代币|加密货币", re.I)),

    # World / Geopolitics
    ("特朗普", re.compile(r"\btrump\b|特朗普|川普|白宫", re.I)),
    ("美国政经", re.compile(r"congress|senate|pentagon|supreme court|国会|参议院|五角大楼|华盛顿|美国政府", re.I)),
    ("欧盟欧洲", re.compile(r"european union|\beu\b|germany|france|britain|\buk\b|欧盟|欧洲|德国|法国|英国", re.I)),
    ("日本", re.compile(r"\bjapan\b|tokyo|yen|日本|东京|日元|日央行", re.I)),
    ("韩国", re.compile(r"\bkorea\b|seoul|韩国|首尔", re.I)),
    ("俄乌局势", re.compile(r"\bukraine\b|\brussia\b|putin|zelensky|乌克兰|俄罗斯|普京", re.I)),
    ("中东局势", re.compile(r"\bisrael\b|\bgaza\b|\biran\b|middle east|以色列|加沙|伊朗|中东", re.I)),
    ("印度东南亚", re.compile(r"\bindia\b|vietnam|indonesia|singapore|australia|philippines|印度|东南亚|新加坡|澳洲|菲律宾", re.I)),

    # Science / Pharma / Health
    ("FDA医药", re.compile(r"\bfda\b|\bbiotech\b|\bpharma\b|clinical trial|医药|临床|新药|药企", re.I)),
    ("减肥药GLP1", re.compile(r"eli lilly|novo nordisk|ozempic|wegovy|zepbound|glp-1|obesity|礼来|诺和诺德|减肥药|肥胖症", re.I)),
    ("癌症抗癌", re.compile(r"\bcancer\b|tumor|oncology|癌症|肿瘤|抗癌", re.I)),
    ("疫苗免疫", re.compile(r"vaccine|virus|measles|flu|immune|疫苗|病毒|传染病|免疫", re.I)),
    ("基因脑科学", re.compile(r"crispr|\bgene\b|dna|neuroscience|alzheimer|brain|基因|脑科学|神经|阿尔茨海默", re.I)),
    ("气候环境", re.compile(r"climate|carbon|warming|glacier|ocean|气候|碳排放|环保", re.I)),
    ("睡眠健康", re.compile(r"\bsleep\b|insomnia|longevity|aging|anti-aging|睡眠|失眠|抗衰|长寿|衰老", re.I)),
    ("饮食营养", re.compile(r"nutrition|diet|vitamin|gut|protein|alcohol|营养|饮食|维生素|肠道|饮酒|咖啡", re.I)),
    ("心理压力", re.compile(r"mental health|anxiety|depression|stress|therapy|burnout|心理|焦虑|抑郁|压力|情绪|职场倦怠", re.I)),
    ("运动康复", re.compile(r"exercise|workout|running|back pain|muscle|fitness|运动|健身|腰痛|康复|心血管", re.I)),

    # Gadgets / Gaming / Entertainment / Sports
    ("数码硬件", re.compile(r"headphone|earbuds|camera|wearable|smartwatch|smart glasses|gpu|monitor|智能眼镜|耳机|相机|手表|平板|路由器|效率工具", re.I)),
    ("任天堂", re.compile(r"\bnintendo\b|switch\s*2?|zelda|mario|pokemon|任天堂|宝可梦", re.I)),
    ("Steam游戏", re.compile(r"\bsteam\b|\bvalve\b|pc game|epic games|游戏开发|独立游戏", re.I)),
    ("主机大作", re.compile(r"playstation|\bps5\b|\bxbox\b|\bgta\b|rockstar|sony|blizzard|mihoyo|capcom|索尼|暴雪|米哈游|卡普空|主机游戏", re.I)),
    ("影音流媒体", re.compile(r"\bnetflix\b|\bdisney\b|\bhbo\b|hollywood|box office|oscar|letterboxd|电影|票房|好莱坞|剧集|流媒体", re.I)),
    ("动漫二次元", re.compile(r"\banime\b|\bmanga\b|vtuber|动画|漫画|番剧|二次元", re.I)),
    ("NBA", re.compile(r"(?<![a-z])nba(?![a-z])|\blakers\b|\bwarriors\b|\bceltics\b|\bknicks\b|\bnuggets\b|篮球|掘金|湖人|勇士|尼克", re.I)),
    ("足球英超", re.compile(r"premier league|champions league|\bfifa\b|world cup|arsenal|liverpool|chelsea|manchester|real madrid|barcelona|英超|欧冠|世界杯|足球|曼联|利物浦|皇马", re.I)),
    ("F1赛车", re.compile(r"formula\s*1|(?<![a-z])f1(?![a-z])|verstappen|hamilton|ferrari|red bull|mclaren|红牛|迈凯伦|法拉利|赛车", re.I)),
    ("综合体育", re.compile(r"\bnfl\b|\bmlb\b|\bnhl\b|tennis|olympic|baseball|golf|网球|棒球|奥运|高尔夫|美职棒", re.I)),
]

_MARKET_SCOPE_RE = re.compile(
    r"股市|美股|港股|A股|股价|债市|国债|汇率|金价|黄金|原油|期货|降息|加息|通胀|美联储|央行|财报|营收|利润|估值|融资|上市|增持|减持|抛售|流出|流入|套现|市值|做空|创业板|科创50|恒指|恒科指|标普|纳斯达克|比特币|以太坊|加密|(?<![a-z])(?:stock|stocks|market|markets|etf|btc|bitcoin|eth|ethereum|fed|fomc|interest rate|rate cut|rate hike|earnings|revenue|ipo|funding|shares|futures|bond|yield|crude|oil price|gold price|wall street|nasdaq|s&p|dow|tariff|tariffs|crypto|valuation)(?![a-z])",
    re.I,
)
_NON_MARKET_PREFIX_RE = re.compile(r"^\s*(?:Show HN|Ask HN|Launch HN|Tell HN)\b", re.I)
_BULLISH_RE = re.compile(
    r"大涨|飙升|反弹|走高|创新高|获批|增持|抄底|利好|超预期|净流入|盈利大增|融资\d|股指期货上涨|涨超\d|拉升\d|(?<![a-z])(?:surge|surges|soar|soars|rally|rallies|rebound|rebounds|record high|inflow|inflows|beat estimates?|raises \$|boosts guidance|shares jump|shares rise|futures rise|futures climb|stocks rise|stocks climb)(?![a-z])",
    re.I,
)
_BEARISH_RE = re.compile(
    r"暴跌|大跌|收跌|续跌|抛售|退潮|崩盘|净流出|裁员|亏损|拖累|谈判破裂|失速|萎缩|下挫|滑坡|减持|缩减\d|(?<![a-z])(?:plunge|plunges|plummet|plummets|tumble|tumbles|selloff|sell-off|outflow|outflows|layoff|layoffs|slump|slumps|collapse|shares fall|shares drop)(?![a-z])",
    re.I,
)
_RISK_RE = re.compile(
    r"警告|警示|重大缺陷|安全漏洞|遭攻击|被盗|制裁|反垄断|起诉|监管收紧|内控缺陷|绯闻|危机|恐慌|停牌|(?<![a-z])(?:halted|warns|warning|critical flaw|vulnerability|hacked|exploit|sanctions?|lawsuit|antitrust|crisis|data breach)(?![a-z])",
    re.I,
)

_FLASH_WIRE_SOURCES = {
    "CNBC Top News", "CNBC Markets", "MarketWatch Top Stories", "Seeking Alpha Market News",
    "Investing.com Macro", "Hacker News Frontpage", "TechCrunch AI", "Solidot",
    "BBC World", "NPR News", "BBC中文", "ScienceDaily Top", "Phys.org Breaking",
    "The Block", "Cointelegraph", "PANews 中文", "深潮 TechFlow", "华尔街见闻", "V2EX 热门",
}


def enrich_entities_sentiment_and_radar(events: list[dict]) -> list[dict]:
    """Attach canonical entity tags, precision sentiment, strict flash/deep depth, and build Hot-Word Radar."""
    radar: dict[str, dict] = {}
    for ev in events:
        title_txt = f"{ev.get('title', '')} {ev.get('title_zh', '')}"
        text = f"{title_txt} {ev.get('impact_zh', '')}"
        ents: list[str] = []
        for label, pat in _ENTITY_RULES:
            if pat.search(text):
                ents.append(label)
                if len(ents) >= 4:
                    break
        ev["entities"] = ents

        # Strict flash vs deep depth (respect feed style; never mislabel wire flashes as deep!)
        src = ev.get("source", "")
        explicit_style = ev.get("feed_style")
        if explicit_style in ("flash", "deep"):
            ev["content_type"] = explicit_style
        elif src in _FLASH_WIRE_SOURCES:
            ev["content_type"] = "flash"
        else:
            ev["content_type"] = "deep"

        # Precision Sentiment: trust DeepSeek if provided; fallback ONLY on market/business-relevant events
        sent = ev.get("sentiment") or ""
        if _NON_MARKET_PREFIX_RE.search(ev.get("title", "")):
            sent = "neutral"
            ev["sentiment"] = sent
        elif sent not in ("bullish", "bearish", "risk", "neutral"):
            is_mkt = ev.get("category") in ("finance", "crypto") or bool(_MARKET_SCOPE_RE.search(text))
            if not is_mkt:
                sent = "risk" if _RISK_RE.search(title_txt) and ev.get("category") in ("world", "dev_sec") else "neutral"
            elif _RISK_RE.search(text):
                sent = "risk"
            else:
                b_hit = _BULLISH_RE.search(text)
                d_hit = _BEARISH_RE.search(text)
                if b_hit and d_hit:
                    # English "X rises after Y sell-off" states main direction BEFORE "after"; Chinese states result LATER
                    if ev.get("lang") == "en" and " after " in ev.get("title", "").lower():
                        sent = "bullish" if b_hit.start() < d_hit.start() else "bearish"
                    else:
                        sent = "bullish" if b_hit.start() > d_hit.start() else "bearish"
                elif d_hit:
                    sent = "bearish"
                elif b_hit:
                    sent = "bullish"
                else:
                    sent = "neutral"
            ev["sentiment"] = sent

        for ent in ents:
            slot = radar.setdefault(ent, {"name": ent, "count": 0, "score": 0.0, "bullish": 0, "bearish": 0, "risk": 0})
            slot["count"] += 1
            slot["score"] += float(ev.get("signal_score", 1.0))
            if sent in ("bullish", "bearish", "risk"):
                slot[sent] += 1

    top_radar = sorted(radar.values(), key=lambda x: (-x["count"], -x["score"]))[:14]
    for r in top_radar:
        r["score"] = round(r["score"], 1)
    return top_radar


_CAT_SHORT_MAP = {
    "finance": "金融", "ai_tech": "AI科技", "ev_auto": "智驾", "dev_sec": "开发",
    "startup": "创投", "world": "国际", "science": "科学", "crypto": "Web3",
    "cn": "中文", "gadgets": "数码", "gaming": "游戏", "health": "健康", "sports": "体育",
}


def compute_risk_pulse_and_trends(
    events: list[dict],
    market_ticker: list[dict],
    hot_entities: list[dict],
    arch_dir: Path | None = None,
) -> dict:
    """Compute Global Risk Temperature Gauge (0-100), Cross-Domain Convergence, and Trend Lifecycle Badges."""
    now = time.time()

    # 1. Cross-Domain Signal Convergence (entities triggering >= 2 distinct verticals simultaneously)
    ent_cats: dict[str, set[str]] = {}
    ent_cnt: dict[str, int] = {}
    for ev in events[:220]:
        cat = str(ev.get("category") or "")
        for ent in (ev.get("entities") or []):
            ent_cats.setdefault(ent, set()).add(cat)
            ent_cnt[ent] = ent_cnt.get(ent, 0) + 1
    conv_list = []
    for ent, cats in ent_cats.items():
        if len(cats) >= 2 and ent_cnt.get(ent, 0) >= 3:
            ordered_cats = sorted(cats)[:4]
            conv_list.append(
                {
                    "entity": ent,
                    "cats": ordered_cats,
                    "cat_labels": [_CAT_SHORT_MAP.get(c, c) for c in ordered_cats],
                    "count": ent_cnt[ent],
                }
            )
    conv_list.sort(key=lambda x: (-len(x["cats"]), -x["count"]))
    top_conv = conv_list[:4]

    # 2. Global Risk Temperature Score (0=Risk-On Optimistic, 50=Neutral, 100=Risk-Off Alert)
    score = 48.0
    risk_syms = {"^GSPC", "^IXIC", "^N225", "BTC-USD"}
    eq_pcts = [float(m.get("pct", 0.0)) for m in market_ticker if m.get("symbol") in risk_syms]
    if eq_pcts:
        avg_eq = sum(eq_pcts) / len(eq_pcts)
        # Market drawdown pushes risk score UP; rally pushes risk score DOWN
        score += max(-20.0, min(22.0, -avg_eq * 6.5))
    gold = next((m for m in market_ticker if m.get("symbol") == "GC=F"), None)
    if gold and float(gold.get("pct", 0.0)) > 0.8:
        score += min(6.0, float(gold["pct"]) * 2.0)

    top_slice = events[:100]
    n_bull = sum(1 for e in top_slice if e.get("sentiment") == "bullish")
    n_bear = sum(1 for e in top_slice if e.get("sentiment") == "bearish")
    n_risk = sum(1 for e in top_slice if e.get("sentiment") == "risk")
    n_sent = max(1, n_bull + n_bear + n_risk)
    sent_tilt = ((n_risk * 1.45 + n_bear) - n_bull * 0.9) / n_sent
    score += max(-16.0, min(20.0, sent_tilt * 22.0))
    score += min(10.0, len(top_conv) * 2.5)
    score_int = int(max(12, min(94, round(score))))

    if score_int >= 72:
        level, label, emoji = "risk_off", "避险警戒", "🔴"
    elif score_int >= 58:
        level, label, emoji = "tense", "情绪紧绷", "🟠"
    elif score_int >= 42:
        level, label, emoji = "neutral", "震荡中性", "🟡"
    else:
        level, label, emoji = "risk_on", "偏暖乐观", "🟢"

    conv_phrase = (
        f"「{'」「'.join(c['entity'] for c in top_conv[:2])}」正引发跨领域共振"
        if top_conv
        else "各板块独立轮动"
    )
    summary = f"利好 {n_bull} · 利空 {n_bear} · 风险警示 {n_risk} ｜ {conv_phrase}"

    # 3. Trend Lifecycle Badges (compare against previous 30-min snapshot cached in archive/_trend_prev.json)
    prev_events: dict[str, int] = {}
    prev_entities: dict[str, int] = {}
    prev_ts = 0.0
    snap_path = (arch_dir / "_trend_prev.json") if arch_dir else None
    if snap_path and snap_path.exists():
        try:
            raw = json.loads(snap_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                prev_ts = float(raw.get("ts") or 0.0)
                if now - prev_ts <= 36 * 3600:
                    prev_events = {str(k): int(v) for k, v in (raw.get("publisher_counts") or {}).items()}
                    prev_entities = {str(k): int(v) for k, v in (raw.get("entities") or {}).items()}
        except Exception:
            pass

    has_prev = bool(prev_events)
    for ev in events:
        eid = str(ev.get("id") or "")
        uniq = int(ev.get("unique_sources", 1) or 1)
        pub_ts = float(ev.get("published_ts") or 0.0)
        age_sec = (now - pub_ts) if pub_ts > 0 else 99999.0

        tag = ""
        delta = 0
        if has_prev and eid in prev_events:
            prev_c = prev_events[eid]
            if uniq > prev_c:
                tag = "rising"
                delta = uniq - prev_c
            elif uniq >= 4:
                tag = "sustained"
        else:
            if (age_sec <= 5400 and (uniq >= 2 or float(ev.get("signal_score", 0)) >= 3.0)) or (uniq >= 3 and age_sec <= 14400):
                tag = "burst"
                delta = uniq
            elif uniq >= 5:
                tag = "sustained"
        ev["trend_tag"] = tag
        ev["trend_delta"] = delta

    for r in hot_entities:
        nm = str(r.get("name") or "")
        cur_c = int(r.get("count", 0) or 0)
        if prev_entities and nm in prev_entities:
            d = cur_c - prev_entities[nm]
            r["delta"] = d if d >= 2 else 0
        else:
            r["delta"] = 0

    if snap_path and (not snap_path.exists() or (now - prev_ts) >= 600):
        try:
            snap_path.parent.mkdir(parents=True, exist_ok=True)
            snap_payload = {
                "ts": round(now, 1),
                "publisher_counts": {str(e["id"]): int(e.get("unique_sources", 1) or 1) for e in events[:320]},
                "entities": {str(r["name"]): int(r.get("count", 0) or 0) for r in hot_entities},
            }
            snap_path.write_text(json.dumps(snap_payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    return {
        "score": score_int,
        "level": level,
        "label": label,
        "emoji": emoji,
        "summary": summary,
        "bullish": n_bull,
        "bearish": n_bear,
        "risk": n_risk,
        "convergence": top_conv,
    }


_FONT5X7: dict[str, tuple[str, ...]] = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("11111", "00100", "00100", "00100", "00100", "00100", "11111"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "0": ("01110", "10011", "10101", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("01110", "10000", "11110", "10001", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    ":": ("00000", "00100", "00100", "00000", "00100", "00100", "00000"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    "%": ("11001", "11010", "00100", "00100", "01011", "10011", "00000"),
    "/": ("00001", "00010", "00100", "00100", "01000", "10000", "00000"),
    "|": ("00100", "00100", "00100", "00100", "00100", "00100", "00100"),
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
}


def _make_og_cover_png(path: Path, payload: dict | None = None, width: int = 1200, height: int = 630) -> None:
    """Write a crisp zero-dep 1200x630 dynamic daily OG cover PNG with live date & market pulse."""
    buf = bytearray(width * height * 3)
    # 1. Background gradient + top cyan->purple brand ribbon
    for y in range(height):
        fy = y / height
        row_off = y * width * 3
        if y < 12:
            for x in range(width):
                fx = x / width
                p = row_off + x * 3
                buf[p] = int(14 + 154 * fx)
                buf[p + 1] = int(165 - 80 * fx)
                buf[p + 2] = int(233 + 14 * fx)
        else:
            base_r = int(8 + 10 * fy)
            base_g = int(13 + 15 * fy)
            base_b = int(26 + 28 * fy)
            for x in range(width):
                fx = x / width
                p = row_off + x * 3
                buf[p] = base_r + int(12 * fx)
                buf[p + 1] = base_g + int(18 * fx)
                buf[p + 2] = base_b + int(34 * fx)

    def fill_rect(x0: int, y0: int, w: int, h: int, col: tuple[int, int, int]) -> None:
        r, g, b = col
        x1 = min(width, max(0, x0 + w))
        y1 = min(height, max(0, y0 + h))
        xs = max(0, x0)
        for yy in range(max(0, y0), y1):
            off = yy * width * 3
            for xx in range(xs, x1):
                p = off + xx * 3
                buf[p] = r
                buf[p + 1] = g
                buf[p + 2] = b

    def draw_text(text: str, x0: int, y0: int, scale: int, col: tuple[int, int, int]) -> None:
        cx = x0
        for ch in text.upper():
            glyph = _FONT5X7.get(ch, _FONT5X7[" "])
            for gy, row_str in enumerate(glyph):
                for gx, bit in enumerate(row_str):
                    if bit == "1":
                        fill_rect(cx + gx * scale, y0 + gy * scale, scale, scale, col)
            cx += 6 * scale

    # 2. Left glowing circle + crisp lightning bolt mark
    cx_c, cy_c = 152, 210
    for y in range(110, 310):
        off = y * width * 3
        dy2 = (y - cy_c) ** 2
        for x in range(52, 252):
            d2 = (x - cx_c) ** 2 + dy2
            if d2 < 9000:
                blend = max(0.0, 1.0 - d2 / 9000.0)
                p = off + x * 3
                buf[p] = min(255, int(buf[p] + 45 * blend))
                buf[p + 1] = min(255, int(buf[p + 1] + 165 * blend))
                buf[p + 2] = min(255, int(buf[p + 2] + 225 * blend))
    # Stylized bolt
    fill_rect(136, 150, 32, 16, (240, 249, 255))
    fill_rect(126, 166, 34, 16, (240, 249, 255))
    fill_rect(116, 182, 68, 18, (240, 249, 255))
    fill_rect(146, 200, 32, 18, (240, 249, 255))
    fill_rect(136, 218, 30, 18, (240, 249, 255))
    fill_rect(128, 236, 24, 18, (240, 249, 255))

    # 3. Dynamic Brand Title + Date + Feed Stats
    p = payload or {}
    gen_at = str(p.get("generated_at") or datetime.now().strftime("%Y-%m-%d %H:%M"))
    feeds_ok = int(p.get("feeds_ok") or 102)
    uniq = int((p.get("stats") or {}).get("unique_events") or len(p.get("events") or []))
    draw_text("SIGNAL BRIEF", 280, 128, 10, (238, 243, 251))
    draw_text(f"{gen_at}  GMT+8", 284, 224, 5, (56, 189, 248))
    draw_text(f"{feeds_ok} FEEDS  |  13 CHANNELS  |  {uniq} SIGNALS", 284, 280, 4, (148, 178, 218))

    # 4. Dynamic Live Market Pulse Cards (SPX, NDX, GOLD, BTC)
    mkt = p.get("market_ticker") or []
    wanted = [("^GSPC", "SPX 500"), ("^IXIC", "NASDAQ"), ("GC=F", "GOLD"), ("BTC-USD", "BITCOIN")]
    cards = []
    for sym, lbl in wanted:
        hit = next((m for m in mkt if m.get("symbol") == sym), None)
        if hit:
            cards.append((lbl, float(hit.get("pct", 0.0))))
    if not cards:
        cards = [("SPX 500", 0.0), ("NASDAQ", 0.0), ("GOLD", 0.0), ("BITCOIN", 0.0)]

    card_w = 248
    gap = 24
    start_x = 68
    card_y = 374
    for idx, (lbl, pct) in enumerate(cards[:4]):
        bx = start_x + idx * (card_w + gap)
        fill_rect(bx, card_y, card_w, 138, (15, 23, 42))
        fill_rect(bx, card_y, card_w, 4, (35, 49, 82))
        bar_col = (244, 63, 94) if pct >= 0 else (34, 197, 94)
        fill_rect(bx, card_y + 130, card_w, 8, bar_col)
        draw_text(lbl, bx + 20, card_y + 24, 4, (139, 158, 192))
        sign = "+" if pct >= 0 else "-"
        draw_text(f"{sign}{abs(pct):.2f}%", bx + 20, card_y + 70, 5, bar_col)

    site_host = (urllib.parse.urlparse(get_site_base_url()).netloc or "signal-brief-e8i.pages.dev").upper()
    draw_text(f"{site_host}  |  30M LIVE", 68, 558, 4, (100, 120, 156))

    # Encode RGB buffer to PNG
    raw_rows = bytearray()
    stride = width * 3
    for y in range(height):
        raw_rows.append(0)
        raw_rows.extend(buf[y * stride : (y + 1) * stride])

    def chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6)) + chunk(b"IEND", b"")
    path.write_bytes(png)


def _make_podcast_cover_png(path: Path, width: int = 1400, height: int = 1400, feeds_total: int = 116) -> None:
    """Write a crisp zero-dep 1400x1400 square PNG cover meeting Apple Podcasts / Xiaoyuzhou specs."""
    buf = bytearray(width * height * 3)
    # Deep editorial navy gradient with top & bottom cyan->purple brand ribbons
    for y in range(height):
        fy = y / height
        row_off = y * width * 3
        if y < 24 or y >= height - 24:
            for x in range(width):
                fx = x / width
                p = row_off + x * 3
                buf[p] = int(14 + 154 * fx)
                buf[p + 1] = int(165 - 80 * fx)
                buf[p + 2] = int(233 + 14 * fx)
        else:
            br = int(8 + 14 * fy)
            bg = int(13 + 22 * fy)
            bb = int(28 + 42 * fy)
            for x in range(width):
                fx = x / width
                p = row_off + x * 3
                buf[p] = br + int(14 * fx)
                buf[p + 1] = bg + int(16 * fx)
                buf[p + 2] = bb + int(34 * fx)

    def fill_rect(x0: int, y0: int, w: int, h: int, col: tuple[int, int, int]) -> None:
        r, g, b = col
        x1 = min(width, max(0, x0 + w))
        y1 = min(height, max(0, y0 + h))
        xs = max(0, x0)
        for yy in range(max(0, y0), y1):
            off = yy * width * 3
            for xx in range(xs, x1):
                p = off + xx * 3
                buf[p] = r
                buf[p + 1] = g
                buf[p + 2] = b

    def draw_centered_text(text: str, y0: int, scale: int, col: tuple[int, int, int]) -> None:
        total_w = len(text) * 6 * scale - scale
        cx = (width - total_w) // 2
        for ch in text.upper():
            glyph = _FONT5X7.get(ch, _FONT5X7[" "])
            for gy, row_str in enumerate(glyph):
                for gx, bit in enumerate(row_str):
                    if bit == "1":
                        fill_rect(cx + gx * scale, y0 + gy * scale, scale, scale, col)
            cx += 6 * scale

    # Centered glowing cyan/purple emblem + stylized lightning bolt
    cx_c, cy_c = width // 2, 470
    rad = 260
    rad2 = rad * rad
    for y in range(cy_c - rad, cy_c + rad):
        off = y * width * 3
        dy2 = (y - cy_c) ** 2
        for x in range(cx_c - rad, cx_c + rad):
            d2 = (x - cx_c) ** 2 + dy2
            if d2 < rad2:
                blend = max(0.0, 1.0 - d2 / rad2)
                p = off + x * 3
                buf[p] = min(255, int(buf[p] + (42 + 68 * (x / width)) * blend))
                buf[p + 1] = min(255, int(buf[p + 1] + 150 * blend))
                buf[p + 2] = min(255, int(buf[p + 2] + 220 * blend))
    # Bold white lightning mark centered at (700, 470)
    fill_rect(664, 330, 76, 42, (245, 250, 255))
    fill_rect(638, 372, 84, 42, (245, 250, 255))
    fill_rect(608, 414, 184, 46, (245, 250, 255))
    fill_rect(682, 460, 82, 44, (245, 250, 255))
    fill_rect(658, 504, 74, 44, (245, 250, 255))
    fill_rect(636, 548, 60, 44, (245, 250, 255))

    # Waveform bars flanking the emblem
    bar_heights = [60, 120, 190, 140, 85]
    for i, bh in enumerate(bar_heights):
        by = cy_c - bh // 2
        fill_rect(190 + i * 38, by, 18, bh, (56, 189, 248))
        fill_rect(width - 208 - i * 38, by, 18, bh, (168, 85, 247))

    # Crisp high-contrast title typography
    draw_centered_text("SIGNAL BRIEF", 820, 16, (242, 246, 252))
    draw_centered_text("DAILY AI PODCAST", 990, 9, (56, 189, 248))
    fill_rect(260, 1110, width - 520, 4, (38, 56, 94))
    draw_centered_text(f"{int(feeds_total or 116)} FEEDS | 13 CHANNELS | 2-HOST", 1168, 5, (148, 178, 218))
    site_host = (urllib.parse.urlparse(get_site_base_url()).netloc or "signal-brief-e8i.pages.dev").upper()
    draw_centered_text(site_host, 1255, 5, (100, 125, 164))

    raw_rows = bytearray()
    stride = width * 3
    for y in range(height):
        raw_rows.append(0)
        raw_rows.extend(buf[y * stride : (y + 1) * stride])

    def chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6)) + chunk(b"IEND", b"")
    path.write_bytes(png)


def build_bootstrap_payload(payload: dict, top_n: int = 36, per_cat: int = 3) -> dict:
    """Create a lightweight initial payload (~10-15% of full latest.json) for instant first paint."""
    events = payload.get("events") or []
    seen_idx: set[int] = set()
    cat_counts: dict[str, int] = {}

    for idx, ev in enumerate(events):
        cat = str(ev.get("category") or "")
        if idx < top_n:
            seen_idx.add(idx)
            if cat:
                cat_counts[cat] = cat_counts.get(cat, 0) + 1
        elif cat and cat_counts.get(cat, 0) < per_cat:
            seen_idx.add(idx)
            cat_counts[cat] = cat_counts.get(cat, 0) + 1

    # A late bilingual pair should be present on first paint too, without
    # moving it out of rank order or expanding the bootstrap by more than two.
    for lang in ("zh", "en"):
        def quality(event):
            view = event.get("comparison_" + lang) or {}
            rows = view.get("reports") or []
            if len(rows) < 2 or rows[0]["title"] == rows[1]["title"]:
                return -1
            return (8 * bool(view.get("bilingual")) + 4 * any(r.get("detail") for r in rows[:2])
                    + 2 * bool(view.get("common")) + any(r.get("cites") for r in rows[:2]))

        if events:
            pos = max(range(len(events)), key=lambda i: quality(events[i]))
            if pos not in seen_idx and quality(events[pos]) >= 0:
                seen_idx.add(pos)
    lite = dict(payload)
    lite["events"] = [events[i] for i in sorted(seen_idx)]
    lite["feed_status"] = []
    lite["_partial"] = True
    return lite


def write_pwa_app_bundle(
    app_dir: Path,
    payload: dict,
    html_standalone: str,
    keep_days: int = 60,
) -> list[str]:
    """Write standalone PWA App + decoupled JSON + 60-day JSON / permanent HTML archive + OG PNG + RSS."""
    app_dir.mkdir(parents=True, exist_ok=True)
    data_dir = app_dir / "data"
    arch_dir = data_dir / "archive"
    arch_dir.mkdir(parents=True, exist_ok=True)

    today_str = datetime.now().strftime("%Y-%m-%d")
    site_base = get_site_base_url()
    story_urls = write_event_pages(app_dir, payload, site_base)
    (arch_dir / f"{today_str}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )

    arch_files = sorted(arch_dir.glob("????-??-??.json"), reverse=True)
    for old in arch_files[keep_days:]:
        old.unlink(missing_ok=True)
    dates = [f.stem for f in arch_files[:keep_days]]

    payload_with_dates = dict(payload)
    payload_with_dates["archive_dates"] = dates
    (data_dir / "dates.json").write_text(json.dumps(dates, ensure_ascii=False), encoding="utf-8")
    (data_dir / "latest.json").write_text(
        json.dumps(payload_with_dates, ensure_ascii=False), encoding="utf-8"
    )
    (data_dir / "latest-top.json").write_text(
        json.dumps(build_bootstrap_payload(payload_with_dates), ensure_ascii=False), encoding="utf-8"
    )

    site_slash = f"{site_base}/"
    (app_dir / "manifest.json").write_text(
        json.dumps(_PWA_MANIFEST, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (app_dir / "icon.svg").write_text(_PWA_ICON_SVG, encoding="utf-8")
    _make_og_cover_png(app_dir / "og-cover.png", payload_with_dates)
    _make_podcast_cover_png(app_dir / "podcast-cover.png", feeds_total=int(payload_with_dates.get("feeds_total") or 116))
    (app_dir / "sw.js").write_text(_PWA_SW_JS, encoding="utf-8")
    services = service_urls(site_base)
    for script in ("qrcode.js", "pulse.js"):
        shutil.copyfile(Path(__file__).with_name(script), app_dir / script)
    flagship_tpl = Path(__file__).resolve().parent / "flagship_index.html"
    if flagship_tpl.exists():
        flagship_html = flagship_tpl.read_text(encoding="utf-8").replace("__SITE_BASE_URL__", site_base)
        comparison_pages = {row[0]: slug for slug, row in COMPARE.items()}
        flagship_html = flagship_html.replace('"__COMPARISON_PAGES__"', json.dumps(comparison_pages))
        flagship_html = flagship_html.replace('"__LEGACY_ZH__"', json.dumps(_LEGACY_ZH))
        flagship_html = flagship_html.replace("全球 120 ", f"全球 {int(payload.get('feeds_total') or 120)} ")
        for key, value in services.items():
            flagship_html = flagship_html.replace(f"__SIGNAL_{key}__", value)
        (app_dir / "index.html").write_text(flagship_html, encoding="utf-8")
        live = app_dir / "en" / "live"
        live.mkdir(parents=True, exist_ok=True)
        (live / "index.html").write_text(english_reader(flagship_html, site_base), encoding="utf-8")
    else:
        (app_dir / "index.html").write_text(html_standalone, encoding="utf-8")
    write_rss_xml(app_dir / "rss.xml", payload_with_dates, site_url=site_slash)
    write_rss_xml(app_dir / "rss-featured.xml", payload_with_dates, site_url=site_slash, featured_only=True)
    for ch_id, ch_lbl in _CHANNEL_RSS_META.items():
        write_rss_xml(
            app_dir / f"rss-{ch_id}.xml",
            payload_with_dates,
            site_url=site_slash,
            category=ch_id,
            channel_label=ch_lbl,
        )
    try:
        write_seo_static_bundle(app_dir, payload_with_dates, site_url=site_base, arch_dir=arch_dir, story_urls=story_urls)
    except Exception as exc:  # SEO pages must never block the core site build
        print(f"[seo] WARNING: static SEO bundle failed: {type(exc).__name__}: {exc}")
    write_podcast_xml(app_dir / "podcast.xml", payload_with_dates, site_url=site_slash)
    cf_wa_token = os.environ.get("CF_WEB_ANALYTICS_TOKEN", "").strip()
    if cf_wa_token and re.fullmatch(r"[A-Za-z0-9_-]{16,64}", cf_wa_token):
        beacon = (
            '\n<!-- Cloudflare Web Analytics -->'
            f'<script defer src="https://static.cloudflareinsights.com/beacon.min.js" '
            f'data-cf-beacon=\'{{"token": "{cf_wa_token}"}}\'></script>'
            '<!-- End Cloudflare Web Analytics -->\n'
        )
        injected = 0
        for html_file in app_dir.rglob("*.html"):
            txt = html_file.read_text(encoding="utf-8")
            if "static.cloudflareinsights.com/beacon.min.js" not in txt and "</body>" in txt:
                html_file.write_text(txt.replace("</body>", f"{beacon}</body>", 1), encoding="utf-8")
                injected += 1
        print(f"[analytics] Injected Cloudflare Web Analytics beacon into {injected} HTML pages.")

    inject_page_services(app_dir, services)

    gsc_token = os.environ.get("GOOGLE_SITE_VERIFICATION", "").strip()
    bing_token = os.environ.get("BING_SITE_VERIFICATION", "").strip()
    meta_tags = []
    if gsc_token and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", gsc_token):
        meta_tags.append(f'<meta name="google-site-verification" content="{gsc_token}" />')
    if bing_token and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", bing_token):
        meta_tags.append(f'<meta name="msvalidate.01" content="{bing_token}" />')
    if meta_tags:
        idx_file = app_dir / "index.html"
        if idx_file.exists():
            txt = idx_file.read_text(encoding="utf-8")
            inject_block = "\n".join(t for t in meta_tags if t not in txt)
            if inject_block and "</head>" in txt:
                idx_file.write_text(txt.replace("</head>", f"{inject_block}\n</head>", 1), encoding="utf-8")
                print(f"[seo] Injected search-engine verification meta tag(s) into index.html.")
    return dates
