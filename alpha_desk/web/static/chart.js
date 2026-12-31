// alpha-desk 차트. 종목 상세, 섹터 그룹 상세, 거시지표 화면에서 불러온다. Lightweight Charts 5.x 기준이다.
// 차트를 그릴 자리의 `data-src` 주소에서 JSON을 받아 그린다.
(function () {
  'use strict';

  const WON_PER_EOK = 100000000;
  const DEFAULT_RANGE = 250; // 처음 보여 주는 기간(거래일 수). 기간 버튼의 "1년"과 같다
  const DEFAULT_YEARS = 1; // 거시지표 차트가 처음 보여 주는 기간(년)
  const BAR_SCALE_WIDTH = 72; // 위아래로 놓인 막대 차트의 날짜가 맞도록 값 축의 너비를 같게 둔다
  const charts = []; // 화면 색을 바꿀 때 다시 칠할 차트 목록

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function showMessage(element, text) {
    const message = document.createElement('p');
    message.className = 'chart-msg';
    message.textContent = text;
    element.replaceChildren(message);
  }

  function themeOptions() {
    return {
      layout: {
        background: { type: 'solid', color: cssVar('--surface') },
        textColor: cssVar('--muted'),
        fontFamily: cssVar('--font'),
      },
      grid: { vertLines: { color: cssVar('--border') }, horzLines: { color: cssVar('--border') } },
      rightPriceScale: { borderColor: cssVar('--border') },
      timeScale: { borderColor: cssVar('--border') },
    };
  }

  // 축과 십자선에 보이는 숫자. 쉼표를 넣고 소수 자릿수를 맞춘다.
  function numberFormatter(digits) {
    return function (value) {
      return value.toLocaleString('ko-KR', { minimumFractionDigits: digits, maximumFractionDigits: digits });
    };
  }

  function twoDigits(value) {
    return String(value % 100).padStart(2, '0');
  }

  // 차트의 날짜를 `YY/MM/DD`로 적는다. 라이브러리는 날짜를 넣은 그대로의 문자열('YYYY-MM-DD'),
  // { year, month, day } 객체, 숫자(UTC 초) 가운데 하나로 넘긴다.
  function formatDay(time) {
    let parts;
    if (typeof time === 'string') {
      parts = time.slice(0, 10).split('-').map(Number);
    } else if (typeof time === 'number') {
      const date = new Date(time * 1000);
      parts = [date.getUTCFullYear(), date.getUTCMonth() + 1, date.getUTCDate()];
    } else {
      parts = [time.year, time.month, time.day];
    }
    return parts.map(twoDigits).join('/');
  }

  function makeChart(element, digits) {
    const options = Object.assign({ autoSize: true }, themeOptions());
    // 십자선 날짜(localization)와 시간 축 눈금(tickMarkFormatter)을 같은 형식으로 맞춘다.
    options.localization = {
      priceFormatter: numberFormatter(digits),
      dateFormat: 'yy/MM/dd',
      timeFormatter: formatDay,
    };
    options.timeScale = Object.assign({ tickMarkFormatter: formatDay }, options.timeScale);
    // 휠은 페이지 스크롤에 양보하고, Ctrl을 누른 채 굴릴 때만 확대한다(wheelZoom).
    // 끌어서 이동, 축 끌기, 두 손가락 확대는 그대로 둔다.
    options.handleScroll = { mouseWheel: false };
    options.handleScale = { mouseWheel: false };
    const chart = window.LightweightCharts.createChart(element, options);
    const entry = {
      chart: chart,
      zoomable: true,
      painters: [],
      restyle: function () {
        chart.applyOptions(themeOptions());
        entry.painters.forEach(function (paint) { paint(); });
      },
    };
    charts.push(entry);
    element.addEventListener('wheel', function (event) { wheelZoom(entry, element, event); },
      { passive: false });
    return entry;
  }

  // Ctrl + 휠: 마우스가 놓인 날짜를 중심으로 보이는 범위를 넓히거나 좁힌다.
  // Ctrl 없이 굴리면 아무것도 하지 않아 페이지가 스크롤된다.
  function wheelZoom(entry, element, event) {
    if (!event.ctrlKey || !entry.zoomable || !event.deltaY) return;
    event.preventDefault();  // 브라우저의 화면 확대를 막는다
    const scale = entry.chart.timeScale();
    const range = scale.getVisibleLogicalRange();
    if (!range) return;
    const x = event.clientX - element.getBoundingClientRect().left;
    let anchor = scale.coordinateToLogical(x);
    if (anchor === null || anchor === undefined) anchor = (range.from + range.to) / 2;
    const factor = event.deltaY > 0 ? 1.15 : 1 / 1.15;  // 아래로 굴리면 넓게, 위로 굴리면 좁게
    const from = anchor - (anchor - range.from) * factor;
    const to = anchor + (range.to - anchor) * factor;
    if (to - from < 5) return;  // 너무 좁게는 확대하지 않는다
    scale.setVisibleLogicalRange({ from: from, to: to });
  }

  // 캔들과 거래량. 돌려주는 함수로 보이는 기간(거래일 수)을 바꾼다.
  function candleChart(element, bars, digits) {
    const LC = window.LightweightCharts;
    const entry = makeChart(element, digits);
    const candles = entry.chart.addSeries(LC.CandlestickSeries, {
      priceFormat: { type: 'price', precision: digits, minMove: Math.pow(10, -digits) },
    });
    // 거래량은 같은 차트의 아래쪽에 축 없이 겹친다.
    const volume = entry.chart.addSeries(LC.HistogramSeries, {
      priceFormat: { type: 'volume' }, priceScaleId: '', lastValueVisible: false, priceLineVisible: false,
    });
    candles.priceScale().applyOptions({ scaleMargins: { top: 0.06, bottom: 0.24 } });
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    candles.setData(bars.map(function (bar) {
      return { time: bar.time, open: bar.open, high: bar.high, low: bar.low, close: bar.close };
    }));
    const paint = function () {
      const up = cssVar('--up');
      const down = cssVar('--down');
      candles.applyOptions({
        upColor: up, downColor: down, borderUpColor: up, borderDownColor: down, wickUpColor: up, wickDownColor: down,
      });
      // 색 뒤의 66은 투명도다. 색 변수는 #rrggbb 꼴이다.
      volume.setData(bars.map(function (bar) {
        return { time: bar.time, value: bar.volume, color: (bar.close >= bar.open ? up : down) + '66' };
      }));
    };
    paint();
    entry.painters.push(paint);
    return function (days) {
      if (bars.length <= days) {
        entry.chart.timeScale().fitContent();
        return;
      }
      entry.chart.timeScale().setVisibleRange({ from: bars[bars.length - days].time, to: bars[bars.length - 1].time });
    };
  }

  // 선 여러 개. lines는 { data, colorVar } 목록이다.
  function lineChart(element, lines, digits) {
    const LC = window.LightweightCharts;
    const entry = makeChart(element, digits);
    lines.forEach(function (item) {
      const line = entry.chart.addSeries(LC.LineSeries, {
        lineWidth: 2,
        priceLineVisible: false,
        priceFormat: { type: 'price', precision: digits, minMove: Math.pow(10, -digits) },
      });
      line.setData(item.data);
      const paint = function () { line.applyOptions({ color: cssVar(item.colorVar) }); };
      paint();
      entry.painters.push(paint);
    });
    entry.chart.timeScale().fitContent();
  }

  // 거시지표 카드의 선 차트. payload는 { points, events }다.
  // 관련 이벤트가 가리키는 값에 점을 찍는다. 돌려주는 함수로 보이는 기간(년)을 바꾼다.
  function macroChart(element, payload) {
    const LC = window.LightweightCharts;
    const points = payload.points;
    const entry = makeChart(element, 2);
    // 작은 차트에서는 로고가 선을 가리므로 끄고, 출처는 바닥글에 적는다.
    entry.chart.applyOptions({ layout: { attributionLogo: false } });
    const line = entry.chart.addSeries(LC.LineSeries, {
      lineWidth: 2,
      priceLineVisible: false,
      priceFormat: { type: 'price', precision: 2, minMove: 0.01 },
    });
    line.setData(points);
    // 점을 찍을 값의 날짜(event.time)는 서버가 정해 준다. 같은 날에 겹치면 한 번만 찍는다.
    // 날짜는 'YYYY-MM-DD'라 글자 순서가 날짜 순서와 같다.
    const times = [];
    payload.events.forEach(function (event) {
      if (times.indexOf(event.time) < 0) times.push(event.time);
    });
    times.sort(); // 점은 오래된 날짜부터 넘겨야 한다
    const dots = LC.createSeriesMarkers(line, []);
    const paint = function () {
      line.applyOptions({ color: cssVar('--accent') });
      dots.setMarkers(times.map(function (time) {
        return { time: time, position: 'inBar', shape: 'circle', color: cssVar('--text'), size: 0.6 };
      }));
    };
    paint();
    entry.painters.push(paint);
    return function (years) {
      const last = points[points.length - 1].time;
      const cutoff = String(Number(last.slice(0, 4)) - years) + last.slice(4);
      const first = points.find(function (item) { return item.time >= cutoff; });
      if (first.time === points[0].time) {
        entry.chart.timeScale().fitContent();
        return;
      }
      entry.chart.timeScale().setVisibleRange({ from: first.time, to: last });
    };
  }

  // 막대 계열 하나짜리 작은 차트. 0을 기준으로 위아래로 그린다.
  // 여러 개를 위아래로 놓으므로 끌거나 확대하지 못하게 해 날짜가 어긋나지 않게 한다.
  function barChart(element, data, colorVar, showTime) {
    const LC = window.LightweightCharts;
    const entry = makeChart(element, 0);
    entry.zoomable = false;
    entry.chart.applyOptions({
      handleScroll: false,
      handleScale: false,
      rightPriceScale: { minimumWidth: BAR_SCALE_WIDTH },
      timeScale: { visible: showTime },
    });
    const bars = entry.chart.addSeries(LC.HistogramSeries, {
      priceLineVisible: false,
      lastValueVisible: false,
      priceFormat: { type: 'price', precision: 0, minMove: 1 },
    });
    bars.setData(data);
    const paint = function () { bars.applyOptions({ color: cssVar(colorVar) }); };
    paint();
    entry.painters.push(paint);
    entry.chart.timeScale().fitContent();
  }

  // 원화 금액을 억 단위 정수로 바꾼다. 음수도 0에서 먼 쪽으로 반올림한다(사사오입).
  // 끝의 `+ 0`은 -0을 0으로 바꾼다(-0은 축에 "-0"으로 찍힌다).
  function toEok(won) {
    return Math.sign(won) * Math.round(Math.abs(won) / WON_PER_EOK) + 0;
  }

  // 날짜별 순매수(원)를 첫날부터 더한 누적값(억 원)으로 바꾼다.
  function cumulative(flows, key) {
    let total = 0;
    return flows.map(function (flow) {
      total += flow[key];
      return { time: flow.time, value: toEok(total) };
    });
  }

  // 날짜별 순매수(억 원).
  function daily(flows, key) {
    return flows.map(function (flow) {
      return { time: flow.time, value: toEok(flow[key]) };
    });
  }

  // 여러 버튼 중 하나를 고르는 묶음(기간 버튼).
  function segment(box, onPick) {
    box.addEventListener('click', function (event) {
      const button = event.target.closest('button[data-value]');
      if (!button) return;
      box.querySelectorAll('button').forEach(function (other) { other.classList.toggle('active', other === button); });
      onPick(button.dataset.value);
    });
  }

  // 자리의 `data-src`에서 데이터를 받아 draw로 그린다. 실패하면 그 자리에 이유를 적는다.
  function load(id, draw) {
    const element = document.getElementById(id);
    if (element) loadInto(element, draw); // 없으면 이 화면에 없는 차트
  }

  // 응답은 줄의 목록이거나, 줄이 `points`에 든 객체(거시지표)다.
  async function loadInto(element, draw) {
    if (!window.LightweightCharts) {
      showMessage(element, '차트를 불러오지 못했습니다. 인터넷 연결을 확인하세요.');
      return;
    }
    try {
      const response = await fetch(element.dataset.src);
      if (!response.ok) throw new Error('응답 코드 ' + response.status);
      const data = await response.json();
      const rows = Array.isArray(data) ? data : data.points;
      if (!rows.length) {
        showMessage(element, '그릴 데이터가 없습니다.');
        return;
      }
      draw(element, data);
    } catch (error) {
      console.error('차트를 그리지 못했습니다:', element.dataset.src, error);
      showMessage(element, '차트를 그리지 못했습니다: ' + error.message);
    }
  }

  document.addEventListener('alpha-theme', function () {
    charts.forEach(function (entry) { entry.restyle(); });
  });

  load('price-chart', function (element, bars) {
    const setRange = candleChart(element, bars, Number(element.dataset.precision) || 0);
    setRange(DEFAULT_RANGE);
    const range = document.getElementById('range');
    if (range) segment(range, function (value) { setRange(Number(value)); });
  });

  load('flow-chart', function (element, flows) {
    lineChart(element, [
      { data: cumulative(flows, 'foreign_net'), colorVar: '--accent' },
      { data: cumulative(flows, 'institution_net'), colorVar: '--line-2' },
      { data: cumulative(flows, 'individual_net'), colorVar: '--muted' },
    ], 0);
    // 일별 순매수는 같은 데이터로 계열마다 작은 막대 차트를 그린다. 날짜 축은 맨 아래 차트에만 둔다.
    // 접힌 동안에는 자리의 크기가 0이라 처음 펼칠 때 한 번만 그린다.
    const fold = document.getElementById('flow-bars');
    if (!fold) return;
    let drawn = false;
    const drawBars = function () {
      if (drawn || !fold.open) return;
      drawn = true;
      const boxes = fold.querySelectorAll('[data-flow]');
      boxes.forEach(function (box, index) {
        barChart(box, daily(flows, box.dataset.flow), box.dataset.color, index === boxes.length - 1);
      });
    };
    fold.addEventListener('toggle', drawBars);
    drawBars(); // 데이터가 오기 전에 이미 펼쳐 둔 경우
  });

  // 섹터 그룹 상세: 판정 기간마다 선 하나를 그린다. payload는 { periods, points }이고
  // 점에는 값이 있는 기간만 키로 들어 있다. 범례(`return-legend`)도 같은 색으로 채운다.
  load('return-chart', function (element, payload) {
    const colors = ['--accent', '--line-2', '--muted'];
    const lines = payload.periods.map(function (period, index) {
      const key = String(period);
      const data = payload.points
        .filter(function (point) { return point[key] !== undefined; })
        .map(function (point) { return { time: point.time, value: point[key] }; });
      return { data: data, colorVar: colors[Math.min(index, colors.length - 1)], label: period + '일 수익률' };
    });
    lineChart(element, lines, 2);
    const legend = document.getElementById('return-legend');
    if (!legend) return;
    legend.replaceChildren.apply(legend, lines.map(function (line) {
      const item = document.createElement('span');
      const mark = document.createElement('i');
      mark.style.background = 'var(' + line.colorVar + ')';
      item.append(mark, line.label);
      return item;
    }));
  });

  // 거시지표 화면: 카드가 화면에 들어올 때 그 차트를 그린다(카드가 여러 개다).
  // 기간 버튼은 이미 그린 차트와 나중에 그릴 차트 모두에 적용한다.
  const macroBoxes = document.querySelectorAll('[data-macro]');
  if (macroBoxes.length) {
    let years = DEFAULT_YEARS;
    const setters = [];
    const drawMacro = function (box) {
      loadInto(box, function (element, payload) {
        const setYears = macroChart(element, payload);
        setYears(years);
        setters.push(setYears);
      });
    };
    if ('IntersectionObserver' in window) {
      const observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (item) {
          if (!item.isIntersecting) return;
          observer.unobserve(item.target);
          drawMacro(item.target);
        });
      }, { rootMargin: '200px' });
      macroBoxes.forEach(function (box) { observer.observe(box); });
    } else {
      macroBoxes.forEach(drawMacro);
    }
    const period = document.getElementById('period');
    if (period) {
      segment(period, function (value) {
        years = Number(value);
        setters.forEach(function (setYears) { setYears(years); });
      });
    }
  }
})();
