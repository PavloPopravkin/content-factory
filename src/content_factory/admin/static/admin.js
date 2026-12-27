// Behaviour the pages need on top of htmx. Served from our own origin (the page CSP allows no inline script).
// Every page works as plain links without this file; it adds the CSRF header, 4xx fragments and focus handling.
(function () {
  "use strict";

  // htmx keeps snapshots of visited pages in localStorage (one origin for every Postiz user of this browser). A page
  // of this admin is private to one session, so the cache is off (historyCacheSize 0 in base.html: Back asks the
  // server again, with the current cookie) and a cache left by an earlier build is dropped here.
  try {
    localStorage.removeItem("htmx-history-cache");
  } catch (error) {
    // Storage may be blocked; there is then nothing to clear.
  }

  var meta = document.querySelector('meta[name="cf-csrf"]');
  var csrf = meta ? meta.getAttribute("content") : "";

  // Every non-GET htmx request carries the session's CSRF token (auth.py requires the X-CF-CSRF header).
  document.body.addEventListener("htmx:configRequest", function (event) {
    if (csrf) {
      event.detail.headers["X-CF-CSRF"] = csrf;
    }
  });

  // The approve endpoint answers a refusal (stale hash, not an approver) with 4xx and a fragment to show in place.
  // htmx does not swap error responses by default; the server marks the ones it wants swapped.
  document.body.addEventListener("htmx:beforeSwap", function (event) {
    var xhr = event.detail.xhr;
    if (xhr && xhr.status >= 400 && xhr.getResponseHeader("X-CF-Fragment") === "1") {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });

  // An approval changes the post beside the panel (status, hash, history). The panel keeps its confirmation; the
  // rest of the sheet is fetched again from the same address.
  document.body.addEventListener("cf:approved", function () {
    var main = document.getElementById("slot-main");
    if (main && window.htmx) {
      window.htmx.ajax("GET", window.location.pathname, { target: "#slot-main", select: "#slot-main", swap: "outerHTML" });
    }
  });

  // After a page-level swap, move focus to the heading so a screen reader announces the new view.
  document.body.addEventListener("htmx:afterSwap", function (event) {
    var target = event.detail.target;
    if (target && target.id === "main") {
      var heading = target.querySelector("h1");
      if (heading) {
        heading.setAttribute("tabindex", "-1");
        heading.focus({ preventScroll: true });
      }
    }
  });

  // A request that never arrived (the factory is down, the session ended) must not look like a slow page.
  // The texts are data-* attributes of the notice (base.html), in the language of the page.
  var notice = document.getElementById("net-error");
  function show(name, status) {
    if (notice) {
      notice.textContent = (notice.getAttribute(name) || "").replace("{status}", String(status));
      notice.hidden = false;
    }
  }
  document.body.addEventListener("htmx:sendError", function () {
    show("data-unanswered", 0);
  });
  document.body.addEventListener("htmx:responseError", function (event) {
    var status = event.detail.xhr ? event.detail.xhr.status : 0;
    if (status === 401) {
      show("data-session-ended", status);
    } else if (status === 403) {
      show("data-forbidden", status);
    } else {
      show("data-refused", status);
    }
  });
  document.body.addEventListener("htmx:beforeRequest", function () {
    if (notice) {
      notice.hidden = true;
    }
  });
})();
