// People sheet: open/close the <dialog>, close on backdrop click.
(function () {
  "use strict";
  document.addEventListener("click", function (event) {
    var opener = event.target.closest("[data-dialog-open]");
    if (opener) {
      var dialog = document.getElementById(opener.getAttribute("data-dialog-open"));
      if (dialog && typeof dialog.showModal === "function") dialog.showModal();
      return;
    }
    if (event.target.closest("[data-dialog-close]")) {
      var parent = event.target.closest("dialog");
      if (parent) parent.close();
      return;
    }
    if (event.target.tagName === "DIALOG") event.target.close();
  });
})();

// Forms with data-confirm ask before they submit (restore backup). A form htmx already
// handled (and asked through hx-confirm) arrives here with the default prevented.
(function () {
  "use strict";
  document.addEventListener("submit", function (event) {
    if (event.defaultPrevented) return;
    var message = event.target.getAttribute && event.target.getAttribute("data-confirm");
    if (message && !window.confirm(message)) event.preventDefault();
  });
})();

// Copy buttons (Trakt device code): copy data-copy, then show data-copied for a moment.
(function () {
  "use strict";
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-copy]");
    if (!button || !navigator.clipboard) return;
    navigator.clipboard.writeText(button.getAttribute("data-copy")).then(function () {
      var label = button.querySelector("span");
      var original = label.textContent;
      label.textContent = button.getAttribute("data-copied");
      setTimeout(function () { label.textContent = original; }, 2000);
    });
  });
})();

// Filter panels (details[data-inline-md]): a disclosure below md, always open from md.
(function () {
  "use strict";
  var wide = window.matchMedia("(min-width: 768px)");
  function sync() {
    document.querySelectorAll("details[data-inline-md]").forEach(function (panel) {
      if (wide.matches) {
        panel.open = true;
        panel.setAttribute("data-inline", "");
      } else {
        panel.removeAttribute("data-inline");
      }
    });
  }
  sync();
  if (wide.addEventListener) wide.addEventListener("change", sync);
  // htmx swaps in a new panel when a chip or a sort header reloads the page section.
  document.addEventListener("htmx:load", sync);
})();

// Backlog preview: check all / uncheck all, and keep the send button's count and state in step.
(function () {
  "use strict";
  function update(form) {
    var send = document.querySelector("[data-send]");
    if (!send) return;
    var n = form.querySelectorAll('input[name="keep"]:checked').length;
    var template = send.getAttribute(n === 1 ? "data-one" : "data-other");
    send.textContent = template.replace("{n}", n);
    send.disabled = n === 0;
  }
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-check-all]");
    if (!button) return;
    var form = button.closest("[data-backlog-form]");
    var on = button.getAttribute("data-check-all") === "1";
    form.querySelectorAll('input[name="keep"]').forEach(function (box) { box.checked = on; });
    update(form);
  });
  document.addEventListener("change", function (event) {
    var form = event.target.closest && event.target.closest("[data-backlog-form]");
    if (form) update(form);
  });
})();

// Cell popovers (runs table): they work as plain <details>; this only closes an open one
// on a click outside it or on Escape, and keeps one open at a time.
(function () {
  "use strict";
  function closeAll(except) {
    document.querySelectorAll("details.cell-popover[open]").forEach(function (popover) {
      if (popover !== except) popover.open = false;
    });
  }
  document.addEventListener("click", function (event) {
    closeAll(event.target.closest("details.cell-popover"));
  });
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    var open = event.target.closest && event.target.closest("details.cell-popover[open]");
    closeAll(null);
    if (open) open.querySelector("summary").focus();
  });
})();

// Filter chips and "Remove all filters" reload the whole titles section, so the link that
// had focus is gone: once the swap settles, focus moves to the result count.
(function () {
  "use strict";
  document.addEventListener("htmx:afterSettle", function (event) {
    var config = event.detail && event.detail.requestConfig;
    var source = config && config.elt;
    if (!source || !source.matches || !source.matches(".filter-chip, .filter-clear")) return;
    var count = document.getElementById("titles-count");
    if (count) count.focus();
  });
})();

// Cards marked data-swap-errors re-render themselves on a 400 (the form with its message),
// so htmx swaps that response instead of dropping it. A Cancel button with
// data-details-close resets its form and closes the enclosing <details>.
(function () {
  "use strict";
  document.addEventListener("htmx:beforeSwap", function (event) {
    var target = event.detail.target;
    if (event.detail.xhr.status === 400 && target && target.hasAttribute("data-swap-errors")) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-details-close]");
    if (!button) return;
    var details = button.closest("details");
    if (details) details.open = false;
  });
})();
