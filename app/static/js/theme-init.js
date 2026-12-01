/* Runs synchronously in <head> to apply the saved theme before first paint (no flash). */
(function () {
  var pref = 'system';
  try { pref = localStorage.getItem('hrm-theme') || 'system'; } catch (e) {}
  var forced = document.documentElement.hasAttribute('data-force-light');  /* print views */
  var dark = !forced && (pref === 'dark' || (pref === 'system' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches));
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  document.documentElement.setAttribute('data-theme-pref', pref);
})();
