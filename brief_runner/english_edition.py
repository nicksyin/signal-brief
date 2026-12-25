"""Enrich the English edition at build time. Never replace the original report."""

from __future__ import annotations

import concurrent.futures
from decimal import Decimal
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from zipfile import ZipFile

if __package__:
    from .translation_guard import facts_preserved, reviewed_english
    from .en_labels import english_source, ENTITIES, SOURCES
else:
    from translation_guard import facts_preserved, reviewed_english
    from en_labels import english_source, ENTITIES, SOURCES


_CHINESE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
_MODEL = "translate-zh_en-1_9"
_SHA256 = "62e7af5a3a48b530e47b7b3e5c78c2de79073ecd815750d2bf3ab35b4a67da2d"
_FILES = ("model/model.bin", "model/config.json", "model/shared_vocabulary.json", "sentencepiece.model")
_CACHE_VERSION = "argos-zh-en-1.9-3"
_GEMINI_CACHE_VERSION = "gemini-zh-en-v1"
# Protect recurring proper names and distinguish ambiguous Chinese time phrases.
_NAMES = {
    "贾跃亭": "Jia Yueting", "法拉第未来": "Faraday Future", "台积电": "TSMC", "英伟达": "NVIDIA", "辉达": "NVIDIA", "英特尔": "Intel",
    "马斯克": "Elon Musk", "黄仁勋": "Jensen Huang", "快手": "Kuaishou", "小米集团": "Xiaomi",
    "比亚迪": "BYD", "赛诺菲": "Sanofi", "百奥赛图": "Biocytogen", "理想汽车": "Li Auto",
    "科创板": "STAR Market", "特斯拉": "Tesla", "台股": "台湾股市", "港股": "香港股市",
    "高市早苗": "Sanae Takaichi", "华为": "Huawei", "多智能体": "multi-agent",
    "甲骨文": "Oracle", "电话会": "earnings call", "业绩会": "earnings call", "法说会": "earnings call",
    "豆包手机": "Doubao phone", "豆包": "Doubao", "智能体": "AI agent", "夜盘": "overnight trading",
    "限售股": "restricted shares", "解禁": "lock-up expiry", "宁德时代": "CATL", "贵州茅台": "Kweichow Moutai",
    "拼多多": "PDD Holdings", "阿里巴巴": "Alibaba", "腾讯": "Tencent", "中芯国际": "SMIC", "美团": "Meituan",
    "比特币内核": "Bitcoin Core", "比特幣內核": "Bitcoin Core", "后量子": "post-quantum",
    "算力": "AI compute", "大模型": "foundation model", "喊卡": "halted", "智驾": "autonomous driving",
}
_NAME_PATTERN = re.compile("|".join(map(re.escape, sorted(_NAMES, key=len, reverse=True))))


# Human-reviewed corrections apply only to the exact source headline.
_REVIEWED = {
    "贾跃亭放弃造车、转战机器人！法拉第未来宣布业务大转向，12年已烧掉40亿美元":
        "Jia Yueting’s Faraday Future shifts from cars to robotics after spending $4 billion in 12 years",
    "贾跃亭造车 12 年仅交付约 20 辆，法拉第未来官宣退出整车制造业务":
        "Faraday Future announces exit from car manufacturing after delivering about 20 cars in 12 years",
    "贾跃亭宣布放弃整车制造业务：12年花费近40亿美元，转向具身机器人":
        "Jia Yueting announces shift from car manufacturing to embodied robotics after spending nearly $4 billion in 12 years",
    "贾跃亭解释为何放弃造车：AI 递归时代让传统巨头、公司失去竞争优势，未来三年 95% 车企可能都会消失":
        "Jia Yueting explains why he gave up making cars and predicts 95% of automakers could disappear within three years as AI erodes their advantage",
    "DeepSeek冲刺科创板 估值目标2500亿美元":
        "DeepSeek targets a $250 billion valuation as it seeks a STAR Market listing",
    "详讯2：高市启程赴美出席G20峰会 与特朗普对话受关注":
        "Takaichi heads to the US for the G20 summit as attention turns to talks with Trump",
    "SOL财库公司Forward董事长Kyle Samani半个月向FalconX及Wintermute转入115.9万枚SOL":
        "Forward chairman Kyle Samani transferred 1,159,000 SOL to FalconX and Wintermute in 15 days",
    "科技爱好者周刊（第 422 期）：Anthropic 员工如何看待 AI":
        "Tech Weekly, issue 422: How Anthropic employees view AI",
    "台股早盘涨逾800点 台积电涨65元":
        "Taiwan stocks gain more than 800 points in early trading, TSMC rises NT$65",
}


def _expand_quantity(match):
    factors = {"万": 10000, "亿": 100000000, "万亿": 1000000000000}
    value = Decimal(match[1]) * factors[match[2]]
    return f"{int(value):,}" if value == int(value) else format(value, ",f")


def _fmt_decimal(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _expand_currency(match):
    value = Decimal(match[1])
    unit = match[2]
    symbol = "HK$" if match[3] == "港元" else "$"
    if unit == "万亿":
        return f" {symbol}{_fmt_decimal(value)} trillion "
    if unit == "亿":
        if value >= 10:
            return f" {symbol}{_fmt_decimal(value / Decimal(10))} billion "
        return f" {symbol}{_fmt_decimal(value * Decimal(100))} million "
    # 万 (ten-thousand)
    if value >= 100:
        return f" {symbol}{_fmt_decimal(value / Decimal(100))} million "
    return f" {symbol}{int(value * 10000):,} "


def _prepare(text):
    text = re.sub(r"(?:转战|转型|转向)(?:具身)?机器人(?=[！。，、；。!?]|$)",
                  lambda m: "将业务重心转向" + ("具身" if "具身" in m[0] else "") + "机器人行业", text)
    text = text.replace("法拉第未来（Faraday Future Intelligent Electric Inc.）", "Faraday Future Intelligent Electric Inc.")
    text = text.replace("退出造车", "停止汽车生产").replace("整车业务", "汽车制造业务")
    text = re.sub(r"^详讯\d*[：:]", "", text)
    text = re.sub(r"^高市(?=启程|首相|赴美|将与|会晤)", "高市早苗", text)
    text = re.sub(r"(?<![一二三四五六七八九十两0-9])半个月", "十五天", text)
    # Preserve Chinese currency scales (亿/万亿) so 2320亿美元 never degrades to $23.2 billion.
    text = re.sub(r"(?<![.,\d])(\d{1,12}(?:\.\d+)?)\s*(万亿|亿|万)\s*(美元|港元)", _expand_currency, text)
    # Convert explicit token/share counts before translation to protect decimal scale.
    text = re.sub(r"(?<![.,\d])(\d{1,12}(?:\.\d+)?)\s*(万亿|亿|万)(?=枚|股|辆|台|件|人|份)", _expand_quantity, text)
    text = re.sub(r"冲刺科创板", "计划在科创板上市", text)
    return re.sub(r"\s+", " ", _NAME_PATTERN.sub(lambda m: " " + _NAMES[m[0]] + " ", text)).strip()


def model_path(root: Path) -> Path:
    directory = root / _MODEL
    if all((directory / f).is_file() for f in _FILES):
        return directory
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temp:
        archive = Path(temp) / "model.zip"
        subprocess.run(["curl", "-fsSL", "--retry", "2", "--max-time", "120",
                        "-o", str(archive), f"https://argos-net.com/v1/{_MODEL}.argosmodel"], check=True)
        install_model(archive, directory)
    return directory


def install_model(archive: Path, directory: Path) -> None:
    if hashlib.sha256(archive.read_bytes()).hexdigest() != _SHA256:
        raise ValueError("Unexpected Chinese to English model checksum")
    with ZipFile(archive) as model:
        for filename in _FILES:
            dst = directory / filename
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(model.read(f"{_MODEL}/{filename}"))


def _sentences(text: str):
    # Split long Chinese summaries at sentence boundaries, not in the middle of numbers.
    for sentence in re.split(r"(?<=[。！？；])", text):
        sentence = sentence.strip()
        while len(sentence) > 110:
            cut = max(sentence.rfind(mark, 0, 110) for mark in "，、： ")
            cut = cut + 1 if cut >= 48 else 110
            yield sentence[:cut]
            sentence = sentence[cut:].strip()
        if sentence:
            yield sentence


def translate_local(texts: list[str], root: Path) -> list[str]:
    import ctranslate2
    import sentencepiece

    model = model_path(root)
    tokenizer = sentencepiece.SentencePieceProcessor(model_file=str(model / "sentencepiece.model"))
    engine = ctranslate2.Translator(str(model / "model"), device="cpu", compute_type="int8",
                                   inter_threads=4, intra_threads=1)
    pieces = [(i, segment) for i, text in enumerate(texts) for segment in _sentences(text)]
    batches = [tokenizer.encode(_prepare(segment), out_type=str) for _, segment in pieces]
    answers = engine.translate_batch(batches, beam_size=2, max_batch_size=32, max_decoding_length=192)
    translated = [[] for _ in texts]
    for (i, part), answer in zip(pieces, answers):
        result = "".join(answer.hypotheses[0]).replace("▁", " ").strip()
        if _CHINESE.search(result) or not result:
            # An alternative beam can resolve untranslated tokens on mixed-script headlines.
            retry = engine.translate_batch([tokenizer.encode(part, out_type=str)], beam_size=4)[0]
            result = "".join(retry.hypotheses[0]).replace("▁", " ").strip()
        if "Faraday Future Intelligent Electric Inc." in part:
            result = result.replace("Faraday Future Industrial Electric Inc.", "Faraday Future Intelligent Electric Inc.")
        if "贾跃亭" in part:
            result = result.replace("Jia Yuering", "Jia Yueting")
        translated[i].append(result)
    return [" ".join(strings).strip() for strings in translated]


def _anchors(text: str) -> set[str]:
    # Generic topical terms alone do not identify a story.
    words = re.findall(r"[a-z][a-z0-9-]{1,}", text.lower())
    return {w.rstrip("s") for w in words} - {
        "ai", "llm", "the", "and", "for", "to", "it", "in", "on", "of", "new",
        "an", "by", "or", "is", "from", "more", "with", "ha", "after", "about",
        "will", "agent", "model", "tech", "report", "market", "stock", "than",
    }


def _confirmed_english(ev: dict) -> dict | None:
    """Use only an original, linked English article with corroborating headline cues."""
    title = ev.get("title") or ""
    if not _CHINESE.search(title):
        return None
    anchors = _anchors(title)
    for other in ev.get("others") or []:
        headline = other.get("title", "")
        if not (headline and other.get("url") and re.search("[a-zA-Z]{3}", headline)):
            continue
        if _CHINESE.search(headline):
            continue
        translated = other.get("title_zh") or ""
        # Require two independent names, or substantial overlap with the reverse translation.
        shared = anchors & _anchors(headline)
        def grams(s):
            return {s[i:i+2] for i in range(len(s)-1) if _CHINESE.fullmatch(s[i]) and _CHINESE.fullmatch(s[i+1])}
        left, right = grams(title), grams(translated)
        overlap = len(left & right)
        if len(shared) >= 2 or (overlap >= (2 if shared else 4)
                                and overlap >= 0.32 * min(len(left), len(right))):
            return other
    return None


def _usable(text: str) -> bool:
    return bool(text and re.search(r"[a-zA-Z]", text) and not _CHINESE.search(text))


def _usable_translation(original: str, value: str) -> bool:
    return _usable(value) and facts_preserved(original, value)


def _translate_cached(texts: list[str], cache_file: Path, translate) -> tuple[dict, int]:
    # Refresh only affected cached stories when editorial vocabulary changes.
    def cache_key(text):
        prepared = _prepare(text)
        identity = text if prepared == text else text + "\0" + prepared
        return hashlib.sha256((_CACHE_VERSION + identity).encode()).hexdigest()

    keys = {t: cache_key(t) for t in texts}
    try:
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    output = {text: cache[key] for text, key in keys.items()
              if isinstance(cache.get(key), str) and _usable_translation(text, cache[key])}
    hits = len(output)
    missing = [text for text in keys if text not in output]
    if missing:
        for t in missing:
            cache.pop(keys[t], None)
        try:
            values = translate(missing)
        except Exception as exc:
            print(f"[english] Local translation unavailable ({type(exc).__name__}). Keeping originals and cache.")
            return output, hits
        for text, value in zip(missing, values):
            if _usable_translation(text, value):
                output[text] = value
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            # Keep only this edition plus a bounded tail from previous runs.
            kept = dict(list(cache.items())[-12000:])
            kept.update({keys[text]: value for text, value in output.items()})
            with tempfile.NamedTemporaryFile("w", dir=cache_file.parent, encoding="utf-8", delete=False) as file:
                json.dump(kept, file, ensure_ascii=False)
            os.replace(file.name, cache_file)
        except OSError as exc:
            print(f"[english] Cache unavailable ({type(exc).__name__})")
    return output, hits


def _translate_gemini_batch_zh_en(
    batch: list[tuple[str, str]],
    api_key: str,
    base_url: str,
    model: str,
    timeout: int = 60,
) -> dict[str, str]:
    """Translate a batch of Chinese finance/tech items into natural FT/Bloomberg-style English JSON."""
    sys_prompt = (
        "You are a senior English financial and technology news editor (Financial Times / Bloomberg style).\n"
        "Translate each Chinese news headline, summary, impact note, or briefing into crisp, accurate, idiomatic English.\n"
        "Strict rules:\n"
        "1. Preserve exact proper nouns and product names (英伟达/辉达 -> NVIDIA, 台积电 -> TSMC, 甲骨文 -> Oracle, "
        "豆包 -> Doubao, 宁德时代 -> CATL, 贵州茅台 -> Kweichow Moutai, OpenAI, Skydive, Gemini, iOS, Siri).\n"
        "2. Convert Chinese numeric scales accurately (1万=10,000, 1亿=100 million, 10亿=1 billion, 1万亿=1 trillion; "
        "e.g. 2320亿美元 -> $232 billion, 244亿美元 -> $24.4 billion).\n"
        "3. Use accurate financial English (电话会/业绩会 -> earnings call, 基建博弈 -> infrastructure race, "
        "唱空者 -> bears/skeptics, 账期 -> payment terms, 喊卡 -> halted).\n"
        "4. Output zero Chinese characters. Return ONLY valid JSON: {\"items\": [{\"id\": \"0\", \"en\": \"...\"}]}."
    )
    payload = {"items": [{"id": iid, "zh": txt} for iid, txt in batch]}
    req_obj: dict = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
    }
    if "flash-lite" not in model.lower():
        req_obj["reasoning_effort"] = "low"
    req_body = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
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
            content = (body["choices"][0]["message"]["content"] or "").strip()
            if content.startswith("```"):
                content = re.sub(r"^```(?:json)?\s*", "", content)
                content = re.sub(r"\s*```$", "", content)
            parsed = json.loads(content)
            out: dict[str, str] = {}
            for item in parsed.get("items") or []:
                iid = str(item.get("id", ""))
                en = str(item.get("en", "")).strip()
                if iid and _usable(en):
                    out[iid] = en
            return out
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503) and attempt == 0:
                time.sleep(4.0)
                continue
            print(f"[english-gemini] batch failed: HTTP {exc.code}")
            return {}
        except Exception as exc:
            print(f"[english-gemini] batch failed: {type(exc).__name__}")
            return {}
    return {}


def _translate_cached_gemini(
    texts: list[str],
    cache_file: Path,
    api_key: str,
    base_url: str,
    model: str,
) -> tuple[dict[str, str], int]:
    """Incrementally translate high-priority Chinese texts with free Gemini, caching under a separate key prefix."""
    unique_texts = list(dict.fromkeys(texts))
    if not unique_texts:
        return {}, 0
    keys = {t: hashlib.sha256((_GEMINI_CACHE_VERSION + "\0" + t).encode("utf-8")).hexdigest() for t in unique_texts}
    try:
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}

    output = {t: cache[k] for t, k in keys.items() if isinstance(cache.get(k), str) and _usable_translation(t, cache[k])}
    hits = len(output)
    missing = [t for t in unique_texts if t not in output]
    if missing:
        for t in missing:
            cache.pop(keys[t], None)
        batches = [
            [(str(i), txt) for i, txt in enumerate(missing[start : start + 20])]
            for start in range(0, len(missing), 20)
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            futs = [
                (batch, ex.submit(_translate_gemini_batch_zh_en, batch, api_key, base_url, model))
                for batch in batches
            ]
            for batch, fut in futs:
                res = fut.result()
                for iid, orig_txt in batch:
                    en = res.get(iid, "")
                    if _usable_translation(orig_txt, en):
                        output[orig_txt] = en
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            kept = dict(list(cache.items())[-14000:])
            kept.update({keys[t]: v for t, v in output.items()})
            with tempfile.NamedTemporaryFile("w", dir=cache_file.parent, encoding="utf-8", delete=False) as file:
                json.dump(kept, file, ensure_ascii=False)
            os.replace(file.name, cache_file)
        except OSError as exc:
            print(f"[english-gemini] Cache unavailable ({type(exc).__name__})")
    return output, hits


def add_english_edition(payload: dict, cache_dir: Path, translate=None) -> dict:
    """Preserve IDs, scores, original attribution and the complete list of sources."""
    events = payload.get("events") or []
    payload["en_labels"] = {"sources": SOURCES, "entities": ENTITIES}
    tasks = []
    priority_texts: list[str] = []
    def schedule(obj, field, text, *, priority: bool = False):
        text = (text or "").strip()
        if not text:
            return
        if _CHINESE.search(text):
            tasks.append((obj, field, text))
            if priority:
                priority_texts.append(text)
        elif _usable(text):
            obj[field] = text

    for idx, ev in enumerate(events):
        is_top = idx < 45 or ev.get("count", 1) >= 3
        for r_idx, report in enumerate([ev, *(ev.get("others") or [])]):
            report["source_en"] = english_source(report.get("source", ""), report.get("url", ""))
            # Secondary snippets are citation evidence, never a new translation job.
            for field in (("title", "snippet") if r_idx == 0 else ("title",)):
                value = report.get(field, "")
                approved = (_REVIEWED.get(value) or reviewed_english(value or "")) if field == "title" else None
                if approved:
                    report["title_en"] = approved
                elif _CHINESE.search(value or ""):
                    report.pop(field + "_en", None)
                    schedule(report, field + "_en", value, priority=(is_top and r_idx == 0))
        ev.pop("angles_en", None)
        ev.pop("angles_zh", None)
        ev.pop("impact_en", None)
        schedule(ev, "impact_en", ev.get("impact_zh"), priority=(idx < 30))
        if ev.get("bullets_zh"):
            ev["bullets_en"] = [""] * len(ev["bullets_zh"])
            for i, bullet in enumerate(ev["bullets_zh"]):
                schedule(ev["bullets_en"], i, bullet, priority=(idx < 15))
    for row in payload.get("upcoming_calendar") or []:
        for key in ("title", "impact"):
            schedule(row, key + "_en", row.get(key), priority=True)
    digest = payload.get("daily_digest") or {}
    # Both live and cached editorials can reuse the same translated text.
    # Rule-based digests are composed from localized story links in the reader.
    if digest.get("source") in ("deepseek", "deepseek-cached", "gemini", "gemini-cached"):
        for key in ("headline", "summary"):
            schedule(digest, key + "_en", digest.get(key), priority=True)
        digest["channels_en"] = {}
        for channel, copy in (digest.get("channels") or {}).items():
            schedule(digest["channels_en"], channel, copy, priority=True)

    cache_file = cache_dir / "daily_brief_en_cache.json"
    output: dict[str, str] = {}
    hits = 0
    llm_en_fields = 0
    llm_en_hits = 0
    gem_key = os.environ.get("GEMINI_API_KEY", "").strip() if translate is None else ""
    if gem_key and priority_texts:
        gem_base = os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").strip() or "https://generativelanguage.googleapis.com/v1beta/openai"
        gem_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
        gem_out, gem_hits = _translate_cached_gemini(priority_texts, cache_file, gem_key, gem_base, gem_model)
        output.update(gem_out)
        llm_en_hits = gem_hits
        llm_en_fields = max(0, len(gem_out) - gem_hits)
        hits += gem_hits

    remaining_texts = [text for _, _, text in tasks if text not in output]
    if remaining_texts:
        local_out, local_hits = _translate_cached(
            remaining_texts,
            cache_file,
            translate or (lambda items: translate_local(items, cache_dir / "daily_brief_nmt")),
        )
        output.update(local_out)
        hits += local_hits

    for obj, key, text in tasks:
        if text in output:
            obj[key] = output[text]

    stats = {"translated_fields": len(output) - hits, "cache_hits": hits,
             "english_reports": 0, "missing_headlines": 0}
    if gem_key:
        stats["llm_en_fields"] = llm_en_fields
        stats["llm_en_cache_hits"] = llm_en_hits
    for ev in events:
        ev.pop("preferred_en", None)
        preferred = _confirmed_english(ev)
        if preferred:
            # Keep title_en as the translation of this publisher's own story for the timeline.
            ev["preferred_en"] = {k: preferred[k] for k in ("title", "source", "source_en", "url", "snippet")
                                  if preferred.get(k)}
            stats["english_reports"] += 1
        if not (preferred or _usable(ev.get("title", "")) or ev.get("title_en")):
            stats["missing_headlines"] += 1
    payload["english_edition"] = stats
    print("[english]", stats)
    return stats
