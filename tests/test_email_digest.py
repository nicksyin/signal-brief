import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from brief_runner import push_webhook


SAMPLE_PAYLOAD = {
    "date": "2026-12-25",
    "generated_at": "2026-12-25 20:00",
    "daily_digest": {
        "headline": "美股盘前走强",
        "summary": "通胀放缓提振科技股。",
    },
    "market_ticker": [
        {"symbol": "^GSPC", "label": "标普500", "pct": 0.71},
        {"symbol": "^IXIC", "label": "纳斯达克", "pct": -0.25},
    ],
    "events": [
        {
            "id": "e1",
            "category": "finance",
            "title_zh": "美联储官员释放温和信号",
            "source": "WSJ Markets",
            "url": "https://example.com/a",
            "count": 3,
            "impact_zh": "美债收益率小幅回落。",
        }
    ],
    "upcoming_calendar": [
        {"date": "01-08", "tag": "宏观", "title": "美国 12 月非农就业报告 (NFP)", "impact": "牵动利率预期"}
    ],
}


class EmailDigestTests(unittest.TestCase):
    def test_parse_recipients_dedupes_and_filters_invalid(self):
        out = push_webhook.parse_recipients("a@example.com, invalid; B@Example.com\na@example.com")
        self.assertEqual(out, ["a@example.com", "B@Example.com"])

    def test_render_morning_and_evening_editions(self):
        with patch.dict(os.environ, {"SITE_BASE_URL": "https://brief.nickyin.me"}):
            m_sub, m_html = push_webhook.render_email_digest(SAMPLE_PAYLOAD, edition="morning")
            e_sub, e_html = push_webhook.render_email_digest(SAMPLE_PAYLOAD, edition="evening")
        self.assertIn("信号早报", m_sub)
        self.assertIn("美股盘后复盘", m_sub)
        self.assertIn("信号晚报", e_sub)
        self.assertIn("美股盘前前瞻", e_sub)
        self.assertIn("https://brief.nickyin.me/editions/", e_html)
        self.assertIn("美联储官员释放温和信号", m_html)

    def test_dispatch_sends_individually_and_dedupes_same_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "_email_pushed.json"
            calls = []

            def fake_send(api_key, from_email, to_email, subject, html_body):
                calls.append((api_key, from_email, to_email, subject))
                return True, '{"id":"re_123"}'

            env = {
                "SITE_BASE_URL": "https://brief.nickyin.me",
                "RESEND_API_KEY": "re_test_key",
                "EMAIL_RECIPIENTS": "u1@example.com, u2@example.com",
            }
            with patch.dict(os.environ, env, clear=False), patch.object(push_webhook, "push_resend_email", side_effect=fake_send):
                sent1, fail1 = push_webhook.dispatch_email_digest(SAMPLE_PAYLOAD, state, edition="auto", now_hour=20)
                sent2, fail2 = push_webhook.dispatch_email_digest(SAMPLE_PAYLOAD, state, edition="auto", now_hour=20)
                sent3, fail3 = push_webhook.dispatch_email_digest(SAMPLE_PAYLOAD, state, edition="auto", now_hour=20, force=True)

            self.assertEqual((sent1, fail1), (2, 0))
            self.assertEqual((sent2, fail2), (0, 0))
            self.assertEqual((sent3, fail3), (2, 0))
            self.assertEqual([c[2] for c in calls[:2]], ["u1@example.com", "u2@example.com"])
            self.assertTrue(all("信号晚报" in c[3] for c in calls))

    def test_write_web_editions_preserves_morning_and_evening(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            push_webhook.write_web_editions(app_dir, SAMPLE_PAYLOAD, edition="morning")
            push_webhook.write_web_editions(app_dir, SAMPLE_PAYLOAD, edition="evening")
            self.assertTrue((app_dir / "editions" / "2026-12-25-morning.html").is_file())
            self.assertTrue((app_dir / "editions" / "2026-12-25-evening.html").is_file())
            self.assertTrue((app_dir / "editions" / "2026-12-25-morning.json").is_file())
            self.assertTrue((app_dir / "editions" / "2026-12-25-evening.json").is_file())
            idx = (app_dir / "editions" / "index.json").read_text(encoding="utf-8")
            self.assertIn("2026-12-25-morning", idx)
            self.assertIn("2026-12-25-evening", idx)
            html = (app_dir / "editions" / "index.html").read_text(encoding="utf-8")
            self.assertIn("返回实时主站", html)
            self.assertIn("2026-12-25-morning.html", html)
            self.assertIn("2026-12-25-evening.html", html)
            self.assertIn("?poster=2026-12-25-evening", html)
            page = (app_dir / "editions" / "2026-12-25-evening.html").read_text(encoding="utf-8")
            self.assertIn("?poster=2026-12-25-evening", page)


if __name__ == "__main__":
    unittest.main()
