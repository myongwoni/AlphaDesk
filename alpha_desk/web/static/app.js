// alpha-desk 공용 스크립트. 화면 색 전환을 맡는다.
(function () {
  'use strict';

  const THEME_KEY = 'alpha-theme';

  function setTheme(theme) {
    document.documentElement.dataset.theme = theme;
    try {
      localStorage.setItem(THEME_KEY, theme);
    } catch (error) {
      // 저장소를 못 쓰는 브라우저에서는 이번 화면에서만 바뀐다.
      console.warn('화면 색 선택을 저장하지 못했습니다:', error);
    }
  }

  const button = document.getElementById('theme-btn');
  if (!button) throw new Error('화면 색 버튼을 찾지 못했습니다: theme-btn');
  const label = function () {
    button.textContent = document.documentElement.dataset.theme === 'dark' ? '☀ 밝은 화면' : '☾ 어두운 화면';
  };
  label();
  button.addEventListener('click', function () {
    setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
    label();
  });
})();
