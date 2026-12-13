// Theme "system": follow the OS colour scheme, live. Loaded synchronously in
// <head> (only for that theme) so data-theme is right before first paint.
(function () {
  var root = document.documentElement;
  var query = window.matchMedia("(prefers-color-scheme: dark)");
  var apply = function () { root.setAttribute("data-theme", query.matches ? "dark" : "light"); };
  apply();
  query.addEventListener("change", apply);
})();
