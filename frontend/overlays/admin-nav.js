/* Admin nav — one quiet strip of chrome for every operator page.
 *
 * The server decides which links exist for the origin that asked
 * (GET /admin-nav); this file only draws them, so a page can never offer a
 * link its own listener would 404.
 *
 * Failure is silent on purpose: no slot, a failed fetch, an empty list, a body
 * that is not the shape we expect — all of them leave the page exactly as it
 * was. A missing nav is invisible; a broken nav is a visible bug.
 *
 * The current page is marked from location.pathname rather than from the
 * response: a fetch's Referer header is optional (referrer policy can drop it),
 * and the document always knows its own URL.
 */
(function () {
  "use strict";

  var slot = document.getElementById("admin-nav");
  if (!slot) return;

  /* Trailing slash off, keeps "/" as "/" — so "/overlays/" and "/overlays"
   * are the same page, which is how the hub is linked from both places. */
  function normalize(path) {
    return path.length > 1 ? path.replace(/\/+$/, "") : "/";
  }

  /* Exact match, or a path below it — "/overlays/mostlikes" keeps the Overlay
   * hub marked, but "/" only ever matches "/" or "/events" would light Home. */
  function isCurrent(href, path) {
    var target = normalize(href);
    if (target === "/") return path === "/";
    return path === target || path.indexOf(target + "/") === 0;
  }

  function build(items, path) {
    var nav = document.createElement("nav");
    nav.className = "admin-nav";
    nav.setAttribute("aria-label", "Admin");

    var inner = document.createElement("div");
    inner.className = "admin-nav-inner";

    var list = document.createElement("ul");
    items.forEach(function (item) {
      if (!item || typeof item.href !== "string" || typeof item.label !== "string") return;

      var li = document.createElement("li");
      var link = document.createElement("a");
      link.href = item.href;
      link.textContent = item.label;
      if (isCurrent(item.href, path)) link.setAttribute("aria-current", "page");
      li.appendChild(link);
      list.appendChild(li);
    });

    if (!list.firstChild) return null;

    inner.appendChild(list);
    nav.appendChild(inner);
    return nav;
  }

  function render(items) {
    var nav = build(items, normalize(location.pathname));
    if (!nav) return;

    // Styles ride with the markup: the nav either appears styled or not at all,
    // and there is no second request that could fail on its own.
    var style = document.createElement("style");
    style.textContent = [
      ".admin-nav{",
      'font-family:ui-sans-serif,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;',
      "font-size:.8125rem;line-height:1;color:#55525c;",
      "border-bottom:1px solid #dedad2;margin:0 0 1.25rem }",
      ".admin-nav-inner{max-width:var(--an-width,none);margin:0 auto}",
      ".admin-nav ul{display:flex;flex-wrap:wrap;align-items:stretch;margin:0;padding:0;list-style:none}",
      ".admin-nav li{display:flex}",
      ".admin-nav a{display:inline-flex;align-items:center;min-height:44px;padding:0 .8rem;",
      "color:inherit;text-decoration:none;white-space:nowrap;",
      "border-bottom:2px solid transparent;margin-bottom:-1px}",
      // Four items need ~314px; below 30rem trim the side padding so they stay
      // on one line inside the hub's 40px body gutter.
      "@media (max-width:30rem){.admin-nav a{padding:0 .5rem}}",
      ".admin-nav a:hover{background:#f2f0ea;color:#17161b}",
      '.admin-nav a[aria-current="page"]{color:#17161b;font-weight:650;border-bottom-color:#0b5466}',
      ".admin-nav a:focus-visible{outline:2px solid #0b5466;outline-offset:-2px}",
      // The overlay hub is its own visual world; it asks for the dark register
      // with one attribute on <html> and gets the hub's own palette, not ours.
      '[data-admin-nav-tone="dark"] .admin-nav{color:#b0b0cc;border-bottom-color:rgba(255,255,255,.12)}',
      '[data-admin-nav-tone="dark"] .admin-nav a:hover{background:rgba(255,255,255,.06);color:#fff}',
      '[data-admin-nav-tone="dark"] .admin-nav a[aria-current="page"]{color:#25f4ee;border-bottom-color:#25f4ee}',
      '[data-admin-nav-tone="dark"] .admin-nav a:focus-visible{outline-color:#25f4ee}',
    ].join("");

    (document.head || document.documentElement).appendChild(style);
    slot.appendChild(nav);
  }

  if (!window.fetch) return;

  fetch("/admin-nav", {
    credentials: "same-origin",
    headers: { Accept: "application/json" },
  })
    .then(function (response) {
      if (!response.ok) throw new Error("admin-nav " + response.status);
      return response.json();
    })
    .then(function (data) {
      var items = data && Array.isArray(data.items) ? data.items : [];
      if (!items.length) return;
      render(items);
    })
    .catch(function () {
      /* nothing: the page must never look broken because the nav failed */
    });
})();
