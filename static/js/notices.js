/*
 * MeshDash notices — approval requests from the AI connector and critical
 * mesh events, shown wherever you are in the panel.
 * Fed by SSE events 'approval_request' and 'mesh_event'; on load it also
 * picks up approvals that arrived while the page was closed.
 */
(function () {
  if (window.MDNotices) return;
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const shown = new Set();
  let box = null;

  function host() {
    if (box && document.body.contains(box)) return box;
    box = document.createElement('div');
    box.id = 'md-notices';
    box.style.cssText = 'position:fixed;top:62px;right:16px;z-index:100000;display:flex;flex-direction:column;gap:10px;max-width:min(380px,calc(100vw - 32px))';
    document.body.appendChild(box);
    return box;
  }

  function card(html, accent) {
    const c = document.createElement('div');
    c.style.cssText = `background:var(--bg1,#0d1520);border:1px solid ${accent};border-left:4px solid ${accent};border-radius:10px;padding:12px 14px;` +
      'box-shadow:0 10px 30px rgba(0,0,0,.5);font-size:12.5px;color:var(--txt2,#b8c8d8);line-height:1.45';
    c.innerHTML = html;
    host().appendChild(c);
    return c;
  }

  async function decide(id, approve, el) {
    el.querySelectorAll('button').forEach(b => b.disabled = true);
    try {
      const r = await fetch('/api/ai/approvals/' + encodeURIComponent(id), {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': window._csrfToken || ''},
        body: JSON.stringify({approve})
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status));
      const label = {done: 'Approved and done', failed: 'Approved but it failed', rejected: 'Declined'}[j.status] || j.status;
      el.querySelector('.md-n-act').innerHTML = `<span style="color:var(--txt3)">${esc(label)}${j.result && j.result.dry_run ? ' (dry run — nothing sent)' : ''}</span>`;
      setTimeout(() => el.remove(), 4000);
    } catch (e) {
      el.querySelector('.md-n-act').innerHTML = `<span style="color:var(--err,#ff3050)">${esc(e.message)}</span>`;
      setTimeout(() => el.remove(), 6000);
    }
  }

  function approval(a) {
    if (!a || !a.id || shown.has('a' + a.id)) return;
    shown.add('a' + a.id);
    const el = card(`<div style="font-weight:700;color:var(--txt,#e6f1fb);margin-bottom:4px"><i class="fas fa-robot"></i> Approval needed</div>
      <div><b>${esc(a.requested_by || 'An AI')}</b> wants to:</div>
      <div style="margin:6px 0;padding:8px;background:var(--bg,#0a1018);border-radius:6px;font-family:var(--mono,monospace);font-size:12px;word-break:break-word">${esc(a.summary)}</div>
      <div class="md-n-act" style="display:flex;gap:8px;margin-top:8px">
        <button class="btn btn-sm btn-ok" data-a="1">APPROVE</button><button class="btn btn-sm btn-err" data-a="0">DECLINE</button>
        <button class="btn btn-sm" data-later="1" style="margin-left:auto">LATER</button></div>`, 'var(--warn,#ffa826)');
    el.addEventListener('click', e => {
      const b = e.target.closest('button'); if (!b) return;
      if (b.dataset.later) { el.remove(); return; }
      decide(a.id, b.dataset.a === '1', el);
    });
  }

  function meshEvent(ev) {
    if (!ev || shown.has('e' + ev.id)) return;
    shown.add('e' + ev.id);
    const crit = ev.severity === 'critical';
    const el = card(`<div style="font-weight:700;color:${crit ? 'var(--err,#ff3050)' : 'var(--warn,#ffa826)'};margin-bottom:4px">
      <i class="fas ${crit ? 'fa-triangle-exclamation' : 'fa-bell'}"></i> ${crit ? 'Possible emergency' : 'Mesh alert'}</div>
      <div>${esc(ev.title)}</div><div style="text-align:right;margin-top:6px"><button class="btn btn-sm">DISMISS</button></div>`,
      crit ? 'var(--err,#ff3050)' : 'var(--warn,#ffa826)');
    el.querySelector('button').onclick = () => el.remove();
    if (!crit) setTimeout(() => el.remove(), 15000);
  }

  async function checkPending() {
    try {
      const r = await fetch('/api/ai/approvals?status=pending');
      if (!r.ok) return;
      (await r.json()).forEach(approval);
    } catch (e) { /* not signed in / no rights */ }
  }

  window.MDNotices = {approval, meshEvent, checkPending};
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => setTimeout(checkPending, 2500));
  else setTimeout(checkPending, 2500);
})();
