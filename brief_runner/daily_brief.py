#!/usr/bin/env python3
"""Daily Signal Brief — Zero-Dependency Personal Morning Brief & News Deduplicator.

Fetches your favorite Finance, Macro, AI/Tech, and Chinese Business RSS/Atom feeds,
filters ad/promo noise, deduplicates & clusters multi-source breaking stories in <100ms
using the Dark Factory evolved `NewsDeduplicator` (0 external deps, 0 LLM tokens),
and renders a crisp interactive local HTML morning brief (plus optional Markdown export).

Usage:
    python3 daily_brief.py --open
    python3 daily_brief.py --feeds feeds.json -o brief_today.html --markdown brief_today.md
    python3 daily_brief.py --no-seen   # ignore cross-day seen history
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import hashlib
import html
import json
import re
import subprocess
import sys
import time
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Prefer bundled evolved engine; fall back to showcase_news_dedup baseline if not yet synced
try:
    from news_dedup_engine import EventCluster, NewsDeduplicator, NewsItem
except ImportError:
    sys.path.insert(0, str(HERE.parents[1] / "showcase_news_dedup" / "src"))
    from news_dedup import EventCluster, NewsDeduplicator, NewsItem  # type: ignore

from brief_enhancers import (
    build_rule_calendar,
    compute_market_pulse,
    compute_risk_pulse_and_trends,
    enrich_entities_sentiment_and_radar,
    feed_title_and_identity,
    fetch_market_ticker,
    finalize_chinese_digest,
    generate_daily_audio_mp3,
    load_feed_cache,
    merge_cross_lingual,
    merge_structured_calendar,
    pick_best_representative,
    post_polish_ct2_zh,
    save_feed_cache,
    trad_to_simp,
    translate_events_incremental_deepseek,
    write_pwa_app_bundle,
)
from brief_ui import render_brief_html
from publisher_stats import coverage_stats, publisher_key, rank_coverage, story_order
from brief_events import prepare_comparisons
from translation_guard import guard_translation
from english_edition import add_english_edition


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_BAD_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_STRAY_AMP_RE = re.compile(r"&(?!#(?:\d+|x[0-9a-fA-F]+);|[a-zA-Z][a-zA-Z0-9]+;)")
_TRANS_MARKER_RE = re.compile(r"§\s*(\d+)\s*§\s*")
_TRANS_CLEAN_RE = re.compile(r"§\s*\d*\s*§?")
_RSS_BOILERPLATE_RE = re.compile(
    r"(?i)(?:Article URL:\s*\S+|Comments URL:\s*\S+|Points:\s*\d+|#\s*Comments:\s*\d+|"
    r"The post .*? appeared first on .*|Continue reading.*|Discussion\s*\|\s*Link|"
    r"点击查看原文>?|查看原文>?|阅读原文>?|原载于\S+|本文来自\S+|Read more\.{0,3}|"
    r"\[\s*(?:\.{3}|…)\s*\]|\(\s*…\s*\))"
)
_BARE_URL_RE = re.compile(r"^\s*https?://\S+\s*$", re.I)
_INLINE_URL_RE = re.compile(r"https?://\S+", re.I)
_NOISE_TITLE_RE = re.compile(
    r"(?i)(?:YC\s+[SWF]\d{2}.*(?:hiring|招聘)|正在.*招聘.*(?:工程师|开发|产品|设计)|"
    r"上线.*(?:积分赛|交易赛|合约赛|狂欢|大奖)|瓜分.*(?:奖池|USDT|奖金)|"
    r"参与角逐.*大奖|有奖问答|邀请好友.*返佣|限时.*(?:抽奖|空投|福利))"
)
_IMG_SRC_RE = re.compile(r"""<img\b[^>]*?\bsrc=["'](https://[^"'\s<>]+)["']""", re.I)
_OG_META_RES = [
    re.compile(r"""<meta[^>]+(?:property|name)=["'](?:og:image:secure_url|og:image|twitter:image:src|twitter:image)["'][^>]+content=["'](https://[^"'\s<>]+)["']""", re.I),
    re.compile(r"""<meta[^>]+content=["'](https://[^"'\s<>]+)["'][^>]+(?:property|name)=["'](?:og:image:secure_url|og:image|twitter:image:src|twitter:image)["']""", re.I),
]
_BAD_IMG_RE = re.compile(
    r"(?i)(?:1x1|pixel|spacer|blank\.gif|gravatar|avatar|favicon|sprite|feedburner|"
    r"doubleclick|scorecardresearch|smilies|emoji|badge|default[-_]?og|og[-_]?default|"
    r"default[-_]?share|fallback|placeholder|site[-_]?icon|brand[-_]?logo|"
    r"cnbc_logo|wsj[-_]?logo|reuters[-_]?default|bloomberg[-_]?logo|ft[-_]?logo|"
    r"\.svg(?:\?|$)|\.ico(?:\?|$)|/logo(?:[-_.]|\b))"
)


_FLAKY_IMG_RE = re.compile(r"(?i)(?:/cdn-cgi/image/|blogger\.googleusercontent\.com|variety\.com/wp-content/)")
_AI_CORE_RE = re.compile(r"(?i)\b(?:anthropic|claude|openai|chatgpt|gpt-\d|gemini|deepseek|llm|mistral|copilot|nvidia|英伟达|大模型|人工智能)\b|黄仁勋")
_CRYPTO_CORE_RE = re.compile(r"(?i)\b(?:bitcoin|btc|ethereum|eth|solana|sol|web3|defi|stablecoin|tether|usdt|usdc|binance|coinbase|crypto\s*(?:currency|exchange|market|token|etf)?)\b|比特币|以太坊|加密货币|稳定币|币安|链上")
_SEC_CORE_RE = re.compile(r"(?i)\b(?:zero-day|cve-\d|ransomware|malware|cryptography|elliptic\s*curve|cybersecurity|breach|vulnerability|backdoor|phishing)\b|密码学|零日漏洞|勒索软件|网络安全|黑客攻击")
_FIN_CORE_RE = re.compile(r"(?i)\b(?:federal\s+reserve|fomc|powell|interest\s+rate|rate\s+hike|rate\s+cut|cpi|inflation|treasury|s&p\s*500|nasdaq|wall\s+street|earnings|ipo)\b|美联储|降息|加息|通胀|美债|央行|标普|纳斯达克|财报")
_EV_CORE_RE = re.compile(r"(?i)\b(?:tesla|byd|ev\b|electric\s+vehicle|autonomous\s+driv|robotaxi|waymo)\b|特斯拉|比亚迪|新能源车|智驾|自动驾驶")


def _resolve_cluster_category(members: list[dict], rep: dict) -> str:
    """Weighted multi-source category vote with semantic guards (prevents e.g. Anthropic cryptography -> crypto)."""
    votes: dict[str, float] = {}
    specialized = {"finance", "ai_tech", "ev_auto", "dev_sec", "startup", "science", "crypto", "gadgets", "gaming", "health", "sports"}
    has_spec = any(m.get("category") in specialized for m in members)
    for m in members:
        c = m.get("category") or "world"
        w = float(m.get("feed_weight") or 1.0)
        # Mildly discount generic catch-all feeds (world/cn) when specialized vertical feeds also cover the story
        if has_spec and c in ("world", "cn"):
            w *= 0.62
        if m is rep:
            w *= 1.15
        votes[c] = votes.get(c, 0.0) + w
    best_cat = max(votes.items(), key=lambda kv: kv[1])[0] if votes else (rep.get("category") or "world")

    text = " ".join(filter(None, [rep.get("title", ""), rep.get("title_zh", ""), " ".join(m.get("title", "") for m in members[:3])]))
    has_ai = bool(_AI_CORE_RE.search(text))
    has_crypto = bool(_CRYPTO_CORE_RE.search(text))
    has_sec = bool(_SEC_CORE_RE.search(text))
    has_fin = bool(_FIN_CORE_RE.search(text))
    has_ev = bool(_EV_CORE_RE.search(text))

    # Guard 1: AI / cryptography stories without real Web3/crypto tokens must never land in crypto
    if best_cat == "crypto" and not has_crypto:
        if has_ai:
            best_cat = "ai_tech"
        elif has_sec:
            best_cat = "dev_sec"
    # Guard 2: Generic 'world' catch-all upgrades cleanly when core domain is unmistakable
    if best_cat == "world":
        if has_fin and not has_ai:
            best_cat = "finance"
        elif has_ai and has_sec and votes.get("dev_sec", 0) > votes.get("ai_tech", 0):
            best_cat = "dev_sec"
        elif has_ai:
            best_cat = "ai_tech"
        elif has_ev and votes.get("ev_auto", 0) > 0:
            best_cat = "ev_auto"
    return best_cat


def _pick_best_cluster_image(members: list[dict], rep: dict) -> str:
    """Pick cleanest editorial cover photo across cluster members, preferring reliable non-proxy CDNs."""
    cands: list[tuple[int, float, float, str]] = []
    for m in members:
        u = m.get("image_url") or ""
        if not u:
            continue
        reliable = 0 if _FLAKY_IMG_RE.search(u) else 1
        is_rep = 1 if m is rep else 0
        cands.append((reliable, is_rep, float(m.get("feed_weight") or 1.0), u))
    if not cands:
        return ""
    cands.sort(key=lambda x: (-x[0], -x[1], -x[2]))
    return cands[0][3]


def _clean_image_url(raw: str | None) -> str:
    if not raw:
        return ""
    u = html.unescape(str(raw)).strip()
    if u.startswith("//"):
        u = "https:" + u
    if not u.startswith("https://") or len(u) > 600:
        return ""
    if _BAD_IMG_RE.search(u):
        return ""
    return u


def _extract_rss_image(el: ET.Element, raw_html_chunks: list[str]) -> str:
    # 1. Explicit media:content / media:thumbnail / enclosure (including inside media:group)
    candidates: list[tuple[int, str]] = []
    for node in el.iter():
        lt = _local_tag(node.tag)
        if lt in ("content", "thumbnail", "enclosure"):
            u = _clean_image_url(node.attrib.get("url") or node.attrib.get("href"))
            if not u:
                continue
            mtype = (node.attrib.get("type") or "").lower()
            medium = (node.attrib.get("medium") or "").lower()
            if lt == "enclosure" and mtype and not mtype.startswith("image/"):
                continue
            if lt == "content" and medium and medium != "image" and not mtype.startswith("image/"):
                continue
            try:
                w = int(str(node.attrib.get("width") or "0").replace("px", ""))
            except ValueError:
                w = 0
            if 0 < w < 180:
                continue
            score = (w if w > 0 else 600) + (150 if lt == "content" else 0)
            candidates.append((score, u))
    if candidates:
        candidates.sort(key=lambda x: -x[0])
        return candidates[0][1]
    # 2. Inline <img src="https://..."> inside description / content:encoded
    for chunk in raw_html_chunks:
        for m in _IMG_SRC_RE.finditer(chunk):
            u = _clean_image_url(m.group(1))
            if u:
                return u
    return ""


def _fetch_og_image(url: str, timeout: int = 4) -> str:
    if not url or not url.startswith("http"):
        return ""
    try:
        proc = subprocess.run(
            [
                "curl",
                "-fsSL",
                "-L",
                "--max-time",
                str(timeout),
                "--max-filesize",
                "450000",
                "-A",
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                url,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout + 2,
        )
        head = proc.stdout[:70000].decode("utf-8", errors="ignore")
    except Exception:
        return ""
    for pat in _OG_META_RES:
        m = pat.search(head)
        if m:
            u = _clean_image_url(m.group(1))
            if u:
                return u
    return ""


def _enrich_top_event_images(events: list[dict], cache_path: Path, max_fetch: int = 48) -> None:
    """Attach cached real og:image cover photos to Top hot/multi-source stories missing RSS images."""
    now = time.time()
    cache: dict[str, dict] = {}
    if cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict) and now - float(v.get("ts", 0)) < 72 * 3600:
                        # Negative cache expires faster (12h)
                        if v.get("img") or (now - float(v.get("ts", 0)) < 12 * 3600):
                            cache[k] = v
        except Exception:
            cache = {}

    # Select priority events: Top 28 overall + Top 3 per vertical
    targets: list[dict] = []
    seen_ids: set[str] = set()
    for ev in events[:28]:
        if ev["id"] not in seen_ids:
            targets.append(ev)
            seen_ids.add(ev["id"])
    per_cat: dict[str, int] = {}
    for ev in events:
        c = ev.get("category", "")
        if per_cat.get(c, 0) < 3:
            per_cat[c] = per_cat.get(c, 0) + 1
            if ev["id"] not in seen_ids:
                targets.append(ev)
                seen_ids.add(ev["id"])

    rss_cnt = sum(1 for ev in events if ev.get("image_url"))
    cache_hits = 0
    to_fetch: list[tuple[dict, list[str]]] = []
    for ev in targets:
        if ev.get("image_url"):
            continue
        urls = [ev.get("url", "")] + [o.get("url", "") for o in (ev.get("others") or [])[:2]]
        urls = [u for u in urls if u and u.startswith("http")]
        if not urls:
            continue
        # Check cache across primary + fallback URLs
        found_cached = False
        all_cached = True
        for u in urls:
            if u in cache:
                if cache[u].get("img"):
                    ev["image_url"] = cache[u]["img"]
                    cache_hits += 1
                    found_cached = True
                    break
            else:
                all_cached = False
        if not found_cached and not all_cached and len(to_fetch) < max_fetch:
            to_fetch.append((ev, [u for u in urls if u not in cache]))

    fetched_ok = 0
    t0 = time.perf_counter()
    if to_fetch:
        def _resolve_one(pair: tuple[dict, list[str]]) -> tuple[dict, str, list[tuple[str, str]]]:
            ev_obj, cand_urls = pair
            updates: list[tuple[str, str]] = []
            for cu in cand_urls[:2]:
                img = _fetch_og_image(cu, timeout=4)
                updates.append((cu, img))
                if img:
                    return ev_obj, img, updates
            return ev_obj, "", updates

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            for ev_obj, img, updates in pool.map(_resolve_one, to_fetch):
                for cu, cimg in updates:
                    cache[cu] = {"img": cimg, "ts": round(now, 1)}
                if img:
                    ev_obj["image_url"] = img
                    fetched_ok += 1

    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    total_img = sum(1 for ev in events if ev.get("image_url"))
    print(
        f"[images] total_with_img={total_img} (rss={rss_cnt}, og_cache={cache_hits}, "
        f"og_fetched={fetched_ok}/{len(to_fetch)}) in {time.perf_counter() - t0:.1f}s"
    )


def _trim_snippet_clean(raw: str, title: str = "", max_len: int = 230) -> str:
    """Clean RSS boilerplate/bare URLs and truncate at a natural sentence boundary (never mid-word)."""
    if not raw:
        return ""
    s = _RSS_BOILERPLATE_RE.sub(" ", raw)
    s = re.sub(r"^\s*(?:#\S+\s+)+", "", s)  # strip leading feed hashtags like "#安全预警 "
    s = _WS_RE.sub(" ", s).strip(" -|—:：·…")
    if not s or _BARE_URL_RE.match(s):
        return ""
    # Strip trailing or standalone bare URLs inside short snippets
    no_url = _WS_RE.sub(" ", _INLINE_URL_RE.sub("", s)).strip()
    if len(no_url) < 12:
        return ""
    s = no_url
    if title and s.lower() == title.strip().lower():
        return ""
    if len(s) <= max_len:
        return s
    cand = s[:max_len]
    # Prefer breaking cleanly at a natural sentence/clause ending in the back 45%
    min_cut = int(max_len * 0.52)
    for sep in ("。", "！", "？", ". ", "! ", "? ", "；", "; "):
        pos = cand.rfind(sep)
        if pos >= min_cut:
            return cand[: pos + len(sep)].strip()
    # Otherwise never split an English word in half
    if cand[-1].isascii() and cand[-1].isalnum() and len(s) > max_len and s[max_len].isascii() and s[max_len].isalnum():
        sp = cand.rfind(" ")
        if sp >= min_cut:
            cand = cand[:sp]
    return cand.rstrip(" ,，、;；:：-—") + "…"


def _is_mostly_chinese(text: str) -> bool:
    if not text:
        return False
    cjk = len(_CJK_RE.findall(text))
    non_ws = len(_WS_RE.sub("", text))
    return cjk >= 4 and (cjk / max(1, non_ws)) >= 0.16


def _parse_xml_tolerant(raw_bytes: bytes) -> ET.Element:
    try:
        return ET.fromstring(raw_bytes)
    except ET.ParseError:
        txt = raw_bytes.decode("utf-8", errors="ignore")
        txt = _BAD_XML_CTRL_RE.sub("", txt)
        txt = _STRAY_AMP_RE.sub("&amp;", txt)
        return ET.fromstring(txt.encode("utf-8"))


def _translate_chunk_zh(indexed_items: list[tuple[int, str]], timeout: int = 12) -> dict[int, str]:
    """Zero-token batch EN->ZH translator using Google Translate public gtx endpoint."""
    if not indexed_items:
        return {}
    lines = []
    for pos, (_, txt) in enumerate(indexed_items):
        clean = _WS_RE.sub(" ", txt).replace("§", " ").strip()
        lines.append(f"§{pos}§ {clean}")
    joined = "\n".join(lines)
    try:
        raw = subprocess.check_output(
            [
                "curl",
                "-fsSL",
                "--max-time",
                str(timeout),
                "-X",
                "POST",
                "-A",
                "Mozilla/5.0 DailySignalBrief/1.0",
                "--data-urlencode",
                f"q={joined}",
                "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=zh-CN&dt=t",
            ],
            stderr=subprocess.DEVNULL,
        )
        parsed = json.loads(raw.decode("utf-8"))
        full_zh = "".join(seg[0] for seg in parsed[0] if seg and seg[0])
    except Exception:
        return {}

    parts = _TRANS_MARKER_RE.split(full_zh)
    out: dict[int, str] = {}
    if len(parts) >= 3:
        for i in range(1, len(parts) - 1, 2):
            try:
                pos = int(parts[i])
            except ValueError:
                continue
            if 0 <= pos < len(indexed_items):
                val = _WS_RE.sub(" ", _TRANS_CLEAN_RE.sub("", parts[i + 1])).strip()
                if val:
                    out[indexed_items[pos][0]] = val
    return out


_CT2_MODEL_URL = "https://argos-net.com/v1/translate-en_zh-1_9.argosmodel"
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'“‘(])")
_PRESERVE_CASE = {
    "openai", "nvidia", "anthropic", "deepseek", "google", "apple", "microsoft", "meta", "tesla", "amazon",
    "bitcoin", "ethereum", "solana", "nasdaq", "fed", "china", "chinese", "america", "american", "russia",
    "russian", "ukraine", "ukrainian", "israel", "gaza", "iran", "europe", "european", "japan", "japanese",
    "korea", "korean", "india", "indian", "taiwan", "trump", "biden", "powell", "musk", "huang", "jensen",
    "modi", "altman", "claude", "gemini", "chatgpt", "starkware", "lockheed", "martin", "senate", "congress",
    "white", "house", "wall", "street", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
    "sunday", "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
}


def _normalize_title_case(text: str) -> str:
    """Convert English Title-Cased headlines to natural sentence case for cleaner NMT output."""
    words = text.split()
    alpha_words = [w for w in words if len(w) >= 4 and w[0].isalpha()]
    if len(alpha_words) < 4:
        return text
    cap_ratio = sum(1 for w in alpha_words if w[0].isupper() and not w.isupper()) / len(alpha_words)
    if cap_ratio < 0.62:
        return text
    out = []
    for i, w in enumerate(words):
        core = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", w)
        low = core.lower()
        # Keep first word, acronyms (NSA/AI/FDA/GDP/S&P), CamelCase (OpenAI/DeepSeek), or known proper nouns
        if (
            i == 0
            or (len(core) >= 2 and core.isupper())
            or any(c.isupper() for c in core[1:])
            or low in _PRESERVE_CASE
            or (i > 0 and words[i - 1].endswith((":", "—", "-", "?", "!")))
        ):
            out.append(w)
        else:
            out.append(w.lower())
    return " ".join(out)


def _clean_sp_zh(raw: str) -> str:
    s = re.sub(r"([A-Za-z0-9])▁([A-Za-z0-9])", r"\1 \2", raw)
    s = s.replace("▁", "")
    s = re.sub(r"\s*,\s*", "，", s)
    s = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", s)
    return _WS_RE.sub(" ", s).strip()


def _ensure_ct2_en_zh_model() -> Path | None:
    """Locate or download the open-source Argos CTranslate2 EN->ZH int8 model (~79 MB)."""
    candidates = [
        Path.home() / ".cache" / "daily_brief_nmt" / "translate-en_zh-1_9",
        Path.home() / ".local" / "share" / "argos-translate" / "packages" / "translate-en_zh-1_9",
    ]
    for p in candidates:
        if (p / "model" / "model.bin").exists() and (p / "sentencepiece.model").exists():
            return p

    target_root = Path.home() / ".cache" / "daily_brief_nmt"
    target_root.mkdir(parents=True, exist_ok=True)
    archive = target_root / "translate-en_zh-1_9.argosmodel"
    try:
        subprocess.check_call(
            ["curl", "-fsSL", "--max-time", "90", "-o", str(archive), _CT2_MODEL_URL],
            stderr=subprocess.DEVNULL,
        )
        with zipfile.ZipFile(archive, "r") as zf:
            for info in zf.infolist():
                # Only extract model & sentencepiece files (skip stanza)
                if "/stanza/" in info.filename:
                    continue
                zf.extract(info, target_root)
        archive.unlink(missing_ok=True)
        model_dir = target_root / "translate-en_zh-1_9"
        if (model_dir / "model" / "model.bin").exists() and (model_dir / "sentencepiece.model").exists():
            return model_dir
    except Exception:
        archive.unlink(missing_ok=True)
    return None


def _translate_texts_ct2_zh(texts: list[str]) -> dict[int, str] | None:
    """100% local CPU batch EN->ZH neural translation via CTranslate2 int8 (0 API, 0 Token)."""
    try:
        import ctranslate2  # type: ignore
        import sentencepiece as spm  # type: ignore
    except ImportError:
        return None

    model_dir = _ensure_ct2_en_zh_model()
    if model_dir is None:
        return None

    sp = spm.SentencePieceProcessor(model_file=str(model_dir / "sentencepiece.model"))
    tr = ctranslate2.Translator(
        str(model_dir / "model"),
        device="cpu",
        compute_type="int8",
        inter_threads=4,
        intra_threads=1,
    )

    # Split multi-sentence texts cleanly so NMT never truncates long snippets
    sent_tokens: list[list[str]] = []
    sent_owners: list[int] = []
    for idx, txt in enumerate(texts):
        t = _WS_RE.sub(" ", txt).strip()
        if not t or _is_mostly_chinese(t):
            continue
        sents = _SENT_SPLIT_RE.split(t) if len(t) > 110 else [t]
        for s in sents[:3]:
            s_norm = _normalize_title_case(s.strip())
            if s_norm:
                sent_tokens.append(sp.encode(s_norm, out_type=str))
                sent_owners.append(idx)

    if not sent_tokens:
        return {}

    translated = tr.translate_batch(sent_tokens, max_batch_size=64, beam_size=2, max_decoding_length=128)
    grouped: dict[int, list[str]] = {}
    for owner, res in zip(sent_owners, translated):
        if res.hypotheses:
            piece = _clean_sp_zh(sp.decode(res.hypotheses[0]))
            if piece:
                grouped.setdefault(owner, []).append(piece)

    return {idx: "".join(parts) for idx, parts in grouped.items()}


def _translate_texts_zh(texts: list[str], max_chars: int = 1750, max_items: int = 14) -> tuple[dict[int, str], str]:
    """Translate short English texts into Simplified Chinese (local CTranslate2 primary, online fallback)."""
    ct2_res = _translate_texts_ct2_zh(texts)
    if ct2_res is not None:
        return ct2_res, "local-ct2"

    chunks: list[list[tuple[int, str]]] = []
    cur: list[tuple[int, str]] = []
    cur_len = 0
    for idx, txt in enumerate(texts):
        t = txt.strip()
        if not t or _is_mostly_chinese(t):
            continue
        if cur and (cur_len + len(t) > max_chars or len(cur) >= max_items):
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append((idx, t))
        cur_len += len(t) + 8
    if cur:
        chunks.append(cur)

    if not chunks:
        return {}, "none"

    results: dict[int, str] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_translate_chunk_zh, ch) for ch in chunks]
        for fut in concurrent.futures.as_completed(futs):
            try:
                results.update(fut.result())
            except Exception:
                pass
    return results, "online-gtx"


def _clean_html(raw: str | None) -> str:
    if not raw:
        return ""
    txt = html.unescape(_TAG_RE.sub(" ", raw))
    txt = _RSS_BOILERPLATE_RE.sub(" ", txt)
    return _WS_RE.sub(" ", txt).strip()


def _parse_date(raw: str | None, force_tz_offset: float | None = None) -> float:
    if not raw:
        return 0.0
    s = raw.strip()
    dt = None
    try:
        dt = email.utils.parsedate_to_datetime(s)
    except Exception:
        pass
    if dt is None:
        # ISO 8601 fallback (Atom feeds)
        try:
            iso = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
        except Exception:
            return 0.0
    if force_tz_offset is not None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=float(force_tz_offset))))
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _fetch_one_feed(feed_cfg: dict, max_items: int, timeout: int = 8) -> tuple[str, str, list[dict], str | None, float]:
    name = feed_cfg["name"]
    url = feed_cfg["url"]
    cat = feed_cfg.get("category", "general")
    weight = float(feed_cfg.get("weight", 1.0))
    style = str(feed_cfg.get("style", "flash"))
    feed_timeout = int(feed_cfg.get("timeout", timeout))
    force_tz_offset = feed_cfg.get("force_tz_offset")
    feed_format = str(feed_cfg.get("format", "rss"))
    t0 = time.perf_counter()

    if feed_format == "hf_papers":
        try:
            raw = subprocess.check_output(
                ["curl", "-fsSL", "--max-time", str(max(feed_timeout, 12)), "-A", "Mozilla/5.0 DailySignalBrief/2.0", url],
                stderr=subprocess.DEVNULL,
            )
            arr = json.loads(raw.decode("utf-8"))
            out: list[dict] = []
            for row in (arr if isinstance(arr, list) else [])[:max_items]:
                paper = row.get("paper") or {}
                pid = str(paper.get("id") or "").strip()
                title = _WS_RE.sub(" ", str(paper.get("title") or row.get("title") or "")).strip()
                if not title or not pid:
                    continue
                upvotes = int(paper.get("upvotes") or 0)
                disp_title = f"{title} (▲{upvotes} HF)" if upvotes >= 5 else title
                desc = _trim_snippet_clean(str(paper.get("summary") or row.get("summary") or ""), title, max_len=360)
                pub_raw = str(row.get("submittedOnDailyAt") or row.get("publishedAt") or paper.get("publishedAt") or "")
                now_hf = time.time()
                ts = _parse_date(pub_raw) if pub_raw else now_hf
                # Papers featured on today's HuggingFace Daily Papers feed may carry an earlier arXiv submission date
                if ts <= 0 or (now_hf - ts) > 36 * 3600:
                    ts = now_hf - 1800
                link = f"https://huggingface.co/papers/{pid}"
                img_u = _clean_image_url(row.get("thumbnail") or paper.get("thumbnail") or "")
                uid = hashlib.sha256(f"{name}|{link}|{title}".encode("utf-8")).hexdigest()[:12]
                out.append(
                    {
                        "id": f"art_{uid}",
                        "title": disp_title,
                        "snippet": desc,
                        "text": f"{disp_title}. {desc}"[:650],
                        "source": name,
                        "category": cat,
                        "feed_weight": weight,
                        "feed_style": style,
                        "url": link,
                        "image_url": img_u,
                        "published_ts": min(ts, time.time()) if ts > 0 else time.time(),
                    }
                )
            return name, cat, out, (None if out else "EmptyHF"), round((time.perf_counter() - t0) * 1000.0, 1)
        except Exception as exc:
            return name, cat, [], type(exc).__name__, round((time.perf_counter() - t0) * 1000.0, 1)

    root = None
    last_err = ""
    for attempt_timeout in (feed_timeout, max(feed_timeout + 4, 14)):
        try:
            raw = subprocess.check_output(
                [
                    "curl",
                    "-fsSL",
                    "--max-time",
                    str(attempt_timeout),
                    "-A",
                    "Mozilla/5.0 DailySignalBrief/2.0",
                    "-H",
                    "Accept: application/rss+xml, application/xml, text/xml, */*",
                    url,
                ],
                stderr=subprocess.DEVNULL,
            )
            root = _parse_xml_tolerant(raw)
            break
        except Exception as exc:
            last_err = f"{type(exc).__name__}"
            time.sleep(0.8)
    if root is None:
        return name, cat, [], last_err, round((time.perf_counter() - t0) * 1000.0, 1)

    chan_pub_el = root.find("./channel/pubDate")
    chan_ts = _parse_date(chan_pub_el.text.strip(), force_tz_offset=force_tz_offset) if (chan_pub_el is not None and chan_pub_el.text) else 0.0
    entries = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    out: list[dict] = []
    for idx, el in enumerate(entries[:max_items]):
        title = ""
        desc = ""
        link = ""
        ts = 0.0
        raw_html_chunks: list[str] = []
        for ch in el:
            lt = _local_tag(ch.tag)
            if lt == "title" and ch.text and not title:
                title = _clean_html(ch.text)
            elif lt in ("description", "summary", "content", "encoded") and ch.text:
                raw_html_chunks.append(ch.text)
                cleaned = _clean_html(ch.text)
                if len(cleaned) > len(desc):
                    desc = cleaned
            elif lt == "link":
                href = ch.attrib.get("href")
                if href and not link:
                    link = href.strip()
                elif ch.text and not link:
                    link = ch.text.strip()
            elif lt in ("pubdate", "published", "updated", "date") and ch.text:
                cand_ts = _parse_date(ch.text.strip(), force_tz_offset=force_tz_offset)
                if cand_ts > ts:
                    ts = cand_ts

        if not title:
            continue
        img_u = _extract_rss_image(el, raw_html_chunks)
        if ts == 0.0 and chan_ts > 0.0:
            ts = chan_ts
        desc = _trim_snippet_clean(desc, title, max_len=480)
        # Enrich bare Product Hunt / GitHub Trending names with their concise 1-line tagline
        if name in ("Product Hunt", "GitHub Trending") and len(title) < 42 and desc:
            tagline = _trim_snippet_clean(desc, title, max_len=68)
            if tagline and tagline.lower() != title.lower():
                title = f"{title}: {tagline}"
        # Keep the original hash policy even for short titles which only
        # start receiving script conversion in this version.
        identity_title = title
        chinese_title = _is_mostly_chinese(title)
        if chinese_title:
            title, identity_title = feed_title_and_identity(title)
        elif feed_cfg.get("lang") == "zh":
            title = trad_to_simp(title)
        if desc and (chinese_title or feed_cfg.get("lang") == "zh" or _is_mostly_chinese(desc)):
            desc = trad_to_simp(desc)
        snippet = desc if desc else ""
        combined = f"{title}. {snippet}" if snippet else title
        uid = hashlib.sha256(f"{name}|{link}|{identity_title}".encode("utf-8")).hexdigest()[:12]
        out.append(
            {
                "id": f"art_{uid}",
                "title": title,
                "snippet": snippet,
                "text": combined[:650],
                "source": name,
                "category": cat,
                "feed_weight": weight,
                "feed_style": style,
                "url": link or url,
                "image_url": img_u,
                "published_ts": ts,
            }
        )

    # Safeguard: detect Chinese feeds emitting UTC+8 mislabeled as GMT/UTC and clamp minor future clock skew
    now = time.time()
    is_cn_feed = bool(out) and sum(1 for a in out[:5] if _is_mostly_chinese(a["title"])) >= 3
    if force_tz_offset is None and (cat == "cn" or is_cn_feed) and out:
        max_ts = max((a["published_ts"] for a in out), default=0.0)
        if max_ts > now + 1800 and (max_ts - 28800) <= now + 600:
            for a in out:
                if a["published_ts"] > 0:
                    a["published_ts"] -= 28800
    for a in out:
        if a["published_ts"] > now:
            a["published_ts"] = now
    return name, cat, out, None, round((time.perf_counter() - t0) * 1000.0, 1)


def _load_seen(path: Path, ttl_days: int = 3) -> dict[str, float]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cutoff = time.time() - ttl_days * 86400
        return {k: float(v) for k, v in data.items() if float(v) >= cutoff}
    except Exception:
        return {}


def _save_seen(path: Path, seen: dict[str, float]) -> None:
    try:
        path.write_text(json.dumps(seen, indent=2), encoding="utf-8")
    except Exception:
        pass


def _event_fingerprint(title: str) -> str:
    norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", title.lower())
    return hashlib.sha256(norm[:80].encode("utf-8")).hexdigest()[:16]


def _compile_kw_pattern(kw: str) -> re.Pattern[str]:
    k = kw.strip()
    if all(ord(c) < 128 for c in k):
        return re.compile(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", re.I)
    return re.compile(re.escape(k), re.I)


def run_brief(
    feeds_path: Path,
    out_html: Path,
    out_md: Path | None = None,
    use_seen: bool = True,
    show_hub_nav: bool = False,
    translate: bool = True,
    app_dir: Path | None = None,
    trans_cache_path: Path | None = None,
    feed_cache_path: Path | None = None,
) -> dict:
    cfg = json.loads(feeds_path.read_text(encoding="utf-8"))
    feeds = cfg.get("feeds", [])
    feed_style_by_name = {f["name"]: str(f.get("style", "flash")) for f in feeds if f.get("name")}
    feed_lang_by_name = {f["name"]: str(f.get("lang", "en")) for f in feeds if f.get("name")}
    default_max_age_h = float(cfg.get("max_age_hours", 48))
    feed_max_age_by_name = {
        f["name"]: float(f.get("max_age_hours", default_max_age_h)) * 3600.0
        for f in feeds if f.get("name")
    }
    max_per_feed = int(cfg.get("max_items_per_feed", 20))
    max_age_sec = default_max_age_h * 3600.0
    boost_patterns = [_compile_kw_pattern(k) for k in cfg.get("boost_keywords", []) if k.strip()]
    topic_patterns = {
        topic: [_compile_kw_pattern(k) for k in kws if k.strip()]
        for topic, kws in cfg.get("topic_keywords", {}).items()
    }
    mute_kws = [k.lower() for k in cfg.get("mute_keywords", [])]

    f_cache_path = feed_cache_path or (Path.home() / ".cache" / "daily_brief_feed_cache.json")
    feed_cache = load_feed_cache(f_cache_path, ttl_hours=24)

    raw_articles: list[dict] = []
    feed_status: list[dict] = []
    feeds_ok = 0
    now_fetch = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=36) as ex:
        mkt_fut = ex.submit(fetch_market_ticker, Path.home() / ".cache" / "daily_brief_market_cache.json")
        futs = [ex.submit(_fetch_one_feed, f, max_per_feed) for f in feeds]
        for fut in concurrent.futures.as_completed(futs):
            name, cat, items, err, ms = fut.result()
            ok = not err and bool(items)
            used_cache = False
            if ok:
                feeds_ok += 1
                raw_articles.extend(items)
                feed_cache[name] = {"ts": now_fetch, "items": items}
            elif name in feed_cache and feed_cache[name].get("items"):
                cached_items = feed_cache[name]["items"]
                for ci in cached_items:
                    if _is_mostly_chinese(ci.get("title", "")):
                        ci["title"] = trad_to_simp(ci["title"])
                        if ci.get("snippet"):
                            ci["snippet"] = trad_to_simp(ci["snippet"])
                raw_articles.extend(cached_items)
                feeds_ok += 1
                used_cache = True
                items = cached_items
            feed_status.append(
                {
                    "name": name,
                    "category": cat,
                    "lang": feed_lang_by_name.get(name, "en"),
                    "ok": ok or used_cache,
                    "cached": used_cache,
                    "count": len(items),
                    "ms": ms,
                    "err": "" if ok else (f"缓存兜底({err})" if used_cache else (err or "empty")),
                }
            )
        market_ticker = mkt_fut.result()
    save_feed_cache(f_cache_path, feed_cache)
    feed_status.sort(key=lambda x: (not x["ok"], x.get("cached", False), x.get("lang", "en") != "zh", x["category"], x["name"]))

    now = time.time()
    ads_filtered = 0
    stale_filtered = 0
    clean_articles: list[dict] = []
    seen_urls: set[str] = set()
    for a in raw_articles:
        if a["url"] in seen_urls:
            continue
        seen_urls.add(a["url"])
        low = f"{a['title']} {a['snippet']}".lower()
        if any(mk in low for mk in mute_kws) or _NOISE_TITLE_RE.search(a["title"]):
            ads_filtered += 1
            continue
        item_max_age = feed_max_age_by_name.get(a["source"], max_age_sec)
        if a["published_ts"] > 0 and (now - a["published_ts"]) > item_max_age:
            stale_filtered += 1
            continue
        clean_articles.append(a)

    # Deduplicate & cluster with Dark Factory evolved engine
    news_items = [
        NewsItem(
            id=a["id"],
            title=a["title"],
            text=a["text"],
            source=a["source"],
            url=a["url"],
            published_ts=a["published_ts"],
        )
        for a in clean_articles
    ]
    by_id = {a["id"]: a for a in clean_articles}
    dedup = NewsDeduplicator()
    t0 = time.perf_counter()
    clusters: list[EventCluster] = dedup.cluster(news_items)
    dedup_ms = (time.perf_counter() - t0) * 1000.0

    seen_path = Path.home() / ".daily_brief_seen.json"
    seen_map = _load_seen(seen_path) if use_seen else {}

    events: list[dict] = []
    for cl in clusters:
        members = [by_id[mid] for mid in cl.member_ids]
        rep = pick_best_representative(members, by_id[cl.representative_id])
        others = [m for m in members if m["id"] != rep["id"]]

        # Signal score components: multi-source resonance + feed authority + keyword boost + freshness
        combined_titles = " ".join(m["title"] for m in members)
        kw_hits = sum(1 for pat in boost_patterns if pat.search(combined_titles))
        # Each outlet contributes once to feed authority, irrespective of syndication volume.
        weights = {}
        for m in members:
            brand = publisher_key(m["source"])
            weights[brand] = max(weights.get(brand, 0), m["feed_weight"])
        avg_weight = sum(weights.values()) / len(weights)
        newest_ts = max((m["published_ts"] for m in members), default=0.0)
        # Cross-topic semantic tags based on representative headline (avoids tangential noise in large clusters)
        rep_title = rep["title"]
        matched_topics = {rep["category"]}
        for topic_id, pats in topic_patterns.items():
            if topic_id not in matched_topics and any(p.search(rep_title) for p in pats):
                matched_topics.add(topic_id)

        fp = _event_fingerprint(rep["title"])
        seen_before = fp in seen_map

        others.sort(key=lambda o: (-o["published_ts"], o["source"]))

        best_cat = _resolve_cluster_category(members, rep)
        matched_topics.add(best_cat)
        best_img = _pick_best_cluster_image(members, rep)

        ev_lang = "zh" if _is_mostly_chinese(rep["title"]) else "en"
        events.append(
            {
                "id": cl.cluster_id,
                "title": rep["title"],
                "title_zh": "",
                "snippet": _trim_snippet_clean(rep.get("snippet", ""), rep["title"], max_len=230),
                "snippet_zh": "",
                "impact_zh": "",
                "angles_zh": "",
                "bullets_zh": [],
                "lang": ev_lang,
                "source": rep["source"],
                "category": best_cat,
                "feed_style": rep.get("feed_style") or feed_style_by_name.get(rep["source"], ""),
                "topics": sorted(matched_topics),
                "url": rep["url"],
                "image_url": best_img,
                "published_ts": round(newest_ts, 1),
                "avg_weight": round(avg_weight, 3),
                "base_kw_hits": kw_hits,
                "_weights": weights,
                "seen_before": seen_before,
                "others": [
                    {
                        "title": o["title"],
                        "title_zh": "",
                        "lang": "zh" if _is_mostly_chinese(o["title"]) else "en",
                        "snippet": _trim_snippet_clean(o.get("snippet", ""), o["title"], max_len=230),
                        "source": o["source"],
                        "url": o["url"],
                        "published_ts": round(o["published_ts"], 1),
                    }
                    for o in others
                ],
                "_fp": fp,
            }
        )

        rank_coverage(events[-1], now)

    events.sort(key=story_order)
    top_n = int(cfg.get("top_events_default", 40))

    if use_seen:
        for ev in events[:top_n]:
            seen_map[ev["_fp"]] = now
        _save_seen(seen_path, seen_map)

    for ev in events:
        ev.pop("_fp", None)

    # Balanced per-channel reservation: guarantee top 26 events per category, then fill up to max(top_n, 580)
    max_total = max(top_n, 580)
    per_cat_min = 26
    reserved_ids: set[str] = set()
    cat_counts: dict[str, int] = {}
    final_events: list[dict] = []
    for ev in events:
        cat = ev.get("category", "general")
        if cat_counts.get(cat, 0) < per_cat_min:
            final_events.append(ev)
            reserved_ids.add(ev["id"])
            cat_counts[cat] = cat_counts.get(cat, 0) + 1
    for ev in events:
        if len(final_events) >= max_total:
            break
        if ev["id"] not in reserved_ids:
            final_events.append(ev)
            reserved_ids.add(ev["id"])
    final_events.sort(key=story_order)
    selected = len(final_events)

    # Incremental DeepSeek LLM translation + 1-line impact (with persistent cache & local CTranslate2 fallback)
    translate_ms = 0.0
    translated_count = 0
    cache_hits = 0
    llm_translated = 0
    translate_engine = "none"
    daily_digest: dict = {}
    if translate and final_events:
        t_tr = time.perf_counter()
        c_path = trans_cache_path or (Path.home() / ".cache" / "daily_brief_trans_cache.json")
        cache_hits, llm_translated, ds_engine, daily_digest = translate_events_incremental_deepseek(final_events, c_path)

        # Local CTranslate2 fallback for any remaining untranslated English strings
        to_trans: list[str] = []
        slots: list[tuple[dict, str]] = []
        for ev in final_events:
            if ev["lang"] == "en" and not ev["title_zh"]:
                to_trans.append(ev["title"])
                slots.append((ev, "title_zh"))
                if ev["snippet"] and ev["snippet"] != ev["title"] and not _is_mostly_chinese(ev["snippet"]):
                    to_trans.append(ev["snippet"][:240])
                    slots.append((ev, "snippet_zh"))
            for o in ev["others"]:
                if not o["title_zh"] and not _is_mostly_chinese(o["title"]):
                    to_trans.append(o["title"])
                    slots.append((o, "title_zh"))
        fb_engine = "none"
        if to_trans:
            tr_map, fb_engine = _translate_texts_zh(to_trans)
            for idx, zh_txt in tr_map.items():
                obj, field = slots[idx]
                translated = post_polish_ct2_zh(zh_txt) if fb_engine == "local-ct2" else zh_txt
                obj[field] = trad_to_simp(translated)

            # Validate only newly translated titles after the summary is filled,
            # so a rejected title also falls back to the original summary.
            for obj, field in slots:
                if field == "title_zh":
                    guard_translation(obj)

        if ds_engine.endswith("-cached"):
            base_eng = ds_engine[:-7]
            translate_engine = ds_engine if fb_engine == "none" else f"{base_eng}+{fb_engine}"
        else:
            translate_engine = fb_engine if fb_engine != "none" else ds_engine

        translated_count = sum(1 for ev in final_events if ev["lang"] == "en" and ev["title_zh"])
        translate_ms = (time.perf_counter() - t_tr) * 1000.0

        # Post-translation cross-lingual deduplication (merge CN + EN coverage of same event)
        final_events = merge_cross_lingual(final_events, now)
        daily_digest = finalize_chinese_digest(final_events, daily_digest)

    # Enrich Top hot / per-vertical events with cached real editorial og:image cover photos
    _enrich_top_event_images(final_events, Path.home() / ".cache" / "daily_brief_img_cache.json")

    # Enrich all events with canonical entity tags, sentiment, flash/deep depth, and build Hot-Word Radar
    hot_entities = enrich_entities_sentiment_and_radar(final_events)
    for ev in final_events:
        ev.pop("feed_style", None)
        ev.pop("_weights", None)
    today_date = datetime.now().strftime("%Y-%m-%d")
    raw_cal = daily_digest.pop("calendar", None) or build_rule_calendar(final_events, chinese_only=translate)
    upcoming_calendar = merge_structured_calendar(today_date, raw_cal)
    arch_dir_for_trends = (app_dir / "data" / "archive") if app_dir is not None else None
    risk_pulse = compute_risk_pulse_and_trends(final_events, market_ticker, hot_entities, arch_dir=arch_dir_for_trends)
    market_pulse = compute_market_pulse(market_ticker)

    raw_total = len(raw_articles)
    stats = coverage_stats(final_events, raw=raw_total, clean=len(clean_articles), candidates=len(events),
                           selected=selected, ads=ads_filtered, stale=stale_filtered)
    payload = {
        "title": cfg.get("title", "信号早报 · 全球多主题实时中文智能早报"),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "generated_ts": round(now, 1),
        "date": today_date,
        "archive_dates": [today_date],
        "feeds_ok": feeds_ok,
        "feeds_total": len(feeds),
        "feed_status": feed_status,
        "market_ticker": market_ticker,
        "market_pulse": market_pulse,
        "hot_entities": hot_entities,
        "dedup_ms": round(dedup_ms, 2),
        "translate_ms": round(translate_ms, 1),
        "translated_count": translated_count,
        "cache_hits": cache_hits,
        "llm_translated": llm_translated,
        "translate_engine": translate_engine,
        "originals_only": not translate,
        "daily_digest": daily_digest,
        "upcoming_calendar": upcoming_calendar,
        "risk_pulse": risk_pulse,
        "stats": stats,
        "events": final_events,
    }

    if translate:
        add_english_edition(payload, c_path.parent)
    prepare_comparisons(payload)

    if app_dir is not None:
        arch_dir = app_dir / "data" / "archive"
        existing_dates = sorted([f.stem for f in arch_dir.glob("????-??-??.json")], reverse=True) if arch_dir.exists() else []
        dates_preview = sorted(set([today_date] + existing_dates), reverse=True)[:7]
        payload["archive_dates"] = dates_preview
        audio_meta = generate_daily_audio_mp3(payload, app_dir)
        if audio_meta:
            payload.update(audio_meta)
        html_standalone = render_brief_html(payload, show_hub_nav=False, standalone_app=True)
        write_pwa_app_bundle(app_dir, payload, html_standalone, keep_days=7)
        try:
            from push_webhook import write_web_editions
        except ImportError:
            from .push_webhook import write_web_editions
        write_web_editions(app_dir, payload)

    out_html.write_text(render_brief_html(payload, show_hub_nav=show_hub_nav, standalone_app=False), encoding="utf-8")

    if out_md is not None:
        md_lines = [
            f"# {payload['title']} ({payload['generated_at']})",
            "",
            f"> 抓取 `{raw_total}` 篇 → 筛选后 `{len(clean_articles)}` 篇 → 刊出 `{stats['published_reports']}` 篇，合并展示 `{stats['duplicates_collapsed']}` 篇 → **`{len(final_events)}` 个事件（合并占刊出量 {stats['reduction_pct']:.1f}%，纯本地耗时 `{dedup_ms:.1f} ms`）**",
            "",
        ]
        for idx, ev in enumerate(final_events[:20], 1):
            hot = f" 🔥 {ev['unique_sources']} 家媒体" if ev["unique_sources"] >= 2 else ""
            ts_str = (
                f" ({datetime.fromtimestamp(ev['published_ts']).strftime('%m-%d %H:%M')})"
                if ev["published_ts"] > 0
                else ""
            )
            disp_t = ev["title_zh"] or ev["title"]
            disp_s = ev["snippet_zh"] or ev["snippet"]
            md_lines.append(f"{idx}. **[{ev['source']}] [{disp_t}]({ev['url']})**{ts_str}{hot}")
            if ev.get("impact_zh"):
                md_lines.append(f"   - 💡 {ev['impact_zh']}")
            if disp_s and disp_s != disp_t and disp_s != ev["title"]:
                md_lines.append(f"   - {disp_s[:180]}")
        out_md.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    return payload


def main() -> int:
    p = argparse.ArgumentParser(description="Daily Signal Brief — Zero-dep local RSS dedup & morning brief.")
    p.add_argument("--feeds", default=str(HERE / "feeds.json"), help="Path to feeds.json config")
    p.add_argument("-o", "--output", default=str(HERE / "brief_today.html"), help="Output HTML path")
    p.add_argument("--app-dir", help="Optional standalone PWA App output directory (with JSON, 7-day archive & RSS)")
    p.add_argument("--trans-cache", help="Optional incremental translation cache JSON path")
    p.add_argument("--feed-cache", help="Optional 24h per-feed fallback cache JSON path")
    p.add_argument("--markdown", help="Optional Markdown output path")
    p.add_argument("--no-seen", action="store_true", help="Do not read/update cross-day seen cache")
    p.add_argument("--no-translate", action="store_true", help="Skip automatic translation in both directions")
    p.add_argument("--hub-nav", action="store_true", help="Include Showcase Hub top navigation bar")
    p.add_argument("--open", action="store_true", help="Open generated brief in browser")
    args = p.parse_args()

    out_html = Path(args.output).resolve()
    out_md = Path(args.markdown).resolve() if args.markdown else None
    app_dir = Path(args.app_dir).resolve() if args.app_dir else None
    trans_cache = Path(args.trans_cache).resolve() if args.trans_cache else None
    feed_cache = Path(args.feed_cache).resolve() if args.feed_cache else None
    payload = run_brief(
        Path(args.feeds),
        out_html,
        out_md=out_md,
        use_seen=not args.no_seen,
        show_hub_nav=args.hub_nav,
        translate=not args.no_translate,
        app_dir=app_dir,
        trans_cache_path=trans_cache,
        feed_cache_path=feed_cache,
    )
    st = payload["stats"]
    print(
        f"[Daily Signal Brief] {payload['feeds_ok']}/{payload['feeds_total']} feeds | "
        f"{st['raw_fetched']} raw -> {st['published_reports']} published -> {st['unique_events']} events "
        f"(-{st['reduction_pct']:.1f}%, {st['multi_source_events']} multi-source hot stories, "
        f"ads={st['ads_filtered']}, dedup={payload['dedup_ms']:.1f} ms, "
        f"translated={payload['translated_count']} (cache={payload['cache_hits']}, llm={payload['llm_translated']}) "
        f"via {payload.get('translate_engine')} in {payload['translate_ms']:.0f} ms)"
    )
    print(f"HTML Brief: {out_html}")
    if app_dir:
        print(f"PWA App   : {app_dir}")
    if out_md:
        print(f"Markdown  : {out_md}")
    if args.open:
        webbrowser.open(out_html.as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
