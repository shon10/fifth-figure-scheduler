#!/usr/bin/env python3
"""The Fifth Figure: post each night's Reel to Instagram at its slot, from GitHub Actions (clock.yml).

This repo is public, so everything that would spoil a night is encrypted with FF_MEDIA_KEY (a repo secret):
queue.enc holds the nights' times, captions and comments; the release `media` holds the videos.

  python poster.py gate                  is a night due? (GITHUB_OUTPUT: run, night, asset, mode)
  python poster.py stage   --night N     decrypt the video into _site/ under a random name, check the checksum
  python poster.py prepare --night N     Instagram fetches it from Pages: unpublished Reel, AI label on
  python poster.py publish --night N     at the slot: not already up? publish, check AI label, post the comment

Never prints captions, comments or the temporary video link: the run logs are public.
Problems that must not pass silently go to .ci/alerts.txt; the workflow fails on them (GitHub emails you).
"""
import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CI = os.path.join(HERE, ".ci")
QUEUE = os.path.join(HERE, "queue.enc")
POSTED = os.path.join(HERE, "posted.json")
RUN = os.path.join(CI, "run.json")
ALERTS = os.path.join(CI, "alerts.txt")
GRAPH = "https://graph.instagram.com/v23.0"
USERNAME = "the.fifth.figure"
PAGES = "https://shon10.github.io/fifth-figure-scheduler"
LEAD = dt.timedelta(minutes=40)        # a run this long before the slot stages and prepares, then waits
LATE_LIMIT = dt.timedelta(hours=20)    # after this a night is "missed" (post it by hand), never posted late
TOKEN_WARN = dt.timedelta(days=45)     # Instagram tokens last 60 days
MAGIC = b"FF1\0"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


class MetaError(Exception):
    pass


# ------------------------------------------------------------------ helpers
def now():
    return dt.datetime.now(dt.timezone.utc)


def ist(t):
    return t.astimezone(IST).strftime("%a %d %b %H:%M IST")


def alert(msg):
    print(f"::error title=The Fifth Figure::{msg}", flush=True)
    os.makedirs(CI, exist_ok=True)
    with open(ALERTS, "a") as f:
        f.write(msg + "\n")


def output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    for k, v in kv.items():
        print(f"  {k}={v}")
        if path:
            with open(path, "a") as f:
                f.write(f"{k}={v}\n")


def key():
    raw = os.environ.get("FF_MEDIA_KEY", "").strip()
    if not raw:
        raise SystemExit("FF_MEDIA_KEY secret is missing.")
    return base64.b64decode(raw)


def encrypt(data, k):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    return MAGIC + nonce + AESGCM(k).encrypt(nonce, data, MAGIC)


def decrypt(blob, k=None):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if blob[:4] != MAGIC:
        raise SystemExit("Not an encrypted Fifth Figure file.")
    return AESGCM(k or key()).decrypt(blob[4:16], blob[16:], MAGIC)


def load_queue():
    return json.loads(decrypt(open(QUEUE, "rb").read()))["nights"]


def night(n):
    for x in load_queue():
        if x["night"] == n:
            return x
    raise SystemExit(f"Night {n} isn't in the queue.")


def load_posted():
    return json.load(open(POSTED)) if os.path.exists(POSTED) else {}


def save_posted(p):
    json.dump(p, open(POSTED, "w"), indent=2, sort_keys=True)
    open(POSTED, "a").write("\n")


def load_run():
    return json.load(open(RUN)) if os.path.exists(RUN) else {}


def save_run(r):
    os.makedirs(CI, exist_ok=True)
    json.dump(r, open(RUN, "w"))


def call(method, url, params=None, timeout=120):
    data = None
    if params:
        if method == "GET":
            url += "?" + urllib.parse.urlencode(params)
        else:
            data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            err = json.loads(body).get("error", {})
            msg = f"{err.get('message', body)} (code {err.get('code')})"
        except ValueError:
            msg = body[:300]
        raise MetaError(f"HTTP {e.code}: {msg}") from None


def account():
    tok = os.environ.get("IG_TOKEN", "").strip()
    if not tok:
        raise MetaError("IG_TOKEN secret is missing: double-click 'Send Instagram token to GitHub.command' on the Mac")
    me = call("GET", f"{GRAPH}/me", {"fields": "user_id,username", "access_token": tok})
    if me.get("username", "").lower() != USERNAME:
        raise MetaError(f"the token is for @{me.get('username')}, not @{USERNAME}")
    return tok, str(me.get("user_id") or me["id"])


def already_up(tok, ig, n):
    """Our own recent posts: is this night already on the account (e.g. a lost publish response)?"""
    first = n["caption"].split("\n")[0].strip()
    tag = f"Night {n['night']:02d}."
    r = call("GET", f"{GRAPH}/{ig}/media", {"fields": "id,caption,permalink", "limit": 25, "access_token": tok})
    for m in r.get("data", []):
        cap = m.get("caption") or ""
        if cap.startswith(first) and tag in cap:
            return m
    return None


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------ commands
def cmd_gate(a):
    t = now()
    sent = os.environ.get("IG_TOKEN_SENT_AT", "").strip()
    if sent:
        age = t - dt.datetime.fromisoformat(sent)
        if age > TOKEN_WARN:
            alert(f"The Instagram token in GitHub is {age.days} days old and stops working at 60. On the Mac, double-click "
                  "'Check connections.command', then 'Send Instagram token to GitHub.command'.")
    queue = sorted(load_queue(), key=lambda x: x["night"])
    rehearse = os.environ.get("REHEARSE_NIGHT", "").strip()
    if rehearse:
        if not rehearse.isdigit():
            raise SystemExit("rehearse_night must be a night number.")
        n = night(int(rehearse))
        print(f"gate: REHEARSAL of Night {n['night']} (stage + prepare, never publish)")
        output(run="true", night=n["night"], asset=n["asset"], mode="rehearse")
        return
    posted, changed, due = load_posted(), False, None
    for n in queue:
        k = str(n["night"])
        if posted.get(k, {}).get("state") in ("published", "missed"):
            continue
        slot = dt.datetime.fromisoformat(n["publish_at"])
        if t > slot + LATE_LIMIT:
            posted[k] = {"state": "missed", "slot": n["publish_at"], "noticed_at": t.isoformat()}
            changed = True
            alert(f"Night {k} wasn't posted to Instagram within 20 h of {ist(slot)}. Post it by hand in the app "
                  "(with the AI label) if you want it up.")
            continue
        if t >= slot - LEAD:
            due = n
            break
    if changed:
        save_posted(posted)
    if not due:
        upcoming = [n for n in queue if str(n["night"]) not in posted]
        nxt = f"next: Night {upcoming[0]['night']} at {ist(dt.datetime.fromisoformat(upcoming[0]['publish_at']))}" \
            if upcoming else "queue is empty: add the next nights (cloud_queue.py push)"
        print(f"gate: nothing due ({nxt})")
        output(run="false")
        return
    print(f"gate: Night {due['night']} due at {ist(dt.datetime.fromisoformat(due['publish_at']))}")
    output(run="true", night=due["night"], asset=due["asset"], mode="post")


def cmd_stage(a):
    n = night(a.night)
    data = decrypt(open(os.path.join(CI, n["asset"]), "rb").read())
    if sha256(data) != n["sha256"]:
        raise SystemExit(f"Night {a.night}: decrypted video isn't the approved file. Nothing staged.")
    name = secrets.token_urlsafe(24) + ".mp4"
    for d in ("_site", "_site_empty"):
        os.makedirs(os.path.join(HERE, d), exist_ok=True)
        with open(os.path.join(HERE, d, "index.html"), "w") as f:
            f.write("<!doctype html><title>.</title>\n")
    with open(os.path.join(HERE, "_site", name), "wb") as f:
        f.write(data)
    save_run({"night": a.night, "url": f"{PAGES}/{name}"})
    print(f"stage: Night {a.night} decrypted and checked ({len(data) / 1e6:.1f} MB)")


def cmd_prepare(a):
    run, n, rehearse = load_run(), night(a.night), a.mode == "rehearse"
    k = str(a.night)
    try:
        tok, ig = account()
        found = already_up(tok, ig, n)
        if found:
            if rehearse:
                print(f"prepare: Night {k} is already on the account; rehearsal stops here")
            else:
                p = load_posted()
                p[k] = {"state": "published", "media_id": found["id"], "permalink": found.get("permalink", ""),
                        "slot": n["publish_at"], "found_existing": True}
                save_posted(p)
                print(f"prepare: Night {k} is already on the account ({found.get('permalink')}); not posting again")
            run["skip"] = True
            save_run(run)
            return
        # wait until Pages serves exactly the approved file
        for i in range(30):
            try:
                with urllib.request.urlopen(run["url"], timeout=120) as r:
                    if sha256(r.read()) == n["sha256"]:
                        break
            except urllib.error.URLError:
                pass
            time.sleep(10)
        else:
            raise MetaError("GitHub Pages didn't serve the video within 5 minutes")
        print("prepare: public copy matches the approved file")
        box = call("POST", f"{GRAPH}/{ig}/media", {
            "media_type": "REELS", "video_url": run["url"], "caption": n["caption"],
            "share_to_feed": "true", "is_ai_generated": "true", "access_token": tok})
        cid = box["id"]
        for i in range(60):
            st = call("GET", f"{GRAPH}/{cid}", {"fields": "status_code,status", "access_token": tok})
            if st.get("status_code") == "FINISHED":
                break
            if st.get("status_code") in ("ERROR", "EXPIRED"):
                raise MetaError(f"Instagram couldn't process the video: {st.get('status')}")
            time.sleep(10)
        else:
            raise MetaError("Instagram was still processing the video after 10 minutes")
        run["container_id"] = cid
        save_run(run)
        print(f"prepare: Instagram has the video; unpublished Reel ready ({'rehearsal, will not publish' if rehearse else 'publishes at the slot'})")
    except MetaError as e:
        alert(f"Night {k}: Instagram prepare failed: {e}")
        raise SystemExit(1)


def cmd_publish(a):
    run, n = load_run(), night(a.night)
    k = str(a.night)
    if a.mode == "rehearse":
        print("publish: rehearsal, nothing published")
        return
    if run.get("skip"):
        print("publish: nothing to do")
        return
    slot = dt.datetime.fromisoformat(n["publish_at"])
    wait = (slot - now()).total_seconds()
    if wait > 0:
        print(f"publish: waiting {wait / 60:.1f} min for {ist(slot)}", flush=True)
        time.sleep(wait)
    try:
        tok, ig = account()
        found = already_up(tok, ig, n)
        if found:
            p = load_posted()
            p[k] = {"state": "published", "media_id": found["id"], "permalink": found.get("permalink", ""),
                    "slot": n["publish_at"], "found_existing": True}
            save_posted(p)
            print(f"publish: Night {k} is already on the account; not posting again")
            return
        st = call("GET", f"{GRAPH}/{run['container_id']}", {"fields": "status_code", "access_token": tok})
        if st.get("status_code") != "FINISHED":
            raise MetaError(f"the prepared Reel is {st.get('status_code')}")
        mid = call("POST", f"{GRAPH}/{ig}/media_publish", {"creation_id": run["container_id"], "access_token": tok})["id"]
    except MetaError as e:
        alert(f"Night {k}: Instagram publish failed: {e}. The next run tries again.")
        raise SystemExit(1)
    late = max(0, (now() - slot).total_seconds() / 60)
    p = load_posted()
    p[k] = {"state": "published", "media_id": mid, "slot": n["publish_at"], "published_at": now().isoformat(),
            "minutes_late": round(late)}
    save_posted(p)
    try:
        info = call("GET", f"{GRAPH}/{mid}", {"fields": "permalink,is_ai_generated", "access_token": tok})
    except MetaError:
        info = call("GET", f"{GRAPH}/{mid}", {"fields": "permalink", "access_token": tok})
    p[k]["permalink"] = info.get("permalink", "")
    p[k]["ai_label"] = info.get("is_ai_generated")
    save_posted(p)
    print(f"publish: Night {k} is live {p[k]['permalink']}" + (f" ({late:.0f} min late)" if late > 5 else ""))
    if info.get("is_ai_generated") is not True:
        alert(f"Night {k} is live on Instagram but Instagram didn't confirm the AI label "
              f"(is_ai_generated={info.get('is_ai_generated')}). Check the post and add the label in the app if it's missing.")
    try:
        call("POST", f"{GRAPH}/{mid}/comments", {"message": n["comment"], "access_token": tok})
        p[k]["commented"] = True
        save_posted(p)
        print(f"publish: comment posted on Night {k} (pin it in the app)")
    except MetaError as e:
        alert(f"Night {k} is live, but the comment couldn't be posted ({e}). Post and pin it by hand.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("gate")
    for name in ("stage", "prepare", "publish"):
        s = sub.add_parser(name)
        s.add_argument("--night", type=int, required=True)
        s.add_argument("--mode", choices=("post", "rehearse"), default="post")
    a = ap.parse_args()
    {"gate": cmd_gate, "stage": cmd_stage, "prepare": cmd_prepare, "publish": cmd_publish}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
