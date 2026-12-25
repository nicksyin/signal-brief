#!/usr/bin/env python3
"""Zero-dep Multi-Channel Distribution Pusher: Telegram Channel (Text + MP3 Audio + Breaking Alerts),
Feishu (飞书) & WeCom (企业微信).

Environment variables (all optional; unconfigured channels gracefully skip):
  - TELEGRAM_BOT_TOKEN   : Bot token from @BotFather
  - TELEGRAM_CHAT_ID     : Target channel/group ID (e.g. @signal_brief_cn or -100xxxxxxxxxx)
  - FEISHU_WEBHOOK_URL   : Feishu custom bot webhook
  - WECOM_WEBHOOK_URL    : WeCom custom bot webhook
  - SITE_BASE_URL        : Canonical site base URL (default: https://signal-brief-e8i.pages.dev)
"""

from __future__ import annotations

import argparse
import html
import json
import os
import time
import urllib.request
import uuid
from pathlib import Path

DEFAULT_SITE_URL = "https://signal-brief-e8i.pages.dev"


def _site_base() -> str:
    return (os.environ.get("SITE_BASE_URL", "") or DEFAULT_SITE_URL).strip().rstrip("/") or DEFAULT_SITE_URL


def _esc(val: object) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def _post_json(url: str, body: dict, timeout: int = 15, extra_headers: dict[str, str] | None = None) -> tuple[bool, str]:
    headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "DailySignalBrief/2.0"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300, resp.read().decode("utf-8", errors="ignore")[:240]
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _post_multipart(url: str, fields: dict[str, str], file_field: str, file_path: Path, mime: str, timeout: int = 45) -> tuple[bool, str]:
    boundary = f"----SignalBrief{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    file_bytes = file_path.read_bytes()
    chunks.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300, resp.read().decode("utf-8", errors="ignore")[:240]
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


# ---- Feishu & WeCom Markdown Morning Brief ----

def build_digest_lines(payload: dict, top_n: int = 8) -> tuple[str, list[str]]:
    site = _site_base()
    gen = payload.get("generated_at", "")
    date_str = payload.get("date", "")
    dig = payload.get("daily_digest") or {}
    headline = dig.get("headline") or "今日全球高信号热点早报"
    summary = dig.get("summary") or ""

    lines = []
    if summary:
        lines.append(f"🧠 **60 秒全局总览**：{summary}\n")
    lines.append("📌 **今日重点热点**")
    for idx, ev in enumerate(payload.get("events", [])[:top_n], 1):
        title = ev.get("title_zh") or ev.get("title", "")
        src = ev.get("source", "")
        hot = f" 🔥{ev['count']}篇" if ev.get("unique_sources", 1) >= 2 else ""
        imp = ev.get("impact_zh") or ""
        lines.append(f"{idx}. [{title}]({ev.get('url', site)})（{src}{hot}）")
        if imp:
            lines.append(f"   > 💡 {imp}")

    cal = (payload.get("upcoming_calendar") or [])[:3]
    if cal:
        lines.append("\n📅 **近期重磅催化**")
        for c in cal:
            lines.append(f"- 【{c.get('date', '近期')} · {c.get('tag', '焦点')}】{c.get('title', '')}")

    lines.append(f"\n👉 [打开完整双语交互早报]({site}/) ｜ [📚 今日静态日刊]({site}/daily/{date_str}.html)")
    return f"⚡ 信号早报 · {gen} | {headline}", lines


def push_feishu(url: str, title: str, lines: list[str]) -> tuple[bool, str]:
    card = {
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
            "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
        },
    }
    return _post_json(url, card)


def push_wecom(url: str, title: str, lines: list[str]) -> tuple[bool, str]:
    body = {"msgtype": "markdown", "markdown": {"content": f"### {title}\n\n" + "\n".join(lines)}}
    return _post_json(url, body)


# ---- Telegram Channel Morning Digest, MP3 Audio & Breaking Multi-Source Alerts ----

def build_telegram_morning_html(payload: dict, top_n: int = 8) -> tuple[str, dict]:
    site = _site_base()
    gen = payload.get("generated_at", "")
    date_str = payload.get("date", "")
    dig = payload.get("daily_digest") or {}
    headline = dig.get("headline") or "今日全球高信号热点早报"
    summary = dig.get("summary") or ""
    mkt = (payload.get("market_ticker") or [])[:4]

    parts = [
        f"⚡ <b>信号早报 · {_esc(date_str or gen)}</b>",
        f"<b>{_esc(headline)}</b>",
    ]
    if mkt:
        mkt_str = " ｜ ".join(
            f"{_esc(m.get('label'))} {'▲' if float(m.get('pct', 0)) >= 0 else '▼'}{abs(float(m.get('pct', 0))):.2f}%"
            for m in mkt
        )
        parts.append(f"<code>{mkt_str}</code>")
    if summary:
        parts.append(f"\n🧠 <b>AI 主编 60 秒总览</b>\n{_esc(summary)}")

    parts.append("\n🔥 <b>今日高信号必读</b>")
    for idx, ev in enumerate((payload.get("events") or [])[:top_n], 1):
        title = (ev.get("title_zh") or ev.get("title") or "").strip()
        src = ev.get("source", "")
        hot = f" 🔥{ev['count']}篇" if int(ev.get("unique_sources", 1) or 1) >= 2 else ""
        url = ev.get("url") or site
        line = f'{idx}. <a href="{_esc(url)}">{_esc(title)}</a> <i>（{_esc(src)}{_esc(hot)}）</i>'
        imp = (ev.get("impact_zh") or "").strip()
        if imp:
            line += f"\n   💡 {_esc(imp)}"
        parts.append(line)

    cal = (payload.get("upcoming_calendar") or [])[:3]
    if cal:
        parts.append("\n📅 <b>近期重磅催化日程</b>")
        for c in cal:
            parts.append(f"• <b>[{_esc(c.get('date', '近期'))} · {_esc(c.get('tag', '焦点'))}]</b> {_esc(c.get('title', ''))}")

    if "feeds_ok" in payload:
        parts.append(f"\n📡 本期信源 {int(payload['feeds_ok'])} 个")
    text = "\n".join(parts)[:3950]

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "⚡ 打开信号早报交互版", "url": f"{site}/"},
                {"text": "📚 今日静态日刊", "url": f"{site}/daily/{date_str}.html" if date_str else f"{site}/daily/"},
            ],
        ]
    }
    return text, keyboard


def build_telegram_breaking_html(ev: dict) -> tuple[str, dict]:
    site = _site_base()
    title = (ev.get("title_zh") or ev.get("title") or "").strip()
    src = ev.get("source", "")
    cnt = int(ev.get("count", 1) or 1)
    uniq = int(ev.get("unique_sources", 1) or 1)
    imp = (ev.get("impact_zh") or "").strip()
    ang = (ev.get("angles_zh") or "").strip()
    url = ev.get("url") or site

    parts = [
        f"🚨 <b>突发多源共振 · 🔥 {cnt} 篇 / {uniq} 家媒体</b>",
        f'<b><a href="{_esc(url)}">{_esc(title)}</a></b>',
        f"<i>代表来源：{_esc(src)} · 推荐分 {float(ev.get('signal_score', 0)):.1f}</i>",
    ]
    if imp:
        parts.append(f"\n💡 <b>核心影响：</b>{_esc(imp)}")
    if ang:
        parts.append(f"⚖️ <b>多源视角：</b>{_esc(ang)}")

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "📖 阅读早报", "url": f"{site}/"},
                {"text": "↗ 阅读原文", "url": url},
            ]
        ]
    }
    return "\n".join(parts)[:3800], keyboard


def push_telegram_message(token: str, chat_id: str, html_text: str, reply_markup: dict | None = None) -> tuple[bool, str]:
    api = f"https://api.telegram.org/bot{token}/sendMessage"
    body: dict = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        body["reply_markup"] = reply_markup
    return _post_json(api, body)


def push_telegram_audio(token: str, chat_id: str, audio_path: Path, payload: dict) -> tuple[bool, str]:
    date_str = payload.get("date", "")
    if payload.get("audio_date", date_str) != date_str:
        return False, "today's audio edition is not available"
    if not audio_path.exists() or audio_path.stat().st_size < 4096:
        return False, "audio file missing or empty"
    dig = payload.get("daily_digest") or {}
    hl = (dig.get("headline") or "今日全球高信号语音早报").strip()
    title = payload.get("audio_title") or f"信号早报 {date_str} · {hl[:40]}"
    api = f"https://api.telegram.org/bot{token}/sendAudio"
    fields = {
        "chat_id": chat_id,
        "title": title,
        "performer": "信号早报 AI 主播",
        "caption": f"🎧 {_esc(title)}",
        "parse_mode": "HTML",
    }
    return _post_multipart(api, fields, "audio", audio_path, "audio/mpeg")


def select_breaking_events(payload: dict, state_path: Path, max_per_run: int = 2) -> tuple[list[dict], dict[str, float]]:
    now = time.time()
    pushed: dict[str, float] = {}
    if state_path.exists():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                pushed = {str(k): float(v) for k, v in raw.items() if now - float(v) < 72 * 3600}
        except Exception:
            pushed = {}

    picks: list[dict] = []
    for ev in payload.get("events") or []:
        eid = str(ev.get("id") or "")
        if not eid or eid in pushed:
            continue
        pub_ts = float(ev.get("published_ts") or 0)
        if pub_ts > 0 and (now - pub_ts) > 4 * 3600:
            continue
        uniq = int(ev.get("unique_sources", 1) or 1)
        sig = float(ev.get("signal_score", 0) or 0)
        if uniq >= 4 or (uniq >= 3 and sig >= 8.5):
            picks.append(ev)
            if len(picks) >= max_per_run:
                break
    return picks, pushed


# ---- Resend Morning / Evening HTML Email Digest (Whitelist) ----

_EMAIL_TOPIC_LABELS = {
    "finance": "金融宏观",
    "ai_tech": "AI科技",
    "world": "全球要闻",
    "science": "科学医药",
    "crypto": "Web3加密",
    "ev_auto": "新能源智驾",
    "dev_sec": "开发安全",
    "startup": "创投出海",
    "gadgets": "数码效率",
    "gaming": "游戏影音",
    "health": "健康长寿",
}


def parse_recipients(raw: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for part in str(raw or "").replace("\n", ",").replace(";", ",").split(","):
        addr = part.strip()
        low = addr.lower()
        if addr and "@" in addr and "." in addr.split("@", 1)[-1] and low not in seen:
            seen.add(low)
            out.append(addr)
    return out


def resolve_email_edition(edition: str = "auto", now_hour: int | None = None) -> str:
    ed = (edition or "auto").strip().lower()
    if ed in ("morning", "evening"):
        return ed
    hour = int(time.strftime("%H")) if now_hour is None else int(now_hour)
    return "morning" if 5 <= hour < 14 else "evening"


def render_email_digest(payload: dict, edition: str = "morning", top_n: int = 8, *, web_mode: bool = False, slug: str = "") -> tuple[str, str]:
    base = _site_base()
    date_str = str(payload.get("date") or time.strftime("%Y-%m-%d"))
    gen = str(payload.get("generated_at") or date_str)
    dig = payload.get("daily_digest") or {}
    headline = str(dig.get("headline") or "全球高信号市场与科技要点").strip()
    summary = str(dig.get("summary") or "").strip()

    is_evening = edition == "evening"
    icon = "🌙" if is_evening else "☀️"
    ed_name = "信号晚报" if is_evening else "信号早报"
    ed_sub = "美股盘前前瞻" if is_evening else "美股盘后复盘"
    subject = f"{icon} {ed_name} · {date_str}（{ed_sub}）| {headline}"

    eff_slug = slug or f"{date_str}-{edition}"
    home_href = "../index.html" if web_mode else f"{base}/"
    poster_href = f"../index.html?poster={eff_slug}" if web_mode else f"{base}/?poster={eff_slug}"
    editions_href = "./index.html" if web_mode else f"{base}/editions/"
    daily_url = f"../daily/{date_str}" if web_mode else f"{base}/daily/{date_str}"
    podcast_url = "../data/daily_brief.mp3" if web_mode else f"{base}/data/daily_brief.mp3"
    top_nav = (
        '<tr><td style="padding:0 0 12px;font-size:13px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">'
        f'<div><a href="{_esc(home_href)}" style="color:#0284c7;font-weight:700;text-decoration:none;">← 返回实时主站</a>'
        f'<span style="color:#94a3b8;margin:0 8px;">|</span>'
        f'<a href="{_esc(editions_href)}" style="color:#334155;font-weight:700;text-decoration:none;">📚 全部早晚报归档</a></div>'
        f'<a href="{_esc(poster_href)}" style="display:inline-block;background:#0284c7;color:#fff;font-weight:700;font-size:12.5px;padding:6px 12px;border-radius:8px;text-decoration:none;">🖼 生成长图海报</a>'
        "</td></tr>"
        if web_mode
        else ""
    )

    mkt = (payload.get("market_ticker") or [])[:4]
    mkt_cells = ""
    if mkt:
        tds = []
        for m in mkt:
            pct = float(m.get("pct") or 0)
            up = pct >= 0
            col = "#15803d" if up else "#dc2626"
            arrow = "▲" if up else "▼"
            tds.append(
                f'<td style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:10px 8px;text-align:center;">'
                f'<div style="font-size:11px;color:#64748b;font-weight:700;">{_esc(m.get("label"))}</div>'
                f'<div style="font-size:14px;color:{col};font-weight:800;margin-top:3px;">{arrow}{abs(pct):.2f}%</div>'
                f"</td>"
            )
        mkt_cells = (
            '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
            'style="margin:0 0 18px;border-collapse:separate;border-spacing:6px 0;">'
            f'<tr>{"".join(tds)}</tr></table>'
        )

    cards = []
    events = (payload.get("events") or [])[:top_n]
    for idx, ev in enumerate(events, 1):
        title = (ev.get("title_zh") or ev.get("title") or "").strip()
        cat = _EMAIL_TOPIC_LABELS.get(str(ev.get("category") or ""), str(ev.get("category") or "焦点"))
        src = str(ev.get("source") or "")
        cnt = int(ev.get("count") or 1)
        hot = f" · 🔥 {cnt}篇共振" if cnt >= 2 else ""
        imp = str(ev.get("impact_zh") or "").strip()
        imp_html = (
            f'<div style="margin:8px 0 0;padding:8px 10px;background:#f0f9ff;border-left:3px solid #0284c7;'
            f'border-radius:6px;font-size:13px;color:#0f172a;line-height:1.55;"><strong>💡 核心影响：</strong>{_esc(imp)}</div>'
            if imp
            else ""
        )
        cards.append(
            '<div style="padding:14px 16px;margin-bottom:12px;background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;">'
            '<div style="font-size:11.5px;color:#64748b;margin-bottom:5px;">'
            f'<span style="display:inline-block;background:#e0f2fe;color:#0369a1;padding:1px 7px;border-radius:99px;font-weight:700;">{_esc(cat)}</span>'
            f'<span style="margin-left:6px;font-weight:700;color:#334155;">{_esc(src)}</span>'
            f"<span>{_esc(hot)}</span></div>"
            '<div style="font-size:16px;font-weight:800;line-height:1.45;margin:0;">'
            f'<a href="{_esc(ev.get("url") or base)}" style="color:#0f172a;text-decoration:none;">{idx}. {_esc(title)} ↗</a></div>'
            f"{imp_html}</div>"
        )

    cal = (payload.get("upcoming_calendar") or [])[:4]
    cal_html = ""
    if cal:
        rows = []
        for c in cal:
            c_imp = str(c.get("impact") or "").strip()
            c_imp_html = f'<div style="font-size:12px;color:#64748b;margin-top:2px;">{_esc(c_imp)}</div>' if c_imp else ""
            rows.append(
                '<div style="padding:6px 0;border-top:1px dashed #e2e8f0;font-size:13px;line-height:1.5;">'
                f'<span style="display:inline-block;background:#fef3c7;color:#b45309;font-weight:800;font-size:11px;padding:1px 6px;border-radius:4px;margin-right:6px;">{_esc(c.get("date") or "近期")}</span>'
                f'<strong style="color:#0f172a;">[{_esc(c.get("tag") or "宏观")}] {_esc(c.get("title") or "")}</strong>'
                f"{c_imp_html}</div>"
            )
        cal_html = (
            '<div style="margin:18px 0;padding:14px 16px;background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;">'
            '<div style="font-size:14px;font-weight:900;color:#0f172a;margin-bottom:10px;">📅 美国近期重磅催化</div>'
            f'{"".join(rows)}</div>'
        )

    summary_block = (
        '<tr><td style="background:#e0f2fe;border:1px solid #bae6fd;border-radius:12px;padding:14px 16px;">'
        '<div style="font-size:13px;font-weight:900;color:#0369a1;margin-bottom:6px;">🧠 AI 主编 60 秒总览</div>'
        f'<div style="font-size:14px;line-height:1.7;color:#0f172a;">{_esc(summary)}</div>'
        "</td></tr><tr><td style=\"height:16px;\"></td></tr>"
        if summary
        else ""
    )

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8" /><meta name="viewport" content="width=device-width,initial-scale=1" /><title>{_esc(subject)}</title></head>
<body style="margin:0;padding:0;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif;color:#0f172a;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f1f5f9;padding:24px 12px;">
<tr><td align="center"><table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:680px;">
{top_nav}
<tr><td style="background:linear-gradient(135deg,#0f172a 0%,#1e293b 100%);border-radius:16px;padding:24px 22px;color:#f8fafc;">
  <div style="font-size:12px;font-weight:800;color:#38bdf8;letter-spacing:0.06em;">{icon} SIGNAL BRIEF · {ed_name}（{ed_sub}）</div>
  <h1 style="margin:8px 0 8px;font-size:21px;line-height:1.35;color:#ffffff;">{_esc(headline)}</h1>
  <div style="font-size:12.5px;color:#94a3b8;">{_esc(gen)} (GMT+8) · 精选全球高信号信源</div>
</td></tr>
<tr><td style="height:16px;"></td></tr>
<tr><td>{mkt_cells}</td></tr>
{summary_block}
<tr><td>
  <div style="font-size:14px;font-weight:900;color:#0f172a;margin:0 0 10px 2px;">🔥 高信号必读（共 {len(events)} 条）</div>
  {"".join(cards)}
</td></tr>
<tr><td>{cal_html}</td></tr>
<tr><td align="center" style="padding:10px 0 18px;">
  <a href="{_esc(poster_href)}" style="display:inline-block;background:#0f172a;color:#ffffff;font-weight:800;font-size:14px;padding:12px 22px;border-radius:10px;text-decoration:none;margin:4px;">🖼 生成本期长图海报</a>
  <a href="{_esc(home_href)}" style="display:inline-block;background:#0284c7;color:#ffffff;font-weight:800;font-size:14px;padding:12px 22px;border-radius:10px;text-decoration:none;margin:4px;">⚡ 打开交互版主站</a>
  <a href="{_esc(editions_href)}" style="display:inline-block;background:#ffffff;color:#0f172a;border:1px solid #cbd5e1;font-weight:700;font-size:13px;padding:11px 16px;border-radius:10px;text-decoration:none;margin:4px;">📚 往期早晚报</a>
  <a href="{_esc(podcast_url)}" style="display:inline-block;background:#ffffff;color:#0f172a;border:1px solid #cbd5e1;font-weight:700;font-size:13px;padding:11px 16px;border-radius:10px;text-decoration:none;margin:4px;">🎧 语音播客</a>
</td></tr>
<tr><td style="text-align:center;font-size:12px;color:#64748b;padding:14px 10px;border-top:1px solid #e2e8f0;line-height:1.7;">
  Signal Brief 每日 08:00 早报（美股盘后复盘）/ 20:00 晚报（美股盘前前瞻）
</td></tr>
</table></td></tr></table>
</body></html>"""
    return subject, html_doc


def write_web_editions(app_dir: Path, payload: dict, *, edition: str = "auto", keep: int = 60, now_hour: int | None = None) -> dict:
    """Write standalone morning/evening HTML edition + editions/index.json & editions/index.html."""
    ed_dir = app_dir / "editions"
    ed_dir.mkdir(parents=True, exist_ok=True)
    ed = resolve_email_edition(edition, now_hour=now_hour)
    date_str = str(payload.get("date") or time.strftime("%Y-%m-%d"))
    gen = str(payload.get("generated_at") or date_str)
    dig = payload.get("daily_digest") or {}
    headline = str(dig.get("headline") or "全球高信号市场与科技要点").strip()
    summary = str(dig.get("summary") or "").strip()

    slug = f"{date_str}-{ed}"
    filename = f"{slug}.html"
    json_filename = f"{slug}.json"
    subject, html_doc = render_email_digest(payload, edition=ed, web_mode=True, slug=slug)
    (ed_dir / filename).write_text(html_doc, encoding="utf-8")

    # Compact snapshot JSON so homepage openDailyPoster() can render a poster for any saved edition
    snap_events = [
        {
            k: ev.get(k)
            for k in (
                "id", "category", "source", "source_en", "lang", "url", "count",
                "title", "title_zh", "title_en", "snippet", "snippet_zh", "snippet_en",
                "impact_zh", "impact_en",
            )
            if ev.get(k) is not None
        }
        for ev in (payload.get("events") or [])[:8]
    ]
    snapshot = {
        "slug": slug,
        "edition": ed,
        "label": "晚报" if ed == "evening" else "早报",
        "subtitle": "美股盘前前瞻" if ed == "evening" else "美股盘后复盘",
        "date": date_str,
        "generated_at": gen,
        "feeds_ok": payload.get("feeds_ok"),
        "feeds_total": payload.get("feeds_total"),
        "daily_digest": dig,
        "market_ticker": payload.get("market_ticker") or [],
        "events": snap_events,
    }
    (ed_dir / json_filename).write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")

    idx_path = ed_dir / "index.json"
    entries: list[dict] = []
    if idx_path.exists():
        try:
            raw = json.loads(idx_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                entries = [x for x in raw if isinstance(x, dict) and x.get("slug")]
        except Exception:
            entries = []

    record = {
        "slug": slug,
        "date": date_str,
        "edition": ed,
        "label": "晚报" if ed == "evening" else "早报",
        "subtitle": "美股盘前前瞻" if ed == "evening" else "美股盘后复盘",
        "headline": headline,
        "summary": summary[:160],
        "generated_at": gen,
        "file": filename,
        "json_file": json_filename,
        "subject": subject,
    }
    entries = [x for x in entries if x.get("slug") != slug]
    entries.append(record)
    entries.sort(key=lambda x: (str(x.get("date", "")), 1 if x.get("edition") == "evening" else 0), reverse=True)
    entries = entries[:keep]
    idx_path.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Render standalone archive index page grouped by date
    grouped: dict[str, dict[str, dict]] = {}
    for row in entries:
        grouped.setdefault(str(row["date"]), {})[str(row["edition"])] = row

    day_blocks = []
    for dt in sorted(grouped.keys(), reverse=True):
        slots = grouped[dt]
        cols = []
        for key, icon, name, sub in (
            ("morning", "☀️", "早报", "美股盘后复盘"),
            ("evening", "🌙", "晚报", "美股盘前前瞻"),
        ):
            it = slots.get(key)
            if it:
                cols.append(
                    f'<div style="flex:1;min-width:240px;padding:14px 16px;background:#fff;border:1px solid #e2e8f0;border-radius:12px;color:#0f172a;display:flex;flex-direction:column;justify-content:space-between;">'
                    f'<a href="./{_esc(it["file"])}" style="text-decoration:none;color:inherit;display:block;">'
                    f'<div style="font-size:12px;font-weight:800;color:#0284c7;">{icon} {name} · {sub}</div>'
                    f'<div style="font-size:15px;font-weight:800;margin:6px 0;line-height:1.4;">{_esc(it.get("headline") or "")}</div>'
                    f'<div style="font-size:12.5px;color:#475569;line-height:1.55;">{_esc(it.get("summary") or "")}</div></a>'
                    f'<div style="display:flex;justify-content:space-between;align-items:center;margin-top:10px;padding-top:8px;border-top:1px dashed #e2e8f0;font-size:11.5px;">'
                    f'<span style="color:#94a3b8;">生成于 {_esc(it.get("generated_at") or dt)}</span>'
                    f'<a href="../index.html?poster={_esc(it["slug"])}" style="color:#0284c7;font-weight:700;text-decoration:none;">🖼 生成长图</a></div></div>'
                )
            else:
                cols.append(
                    f'<div style="flex:1;min-width:240px;padding:14px 16px;background:#f8fafc;border:1px dashed #cbd5e1;border-radius:12px;color:#94a3b8;font-size:13px;">'
                    f'{icon} {name}（{sub}）暂未生成</div>'
                )
        day_blocks.append(
            f'<section style="margin-bottom:20px;"><h2 style="font-size:15px;font-weight:800;color:#334155;margin:0 0 10px;">📅 {_esc(dt)}</h2>'
            f'<div style="display:flex;gap:12px;flex-wrap:wrap;">{"".join(cols)}</div></section>'
        )

    index_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8" /><meta name="viewport" content="width=device-width,initial-scale=1" /><title>☀️ 早报 & 🌙 晚报归档 · Signal Brief</title></head>
<body style="margin:0;padding:24px 16px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif;color:#0f172a;">
<main style="max-width:780px;margin:0 auto;">
  <div style="margin-bottom:14px;"><a href="../index.html" style="color:#0284c7;font-weight:700;text-decoration:none;font-size:14px;">← 返回实时主站</a></div>
  <header style="background:linear-gradient(135deg,#0f172a 0%,#1e293b 100%);color:#fff;border-radius:16px;padding:22px 24px;margin-bottom:22px;">
    <div style="font-size:12px;font-weight:800;color:#38bdf8;letter-spacing:0.06em;">SIGNAL BRIEF EDITIONS</div>
    <h1 style="margin:6px 0 6px;font-size:22px;">☀️ 每日早报 & 🌙 每日晚报</h1>
    <div style="font-size:13px;color:#94a3b8;">08:00 早报（美股盘后复盘） · 20:00 晚报（美股盘前前瞻） · 保留最近 30 天</div>
  </header>
  {"".join(day_blocks)}
</main>
</body></html>"""
    (ed_dir / "index.html").write_text(index_html, encoding="utf-8")
    return record


def push_resend_email(api_key: str, from_email: str, to_email: str, subject: str, html_body: str) -> tuple[bool, str]:
    return _post_json(
        "https://api.resend.com/emails",
        {"from": from_email, "to": [to_email], "subject": subject, "html": html_body},
        timeout=20,
        extra_headers={"Authorization": f"Bearer {api_key}"},
    )


def dispatch_email_digest(
    payload: dict,
    state_path: Path,
    *,
    edition: str = "auto",
    force: bool = False,
    dry_run: bool = False,
    now_hour: int | None = None,
) -> tuple[int, int]:
    ed = resolve_email_edition(edition, now_hour=now_hour)
    date_str = str(payload.get("date") or time.strftime("%Y-%m-%d"))
    slot_key = f"{date_str}-{ed}"
    subject, html_body = render_email_digest(payload, edition=ed)

    if dry_run:
        print(f"=== DRY-RUN EMAIL ({slot_key}) ===")
        print("SUBJECT:", subject)
        print("HTML_BYTES:", len(html_body.encode("utf-8")))
        return 0, 0

    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    recipients = parse_recipients(os.environ.get("EMAIL_RECIPIENTS", ""))
    from_email = os.environ.get("FROM_EMAIL", "").strip() or "信号早报 <brief@mail.nickyin.me>"
    if not api_key or not recipients:
        print("[push_webhook] RESEND_API_KEY or EMAIL_RECIPIENTS not configured; skipping email digest.")
        return 0, 0

    now = time.time()
    sent_log: dict[str, float] = {}
    if state_path.exists():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                sent_log = {str(k): float(v) for k, v in raw.items() if now - float(v) < 14 * 86400}
        except Exception:
            sent_log = {}

    if not force and slot_key in sent_log:
        print(f"[push_webhook] Email slot {slot_key} already sent; skipping duplicate.")
        return 0, 0

    sent = 0
    failed = 0
    for addr in recipients:
        ok, msg = push_resend_email(api_key, from_email, addr, subject, html_body)
        print(f"[push_webhook] Resend email ({slot_key}) -> {addr}: ok={ok} {msg}")
        if ok:
            sent += 1
        else:
            failed += 1

    if sent > 0:
        sent_log[slot_key] = now
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(sent_log, ensure_ascii=False), encoding="utf-8")
    return sent, failed


def main() -> int:
    p = argparse.ArgumentParser(description="Push Daily Signal Brief to Telegram / Feishu / WeCom / Resend Email.")
    p.add_argument("--data", required=True, help="Path to latest.json")
    p.add_argument("--mode", choices=["morning", "breaking", "email", "all"], default="morning", help="Push mode")
    p.add_argument("--edition", choices=["auto", "morning", "evening"], default="auto", help="Email edition label")
    p.add_argument("--audio", help="Optional path to daily-brief.mp3 for Telegram sendAudio")
    p.add_argument("--state", help="Path to breaking-alert dedup state JSON (default: sibling _tg_pushed.json)")
    p.add_argument("--email-state", help="Path to email dedup state JSON (default: sibling _email_pushed.json)")
    p.add_argument("--force-email", action="store_true", help="Send email even if current date+edition was already sent")
    p.add_argument("--dry-run", action="store_true", help="Print formatted messages without calling remote APIs")
    args = p.parse_args()

    data_path = Path(args.data)
    payload = json.loads(data_path.read_text(encoding="utf-8"))
    state_path = Path(args.state) if args.state else (data_path.parent / "archive" / "_tg_pushed.json")
    email_state_path = Path(args.email_state) if args.email_state else (data_path.parent / "archive" / "_email_pushed.json")

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    feishu = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
    wecom = os.environ.get("WECOM_WEBHOOK_URL", "").strip()

    if args.dry_run:
        title, lines = build_digest_lines(payload)
        print("=== DRY-RUN FEISHU / WECOM ===")
        print(title, *lines, sep="\n")
        dispatch_email_digest(payload, email_state_path, edition=args.edition, dry_run=True)
        tg_html, tg_kb = build_telegram_morning_html(payload)
        print("=== DRY-RUN TELEGRAM MORNING HTML ===")
        print(tg_html[:1200])
        print("=== DRY-RUN TELEGRAM KEYBOARD ===")
        print(json.dumps(tg_kb, ensure_ascii=False))
        picks, _ = select_breaking_events(payload, state_path)
        print(f"=== DRY-RUN BREAKING CANDIDATES ({len(picks)}) ===")
        for ev in picks:
            b_html, _ = build_telegram_breaking_html(ev)
            print(b_html)
            print("---")
        if args.audio:
            ap = Path(args.audio)
            print(f"=== DRY-RUN AUDIO === exists={ap.exists()} bytes={ap.stat().st_size if ap.exists() else 0}")
        return 0

    if args.mode in ("morning", "all"):
        if tg_token and tg_chat:
            tg_html, tg_kb = build_telegram_morning_html(payload)
            ok, msg = push_telegram_message(tg_token, tg_chat, tg_html, tg_kb)
            print(f"[push_webhook] Telegram morning text: ok={ok} {msg}")
            if args.audio:
                ok_a, msg_a = push_telegram_audio(tg_token, tg_chat, Path(args.audio), payload)
                print(f"[push_webhook] Telegram morning audio: ok={ok_a} {msg_a}")
        else:
            print("[push_webhook] TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not configured; skipping Telegram morning.")

        if feishu or wecom:
            title, lines = build_digest_lines(payload)
            if feishu:
                ok, msg = push_feishu(feishu, title, lines)
                print(f"[push_webhook] Feishu: ok={ok} {msg}")
            if wecom:
                ok, msg = push_wecom(wecom, title, lines)
                print(f"[push_webhook] WeCom: ok={ok} {msg}")

    if args.mode in ("email", "all"):
        dispatch_email_digest(payload, email_state_path, edition=args.edition, force=args.force_email)

    if args.mode in ("breaking", "all"):
        if tg_token and tg_chat:
            picks, pushed = select_breaking_events(payload, state_path)
            if not picks:
                print("[push_webhook] No new multi-source breaking alerts for Telegram.")
            else:
                changed = False
                for ev in picks:
                    b_html, b_kb = build_telegram_breaking_html(ev)
                    ok, msg = push_telegram_message(tg_token, tg_chat, b_html, b_kb)
                    print(f"[push_webhook] Telegram breaking ({ev['id']}): ok={ok} {msg}")
                    if ok:
                        pushed[str(ev["id"])] = time.time()
                        changed = True
                if changed:
                    state_path.parent.mkdir(parents=True, exist_ok=True)
                    state_path.write_text(json.dumps(pushed, ensure_ascii=False), encoding="utf-8")
        else:
            print("[push_webhook] TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not configured; skipping breaking check.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
