import json, sys, unittest, tempfile, os
from datetime import datetime, timezone, timedelta
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
os.environ["IG_ACCESS_TOKEN"] = "test-token"
import ci_comments as bot
import ci_common as cc

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
UID = cc.CFG["ig_user_id"]
def ts(minutes_ago=0, days_ago=0): return (NOW - timedelta(minutes=minutes_ago, days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S+0000")


class Fake:
    """Simulated Instagram: media, comments, conversations, follow flags; records everything the bot sends."""
    def __init__(self):
        self.comments = []; self.convos = {}; self.follows = {}; self.sent = []; self.replies = []
        self.reject = set(); self.profile_error = False; self.n = 0; self.reject_file = False
    def user_says(self, username, igsid, text, after=1):
        self.n += 1
        c = self.convos.setdefault(igsid, {"username": username, "msgs": []})
        c["msgs"].append({"id": f"m{self.n}", "message": text, "from": {"id": igsid}, "created_time": (NOW + timedelta(minutes=after)).strftime("%Y-%m-%dT%H:%M:%S+0000")})
    def __call__(self, method, url, tok, params):
        if url.endswith("/media"): return {"data": [{"id": "M1", "caption": "x\nComment QR and I'll DM you", "timestamp": ts(60)}]}
        if url.endswith("/comments"): return {"data": self.comments}
        if url.endswith("/replies"): self.replies.append(params["message"]); return {"id": "r"}
        if url.endswith("/messages"):
            rec, msg = json.loads(params["recipient"]), json.loads(params["message"])
            kind = {"file": "file", "image": "image"}.get(msg.get("attachment", {}).get("type"), "button") if "attachment" in msg else ("quick" if "quick_replies" in msg else "text")
            if kind == "file" and self.reject_file: raise RuntimeError('Meta API error 400: {"error":{"code":100,"message":"file"}}')
            if kind in self.reject: raise RuntimeError('Meta API error 400: {"error":{"code":100,"message":"unsupported"}}')
            self.sent.append((rec, kind, msg)); return {"message_id": "x"}
        if url.endswith("/conversations"):
            return {"data": [{"id": f"conv{g}", "participants": {"data": [{"id": UID, "username": "that_works_on_my_machine"}, {"id": g, "username": c["username"]}]}} for g, c in self.convos.items()]}
        if "/conv" in url:
            g = url.rsplit("/conv", 1)[1]; return {"messages": {"data": list(self.convos[g]["msgs"])}}
        if params.get("fields", "").startswith("username,is_user_follow_business"):
            if self.profile_error: raise RuntimeError('Meta API error 400: {"error":{"code":230,"message":"consent"}}')
            return {"username": "u", "is_user_follow_business": self.follows.get(url.rsplit("/", 1)[1], False)}
        raise AssertionError(url)


class T(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp()); bot.STATE = d / "state.json"; bot.CONFIG = d / "cfg.json"
        bot.CONFIG.write_text(json.dumps({"enabled": True, "dry_run": False, "max_dms_per_run": 25, "require_follow": True, "page_username": "that_works_on_my_machine",
            "campaigns": [{"slug": "qr", "keyword": "QR", "pdf_url": "https://x/qr-abc.pdf", "dm_text": "Here: {url}", "dm_intro": "Here you go", "dm_outro": "Share it"}]}))
        self.f = Fake()
    def go(self, at=0, **kw): return bot.run(api=self.f, now=NOW + timedelta(minutes=at), sleep=lambda s: None, **kw)
    def state(self): return json.loads(bot.STATE.read_text())["campaigns"]["qr"]
    def comment(self, cid="c1", user="Ann", text="QR", days=0): self.f.comments.append({"id": cid, "text": text, "username": user, "timestamp": ts(5, days)})
    def kinds(self): return [k for _, k, _ in self.f.sent]

    def test_keyword_matching(self):
        self.assertTrue(bot.keyword_in("qr", "QR")); self.assertTrue(bot.keyword_in("Comment QR please!", "QR")); self.assertTrue(bot.keyword_in("QR🙏", "QR"))
        self.assertFalse(bot.keyword_in("quarter", "QR")); self.assertFalse(bot.keyword_in("QRS", "QR")); self.assertFalse(bot.keyword_in("", "QR"))
    def test_comment_opens_dm_with_button_and_replies_publicly_once(self):
        self.comment(); self.go()
        self.assertEqual(self.kinds(), ["button"]); self.assertEqual(len(self.f.replies), 1); self.assertIn("DMs", self.f.replies[0] + "DMs".join(bot.DEFAULT_PUBLIC))
        self.assertEqual(self.f.sent[0][0], {"comment_id": "c1"}); self.assertEqual(self.state()["users"]["ann"]["stage"], "asked")
        self.go(); self.assertEqual(len(self.f.sent), 1); self.assertEqual(len(self.f.replies), 1)       # second run: nothing new
    def test_falls_back_from_buttons_to_quick_replies_to_text(self):
        self.f.reject = {"button"}; self.comment(); self.go(); self.assertEqual(self.kinds(), ["quick"])
        self.setUp(); self.f.reject = {"button", "quick"}; self.comment(); self.go(); self.assertEqual(self.kinds(), ["text"]); self.assertIn("Reply", self.f.sent[0][2]["text"])
        self.assertEqual(self.state()["users"]["ann"]["mode"], "text")
    def test_following_user_gets_pdf_after_tapping(self):
        self.comment(); self.go(); self.f.follows["g1"] = True; self.f.user_says("Ann", "g1", "Send me the PDF", 2); self.go(at=5)
        self.assertEqual(self.kinds(), ["button", "text", "file", "text"]); self.assertEqual(self.f.sent[2][0], {"id": "g1"}); self.assertEqual(self.f.sent[2][2]["attachment"]["payload"]["url"], "https://x/qr-abc.pdf"); self.assertNotIn("http", self.f.sent[1][2]["text"] + self.f.sent[3][2]["text"])
        self.assertEqual(self.state()["users"]["ann"]["stage"], "done"); self.go(at=6); self.assertEqual(len(self.f.sent), 4)
    def test_non_follower_is_gated_until_they_follow(self):
        self.comment(); self.go(); self.f.user_says("Ann", "g1", "Send me the PDF", 3); self.go(at=5)
        self.assertEqual(self.kinds(), ["button", "quick"]); self.assertIn("instagram.com/that_works_on_my_machine", self.f.sent[1][2]["text"]); self.assertNotIn("qr-abc", json.dumps(self.f.sent[1]))
        self.assertEqual(self.state()["users"]["ann"]["stage"], "gated")
        self.go(at=6); self.assertEqual(len(self.f.sent), 2)                                              # no new message from her: silence
        self.f.user_says("Ann", "g1", "I'm following ✅", 7); self.go(at=8); self.assertEqual(len(self.f.sent), 3)   # still not following: nudge again
        self.f.follows["g1"] = True; self.f.user_says("Ann", "g1", "I'm following ✅", 9); self.go(at=10)
        self.assertIn("file", self.kinds()); self.assertEqual(self.state()["users"]["ann"]["stage"], "done")
    def test_gives_up_after_max_nudges(self):
        c = json.loads(bot.CONFIG.read_text()); c["max_follow_nudges"] = 2; bot.CONFIG.write_text(json.dumps(c))
        self.comment(); self.go()
        for i in range(4): self.f.user_says("Ann", "g1", f"hi {i}", 2 + i * 2); self.go(at=3 + i * 2)
        self.assertEqual(self.state()["users"]["ann"]["stage"], "gave_up"); self.assertEqual(self.kinds().count("quick"), 2)
    def test_follow_check_error_fails_open_after_two_tries(self):
        c = json.loads(bot.CONFIG.read_text()); c["on_check_error"] = "wait"; bot.CONFIG.write_text(json.dumps(c))
        self.f.profile_error = True; self.comment(); self.go(); self.f.user_says("Ann", "g1", "pdf", 3); self.go(at=4)
        self.assertEqual(self.kinds(), ["button"]); self.f.user_says("Ann", "g1", "pdf?", 5); self.go(at=6)
        self.assertIn("file", self.kinds())
    def test_unverifiable_follow_check_asks_then_trusts_second_tap(self):
        self.f.profile_error = True; self.comment(); self.go(); self.f.user_says("Ann", "g1", "Send me the PDF", 2); self.go(at=3)
        self.assertEqual(self.kinds(), ["button", "quick"]); self.assertNotIn("qr-abc", json.dumps(self.f.sent[1]))      # asked to follow, no PDF yet
        self.f.user_says("Ann", "g1", "I'm following ✅", 4); self.go(at=5)
        self.assertIn("file", self.kinds()); self.assertFalse(self.state()["users"]["ann"]["verified"])
    def test_allow_mode_delivers_immediately_when_check_unavailable(self):
        c = json.loads(bot.CONFIG.read_text()); c["on_check_error"] = "allow"; bot.CONFIG.write_text(json.dumps(c))
        self.f.profile_error = True; self.comment(); self.go(); self.f.user_says("Ann", "g1", "pdf", 2); self.go(at=3)
        self.assertEqual(self.kinds(), ["button", "text", "file", "text"])
    def test_falls_back_to_a_link_if_the_file_is_refused(self):
        self.f.follows["g1"] = True; self.f.reject_file = True; self.comment(); self.go(); self.f.user_says("Ann", "g1", "pdf", 2); self.go(at=3)
        self.assertEqual(self.kinds()[-1], "text"); self.assertIn("https://x/qr-abc.pdf", self.f.sent[-1][2]["text"]); self.assertEqual(self.state()["users"]["ann"]["stage"], "done")
    def test_direct_flow_sends_the_pdf_in_the_first_message(self):
        c = json.loads(bot.CONFIG.read_text()); c["flow"] = "direct"; bot.CONFIG.write_text(json.dumps(c))
        self.comment(); self.go()
        self.assertEqual(self.kinds(), ["file"]); self.assertEqual(self.f.sent[0][0], {"comment_id": "c1"}); self.assertEqual(self.f.sent[0][2]["attachment"]["payload"]["url"], "https://x/qr-abc.pdf")
        self.assertEqual(self.state()["users"]["ann"]["stage"], "done"); self.assertEqual(len(self.f.replies), 1); self.go(at=5); self.assertEqual(len(self.f.sent), 1)
    def test_direct_flow_falls_back_to_a_link_if_files_are_refused(self):
        c = json.loads(bot.CONFIG.read_text()); c["flow"] = "direct"; bot.CONFIG.write_text(json.dumps(c))
        self.f.reject_file = True; self.comment(); self.go()
        self.assertEqual(self.kinds(), ["text"]); self.assertIn("https://x/qr-abc.pdf", self.f.sent[0][2]["text"])
    def test_direct_flow_lets_someone_stuck_in_the_old_flow_try_again(self):
        c = json.loads(bot.CONFIG.read_text()); c["flow"] = "direct"; bot.CONFIG.write_text(json.dumps(c))
        bot.STATE.write_text(json.dumps({"campaigns": {"qr": {"done_comments": ["old"], "users": {"ann": {"stage": "asked"}}, "attempts": {}}}}))
        self.comment("c9"); self.go(); self.assertEqual(self.kinds(), ["file"])
    def test_direct_flow_prefers_the_image_then_the_file_then_a_link(self):
        c = json.loads(bot.CONFIG.read_text()); c["flow"] = "direct"; c["campaigns"][0]["image_url"] = "https://x/qr.png"; bot.CONFIG.write_text(json.dumps(c))
        self.comment(); self.go(); self.assertEqual(self.kinds(), ["image"]); self.assertEqual(self.f.sent[0][2]["attachment"]["payload"]["url"], "https://x/qr.png")
        self.setUp(); c["campaigns"][0]["image_url"] = "https://x/qr.png"; bot.CONFIG.write_text(json.dumps(c)); self.f.reject = {"image"}; self.comment(); self.go(); self.assertEqual(self.kinds(), ["file"])
        self.setUp(); bot.CONFIG.write_text(json.dumps(c)); self.f.reject = {"image"}; self.f.reject_file = True; self.comment(); self.go(); self.assertEqual(self.kinds(), ["text"])
    def test_listed_test_accounts_may_repeat(self):
        c = json.loads(bot.CONFIG.read_text()); c["flow"] = "direct"; c["allow_repeat"] = ["Ann"]; bot.CONFIG.write_text(json.dumps(c))
        self.comment("c1"); self.go(); self.comment("c2"); self.go(at=5); self.assertEqual(self.kinds(), ["file", "file"])
        self.comment("c3", "Bob"); self.comment("c4", "Bob"); self.go(at=9); self.assertEqual(self.kinds().count("file"), 3)
    def test_a_check_with_nothing_new_does_not_touch_the_state_file(self):
        self.comment(); self.go()                                   # first run changes the state
        before = bot.STATE.read_text(); mtime = bot.STATE.stat().st_mtime_ns
        self.go(at=5); self.go(at=10)                               # nothing new: no write at all (a write would mean a git commit and a Pages rebuild)
        self.assertEqual(bot.STATE.read_text(), before); self.assertEqual(bot.STATE.stat().st_mtime_ns, mtime)
    def test_reply_older_than_window_expires(self):
        self.comment(); self.go(); self.f.user_says("Ann", "g1", "pdf", 5); self.go(at=60 * 25)
        self.assertEqual(len(self.f.sent), 1)
    def test_old_comment_own_comment_and_other_text_are_ignored(self):
        self.comment("c1", "Ann", "QR", days=8); self.comment("c2", "that_works_on_my_machine", "QR"); self.comment("c3", "Bob", "nice video")
        self.go(); self.assertEqual(self.f.sent, [])
    def test_dry_run_sends_and_records_nothing(self):
        self.comment(); self.go(dry=True); self.assertEqual(self.f.sent, []); self.assertEqual(self.f.replies, []); self.assertFalse(bot.STATE.exists())
    def test_disabled_does_nothing(self):
        bot.CONFIG.write_text(json.dumps({"enabled": False})); self.comment(); self.go(); self.assertEqual(self.f.sent, [])
    def test_permission_error_is_not_retried_forever(self):
        self.f.reject = {"button", "quick", "text"}; self.comment(); self.go(); self.go(); self.go(); self.go()
        self.assertIn("c1", self.state()["done_comments"]); self.assertEqual(self.f.sent, [])
    def test_budget_limits_new_conversations(self):
        c = json.loads(bot.CONFIG.read_text()); c["max_dms_per_run"] = 2; bot.CONFIG.write_text(json.dumps(c))
        for i in range(5): self.comment(f"c{i}", f"u{i}")
        self.go(); self.assertEqual(len(self.f.sent), 2)
    def test_old_state_is_migrated(self):
        bot.STATE.write_text(json.dumps({"campaigns": {"qr": {"done_comments": ["c1"], "done_users": ["ann"], "attempts": {}}}}))
        self.comment(); self.go(); self.assertEqual(self.f.sent, []); self.assertEqual(self.state()["users"]["ann"]["stage"], "done")
    def test_real_clock_timestamps_with_microseconds(self):
        # the bot saves times like 2026-12-28T00:15:57.529264+00:00 and must read them back next run (this crashed the live bot once)
        self.assertEqual(bot.parse_ts("2026-12-28T00:15:57.529264+00:00"), datetime(2026, 12, 28, 0, 15, 57, 529264, tzinfo=timezone.utc))
        self.assertEqual(bot.parse_ts("2026-12-28T05:33:46+0000"), datetime(2026, 12, 28, 5, 33, 46, tzinfo=timezone.utc))
        self.assertEqual(bot.parse_ts("2026-12-28T05:33:46Z"), datetime(2026, 12, 28, 5, 33, 46, tzinfo=timezone.utc))
        now = datetime(2026, 12, 28, 12, 0, 0, 123456, tzinfo=timezone.utc); self.comment(); bot.run(api=self.f, now=now, sleep=lambda s: None)
        self.f.user_says("Ann", "g1", "pdf", 5); bot.run(api=self.f, now=now + timedelta(minutes=10, microseconds=999), sleep=lambda s: None)
        self.assertEqual(self.kinds(), ["button", "quick"])
    def test_a_crash_in_step_two_does_not_lose_step_one(self):
        self.comment(); orig = bot.step_conversations
        def boom(*a, **k): raise RuntimeError("boom")
        bot.step_conversations = boom
        try:
            with self.assertRaises(RuntimeError): self.go()
        finally: bot.step_conversations = orig
        self.assertEqual(self.state()["users"]["ann"]["stage"], "asked"); self.assertIn("c1", self.state()["done_comments"])
if __name__ == "__main__": unittest.main()
