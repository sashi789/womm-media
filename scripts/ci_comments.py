#!/usr/bin/env python3
"""Comment-to-PDF bot. For each campaign (keyword + PDF), find recent comments on the matching Reel that contain the
keyword and send the commenter ONE private reply with the PDF link. Standard library only.

Safe by default: comments.json has "enabled": false and "dry_run": true. A dry run sends nothing and records nothing.
Instagram rules this relies on (Private Replies): one message per comment, within 7 days of the comment.
"""
import json
import re
import sys
import time
from datetime import datetime, timezone

import ci_common as cc

CONFIG = cc.ROOT / "comments.json"
STATE = cc.ROOT / "comments_state.json"
WINDOW_DAYS = 7
PERMANENT = {10, 100, 200, 230, 551}          # permission / invalid comment / user unreachable: do not retry forever


def load(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def keyword_in(text, keyword):
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(keyword)}(?![A-Za-z0-9])", text or "", re.I) is not None


def parse_ts(ts):
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z")


def find_media(api, uid, tok, marker):
    """The Reel for a campaign: the newest recent post whose caption contains the marker (e.g. 'Comment QR')."""
    d = api("GET", f"{cc.GRAPH}/{uid}/media", tok, {"fields": "id,caption,timestamp", "limit": 40})
    for m in d.get("data", []):
        if marker.lower() in (m.get("caption") or "").lower():
            return m
    return None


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


def run(api=cc.call, now=None, dry=None, sleep=time.sleep):
    cfg, state = load(CONFIG, {}), load(STATE, {"campaigns": {}})
    if not cfg.get("enabled"):
        print("comments.json: enabled is false; nothing to do.")
        return 0
    dry = cfg.get("dry_run", True) if dry is None else dry
    now = now or datetime.now(timezone.utc)
    tok, uid, me = cc.token(), cc.CFG["ig_user_id"], cc.CFG["username"].lower()
    budget, sent = int(cfg.get("max_dms_per_run", 25)), 0
    for camp in cfg.get("campaigns", []):
        slug, kw = camp["slug"], camp["keyword"]
        st = state["campaigns"].setdefault(slug, {"done_comments": [], "done_users": [], "attempts": {}})
        media = find_media(api, uid, tok, camp.get("caption_marker", f"Comment {kw}"))
        if not media:
            print(f"[{slug}] no recent post with the caption marker yet")
            continue
        found = comments_for(api, media["id"], tok)
        print(f"[{slug}] media {media['id']}: {len(found)} comments")
        for c in found:
            user = (c.get("username") or "").lower()
            if not keyword_in(c.get("text"), kw) or user == me:
                continue
            if c["id"] in st["done_comments"] or user in st["done_users"]:
                continue
            if (now - parse_ts(c["timestamp"])).days >= WINDOW_DAYS:
                continue
            if sent >= budget:
                print(f"[{slug}] hit max_dms_per_run={budget}; the rest wait for the next run")
                break
            text = camp["dm_text"].replace("{url}", camp["pdf_url"])
            if dry:
                print(f"[{slug}] DRY RUN would DM @{user} (comment {c['id']}): {text[:70]!r}...")
                continue
            try:
                api("POST", f"{cc.GRAPH}/{uid}/messages", tok, {"recipient": json.dumps({"comment_id": c["id"]}), "message": json.dumps({"text": text})})
                st["done_comments"].append(c["id"]); st["done_users"].append(user); sent += 1
                print(f"[{slug}] sent to @{user}")
                sleep(2)
            except RuntimeError as e:
                n = st["attempts"].get(c["id"], 0) + 1
                st["attempts"][c["id"]] = n
                code = next(iter(int(x) for x in re.findall(r'"code":\s*(\d+)', str(e))), 0)
                print(f"[{slug}] FAILED for @{user} (attempt {n}, code {code}): {str(e)[:200]}")
                if code in PERMANENT or n >= 3:
                    st["done_comments"].append(c["id"])
    state["last_run"] = now.isoformat()
    if not dry:
        STATE.write_text(json.dumps(state, indent=2) + "\n")
    print(f"done: {sent} sent{' (dry run)' if dry else ''}")
    return 0


if __name__ == "__main__":
    force_dry = (sys.argv[1] == "dry") if len(sys.argv) > 1 else None
    sys.exit(run(dry=True if force_dry else None))
