#!/usr/bin/env python3
"""Comment-to-PDF bot with a follow gate. Standard library only.

Flow per commenter (per campaign):
  1. comment contains the keyword  -> private reply "tap to get it" (buttons, else plain text) + public reply "check your DMs"
  2. they tap/reply (this gives consent + opens a 24 h window) -> we check whether they follow the page
  3. not following -> "follow first, then tap I'm following"   |   following -> send the PDF link
Safe by default: comments.json has "enabled": false and "dry_run": true. A dry run sends nothing and saves nothing.
Meta rules relied on: one private reply per comment within 7 days; follow-ups only after the user replies, within 24 h;
reading is_user_follow_business needs the user to have messaged us first.
"""
import json
import re
import sys
import time
import zlib
from datetime import datetime, timedelta, timezone

import ci_common as cc

CONFIG = cc.ROOT / "comments.json"
STATE = cc.ROOT / "comments_state.json"
WINDOW_DAYS = 7
REPLY_WINDOW = timedelta(hours=23)
PERMANENT = {10, 100, 200, 230, 551}
DEFAULT_PUBLIC = ["Check your DMs 📩", "Sent! Check your DMs 📬", "On its way, check your DMs 👀", "Just sent it, check your DMs ✨", "Check your inbox 📥"]


def load(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def keyword_in(text, keyword):
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(keyword)}(?![A-Za-z0-9])", text or "", re.I) is not None


def parse_ts(ts):
    """Instagram sends 2026-12-28T05:33:46+0000; our own saved times look like 2026-12-28T00:15:57.529264+00:00."""
    ts = re.sub(r"Z$", "+00:00", ts)
    ts = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", ts)
    return datetime.fromisoformat(ts)


def err_code(e):
    m = re.search(r'"code":\s*(\d+)', str(e))
    return int(m.group(1)) if m else 0


def find_media(api, uid, tok, marker):
    d = api("GET", f"{cc.GRAPH}/{uid}/media", tok, {"fields": "id,caption,timestamp", "limit": 40})
    return next((m for m in d.get("data", []) if marker.lower() in (m.get("caption") or "").lower()), None)


def comments_for(api, media_id, tok, pages=3):
    out, url, params = [], f"{cc.GRAPH}/{media_id}/comments", {"fields": "id,text,username,timestamp", "limit": 100}
    for _ in range(pages):
        d = api("GET", url, tok, params)
        out += d.get("data", [])
        nxt = d.get("paging", {}).get("next")
        if not nxt:
            break
        url, params = nxt.split("?")[0], dict(p.split("=", 1) for p in nxt.split("?", 1)[1].split("&") if "=" in p and not p.startswith("access_token"))
    return out


# ---------------------------------------------------------------- message builders
def send(api, uid, tok, recipient, message):
    return api("POST", f"{cc.GRAPH}/{uid}/messages", tok, {"recipient": json.dumps(recipient), "message": json.dumps(message)})


def first_dm_messages(cfg, camp):
    if cfg.get("flow") == "direct":      # the only reply Meta lets us send after a comment is this first one, so it carries the PDF itself
        out = []
        if camp.get("image_url"):        # an image opens inside Instagram with no "you are leaving" warning
            out.append(("image", {"attachment": {"type": "image", "payload": {"url": camp["image_url"], "is_reusable": True}}}))
        out += [("file", {"attachment": {"type": "file", "payload": {"url": camp["pdf_url"], "is_reusable": True}}}), ("text", deliver_msg(camp))]
        return out
    fd = cfg.get("first_dm", {})
    text = camp.get("first_dm_text") or fd.get("text", "Hey! 👋 Tap the button and I'll send it over.")
    title = fd.get("button", "Send me the PDF")[:20]
    button = {"attachment": {"type": "template", "payload": {"template_type": "button", "text": text,
              "buttons": [{"type": "postback", "title": title, "payload": f"GET_{camp['slug'].upper()}"}]}}}
    quick = {"text": text, "quick_replies": [{"content_type": "text", "title": title, "payload": f"GET_{camp['slug'].upper()}"}]}
    plain = {"text": text + f"\n\nReply \"{fd.get('reply_word', 'PDF')}\" and I'll send it right over."}
    return [("button", button), ("quick", quick), ("text", plain)]


def follow_msg(cfg):
    page = cfg.get("page_username", cc.CFG["username"])
    text = (f"Almost there! 🙌 This one is for people who follow @{page}.\n\n1. Follow: https://instagram.com/{page}\n"
            f"2. Come back and tap \"I'm following\" below.")
    return {"text": text, "quick_replies": [{"content_type": "text", "title": "I'm following ✅", "payload": "FOLLOWING"}]}


def deliver_msg(camp):
    return {"text": camp["dm_text"].replace("{url}", camp["pdf_url"])}


def deliver(api, uid, tok, igsid, cfg, camp):
    """Send the PDF as a real file in the chat (no link, so no GitHub address is shown). Falls back to a link if Meta refuses the file."""
    if cfg.get("deliver_as", "file") == "file":
        try:
            if camp.get("dm_intro"):
                send(api, uid, tok, {"id": igsid}, {"text": camp["dm_intro"]})
            send(api, uid, tok, {"id": igsid}, {"attachment": {"type": "file", "payload": {"url": camp["pdf_url"], "is_reusable": True}}})
            if camp.get("dm_outro"):
                send(api, uid, tok, {"id": igsid}, {"text": camp["dm_outro"]})
            return "file"
        except RuntimeError as e:
            print(f"[{camp['slug']}] sending the PDF as a file failed (code {err_code(e)}): {str(e)[:140]}; falling back to a link")
    send(api, uid, tok, {"id": igsid}, deliver_msg(camp))
    return "link"


# ---------------------------------------------------------------- step 1: new comments
def step_comments(api, cfg, state, tok, uid, me, now, dry, budget, sleep):
    sent = 0
    for camp in cfg.get("campaigns", []):
        slug, kw = camp["slug"], camp["keyword"]
        st = state["campaigns"].setdefault(slug, {"done_comments": [], "users": {}, "attempts": {}})
        media = find_media(api, uid, tok, camp.get("caption_marker", f"Comment {kw}"))
        if not media:
            print(f"[{slug}] no recent post with the caption marker yet")
            continue
        found = comments_for(api, media["id"], tok)
        print(f"[{slug}] media {media['id']}: {len(found)} comments")
        for c in found:
            user = (c.get("username") or "").lower()
            known = st["users"].get(user)
            if user in [u.lower() for u in cfg.get("allow_repeat", [])]:    # test accounts may get the PDF again
                known = None
            if not keyword_in(c.get("text"), kw) or user == me or c["id"] in st["done_comments"]:
                continue
            if known and (cfg.get("flow") != "direct" or known["stage"] == "done"):   # direct flow: someone stuck in the old flow may try again with a new comment
                continue
            if (now - parse_ts(c["timestamp"])).days >= WINDOW_DAYS:
                continue
            if sent >= budget:
                print(f"[{slug}] hit max_dms_per_run={budget}; the rest wait for the next run")
                return sent
            if dry:
                print(f"[{slug}] DRY RUN would open the DM with @{user} (comment {c['id']}) and reply publicly")
                continue
            mode, last = None, None
            for name, msg in first_dm_messages(cfg, camp):
                if cfg.get("flow") != "direct" and name not in cfg.get("first_dm", {}).get("modes", ["button", "quick", "text"]):
                    continue
                try:
                    send(api, uid, tok, {"comment_id": c["id"]}, msg)
                    mode = name
                    break
                except RuntimeError as e:
                    last = e
                    if err_code(e) in PERMANENT and err_code(e) != 100:
                        break
            if mode is None:
                n = st["attempts"].get(c["id"], 0) + 1
                st["attempts"][c["id"]] = n
                print(f"[{slug}] FAILED to DM @{user} (attempt {n}, code {err_code(last)}): {str(last)[:160]}")
                if err_code(last) in PERMANENT or n >= 3:
                    st["done_comments"].append(c["id"])
                continue
            st["done_comments"].append(c["id"])
            st["users"][user] = {"stage": "done" if cfg.get("flow") == "direct" else "asked", "comment_id": c["id"], "mode": mode, "at": now.isoformat(), "nudges": 0, "errors": 0}
            sent += 1
            print(f"[{slug}] {'sent the PDF to' if cfg.get('flow') == 'direct' else 'opened DM with'} @{user} ({mode} mode{'; as a LINK, not a file' if cfg.get('flow') == 'direct' and mode == 'text' else ''})")
            phrases = cfg.get("public_replies") or DEFAULT_PUBLIC
            try:
                api("POST", f"{cc.GRAPH}/{c['id']}/replies", tok, {"message": phrases[zlib.crc32(c["id"].encode()) % len(phrases)]})
            except RuntimeError as e:
                print(f"[{slug}] public reply failed for @{user} (code {err_code(e)}): {str(e)[:120]}")
            sleep(2)
    return sent


# ---------------------------------------------------------------- step 2: people who answered
def user_replies(api, uid, tok, since_ids):
    """{username: (igsid, last user message dict)} for recent conversations."""
    out = {}
    d = api("GET", f"{cc.GRAPH}/{uid}/conversations", tok, {"platform": "instagram", "fields": "id,updated_time,participants", "limit": 25})
    for conv in d.get("data", []):
        people = [p for p in conv.get("participants", {}).get("data", []) if str(p.get("id")) != str(uid)]
        if not people:
            continue
        p = people[0]
        m = api("GET", f"{cc.GRAPH}/{conv['id']}", tok, {"fields": "messages.limit(10){id,message,from,created_time}"})
        msgs = [x for x in m.get("messages", {}).get("data", []) if str(x.get("from", {}).get("id")) == str(p["id"])]
        if msgs:
            msgs.sort(key=lambda x: x["created_time"])
            out[(p.get("username") or "").lower()] = (str(p["id"]), msgs[-1])
    return out


def step_conversations(api, cfg, state, tok, uid, now, dry, sleep):
    waiting = {(slug, u): v for slug, st in state["campaigns"].items() for u, v in st["users"].items() if v["stage"] in ("asked", "gated")}
    if not waiting:
        return 0
    replies = user_replies(api, uid, tok, None)
    camps = {c["slug"]: c for c in cfg.get("campaigns", [])}
    handled = 0
    for (slug, user), v in waiting.items():
        got = replies.get(user)
        if not got:
            continue
        igsid, msg = got
        if msg["id"] == v.get("last_msg"):
            continue                                   # nothing new from them since we last acted
        sent_at = parse_ts(v["at"])
        if parse_ts(msg["created_time"]) <= sent_at:
            continue
        if now - parse_ts(msg["created_time"]) > REPLY_WINDOW:
            print(f"[{slug}] @{user}: their message is older than 23 h, the 24 h window is closing; skipping")
            v["stage"] = "expired"
            continue
        camp = camps[slug]
        following, check_err = None, None
        if cfg.get("require_follow", True):
            try:
                prof = api("GET", f"{cc.GRAPH}/{igsid}", tok, {"fields": "username,is_user_follow_business"})
                following = bool(prof.get("is_user_follow_business"))
            except RuntimeError as e:
                check_err = e
        else:
            following = True
        verified = check_err is None
        if check_err is not None:
            v["errors"] += 1
            mode = cfg.get("on_check_error", "honor")
            print(f"[{slug}] @{user}: follow check failed ({v['errors']}x, code {err_code(check_err)}): {str(check_err)[:100]}")
            if mode == "allow":
                following = True
            elif mode == "honor":                                  # cannot verify: ask them to follow, then trust their second tap
                following = v["stage"] == "gated"
                print(f"[{slug}] @{user}: UNVERIFIED ({'delivering on their word' if following else 'asking them to follow'})")
            elif v["errors"] < cfg.get("fail_open_after_errors", 2):  # "wait": stay silent until the check works
                continue
            else:
                print(f"[{slug}] @{user}: GATE BYPASSED because the follow check keeps failing")
                following = True
        v["last_msg"] = msg["id"]
        if dry:
            print(f"[{slug}] DRY RUN @{user}: following={following} -> would {'send the PDF' if following else 'ask them to follow'}")
            continue
        try:
            if following:
                how = deliver(api, uid, tok, igsid, cfg, camp)
                v["stage"] = "done"
                v["verified"] = verified
                print(f"[{slug}] sent the PDF to @{user} as a {how}{'' if verified else ' (follow not verified)'}")
            else:
                v["nudges"] += 1
                if v["nudges"] > cfg.get("max_follow_nudges", 4):
                    v["stage"] = "gave_up"
                    print(f"[{slug}] @{user} still not following after {v['nudges'] - 1} nudges; giving up")
                else:
                    send(api, uid, tok, {"id": igsid}, follow_msg(cfg))
                    v["stage"] = "gated"
                    print(f"[{slug}] @{user} is not following yet; asked them to follow (nudge {v['nudges']})")
            handled += 1
            sleep(2)
        except RuntimeError as e:
            print(f"[{slug}] FAILED to message @{user} (code {err_code(e)}): {str(e)[:160]}")
    return handled


def run(api=cc.call, now=None, dry=None, sleep=time.sleep):
    cfg, state = load(CONFIG, {}), load(STATE, {"campaigns": {}})
    if not cfg.get("enabled"):
        print("comments.json: enabled is false; nothing to do.")
        return 0
    def snapshot():
        return json.dumps({k: v for k, v in state.items() if k != "last_run"}, sort_keys=True)
    before = snapshot()                                           # taken before the migration so a migration counts as a change
    for st in state["campaigns"].values():                       # migrate the first version's state
        st.setdefault("users", {})
        for u in st.pop("done_users", []):
            st["users"].setdefault(u, {"stage": "done"})
    dry = cfg.get("dry_run", True) if dry is None else dry
    now = now or datetime.now(timezone.utc)
    tok, uid, me = cc.token(), cc.CFG["ig_user_id"], cc.CFG["username"].lower()
    budget = int(cfg.get("max_dms_per_run", 25))
    opened = answered = 0
    try:
        opened = step_comments(api, cfg, state, tok, uid, me, now, dry, budget, sleep)
        answered = step_conversations(api, cfg, state, tok, uid, now, dry, sleep)
    finally:                                                    # never lose what step 1 did if step 2 breaks
        if not dry and snapshot() != before:                    # write only when something changed: every commit triggers a Pages rebuild
            state["last_run"] = now.isoformat()
            STATE.write_text(json.dumps(state, indent=2) + "\n")
    print(f"done: {opened} opened, {answered} answered{' (dry run)' if dry else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(run(dry=True if (len(sys.argv) > 1 and sys.argv[1] == "dry") else None))
