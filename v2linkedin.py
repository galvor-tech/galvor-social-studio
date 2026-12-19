"""LinkedIn sign-in and daily numbers for cms.galvor.ai (19 Dec 2026).

READ ONLY. This file only ever sends GET requests for data: nothing here posts, comments, reacts or messages.
rw_organization_admin (page numbers) is a manage permission by name; LinkedIn has no read-only version of it.
Each person signs in on LinkedIn's own page. The access token is encrypted before it is stored, is never sent
to a browser and never logged. It lasts 60 days; after that the person connects again.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from urllib.parse import quote, urlencode

import requests
from flask import Blueprint, g, jsonify, redirect, request, session

from v2more import PROFILES, _err, _rd, _wr, job, start
from core.store import now_iso

bp3 = Blueprint("v2linkedin", __name__)
CLIENT_ID = os.getenv("LINKEDIN_CLIENT_ID", "77n3fasc3kior7")
REDIRECT = os.getenv("LINKEDIN_REDIRECT", "https://cms.galvor.ai/linkedin/callback")
VERSION = "202611"
API = "https://api.linkedin.com"
ME_SCOPES = ["r_basicprofile", "r_member_postAnalytics", "r_member_profileAnalytics"]
PAGE_SCOPES = ["rw_organization_admin", "r_organization_social"]
FILE = "li_tokens.json"
DAYS, MAX_POSTS, GAP_H = 45, 8, 6          # LinkedIn allows 100 calls a day per person; one sync uses at most about 70
_lk = threading.RLock()


class LIError(Exception):
    pass


# ------------------------------------------------------------------ token storage (encrypted)
def _box():
    from cryptography.fernet import Fernet
    key = os.getenv("STUDIO_SECRET") or ""
    if len(key) < 24:
        raise LIError("The server has no storage key, so LinkedIn cannot be connected.")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"li-token:" + key.encode()).digest()))


def _save_token(mid: str, rec: dict, token: str):
    with _lk:
        d = _rd(FILE, {})
        d[mid] = {**rec, "token": _box().encrypt(token.encode()).decode()}
        _wr(FILE, d)


def _patch(mid: str, **kw):
    with _lk:
        d = _rd(FILE, {})
        if mid in d:
            d[mid].update(kw)
            _wr(FILE, d)


def _live(rec: dict) -> bool:
    return (rec.get("expires") or "") > now_iso()


# ------------------------------------------------------------------ calls
def _get(token: str, path: str, params: str = "") -> dict:
    r = requests.get(f"{API}{path}{'?' + params if params else ''}", timeout=25, headers={
        "Authorization": "Bearer " + token, "LinkedIn-Version": VERSION, "X-Restli-Protocol-Version": "2.0.0"})
    if r.status_code == 401:
        raise LIError("LinkedIn says this connection has ended. Connect again.")
    if r.status_code == 429:
        raise LIError("LinkedIn's daily limit is used up. It tries again tomorrow.")
    if r.status_code >= 400:
        try:
            m = str(r.json().get("message") or "")[:160]
        except ValueError:
            m = ""
        raise LIError(f"LinkedIn answered {r.status_code} for {path.split('/')[-1]}. {m}".strip())
    return r.json()


def _range(a: dt.date, b: dt.date) -> str:
    f = lambda d: f"(year:{d.year},month:{d.month},day:{d.day})"  # noqa: E731
    return f"dateRange=(start:{f(a)},end:{f(b)})"


def _by_day(elements: list, field: str) -> dict:
    out = {}
    for e in elements:
        s = (e.get("dateRange") or {}).get("start") or {}
        if s.get("year"):
            k = dt.date(s["year"], s["month"], s["day"]).isoformat()
            out[k] = out.get(k, 0) + int(e.get(field) or 0)
    return out


def follower_gains(by_day: dict, total: int) -> dict:
    """The docs do not say if the daily figure is new followers or the running total. Values close to the lifetime
    total are running totals, so take the difference from day to day; small values are already the daily gain."""
    if not by_day:
        return {}
    days = sorted(by_day)
    if total > 20 and max(by_day.values()) >= total * .5:
        return {d: max(0, by_day[d] - by_day[p]) for p, d in zip(days, days[1:])}
    return by_day


# ------------------------------------------------------------------ sync: a person
def sync_person(token: str, key: str) -> dict:
    from core import analytics as A
    end = dt.date.today()                        # today is not finished, and the end date is exclusive
    beg = end - dt.timedelta(days=DAYS)
    q = lambda m, agg: _get(token, "/rest/memberCreatorPostAnalytics",  # noqa: E731
                            f"q=me&queryType={m}&aggregation={agg}&{_range(beg, end)}").get("elements") or []
    imp = _by_day(q("IMPRESSION", "DAILY"), "count")
    eng = {}
    for m in ("REACTION", "COMMENT", "RESHARE"):
        for d, v in _by_day(q(m, "DAILY"), "count").items():
            eng[d] = eng.get(d, 0) + v
    el = _get(token, "/rest/memberFollowersCount", "q=me").get("elements") or []
    total = int((el[0] if el else {}).get("memberFollowersCount") or 0)
    fol = follower_gains(_by_day(_get(token, "/rest/memberFollowersCount", "q=dateRange&" + _range(beg, end)).get("elements") or [],
                                 "memberFollowersCount"), total)
    with A._lock:
        data = A._li_store()
        a = A._li_account(data, key)
        _put_days(a, beg, end, {"impressions": imp, "engagements": eng, "new_followers": fol})
        if total:
            a["follower_totals"][(end - dt.timedelta(days=1)).isoformat()] = total
        A._save("linkedin.json", data)
    return {"days": len(imp), "posts": _sync_posts(token, key), "followers": total}


def _put_days(a: dict, beg: dt.date, end: dt.date, fields: dict):
    """Writes each field per day. Quiet days count as 0 only when LinkedIn returned that field at all."""
    d = beg
    while d < end:
        k = d.isoformat()
        row = {f: v.get(k, 0) for f, v in fields.items() if v and (k in v or k > min(v))}
        if row:
            a["daily"].setdefault(k, {}).update(row)
        d += dt.timedelta(days=1)


METRICS = [("IMPRESSION", "impressions"), ("MEMBERS_REACHED", "members_reached"), ("REACTION", "reactions"), ("COMMENT", "comments"),
           ("RESHARE", "reposts"), ("POST_SAVE", "saves"), ("LINK_CLICKS", "clicks")]


def _entity(kind: str, num: str) -> str:
    return f"({'ugc' if kind == 'ugcPost' else 'share'}:{quote(f'urn:li:{kind}:{num}', safe='')})"


def _sync_posts(token: str, key: str) -> int:
    """Totals for the newest posts we know about. LinkedIn does not let apps list a person's posts, so the list is
    the exports plus the weekly read of public posts."""
    from core import analytics as A
    since = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    known = {k: p for k, p in A._li_account(A._li_store(), key)["posts"].items() if (p.get("date") or "") >= since}
    nums = {k.split(":")[-1]: k for k in known}
    todo = [(p["date"], k, None) for k, p in known.items() if k.startswith(("ugcPost:", "share:"))]
    for p in (_rd("v2_own_posts.json", {}).get("posts") or {}).get(key) or []:
        if (p.get("at") or "")[:10] >= since and not any(n in nums for n in p.get("ids") or []):
            act = re.findall(r"activity[-:](\d{15,})", p.get("url") or "")
            ids = [n for n in p.get("ids") or [] if n not in act]
            if ids:
                todo.append(((p["at"])[:10], ids[0], p))
    done = 0
    for date, k, src in sorted(todo, key=lambda x: x[0], reverse=True)[:MAX_POSTS]:
        kinds = [k.split(":")] if src is None else [["share", k], ["ugcPost", k]]
        m, used = {}, None
        for kind, num in kinds:
            try:
                for q, f in METRICS:
                    e = _get(token, "/rest/memberCreatorPostAnalytics",
                             f"q=entity&entity={_entity(kind, num)}&queryType={q}&aggregation=TOTAL").get("elements") or []
                    if e:
                        m[f] = sum(int(x.get("count") or 0) for x in e)
                used = f"{kind}:{num}"
                break
            except LIError as x:
                if "answered 4" not in str(x):     # ended connection or daily limit: stop here
                    raise
        if not used or not m.get("impressions"):
            continue
        m["engagement_rate"] = round(sum(m.get(x) or 0 for x in ("reactions", "comments", "reposts", "saves")) / m["impressions"], 4)
        with A._lock:
            data = A._li_store()
            P = A._li_account(data, key)["posts"]
            old = P.get(used) or {"key": used, "account": key, "date": date, "url": f"https://www.linkedin.com/feed/update/urn:li:{used}",
                                  "title": ((src or {}).get("text") or "").strip().split("\n")[0][:140],
                                  "content_type": (src or {}).get("format") or ""}
            P[used] = {**old, "metrics": {**(old.get("metrics") or {}), **m}, "updated_at": now_iso()}
            A._save("linkedin.json", data)
        done += 1
    return done


# ------------------------------------------------------------------ sync: the Galvor page
def find_page(token: str) -> str | None:
    for e in _get(token, "/rest/organizationAcls", "q=roleAssignee&role=ADMINISTRATOR&state=APPROVED").get("elements") or []:
        urn = e.get("organization") or ""
        o = _get(token, f"/rest/organizations/{urn.split(':')[-1]}")
        if (o.get("vanityName") or "").lower() == "galvorai" or (o.get("localizedName") or "").lower().startswith("galvor"):
            return urn
    return None


def sync_page(token: str, org: str) -> dict:
    from core import analytics as A
    end = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    beg = end - dt.timedelta(days=60)
    ms = lambda d: int(d.timestamp() * 1000)  # noqa: E731
    o = quote(org, safe="")
    iv = f"timeIntervals=(timeRange:(start:{ms(beg)},end:{ms(end)}),timeGranularityType:DAY)"
    day = lambda e: dt.datetime.fromtimestamp(e["timeRange"]["start"] / 1000, dt.timezone.utc).date().isoformat()  # noqa: E731
    rows = {}
    for e in _get(token, "/rest/organizationalEntityShareStatistics", f"q=organizationalEntity&organizationalEntity={o}&{iv}").get("elements") or []:
        rows.setdefault(day(e), {}).update(_share(e.get("totalShareStatistics") or {}))
    for e in _get(token, "/rest/organizationalEntityFollowerStatistics", f"q=organizationalEntity&organizationalEntity={o}&{iv}").get("elements") or []:
        f = e.get("followerGains") or {}
        rows.setdefault(day(e), {})["new_followers"] = int(f.get("organicFollowerGain") or 0) + int(f.get("paidFollowerGain") or 0)
    posts = _get(token, "/rest/posts", f"author={o}&q=author&count=20&sortBy=CREATED").get("elements") or []
    stats = {}
    for kind, field in (("share", "shares"), ("ugcPost", "ugcPosts")):
        urns = [p["id"] for p in posts if f":{kind}:" in p.get("id", "")]
        if urns:
            for e in _get(token, "/rest/organizationalEntityShareStatistics",
                          f"q=organizationalEntity&organizationalEntity={o}&{field}=List({','.join(quote(u, safe='') for u in urns)})").get("elements") or []:
                stats[e.get("share") or e.get("ugcPost")] = _share(e.get("totalShareStatistics") or {})
    n = 0
    with A._lock:
        data = A._li_store()
        a = A._li_account(data, "company")
        for d, r in rows.items():
            a["daily"].setdefault(d, {}).update(r)
        for p in posts:
            m = stats.get(p.get("id"))
            if not m or p.get("lifecycleState") != "PUBLISHED":
                continue
            m = {**m, "engagement_rate": round((m["clicks"] + m["reactions"] + m["comments"] + m["reposts"]) / m["impressions"], 4) if m["impressions"] else 0}
            key = p["id"].replace("urn:li:", "")
            date = dt.datetime.fromtimestamp((p.get("publishedAt") or p.get("createdAt") or 0) / 1000, dt.timezone.utc).date().isoformat()
            title = (p.get("commentary") or "").strip()
            head = _plain(title)[:30]
            # page exports name the same post by another number, so match on the day and the first words
            same = next((k for k, x in a["posts"].items() if k == key or (head and x.get("date") == date and _plain(x.get("title") or "")[:30] == head)), key)
            old = a["posts"].get(same) or {"key": key, "account": "company", "date": date, "title": title[:300], "post_type": "Organic",
                                           "content_type": _kind(p.get("content") or {}), "url": f"https://www.linkedin.com/feed/update/{p['id']}"}
            a["posts"][same] = {**old, "metrics": {**(old.get("metrics") or {}), **m}, "updated_at": now_iso()}
            n += 1
        A._save("linkedin.json", data)
    return {"days": len(rows), "posts": n}


def _plain(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", t.lower())


def _share(t: dict) -> dict:
    n = lambda k: max(0, int(t.get(k) or 0))  # noqa: E731
    return {"impressions": n("impressionCount"), "unique_impressions": n("uniqueImpressionsCount") or n("uniqueImpressionsCounts"),
            "clicks": n("clickCount"), "reactions": n("likeCount"), "comments": n("commentCount"), "reposts": n("shareCount")}


def _kind(c: dict) -> str:
    if "multiImage" in c:
        return "Carousel"
    if "article" in c:
        return "Article"
    u = str((c.get("media") or {}).get("id") or "")
    return "Video" if ":video:" in u else "Document" if ":document:" in u else "Image" if ":image:" in u else "Text"


def sync_one(mid: str) -> str:
    rec = _rd(FILE, {}).get(mid)
    if not rec:
        raise LIError("Not connected.")
    if not _live(rec):
        raise LIError("The 60-day connection ended. Connect again.")
    token = _box().decrypt(rec["token"].encode()).decode()
    out, errs = [], []
    if rec.get("key"):
        try:
            r = sync_person(token, rec["key"])
            out.append(f"{r['days']} days and {r['posts']} posts for {rec['key'].title()}")
        except LIError as e:
            errs.append(str(e))
    if rec.get("page"):
        try:
            r = sync_page(token, rec["page"])
            out.append(f"{r['days']} days and {r['posts']} posts for the Galvor page")
        except LIError as e:
            errs.append("Galvor page: " + str(e))
    _patch(mid, synced=now_iso(), result="; ".join(out), error=" ".join(errs))
    return "; ".join(out + errs)


def sync_all():
    for mid, rec in _rd(FILE, {}).items():
        if _live(rec):
            try:
                print("linkedin sync", rec.get("key") or "page only", sync_one(mid)[:300], flush=True)
            except Exception as e:  # noqa: BLE001
                _patch(mid, error=str(e)[:200] if isinstance(e, LIError) else "The last sync failed.")
                print("linkedin sync failed", rec.get("key"), type(e).__name__, flush=True)


# ------------------------------------------------------------------ sign-in
def _ready() -> bool:
    return bool(os.getenv("LINKEDIN_CLIENT_SECRET"))


@bp3.get("/linkedin/connect")
def connect():
    if not _ready():
        return redirect("/?li=off#performance")
    u = getattr(g, "user", None) or {}
    # LinkedIn cancels the old token when the permissions change, so a reconnect keeps the page if it was there
    page = request.args.get("page") == "1" or any(r.get("page") and r.get("by") == (u.get("email") or "") for r in _rd(FILE, {}).values())
    st = secrets.token_urlsafe(24)
    session["li"] = {"s": st, "t": int(time.time()), "p": page, "u": u.get("email") or ""}
    return redirect("https://www.linkedin.com/oauth/v2/authorization?" + urlencode(
        {"response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT, "state": st,
         "scope": " ".join(ME_SCOPES + (PAGE_SCOPES if page else []))}, quote_via=quote))


@bp3.get("/linkedin/callback")
def callback():
    back = lambda c: redirect(f"/?li={c}#performance")  # noqa: E731
    s = session.pop("li", None) or {}
    u = getattr(g, "user", None) or {}
    if not s or time.time() - s.get("t", 0) > 900 or s.get("u") != (u.get("email") or "") \
            or not hmac.compare_digest(s.get("s", ""), request.args.get("state", "")):
        return back("expired")
    if request.args.get("error") or not request.args.get("code"):
        return back("cancelled")
    try:
        r = requests.post("https://www.linkedin.com/oauth/v2/accessToken", timeout=25, data={
            "grant_type": "authorization_code", "code": request.args["code"], "client_id": CLIENT_ID,
            "client_secret": os.environ["LINKEDIN_CLIENT_SECRET"].strip(), "redirect_uri": REDIRECT})
        tok = r.json() if r.ok else {}
        if not tok.get("access_token"):
            print("linkedin token exchange failed", r.status_code, flush=True)
            return back("failed")
        me = _get(tok["access_token"], "/v2/me")
        slug = (me.get("vanityName") or "").lower()
        key = next((k for k, v in PROFILES.items() if v.rstrip("/").split("/in/")[-1].lower() == slug), None) if slug else None
        org = find_page(tok["access_token"]) if s.get("p") else None
        if not key and not org:
            return back("nobody")                  # not one of the tracked people and not a page admin: keep nothing
        mid = str(me["id"])
        _save_token(mid, {"key": key, "page": org, "by": u.get("email") or "", "name": " ".join(
            x for x in (me.get("localizedFirstName"), me.get("localizedLastName")) if x), "at": now_iso(),
            "expires": (dt.datetime.fromisoformat(now_iso()) + dt.timedelta(seconds=int(tok.get("expires_in") or 5184000))).isoformat()}, tok["access_token"])
        start("linkedin", sync_one, mid)
        return back("ok" if not s.get("p") or org else "nopage")
    except LIError as e:
        print("linkedin callback", str(e)[:200], flush=True)
    except Exception as e:  # noqa: BLE001 - never echo details: they could hold the code or token
        print("linkedin callback", type(e).__name__, flush=True)
    return back("failed")


@bp3.get("/api/v2/linkedin")
def status():
    me = (getattr(g, "user", None) or {})
    L = []
    for mid, r in _rd(FILE, {}).items():
        L.append({"id": hashlib.sha1(mid.encode()).hexdigest()[:10], "name": r.get("name"), "key": r.get("key"), "page": bool(r.get("page")),
                  "expires": r.get("expires"), "live": _live(r), "synced": r.get("synced"), "result": r.get("result"), "error": r.get("error"),
                  "mine": r.get("by") == me.get("email") or me.get("role") == "admin"})
    return jsonify(ok=True, ready=_ready(), rows=L, job=job("linkedin"))


def _find(i):
    return next((m for m in _rd(FILE, {}) if hashlib.sha1(m.encode()).hexdigest()[:10] == i), None)


@bp3.post("/api/v2/linkedin/act")
def act():
    d = request.get_json(silent=True) or {}
    mid = _find(str(d.get("id") or ""))
    me = getattr(g, "user", None) or {}
    if not mid:
        return _err("That connection is gone. Refresh the page.", 404)
    rec = _rd(FILE, {})[mid]
    if rec.get("by") != me.get("email") and me.get("role") != "admin":
        return _err("Only the person who connected it, or an admin, can do that.", 403)
    if d.get("a") == "off":
        try:
            requests.post("https://www.linkedin.com/oauth/v2/revoke", timeout=15, data={
                "client_id": CLIENT_ID, "client_secret": os.environ.get("LINKEDIN_CLIENT_SECRET", "").strip(),
                "token": _box().decrypt(rec["token"].encode()).decode()})
        except Exception:  # noqa: BLE001 - the local copy goes either way
            pass
        with _lk:
            t = _rd(FILE, {})
            t.pop(mid, None)
            _wr(FILE, t)
        return jsonify(ok=True, message="Disconnected. Numbers already saved stay.")
    if d.get("a") == "sync":
        if rec.get("synced") and not rec.get("error") and rec["synced"] > (dt.datetime.fromisoformat(now_iso()) - dt.timedelta(hours=GAP_H)).isoformat():
            return _err("It synced in the last 6 hours. LinkedIn limits how often we can ask.")
        ok = start("linkedin", sync_one, mid)
        return jsonify(ok=True, message="Reading LinkedIn. This takes about a minute." if ok else "A sync is already running.")
    return _err("Unknown action.")
