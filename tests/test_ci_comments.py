import json, sys, unittest, tempfile, os
from datetime import datetime, timezone, timedelta
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
os.environ["IG_ACCESS_TOKEN"] = "test-token"
import ci_comments as bot

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
def ts(days_ago): return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S+0000")

class Fake:
    def __init__(self, comments, fail_codes=None):
        self.comments, self.sent, self.fail = comments, [], fail_codes or {}
    def __call__(self, method, url, tok, params):
        if url.endswith("/media"): return {"data": [{"id": "M1", "caption": "A QR code ...\nComment QR and I'll DM you", "timestamp": ts(1)}, {"id": "M0", "caption": "other"}]}
        if url.endswith("/comments"): return {"data": self.comments}
        if url.endswith("/messages"):
            cid = json.loads(params["recipient"])["comment_id"]
            if cid in self.fail: raise RuntimeError('Meta API error 400: {"error":{"code":%d}}' % self.fail[cid])
            self.sent.append((cid, json.loads(params["message"])["text"])); return {"message_id": "x"}
        raise AssertionError(url)

class T(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp()); bot.STATE = d / "state.json"; bot.CONFIG = d / "cfg.json"
        bot.CONFIG.write_text(json.dumps({"enabled": True, "dry_run": False, "max_dms_per_run": 25, "campaigns": [{"slug": "qr", "keyword": "QR", "pdf_url": "https://x/qr.pdf", "dm_text": "Here: {url}"}]}))
    def run_bot(self, f, **kw): return bot.run(api=f, now=NOW, sleep=lambda s: None, **kw)
    def test_keyword_matching(self):
        self.assertTrue(bot.keyword_in("qr", "QR")); self.assertTrue(bot.keyword_in("Comment QR please!", "QR")); self.assertTrue(bot.keyword_in("QR🙏", "QR"))
        self.assertFalse(bot.keyword_in("quarter", "QR")); self.assertFalse(bot.keyword_in("QRS", "QR")); self.assertFalse(bot.keyword_in("", "QR"))
    def test_sends_once_per_person_and_not_for_others(self):
        f = Fake([{"id": "c1", "text": "QR", "username": "A", "timestamp": ts(1)}, {"id": "c2", "text": "qr please", "username": "a", "timestamp": ts(1)},
                  {"id": "c3", "text": "nice video", "username": "B", "timestamp": ts(1)}, {"id": "c4", "text": "QR", "username": "that_works_on_my_machine", "timestamp": ts(1)}])
        self.run_bot(f); self.assertEqual([c for c, _ in f.sent], ["c1"]); self.assertIn("https://x/qr.pdf", f.sent[0][1])
        f2 = Fake(f.comments); self.run_bot(f2); self.assertEqual(f2.sent, [])          # second run sends nothing
    def test_old_comment_skipped(self):
        f = Fake([{"id": "c1", "text": "QR", "username": "A", "timestamp": ts(8)}]); self.run_bot(f); self.assertEqual(f.sent, [])
    def test_dry_run_sends_and_records_nothing(self):
        f = Fake([{"id": "c1", "text": "QR", "username": "A", "timestamp": ts(1)}]); self.run_bot(f, dry=True)
        self.assertEqual(f.sent, []); self.assertFalse(bot.STATE.exists())
    def test_disabled_does_nothing(self):
        bot.CONFIG.write_text(json.dumps({"enabled": False})); f = Fake([{"id": "c1", "text": "QR", "username": "A", "timestamp": ts(1)}]); self.run_bot(f); self.assertEqual(f.sent, [])
    def test_permission_error_not_retried_forever(self):
        f = Fake([{"id": "c1", "text": "QR", "username": "A", "timestamp": ts(1)}], {"c1": 10}); self.run_bot(f)
        st = json.loads(bot.STATE.read_text()); self.assertIn("c1", st["campaigns"]["qr"]["done_comments"])
    def test_budget(self):
        bot_cfg = json.loads(bot.CONFIG.read_text()); bot_cfg["max_dms_per_run"] = 2; bot.CONFIG.write_text(json.dumps(bot_cfg))
        f = Fake([{"id": f"c{i}", "text": "QR", "username": f"u{i}", "timestamp": ts(1)} for i in range(5)]); self.run_bot(f); self.assertEqual(len(f.sent), 2)
if __name__ == "__main__": unittest.main()
