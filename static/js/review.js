// Feed mock (carousel, scaled slide previews, "see more") + QC review panel on the calendar.
(function () {
  const escH = (s) => String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const tagify = (s) => escH(s).replace(/(^|\s)(#[\wÀ-￿]+)/g, '$1<span class="tag">$2</span>');

  function fitFrames(media) {
    const w = +media.dataset.w, scale = media.clientWidth / w;
    media.querySelectorAll('iframe').forEach((f) => { f.style.transform = 'scale(' + scale + ')'; });
  }
  function show(media, i) {
    const slides = media.querySelectorAll('.fm-slide'), n = slides.length;
    i = (i + n) % n; media._i = i;
    slides.forEach((s, k) => s.classList.toggle('on', k === i));
    [i, i + 1].forEach((k) => { const f = slides[k % n] && slides[k % n].querySelector('iframe[data-src]'); if (f && !f.src) f.src = f.dataset.src; });
    const c = media.querySelector('.fm-count'); if (c) c.textContent = (i + 1) + ' / ' + n;
    const dots = media.parentElement.querySelectorAll('.fm-dots i'); dots.forEach((d, k) => d.classList.toggle('on', k === i));
  }
  function caption(el) {
    const full = el.textContent, see = +el.dataset.see || 0, lead = el.dataset.lead;
    const head = lead ? '<b>' + escH(lead) + '</b> ' : '';
    const firstBreak = full.split('\n').slice(0, 3).join('\n');           // feeds also cut at ~3 lines
    const cut = Math.min(see || full.length, firstBreak.length);
    if (cut >= full.length) { el.innerHTML = head + tagify(full); return; }
    el.innerHTML = head + tagify(full.slice(0, cut).trimEnd()) + '<span class="more">… ' + (lead ? 'more' : 'see more') + '</span>';
    el.querySelector('.more').addEventListener('click', () => { el.innerHTML = head + tagify(full); });
  }
  window.fmInit = function (root) {
    (root || document).querySelectorAll('.fm-cap').forEach(caption);
    (root || document).querySelectorAll('.fm-media').forEach((media) => {
      show(media, 0); fitFrames(media);
      const p = media.querySelector('.fm-nav.prev'), n = media.querySelector('.fm-nav.next');
      if (p) p.addEventListener('click', () => show(media, media._i - 1));
      if (n) n.addEventListener('click', () => show(media, media._i + 1));
    });
  };
  window.addEventListener('resize', () => document.querySelectorAll('.fm-media').forEach(fitFrames));

  // ---------- calendar review panel
  let changed = false;
  function drawer() {
    let d = document.getElementById('rpdrawer');
    if (!d) {
      d = document.createElement('div'); d.id = 'rpdrawer'; d.className = 'rp-drawer';
      d.innerHTML = '<div class="rp-sheet" id="rpsheet"></div>';
      d.addEventListener('click', (e) => { if (e.target === d) rpClose(); });
      document.body.appendChild(d);
    }
    return d;
  }
  window.rpOpen = async function (id) {
    const d = drawer(), sheet = document.getElementById('rpsheet');
    if (!d.classList.contains('on')) sheet.innerHTML = '<p class="muted"><span class="spinner"></span> Loading…</p>';
    d.classList.add('on'); document.body.style.overflow = 'hidden';
    const r = await fetch('/post/' + encodeURIComponent(id) + '/panel');
    if (!r.ok) { sheet.innerHTML = '<p>Could not load this post (' + r.status + ').</p>'; return; }
    sheet.innerHTML = await r.text(); sheet.dataset.id = id;
    requestAnimationFrame(() => fmInit(sheet));
    const u = new URL(location.href); u.searchParams.set('open', id); history.replaceState(null, '', u);
  };
  window.rpClose = function () {
    const d = document.getElementById('rpdrawer'); if (d) d.classList.remove('on');
    document.body.style.overflow = '';
    const u = new URL(location.href); u.searchParams.delete('open'); history.replaceState(null, '', u);
    if (changed) location.reload();
  };
  async function after(j, id) {
    if (!j.ok) { toast(j.error || 'Failed', 6000); return; }
    toast(j.message || 'Saved', 3000); changed = true;
    if (document.querySelector('.rp-drawer.on')) rpOpen(j.id || id); else setTimeout(() => location.reload(), 900);
  }
  window.rpFeedback = async function (id) {
    const t = document.getElementById('rpfb'); const text = (t.value || '').trim();
    if (!text) { toast('Write what should change first'); t.focus(); return; }
    after(await api('/api/post/' + encodeURIComponent(id) + '/feedback', { text }), id);
  };
  window.rpResolve = async function (id, fid, resolved) {
    after(await api('/api/post/' + encodeURIComponent(id) + '/feedback/' + fid, { resolved }), id);
  };
  window.rpApprove = async function (id) {
    const j = await api('/api/post/' + encodeURIComponent(id) + '/status', { status: 'approved' });
    if (j.ok && !j.message) j.message = 'Approved' + (j.notified ? ' · ' + j.notified + ' notified' : '');
    after(j, id);
  };
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && document.querySelector('.rp-drawer.on')) rpClose(); });
})();
