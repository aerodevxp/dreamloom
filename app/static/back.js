/* The Back control in the nav bar. One arrow on every page. It returns to the page you
   actually came from — history.back() when this page was reached from somewhere inside
   Dreamloom — and falls back to the page's own parent breadcrumb (the first `.crumbs` link)
   when it was not: a bookmark, a pasted URL, a fresh tab, or an email link, where
   history.back() would leave the app or do nothing.

   Meant to be used with the arrow key too. Alt + Left is the browser's own back and needs
   no help from this file. */
(function () {
  var btn = document.getElementById("nav-back");
  if (!btn) return;

  var crumb = document.querySelector(".crumbs a[href]");
  var parent = crumb ? crumb.getAttribute("href") : "";
  var fromApp = false;
  try {
    fromApp = !!document.referrer && new URL(document.referrer).origin === location.origin;
  } catch (err) {
    fromApp = false;
  }

  // Nowhere to go: the worlds index opened as the first page of the session.
  if (!fromApp && !parent && location.pathname === "/") {
    btn.hidden = true;
    return;
  }

  btn.setAttribute("href", parent || "/");

  btn.addEventListener("click", function (ev) {
    if (ev.defaultPrevented || ev.button !== 0) return;
    if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
    if (!fromApp) return;  // plain link follow to the breadcrumb parent
    ev.preventDefault();
    history.back();
  });
})();
