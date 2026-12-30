(function () {
  try {
    var stored = localStorage.getItem('aja-theme');
    var theme = stored === 'light' || stored === 'dark' ? stored : 'dark';
    document.documentElement.dataset.theme = theme;
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute('content', theme === 'light' ? '#ffffff' : '#18181b');
    }
  } catch (e) {
    document.documentElement.dataset.theme = 'dark';
  }
})();
