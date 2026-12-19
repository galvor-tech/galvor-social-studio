"""Post as trial: publishes ONE finished reel to Instagram as a trial reel when a person presses the button.

Nothing here runs on a schedule. The video sits in the private bucket as data/trial/<week>/<reel>.mp4 (+ .jpg cover).
Meta has to download it from a web address, so it gets a signed link that stops working after a short time.
graduation_strategy is MANUAL: Instagram never moves a reel to the main page by itself.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import threading
import time
from urllib.parse import quote

import requests
from flask import Blueprint, g, jsonify, redirect, request

from core import analytics as A
from core.config import DATA
from core.store import now_iso
from v2more import _err, _rd, _who, _wr, start

bp4 = Blueprint("v2trial", __name__)
BUCKET = os.getenv("STATE_BUCKET", "cloud-galvor-social-studio")
IG = "https://graph.instagram.com/v27.0"          # the version Meta's trial reel example uses
FILE = "v2_trial_posts.json"
KINDS = {"video": "mp4", "cover": "jpg"}
MAX_MB = {"video": 300, "cover": 8}
POLL, TRIES, STALE_MIN = 20, 24, 15
_lk = threading.RLock()


class Stop(Exception):
    """A clear message for the person who pressed the button."""


class Unsure(Exception):
    """The request may or may not have gone through."""


def _ids(week, rid):
    if not re.fullmatch(r"w\d{1,3}", str(week or "")) or not re.fullmatch(r"[A-Z]\d{1,3}", str(rid or "")):
        raise Stop("Unknown reel.")
    return week, rid


def _path(week, rid, kind):
    return DATA / "trial" / week / f"{rid}.{KINDS[kind]}"


# ------------------------------------------------------------------ signed links
def _sa():
    h, u = {"Metadata-Flavor": "Google"}, "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/"
    return (requests.get(u + "email", headers=h, timeout=5).text.strip(),
            requests.get(u + "token", headers=h, timeout=5).json()["access_token"])


def _sign_blob(email, token, text):
    import base64
    r = requests.post(f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{email}:signBlob", timeout=15,
                      headers={"Authorization": "Bearer " + token}, json={"payload": base64.b64encode(text.encode()).decode()})
    if r.status_code != 200:
        raise Stop(f"The server could not make a link to the file (code {r.status_code}).")
    return base64.b64decode(r.json()["signedBlob"]).hex()


def signed_url(obj: str, seconds: int, download: str = "") -> str:
    """Google Cloud Storage V4 signed GET link."""
    email, token = _sa()
    now = dt.datetime.now(dt.timezone.utc)
    stamp, scope = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d") + "/auto/storage/goog4_request"
    q = {"X-Goog-Algorithm": "GOOG4-RSA-SHA256", "X-Goog-Credential": f"{email}/{scope}", "X-Goog-Date": stamp,
         "X-Goog-Expires": str(seconds), "X-Goog-SignedHeaders": "host"}
    if download:
        q["response-content-disposition"] = f'attachment; filename="{download}"'
    qs = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in sorted(q.items()))
    uri = f"/{BUCKET}/{quote(obj, safe='/')}"
    canon = f"GET\n{uri}\n{qs}\nhost:storage.googleapis.com\n\nhost\nUNSIGNED-PAYLOAD"
    sig = _sign_blob(email, token, f"GOOG4-RSA-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canon.encode()).hexdigest()}")
    return f"https://storage.googleapis.com{uri}?{qs}&X-Goog-Signature={sig}"


# ------------------------------------------------------------------ Instagram
def _ig(method: str, path: str, **p) -> dict:
    token, _ = A._ig_creds()
    hide = lambda s: str(s).replace(token, "<hidden>")[:220] if token else str(s)[:220]  # noqa: E731
    try:
        r = requests.request(method, f"{IG}/{path}", timeout=60, headers={"Authorization": "Bearer " + token},
                             **({"params": p} if method == "GET" else {"data": p}))
    except requests.RequestException as e:
        raise Unsure(type(e).__name__) from None
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code >= 500:
        raise Unsure(f"Instagram answered {r.status_code}")
    if r.status_code >= 400 or "error" in j:
        e = j.get("error") or {}
        raise Stop("Instagram said: " + hide(e.get("error_user_msg") or e.get("message") or f"error {r.status_code}"))
    return j


def make_container(video: str, cover: str, caption: str, ai: bool) -> str:
    _, uid = A._ig_creds()
    p = {"media_type": "REELS", "video_url": video, "caption": caption, "trial_params": json.dumps({"graduation_strategy": "MANUAL"})}
    if cover:
        p["cover_url"] = cover
    if ai:
        p["is_ai_generated"] = "true"
    return _ig("POST", f"{uid}/media", **p)["id"]


def _state(cid: str) -> tuple[str, str]:
    j = _ig("GET", cid, fields="status_code,status")
    return j.get("status_code") or "", str(j.get("status") or "")[:200]


def wait_ready(cid: str):
    for i in range(TRIES):
        try:
            code, why = _state(cid)
        except Unsure:
            code, why = "", ""
        if code in ("FINISHED", "PUBLISHED"):
            return code
        if code in ("ERROR", "EXPIRED"):
            raise Stop(f"Instagram could not use this video. {why}".strip())
        time.sleep(POLL)
    raise Stop("Instagram is taking too long to read the video. Nothing was posted. Press the button again in a few minutes.")


# ------------------------------------------------------------------ post records
def _rec(week, rid) -> dict:
    return (_rd(FILE, {}).get(week) or {}).get(rid) or {}


def _put(week, rid, **kw):
    with _lk:
        d = _rd(FILE, {})
        d.setdefault(week, {}).setdefault(rid, {}).update(kw, updated=now_iso())
        _wr(FILE, d)


def _busy(r: dict) -> bool:
    if r.get("state") not in ("working", "publishing"):
        return False
    age = dt.datetime.fromisoformat(now_iso()) - dt.datetime.fromisoformat(r["updated"])
    return age < dt.timedelta(minutes=STALE_MIN)


def posted_times(week: str) -> dict:
    """Posted reels win over the page's own copy, so an old open tab cannot erase one."""
    return {k: r["posted_at"] for k, r in (_rd(FILE, {}).get(week) or {}).items() if r.get("state") == "posted" and r.get("posted_at")}


def _posted(week, rid, media_id=None):
    link = None
    if media_id:
        try:
            link = _ig("GET", media_id, fields="permalink").get("permalink")
        except (Stop, Unsure):
            pass
    _put(week, rid, state="posted", error="", media_id=media_id, link=link,
         posted_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))


def run(week, rid, caption, ai):
    try:
        r = _rec(week, rid)
        cid, code = r.get("container"), ""
        if cid and r.get("state") in ("publishing", "unsure"):
            # an earlier press may already have posted it: ask Instagram before doing anything
            try:
                code, _ = _state(cid)
            except Stop as e:
                raise Unsure(str(e)) from None
            if code == "PUBLISHED":
                return _posted(week, rid)
            if code not in ("FINISHED", "ERROR", "EXPIRED"):
                raise Unsure("still working")        # never start a second upload while the first may still go live
        # after an unclear answer, reuse the same upload: Instagram can publish one upload only once
        if code != "FINISHED":
            cid = None
        _put(week, rid, state="working", error="")
        if not cid:
            cover = _path(week, rid, "cover").exists()
            cid = make_container(signed_url(f"data/trial/{week}/{rid}.mp4", 3600),
                                 signed_url(f"data/trial/{week}/{rid}.jpg", 3600) if cover else "", caption, ai)
            _put(week, rid, container=cid)
            wait_ready(cid)
        _put(week, rid, state="publishing")
        _, uid = A._ig_creds()
        try:
            mid = _ig("POST", f"{uid}/media_publish", creation_id=cid)["id"]
        except Unsure:
            time.sleep(POLL)
            if _state(cid)[0] != "PUBLISHED":
                raise
            mid = None
        _posted(week, rid, mid)
    except Stop as e:
        _put(week, rid, state="failed", error=str(e))
    except Unsure:
        s = "unsure" if _rec(week, rid).get("state") in ("publishing", "unsure") else "failed"
        _put(week, rid, state=s, error="Instagram did not answer clearly. Look at the account in the Instagram app before you press again."
             if s == "unsure" else "Instagram did not answer. Nothing was posted. Please try again.")
    except Exception as e:  # noqa: BLE001 - details could hold a signed link
        s = "unsure" if _rec(week, rid).get("state") == "publishing" else "failed"
        _put(week, rid, state=s, error="Something went wrong on our side." + (" Check Instagram before you press again." if s == "unsure" else " Nothing was posted."))
        print("trial post", week, rid, type(e).__name__, flush=True)


# ------------------------------------------------------------------ routes
@bp4.get("/api/v2/trial/reels")
def reels():
    week = request.args.get("week", "w1")
    try:
        _ids(week, "A1")
    except Stop as e:
        return _err(str(e))
    folder, out = DATA / "trial" / week, {}
    for k, r in (_rd(FILE, {}).get(week) or {}).items():
        s = r.get("state")
        if s in ("working", "publishing") and not _busy(r):
            s = "unsure" if s == "publishing" else "failed"
        out[k] = {"state": s, "error": r.get("error") or ("The server restarted part way. Press again." if s != r.get("state") else ""),
                  "link": r.get("link"), "by": r.get("by"), "posted_at": r.get("posted_at")}
    files = {f.name for f in folder.iterdir()} if folder.is_dir() else set()
    for f in files:
        rid, _, ext = f.partition(".")
        for kind, x in KINDS.items():
            if x == ext:
                out.setdefault(rid, {})[kind] = True
    return jsonify(ok=True, reels=out, ready=all(A._ig_creds()))


@bp4.get("/api/v2/trial/file/<week>/<rid>/<kind>")
def file(week, rid, kind):
    try:
        _ids(week, rid)
        if kind not in KINDS or not _path(week, rid, kind).exists():
            return _err("That file is not made yet.", 404)
        return redirect(signed_url(f"data/trial/{week}/{rid}.{KINDS[kind]}", 600, f"galvor-{week}-{rid}.{KINDS[kind]}"))
    except Stop as e:
        return _err(str(e))


@bp4.post("/api/v2/trial/post")
def post():
    u = getattr(g, "user", None) or {}
    if u.get("role") not in ("admin", "approver"):
        return _err("Only an approver or admin can post.", 403)
    if request.headers.get("X-Galvor") != "post":        # a form on another site cannot set this header
        return _err("Please use the button on the page.", 403)
    d = request.get_json(silent=True) or {}
    caption = str(d.get("caption") or "").strip()
    try:
        week, rid = _ids(d.get("week"), d.get("id"))
        if not all(A._ig_creds()):
            raise Stop("Instagram is not connected.")
        S = _rd(f"v2_trial_{week}.json", {})
        if (S.get("st") or {}).get(rid) != "keep":
            raise Stop("Keep this script in step 1 first.")
        if not caption or len(caption) > 2200 or caption.count("#") > 30:
            raise Stop("The caption must have 1 to 2,200 characters and at most 30 hashtags.")
        for kind in KINDS:
            f = _path(week, rid, kind)
            if kind == "video" and not f.exists():
                raise Stop("The reel is not made yet.")
            if f.exists() and f.stat().st_size > MAX_MB[kind] * 1024 * 1024:
                raise Stop(f"The {kind} is over Instagram's {MAX_MB[kind]} MB limit.")
        with _lk:
            r = _rec(week, rid)
            if r.get("state") == "posted" or (S.get("posted") or {}).get(rid):
                raise Stop("This reel is already marked as posted.")
            if _busy(r):
                raise Stop("This reel is already being posted.")
            # keep "publishing"/"unsure" so run() asks Instagram first; updated= makes a second press wait
            _put(week, rid, state=r.get("state") if r.get("state") in ("publishing", "unsure") else "working", error="",
                 by=_who(), caption=caption)
            if not start(f"trial-{week}-{rid}", run, week, rid, caption, bool(d.get("ai"))):
                raise Stop("This reel is already being posted.")
    except Stop as e:
        return _err(str(e))
    with open(DATA / "logs_v2_trial.jsonl", "a", encoding="utf-8") as h:
        h.write(json.dumps({"at": now_iso(), "by": _who(), "week": week, "post": rid}) + "\n")
    return jsonify(ok=True)
