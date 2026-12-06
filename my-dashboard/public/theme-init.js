// Sets the colour theme before the app renders (no light/dark flash).
// A file rather than an inline <script> so the Content-Security-Policy can
// forbid inline scripts (SEC-047).
(function () {
  var storageKey = 'rmw-dashboard-theme';
  var theme = 'dark';

  try {
    var savedTheme = window.localStorage.getItem(storageKey);
    if (savedTheme === 'light' || savedTheme === 'dark') {
      theme = savedTheme;
    } else if (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) {
      theme = 'light';
    }
  } catch {
    if (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) {
      theme = 'light';
    }
  }

  window.__RMW_THEME__ = theme;
  document.documentElement.setAttribute('data-theme', theme);
  document.documentElement.style.colorScheme = theme;
})();
