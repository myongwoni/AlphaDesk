// alpha-desk 공용 스크립트. 화면 색 전환, 표 정렬, 표의 전체 선택을 맡는다. 차트는 chart.js에 있다.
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
    // 차트가 있는 화면(chart.js)이 이 알림을 받아 차트를 다시 칠한다.
    document.dispatchEvent(new CustomEvent('alpha-theme'));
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

  // 표 정렬: `data-sortable` 표의 열 제목을 누르면 셀의 `data-sort` 값으로 줄을 다시 놓는다.
  // 값이 빈 셀(`-`)은 방향과 상관없이 맨 뒤에 둔다. 제목의 `data-dir`이 지금 정렬된 방향이다.
  function compareCells(a, b) {
    const numberA = Number(a);
    const numberB = Number(b);
    if (!Number.isNaN(numberA) && !Number.isNaN(numberB)) return numberA - numberB;
    return a.localeCompare(b, 'ko');
  }

  function sortTable(table, index, direction) {
    const body = table.tBodies[0];
    const rows = Array.from(body.rows);
    rows.sort(function (rowA, rowB) {
      const a = rowA.cells[index].dataset.sort || '';
      const b = rowB.cells[index].dataset.sort || '';
      if (a === '' || b === '') return (a === '' ? 1 : 0) - (b === '' ? 1 : 0);
      return direction === 'asc' ? compareCells(a, b) : compareCells(b, a);
    });
    rows.forEach(function (row) { body.appendChild(row); });
  }

  function markSorted(headers) {
    headers.forEach(function (header) {
      const mark = header.dataset.dir === 'asc' ? ' ▲' : header.dataset.dir === 'desc' ? ' ▼' : '';
      header.textContent = header.dataset.label + mark;
    });
  }

  document.querySelectorAll('table[data-sortable]').forEach(function (table) {
    const cells = Array.from(table.tHead.rows[0].cells);
    // 전체 선택 체크박스가 든 열은 정렬하지 않는다(제목 글을 다시 쓰면 체크박스가 지워진다).
    const headers = cells.filter(function (cell) { return !cell.querySelector('[data-check-all]'); });
    headers.forEach(function (header) {
      const index = cells.indexOf(header);
      header.dataset.label = header.textContent;
      header.style.cursor = 'pointer';
      header.addEventListener('click', function () {
        // 처음 누르면 내림차순, 같은 열을 다시 누르면 방향을 뒤집는다.
        const direction = header.dataset.dir === 'desc' ? 'asc' : 'desc';
        headers.forEach(function (other) { delete other.dataset.dir; });
        header.dataset.dir = direction;
        sortTable(table, index, direction);
        markSorted(headers);
      });
    });
    markSorted(headers);
  });

  // 전체 선택: 표 머리의 `data-check-all` 체크박스를 누르면 그 표의 줄(tbody) 체크박스를 모두 켜거나 끈다.
  document.querySelectorAll('input[type="checkbox"][data-check-all]').forEach(function (all) {
    const table = all.closest('table');
    if (!table) throw new Error('전체 선택 체크박스가 표 안에 없습니다: data-check-all');
    all.addEventListener('change', function () {
      table.querySelectorAll('tbody input[type="checkbox"]').forEach(function (box) {
        box.checked = all.checked;
      });
    });
  });
})();
