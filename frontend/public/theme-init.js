(function () {
  var KEY = 'mpi-theme-preference';
  var resolved = 'dark';
  try {
    var stored = localStorage.getItem(KEY);
    var pref = (stored === 'light' || stored === 'dark' || stored === 'system') ? stored : 'system';
    var systemDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
    resolved = pref === 'system' ? (systemDark ? 'dark' : 'light') : pref;
  } catch {
    resolved = 'dark';
  }
  document.documentElement.setAttribute('data-theme', resolved);
  document.documentElement.style.colorScheme = resolved;
})();
