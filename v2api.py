"""JSON API for the new dashboard (static/v2/index.html), 18 Dec 2026.

It reads and writes the Studio's own post store (content/<platform>/.../post.json), so the old Studio
(/old) and the new dashboard always show the same posts. Workflow stage of a post (field post["v2"]):

  plan      -> idea waiting for approval              (v2.idea unset)
  scripts   -> idea approved, words waiting           (v2.idea == ok, script decision != use)
  creatives -> words approved, visual waiting          (image/carousel/reel/video only)
  ready     -> everything approved, waiting to be posted by hand
  posted    -> status published (with the post link)
"""
from __future__ import annotations

import datetime as dt
import json

from flask import Blueprint, current_app, g, jsonify, request

from core import team as teamlib
from core.config import DATA
from core.lint import has_errors, lint_post
from core.store import all_posts, get_post, now_iso, save_post

bp = Blueprint("v2api", __name__)

VISUAL = ("image", "carousel", "reel", "video", "story", "document")
IG_WHO = {"reel": "IG reel"}
VOICE_WHO = {"sunil": "Sunil", "raj": "Raj", "shrutik": "Shrutik", "company": "Galvor LinkedIn"}
REJECTS = DATA / "v2_rejections.json"


def can_ok(u, p) -> bool:
    """New flow has no separate "send for review" step: approvers, admins and QC can approve directly."""
    return bool(u) and (u.get("role") in ("admin", "approver") or teamlib.can_approve(u, p))


def _actor() -> str:
    u = getattr(g, "user", None) or {}
    return u.get("name") or u.get("email") or "Someone"


def who(p: dict) -> str:
    if p.get("platform") == "instagram":
        return IG_WHO.get(p.get("format"), "IG post")
    if p.get("platform") == "newsletter":
        return "Decoded"
    return VOICE_WHO.get(p.get("voice"), (p.get("voice") or "company").title())


def stage(p: dict) -> str:
    v = p.get("v2") or {}
    st = p.get("status")
    if st == "published":
        return "posted"
    if st == "skipped":
        return "skipped"
    if st in ("approved", "scheduled") and (v.get("creative") == "ok" or p.get("format") not in VISUAL):
        return "ready"
    if not v.get("idea") and st in ("idea", "draft"):
        return "plan"
    script_ok = v.get("script") == "ok" or (p.get("script_decision") or {}).get("choice") == "use" \
        or st in ("designed", "in_review", "approved", "scheduled")
    if not script_ok:
        return "scripts"
    if p.get("format") in VISUAL and v.get("creative") != "ok":
        return "creatives"
    return "ready"


def fresh(p: dict) -> bool:
    """Fresh start (user, 18 Dec 2026): only posts made in the new flow, never the old Studio's posts or plan."""
    return bool((p.get("v2") or {}).get("fresh"))


def _img_urls(p: dict) -> list[str]:
    return [f"/media/{p['id']}/{f.split('/')[-1]}" for f in (p.get("images") or [])]


def view(p: dict, full: bool = True) -> dict:
    issues = lint_post(p)
    out = {
        "id": p["id"], "who": who(p), "platform": p.get("platform"), "voice": p.get("voice"), "date": p.get("date"),
        "time": p.get("time"), "title": p.get("title") or p.get("hook") or "(untitled)", "format": p.get("format"),
        "pillar": p.get("pillar"), "status": p.get("status"), "stage": stage(p), "v2": p.get("v2") or {},
        "url": p.get("published_url") or "", "series": p.get("series") or "",
        "errors": [i["message"] for i in issues if i["severity"] == "error"],
        "warns": [i["message"] for i in issues if i["severity"] == "warn"],
    }
    if full:
        out.update({
            "hook": p.get("hook") or "", "caption": p.get("caption") or "", "first_comment": p.get("first_comment") or "",
            "hashtags": p.get("hashtags") or [], "slides": [{k: v for k, v in s.items() if k not in ("bg", "image")}
                                                            for s in ((p.get("creative") or {}).get("slides") or [])],
            "script": p.get("script"), "images": _img_urls(p), "notes": p.get("notes") or "",
            "feedback": (p.get("feedback") or [])[-5:], "can_approve": can_ok(getattr(g, "user", None), p),
        })
    return out


def _monday(s: str | None) -> dt.date:
    if s:
        d = dt.date.fromisoformat(s)
    else:
        t = dt.date.today()
        # from Thursday on, the week being prepared is next week
        d = t + dt.timedelta(days=7) if t.weekday() >= 3 else t
    return d - dt.timedelta(days=d.weekday())


# ------------------------------------------------------------------ reads
@bp.get("/api/v2/me")
def me():
    u = getattr(g, "user", None) or {}
    return jsonify(ok=True, name=u.get("name"), email=u.get("email"), role=u.get("role"),
                   can_edit=teamlib.can_edit(u), qc=teamlib.is_qc(u))


@bp.get("/api/v2/workflow")
def workflow():
    mon = _monday(request.args.get("week"))
    fri = mon + dt.timedelta(days=4)
    posts = [p for p in all_posts() if p.get("platform") != "newsletter" and fresh(p)]
    week = [p for p in posts if mon.isoformat() <= p.get("date", "") <= fri.isoformat()]
    # anything older that is still unfinished stays visible so nothing gets lost
    late = [p for p in posts if p.get("date", "") < mon.isoformat() and p.get("date", "") >= (mon - dt.timedelta(days=14)).isoformat()
            and stage(p) in ("plan", "scripts", "creatives", "ready")]
    rows = [view(p) for p in sorted(week, key=lambda p: (p.get("date", ""), p.get("time", "")))]
    try:
        from core import weekplan
        wp = weekplan.status()
    except Exception as e:  # noqa: BLE001
        wp = {"error": str(e)}
    return jsonify(ok=True, week=mon.isoformat(), days=[(mon + dt.timedelta(days=i)).isoformat() for i in range(5)],
                   posts=rows, weekplan=wp,
                   counts={s: sum(r["stage"] == s for r in rows) for s in ("plan", "scripts", "creatives", "ready", "posted")})


@bp.get("/api/v2/calendar")
def calendar():
    month = request.args.get("month") or dt.date.today().strftime("%Y-%m")
    rows = [view(p, full=False) for p in all_posts() if fresh(p) and (p.get("date") or "").startswith(month)]
    rows.sort(key=lambda r: (r["date"], r["time"] or ""))
    return jsonify(ok=True, month=month, posts=rows)


# ------------------------------------------------------------------ actions
def _err(msg, code=400):
    return jsonify(ok=False, error=msg), code


@bp.post("/api/v2/post/<pid>/action")
def action(pid):
    u = getattr(g, "user", None)
    if not teamlib.can_edit(u):
        return _err("You do not have edit rights.", 403)
    p = get_post(pid)
    if not p or not fresh(p):
        return _err("Post not found", 404)
    d = request.get_json(silent=True) or {}
    a = d.get("a")
    v = p.setdefault("v2", {})
    note = (d.get("note") or "").strip()
    who_ = _actor()

    def fb(text):
        p.setdefault("feedback", []).append({"id": now_iso(), "by": who_, "at": now_iso(), "text": text, "open": True})

    if a == "idea_ok":
        v["idea"] = "ok"; v["idea_by"] = who_
        if p.get("status") == "idea":
            p["status"] = "draft"
        msg = "Approved. It moves to Scripts."
    elif a == "idea_no":
        if not note:
            return _err("Say why in one line.")
        v["idea"] = "no"; v["idea_why"] = note
        p["status"] = "skipped"
        rej = json.loads(REJECTS.read_text(encoding="utf-8")) if REJECTS.exists() else []
        rej.append({"at": now_iso(), "by": who_, "title": p.get("title"), "who": who(p), "why": note})
        REJECTS.write_text(json.dumps(rej[-200:], indent=1, ensure_ascii=False), encoding="utf-8")
        msg = "Rejected. The reason feeds the next plan."
    elif a == "edit":
        if "caption" in d and (p.get("caption") or "").strip() and d["caption"].strip() != p["caption"].strip():
            v.setdefault("edits", []).append({"at": now_iso(), "by": who_, "before": p["caption"], "after": d["caption"]})
            v["edits"] = v["edits"][-10:]   # the Voices tab learns from these
        for k in ("caption", "first_comment", "hook", "title"):
            if k in d:
                p[k] = d[k]
        if p.get("status") in ("approved", "scheduled"):
            p["status"] = "draft"; v.pop("script", None); v.pop("creative", None)
        msg = "Saved."
    elif a == "script_ok":
        if not can_ok(u, p):
            return _err("Only the assigned reviewer or an admin can approve this.", 403)
        errs = [i["message"] for i in lint_post(p) if i["severity"] == "error" and i["field"] != "images"]
        if errs:
            return _err("Fix first: " + "; ".join(errs))
        v["idea"] = v.get("idea") or "ok"
        v["script"] = "ok"; v["script_by"] = who_
        p["script_decision"] = {"choice": "use", "by": who_, "at": now_iso()}
        if p.get("format") not in VISUAL:
            p["status"] = "approved"; v["creative"] = "n/a"
            msg = "Approved. It is in Ready to post."
        else:
            if p.get("status") == "idea":
                p["status"] = "draft"
            msg = "Approved. The creative is next."
            try:
                from core import playbook
                if p.get("format") in ("reel", "video", "story"):
                    playbook.queue_media(p)
                    msg = "Approved. The reel brief is queued for production."
            except Exception:  # noqa: BLE001
                pass
    elif a == "script_back":
        v.pop("script", None)
        p["script_decision"] = {"choice": "pending", "by": who_, "at": now_iso()}
        if p.get("status") in ("approved", "scheduled", "in_review", "designed"):
            p["status"] = "draft"
        fb(note or "Sent back from the dashboard")
        msg = "Sent back with your note."
    elif a == "render":
        from core.render import render_post
        from core.store import folder_of
        if p.get("format") not in ("image", "carousel", "document"):
            return _err("Reels and videos are made in production, not here.")
        if stage(p) != "creatives":
            return _err("Approve the script first. Visuals are made only after the words are approved.")
        if not (p.get("creative") or {}).get("slides"):
            return _err("This post has no slides to render yet.")
        try:
            p["images"] = render_post(p, folder_of(p))
        except Exception as e:  # noqa: BLE001
            return _err(f"Render failed: {e}", 500)
        if p.get("status") in ("idea", "draft"):
            p["status"] = "designed"
        msg = "Rendered. Review it below."
    elif a == "creative_ok":
        if not can_ok(u, p):
            return _err("Only the assigned reviewer or an admin can approve this.", 403)
        if not p.get("images") and p.get("format") in ("image", "carousel", "document"):
            return _err("Render it first.")
        errs = [i["message"] for i in lint_post(p) if i["severity"] == "error"]
        if errs:
            return _err("Fix first: " + "; ".join(errs))
        v["creative"] = "ok"; v["creative_by"] = who_
        p["status"] = "approved"
        msg = "Approved. It is in Ready to post."
    elif a == "creative_no":
        v["creative"] = "no"
        fb(note or "Creative sent back from the dashboard")
        if p.get("status") in ("approved", "scheduled", "designed"):
            p["status"] = "draft"
        msg = "Sent back for a new version."
    elif a == "posted":
        if stage(p) not in ("ready", "posted"):
            return _err("Approve the script (and creative) before marking it posted.")
        url = (d.get("url") or "").strip()
        if not url.startswith("http"):
            return _err("Paste the post link first.")
        p["status"] = "published"; p["published_url"] = url; p["published_at"] = now_iso()
        p.pop("due", None)
        msg = "Posted. Tracking starts now."
    elif a == "move":
        nd = (d.get("date") or "").strip()
        try:
            day = dt.date.fromisoformat(nd)
        except ValueError:
            return _err("Bad date.")
        if day.weekday() > 4:
            return _err("Posting is Monday to Friday only.")
        old = p["date"]
        p["date"] = nd; p["reminders"] = {}; p.pop("due", None)
        if d.get("time"):
            p["time"] = d["time"]
        note = f"{who_}: moved from {old} to {nd} on the dashboard"
        saved = save_post(p, note=note)
        return jsonify(ok=True, post=view(saved), message=f"Moved to {day.strftime('%a %d %b')}.")
    else:
        return _err("Unknown action.")
    saved = save_post(p, note=f"{who_}: dashboard {a}" + (f" ({note})" if note else ""))
    return jsonify(ok=True, post=view(saved), message=msg)


@bp.post("/api/v2/plan/run")
def plan_run():
    from core import weekplan
    if not teamlib.can_edit(getattr(g, "user", None)):
        return _err("You need edit rights to plan the week.", 403)
    r = weekplan.start(_actor())
    return jsonify(**r), (200 if r.get("ok") else 400)


@bp.get("/api/v2/plan/estimate")
def plan_estimate():
    from core import weekplan
    return jsonify(ok=True, **weekplan.estimate())


# ------------------------------------------------------------------ performance (real numbers)
PERF_ACCTS = {"Sunil": ("li", "sunil"), "Raj": ("li", "raj"), "Shrutik": ("li", "shrutik"),
              "Galvor LinkedIn": ("li", "company"), "Galvor Instagram": ("ig", None)}


def _n(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


@bp.get("/api/v2/perf")
def perf():
    """Daily series + posts for the Performance tab and Home, from the Studio's analytics store:
    LinkedIn = imported exports (data/analytics/linkedin.json), Instagram = Graph API sync (instagram.json).
    Old posts' real results are history, not the old plan, so they are used here as baselines."""
    import v2more
    from core import analytics as A
    days_n = int(request.args.get("days", 90))
    end = dt.date.today() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=days_n - 1)
    idx = lambda s: (dt.date.fromisoformat(s[:10]) - start).days  # noqa: E731
    out = {}
    li = A._li_store().get("accounts") or {}
    for name, (plat, key) in PERF_ACCTS.items():
        z = lambda: [0] * days_n  # noqa: E731
        ser = {k: z() for k in (("imp", "reach", "react", "com", "rep", "fol", "clk") if plat == "li"
                                else ("imp", "reach", "like", "com", "save", "share", "fol", "clk"))}
        posts, last, has = [], None, False
        if plat == "li":
            acc = li.get(key) or {}
            daily = acc.get("daily") or {}
            for d, m in daily.items():
                i = idx(d)
                if 0 <= i < days_n:
                    has = True
                    ser["imp"][i] += _n(m.get("impressions"))
                    ser["fol"][i] += _n(m.get("new_followers"))
                    ser["clk"][i] += _n(m.get("clicks"))
                    if key == "company":
                        ser["reach"][i] += _n(m.get("unique_impressions"))
                        ser["react"][i] += _n(m.get("reactions")); ser["com"][i] += _n(m.get("comments")); ser["rep"][i] += _n(m.get("reposts"))
            last = max(daily) if daily else None
            ps = acc.get("posts") or []
            ps = list(ps.values()) if isinstance(ps, dict) else ps
            for p in ps:
                if not isinstance(p, dict) or not p.get("date"):
                    continue
                i = idx(p["date"])
                if not (0 <= i < days_n):
                    continue
                m = p.get("metrics") or {}
                imp = _n(m.get("impressions"))
                eng = _n(m.get("engagements")) or (_n(m.get("reactions")) + _n(m.get("comments")) + _n(m.get("reposts")))
                if key != "company":
                    ser["react"][i] += _n(m.get("reactions")); ser["com"][i] += _n(m.get("comments")); ser["rep"][i] += _n(m.get("reposts"))
                    ser["reach"][i] += _n(m.get("members_reached"))
                title = (p.get("title") or p.get("slug_text") or "").strip().split("\n")[0][:110] or "LinkedIn post"
                posts.append({"i": i, "t": title, "f": (p.get("content_type") or ("Repost" if p.get("post_type") == "Repost" else "Post")),
                              "v": round(imp), "er": round(eng / imp * 100, 1) if imp else 0, "pl": "", "ck": round(_n(m.get("clicks"))),
                              "url": p.get("url") or ""})
        else:
            ig = A._ig_store()
            daily = ig.get("daily") or {}
            for d, m in daily.items():
                i = idx(d)
                if 0 <= i < days_n:
                    has = True
                    ser["clk"][i] += _n(m.get("website_clicks"))
                    ser["fol"][i] += _n(m.get("new_followers"))
            last = (ig.get("last_synced") or "")[:10] or None
            for mid, md in (ig.get("media") or {}).items():
                ts = md.get("timestamp") or ""
                if not ts:
                    continue
                i = idx(ts)
                if not (0 <= i < days_n):
                    continue
                m = md.get("latest") or {}
                v = _n(m.get("views")); inter = _n(m.get("total_interactions"))
                # account-level daily views are partial in the Instagram-login API, so plays and reach come
                # from each post, spread over its first days the way reels are watched (55/25/12/8 %)
                for j, fr in enumerate((.55, .25, .12, .08)):
                    if i + j < days_n:
                        ser["imp"][i + j] += v * fr; ser["reach"][i + j] += _n(m.get("reach")) * fr
                ser["like"][i] += _n(m.get("likes")); ser["com"][i] += _n(m.get("comments"))
                ser["save"][i] += _n(m.get("saves")); ser["share"][i] += _n(m.get("shares")); ser["fol"][i] += _n(m.get("follows"))
                f = {"REELS": "Reel", "FEED": "Carousel" if md.get("media_type") == "CAROUSEL_ALBUM" else "Image"}.get(md.get("media_product_type"), "Post")
                cap = (md.get("caption") or "").strip().split("\n")[0][:110] or "Instagram post"
                posts.append({"i": i, "t": cap, "f": f, "v": round(v), "er": round(inter / v * 100, 1) if v else 0, "pl": "",
                              "tm": ts, "ck": 0, "url": md.get("permalink") or "", "reach": _n(m.get("reach")),
                              "avg_watch_s": round(_n(m.get("avg_watch_time_ms")) / 1000, 1) if m.get("avg_watch_time_ms") else None})
            has = has or bool(posts)
        out[name] = {"p": plat, "has": has, "last": last, "ser": ser, "posts": v2more.enrich(name, sorted(posts, key=lambda x: x["i"]))}
    return jsonify(ok=True, start=start.isoformat(), end=end.isoformat(), n=days_n, accounts=out)


# ------------------------------------------------------------------ research (daily scan results)
PICKS = DATA / "v2_research_picks.json"


def _picks() -> dict:
    return json.loads(PICKS.read_text(encoding="utf-8")) if PICKS.exists() else {}


@bp.get("/api/v2/research")
def research():
    """Real items from the daily Discover scan. 'x' = engagement against the median of the same source,
    so a post is compared with what that source normally returns (Google results carry no engagement)."""
    from statistics import median
    from core import discover as D
    db = D._db()
    items = db.get("items") or {}
    items = list(items.values()) if isinstance(items, dict) else list(items)
    by_src = {}
    for it in items:
        if (it.get("source_kind") or it.get("kind")) != "google" and (it.get("engagement") or 0) > 0:
            by_src.setdefault(it.get("source"), []).append(it["engagement"])
    meds = {k: median(v) for k, v in by_src.items() if len(v) >= 3}
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=int(request.args.get("days", 10)))).isoformat()
    picks = _picks()
    out = []
    for it in items:
        if it.get("hidden") or not it.get("relevant", True):
            continue
        if (it.get("fetched_at") or "") < cutoff:
            continue
        kind = it.get("source_kind") or it.get("kind") or ""
        m = meds.get(it.get("source"))
        x = round((it.get("engagement") or 0) / m, 1) if m and kind != "google" else None
        out.append({"id": it["id"], "kind": kind, "source": it.get("source"), "url": it.get("url"), "author": it.get("author"),
                    "title": (it.get("title") or it.get("text") or "")[:160], "text": (it.get("text") or "")[:400],
                    "posted_at": it.get("posted_at"), "views": it.get("views"), "likes": it.get("likes"),
                    "comments": it.get("comments"), "score": it.get("score"), "relevance": it.get("relevance"),
                    "x": x, "picked": it["id"] in picks, "fetched_at": it.get("fetched_at")})
    out.sort(key=lambda r: (r["x"] or 0, r["score"] or 0), reverse=True)
    scans = db.get("scans") or []
    last = scans[-1] if scans else None
    if last:
        last = {k: last.get(k) for k in ("started_at", "finished_at", "trigger", "sources", "seen", "new")} | {
            "errors": [{"source": e.get("source"), "error": str(e.get("error"))[:160]} for e in (last.get("errors") or [])]}
    from core.config import load_settings
    s = load_settings()
    return jsonify(ok=True, items=out, last_scan=last, auto=bool(s.get("discover_auto")),
                   scan_time_utc=s.get("discover_scan_time"), cap_usd=s.get("discover_daily_cap_usd"))


@bp.post("/api/v2/research/pick")
def research_pick():
    if not teamlib.can_edit(getattr(g, "user", None)):
        return _err("You do not have edit rights.", 403)
    from core import discover as D
    d = request.get_json(silent=True) or {}
    iid = d.get("id")
    it = (D.get_items([iid]) or [None])[0]
    if not it:
        return _err("Item not found", 404)
    picks = _picks()
    if d.get("on", True):
        picks[iid] = {"at": now_iso(), "by": _actor(), "title": (it.get("title") or it.get("text") or "")[:200],
                      "url": it.get("url"), "source": it.get("source"), "text": (it.get("text") or "")[:600]}
        msg = "Added to next week's plan research."
    else:
        picks.pop(iid, None)
        msg = "Removed."
    PICKS.write_text(json.dumps(picks, indent=1, ensure_ascii=False), encoding="utf-8")
    return jsonify(ok=True, message=msg)


@bp.post("/api/v2/research/hide")
def research_hide():
    if not teamlib.can_edit(getattr(g, "user", None)):
        return _err("You do not have edit rights.", 403)
    from core import discover as D
    D.hide((request.get_json(silent=True) or {}).get("id"), True)
    return jsonify(ok=True, message="Hidden.")


@bp.post("/api/v2/research/scan")
def research_scan():
    """Run the saved sources now (same caps as the daily scan)."""
    if not teamlib.can_edit(getattr(g, "user", None)):
        return _err("You do not have edit rights.", 403)
    import threading
    from core import discover as D
    threading.Thread(target=lambda: D.run_scan("manual"), daemon=True).start()
    return jsonify(ok=True, message="Scan started. Results show up in about two minutes.")


# ------------------------------------------------------------------ trial reels (saved choices)
def _trial_file(week: str):
    safe = "".join(c for c in week if c.isalnum() or c in "-_")[:20] or "w1"
    return DATA / f"v2_trial_{safe}.json"


@bp.get("/api/v2/trial")
def trial_get():
    from v2trial import posted_times
    week = request.args.get("week", "w1")
    f = _trial_file(week)
    state = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    state["posted"] = {**(state.get("posted") or {}), **posted_times(week)}
    return jsonify(ok=True, state=state)


@bp.post("/api/v2/trial")
def trial_save():
    if not teamlib.can_edit(getattr(g, "user", None)):
        return _err("You do not have edit rights.", 403)
    d = request.get_json(silent=True) or {}
    keys = ("st", "looks", "covers", "posted", "nums", "shared", "liq2")
    state = {k: d.get(k) or {} for k in keys}
    state["updated_at"] = now_iso(); state["updated_by"] = _actor()
    f = _trial_file(d.get("week", "w1"))
    hist = DATA / "logs_v2_trial.jsonl"
    with open(hist, "a", encoding="utf-8") as h:
        h.write(json.dumps({"at": state["updated_at"], "by": state["updated_by"], "week": d.get("week", "w1")}) + "\n")
    f.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    return jsonify(ok=True)


# ------------------------------------------------------------------ CRM feed (read-only snapshot)
@bp.get("/api/v2/crm")
def crm_feed():
    """Newsletter + Network numbers from the CRM. The file is written by the CRM's read-only
    scripts/cms_feed.py (run in the galvor-crm-maintenance job); the Studio never touches the CRM."""
    f = DATA / "crm_feed.json"
    if not f.exists():
        return jsonify(ok=False, error="No CRM snapshot yet"), 404
    return current_app.response_class(f.read_bytes(), mimetype="application/json")
