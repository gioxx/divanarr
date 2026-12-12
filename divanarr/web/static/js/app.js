// Close the header menu on outside click or Escape.
(function () {
  "use strict";
  function closeMenus(except) {
    document.querySelectorAll("details.menu[open]").forEach(function (menu) {
      if (menu !== except) menu.removeAttribute("open");
    });
  }
  document.addEventListener("click", function (event) {
    closeMenus(event.target.closest("details.menu"));
  });
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    var open = document.querySelector("details.menu[open]");
    if (!open) return;
    open.removeAttribute("open");
    open.querySelector("summary").focus();
  });
})();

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

// Forms with data-confirm ask before they submit (restore backup).
(function () {
  "use strict";
  document.addEventListener("submit", function (event) {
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
