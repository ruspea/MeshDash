"""Plugin static file serving with CSRF bootstrap injection.

Replaces the bare StaticFiles mount for plugin static dirs. Any .html file
served from a plugin's static directory gets a small bootstrap <script>
injected that:

  1. Reads the CSRF token (meta tag first, then the csrf-token cookie —
     the cookie is deliberately NOT HttpOnly, standard double-submit
     pattern).
  2. Exposes it as window._csrfToken.
  3. Wraps window.fetch so every POST/PUT/DELETE/PATCH automatically carries
     the X-CSRF-Token header.

This makes plugin pages self-sufficient: they work framed inside the
dashboard, popped out into their own tab, or opened directly — no reliance
on the parent window injecting the token (which silently failed when the
parent was served from a page other than "/", see issue #15).
"""

import logging
import os

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

logger = logging.getLogger(__name__)

# Injected into every plugin HTML page, just before </head> (or prepended
# to the document if no </head> is present). Keep it dependency-free and
# ES5-safe — plugin pages run in bare iframes.
_CSRF_BOOTSTRAP = """<script>
(function(){
  var t = '';
  try {
    var m = document.querySelector('meta[name="csrf-token"]');
    if (m && m.getAttribute('content')) t = m.getAttribute('content');
  } catch (e) {}
  if (!t) {
    try {
      var mm = document.cookie.match(/(?:^|;\\s*)csrf-token=([^;]*)/);
      if (mm) t = decodeURIComponent(mm[1]);
    } catch (e) {}
  }
  window._csrfToken = t;
  if (window._fetchCsrfWrapped) return; window._fetchCsrfWrapped = true;
  var _origFetch = window.fetch;
  window.fetch = function(url, opts) {
    opts = opts || {};
    var method = (opts.method || 'GET').toUpperCase();
    if (['POST','PUT','DELETE','PATCH'].indexOf(method) !== -1 && window._csrfToken) {
      opts.headers = opts.headers || {};
      var has = opts.headers['X-CSRF-Token'] || opts.headers['x-csrf-token'];
      if (!has) opts.headers['X-CSRF-Token'] = window._csrfToken;
    }
    return _origFetch.call(window, url, opts);
  };
})();
</script>"""


def inject_csrf_bootstrap(html: str) -> str:
    """Insert the CSRF bootstrap script into a plugin HTML page."""
    if "csrf-token" in html and "window._csrfToken" in html and "_origFetch" in html:
        # Already bootstrapped (double injection would double-wrap fetch)
        return html
    if "</head>" in html:
        return html.replace("</head>", _CSRF_BOOTSTRAP + "\n</head>", 1)
    if "</body>" in html:
        return html.replace("</body>", _CSRF_BOOTSTRAP + "\n</body>", 1)
    return _CSRF_BOOTSTRAP + "\n" + html


def _safe_join(static_dir: str, file_path: str) -> str:
    """Resolve file_path inside static_dir, refusing traversal outside it."""
    base = os.path.abspath(static_dir)
    full = os.path.abspath(os.path.join(base, file_path))
    if not (full == base or full.startswith(base + os.sep)):
        raise HTTPException(status_code=404, detail="Not found")
    return full


def register_plugin_static(app, static_prefix: str, static_dir: str, plugin_id: str):
    """Serve a plugin's static dir, injecting the CSRF bootstrap into HTML.

    Replaces the previous `app.mount(prefix, StaticFiles(...))`. Non-HTML
    files are served as plain FileResponses (same behaviour as before);
    HTML files get the bootstrap so state-changing fetches always carry
    the CSRF header.
    """
    static_prefix = static_prefix.rstrip("/")

    async def serve_plugin_file(file_path: str, request: Request):
        if not file_path or file_path.endswith("/"):
            file_path = (file_path or "") + "index.html"
        full = _safe_join(static_dir, file_path)
        if not os.path.isfile(full):
            raise HTTPException(status_code=404, detail="Not found")
        if full.lower().endswith((".html", ".htm")):
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    html = f.read()
            except OSError:
                raise HTTPException(status_code=404, detail="Not found")
            resp = HTMLResponse(content=inject_csrf_bootstrap(html))
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            return resp
        return FileResponse(full)

    # Register BEFORE any other route that might shadow it; FastAPI matches
    # in registration order. The old StaticFiles mount is simply not added.
    app.get(static_prefix + "/{file_path:path}",
            name=f"plugin_static_{plugin_id}")(serve_plugin_file)
    logger.debug(f"Plugin static (CSRF-bootstrapped): {static_prefix} -> {static_dir}")
