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

// Popovers (runs table cells, the header links menu): they work as plain <details>; this
// only closes an open one on a click outside it, on Escape or on a link in the header menu,
// and keeps one open at a time.
(function () {
  "use strict";
  var POPOVERS = "details.cell-popover, details.header-links";
  function closeAll(except) {
    document.querySelectorAll("details.cell-popover[open], details.header-links[open]").forEach(function (popover) {
      if (popover !== except) popover.open = false;
    });
  }
  document.addEventListener("click", function (event) {
    // A quick link in the header menu opens a new tab: close the menu behind it.
    if (event.target.closest(".header-links .user-link")) {
      closeAll(null);
      return;
    }
    closeAll(event.target.closest(POPOVERS));
  });
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    var open = event.target.closest && event.target.closest("details.cell-popover[open], details.header-links[open]");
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
// so htmx swaps that response instead of dropping it.
(function () {
  "use strict";
  document.addEventListener("htmx:beforeSwap", function (event) {
    var target = event.detail.target;
    if (event.detail.xhr.status === 400 && target && target.hasAttribute("data-swap-errors")) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });
})();

// Links card (Settings).
// - The logo <select data-link-icon> keeps its 20px preview in step with the choice.
// - Cancel (data-details-close="<summary id>") puts back the stored values (data-stored,
//   present after a refused edit, else the form's defaults) and closes the edit toggle.
// - After a swap, focus returns to the control that was used, else the form's
//   data-focus-fallback, else the card heading: the old nodes are gone.
(function () {
  "use strict";
  function syncPreview(select) {
    var box = select.closest(".select-box");
    if (!box) return;
    var img = box.querySelector("[data-link-preview-img]");
    var generic = box.querySelector("[data-link-preview-generic]");
    if (!img || !generic) return;
    var isGeneric = select.value === "link";
    if (!isGeneric) img.setAttribute("src", "/static/img/apps/" + encodeURIComponent(select.value) + ".svg");
    img.hidden = isGeneric;
    generic.hidden = !isGeneric;
  }
  document.addEventListener("change", function (event) {
    if (event.target.matches && event.target.matches("select[data-link-icon]")) syncPreview(event.target);
  });
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-details-close]");
    if (!button) return;
    var form = button.closest("form");
    if (form) {
      form.reset();
      form.querySelectorAll("[data-stored]").forEach(function (field) {
        field.value = field.getAttribute("data-stored");
      });
      form.querySelectorAll("select[data-link-icon]").forEach(syncPreview);
    }
    var toggle = document.getElementById(button.getAttribute("data-details-close"));
    var details = toggle && toggle.closest("details");
    if (details) {
      details.open = false;
      toggle.focus();
    }
  });

  // Opening an edit toggle (click, Enter or Space) moves focus to its form's first field.
  // Only user activation counts: a server-rendered open toggle keeps the focus app.js restores.
  document.addEventListener("click", function (event) {
    var summary = event.target.closest && event.target.closest("summary.link-edit-toggle");
    if (!summary) return;
    var details = summary.closest("details");
    window.setTimeout(function () {
      if (!details.open) return;
      var form = document.getElementById(summary.getAttribute("aria-controls"));
      var field = form && form.querySelector("input:not([type=hidden]), select, textarea");
      if (field) field.focus();
    }, 0);
  });

  // The focus to restore belongs to one request (its xhr): other swaps that settle meanwhile,
  // such as the status chip's poll, leave it alone.
  var pending = null;
  document.addEventListener("htmx:beforeRequest", function (event) {
    var form = event.detail.elt;
    if (!form.closest || !form.closest("#links-card")) return;
    var active = document.activeElement;
    pending = {
      xhr: event.detail.xhr,
      ids: [
        active && form.contains(active) ? active.id : "",
        form.getAttribute("data-focus-fallback") || "",
        "links-title",
      ],
    };
  });
  document.addEventListener("htmx:afterRequest", function (event) {
    if (!pending || event.detail.xhr !== pending.xhr) return;
    // Nothing is swapped after a failed request (other than the 400 the card re-renders).
    if (!event.detail.successful && event.detail.xhr.status !== 400) pending = null;
  });
  document.addEventListener("htmx:afterSettle", function (event) {
    if (!pending || event.detail.xhr !== pending.xhr || !document.getElementById("links-card")) return;
    var ids = pending.ids;
    pending = null;
    for (var i = 0; i < ids.length; i++) {
      var el = ids[i] && document.getElementById(ids[i]);
      if (el && !el.disabled && el.getClientRects().length) {
        el.focus();
        return;
      }
    }
  });
})();
