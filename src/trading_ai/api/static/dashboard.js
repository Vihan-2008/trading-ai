// Boot loader. Kept as a classic script (index.html loads /static/dashboard.js) so a browser without
// ES-module support gets a plain message instead of a blank page. The app itself is /static/app.js.
(function () {
  "use strict";
  function fail(text) {
    var main = document.getElementById("main");
    if (!main) return;
    while (main.firstChild) main.removeChild(main.firstChild);
    var box = document.createElement("div");
    box.className = "alert alert-bad";
    box.setAttribute("role", "alert");
    box.textContent = text;
    main.appendChild(box);
  }
  var probe = document.createElement("script");
  if (!("noModule" in probe)) {
    fail("This browser is too old for the dashboard. Use a current version of Firefox, Chrome, Edge or Safari.");
    return;
  }
  import("/static/app.js").catch(function (e) {
    fail("The dashboard failed to load (" + (e && e.message ? e.message : "unknown error") + "). Reload the page; if it persists, check the API service log.");
  });
})();
