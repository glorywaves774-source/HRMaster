/* HRMaster+ report charts (Stage 16). Reads <canvas data-chart='{json}'> — no inline scripts (CSP).
 * Colours come from CSS custom properties (validated palette, light and dark steps), so a theme switch
 * re-reads them. Colour follows the series' fixed slot, never its rank. Every chart also has a data table. */
(function () {
  'use strict';
  if (!window.Chart) return;
  var root = document.documentElement;
  var charts = [];

  function css(name) { return getComputedStyle(root).getPropertyValue(name).trim(); }
  function nf(digits) { return new Intl.NumberFormat('en-GH', { minimumFractionDigits: digits, maximumFractionDigits: digits }); }
  var fmt = {
    int: function (v) { return nf(0).format(v); },
    num: function (v) { return nf(1).format(v); },
    pct: function (v) { return nf(1).format(v) + '%'; },
    rating: function (v) { return nf(2).format(v); },
    money: function (v) { return 'GH₵ ' + nf(2).format(v); },
    days: function (v) { return nf(0).format(v) + ' days'; }
  };
  function axisFmt(kind) {
    return function (v) {
      if (kind === 'money') return 'GH₵ ' + (Math.abs(v) >= 1e6 ? nf(1).format(v / 1e6) + 'm' : Math.abs(v) >= 1e3 ? nf(0).format(v / 1e3) + 'k' : nf(0).format(v));
      if (kind === 'pct') return nf(0).format(v) + '%';
      return nf(Number.isInteger(v) ? 0 : 1).format(v);
    };
  }

  function colours(spec) {
    var ink = css('--chart-ink'), ink2 = css('--chart-ink-2'), grid = css('--chart-grid'), axis = css('--chart-axis');
    var surface = css('--chart-surface');
    var sets = spec.series.map(function (s, i) {
      if (spec.ordinal && spec.series.length === 1) {
        return spec.labels.map(function (_, j) { return css('--ordinal-' + Math.min(5, j + 1)); });
      }
      var slot = (s.slot === undefined || s.slot === null) ? i + 1 : s.slot;
      return css('--series-' + slot);
    });
    return { ink: ink, ink2: ink2, grid: grid, axis: axis, surface: surface, sets: sets };
  }

  function build(canvas) {
    var spec;
    try { spec = JSON.parse(canvas.getAttribute('data-chart')); } catch (e) { return; }
    var c = colours(spec);
    var horizontal = !!spec.horizontal, stacked = !!spec.stacked, line = spec.kind === 'line';
    var valueFmt = fmt[spec.fmt] || fmt.int;
    var n = spec.series.length;
    var datasets = spec.series.map(function (s, i) {
      var ds = { label: s.name, data: s.values, backgroundColor: c.sets[i], borderColor: c.sets[i] };
      if (line) {
        ds.borderWidth = 2; ds.pointRadius = 0; ds.pointHoverRadius = 5; ds.pointHitRadius = 12;
        ds.pointHoverBorderColor = c.surface; ds.pointHoverBorderWidth = 2; ds.tension = 0; ds.fill = false;
      } else {
        ds.maxBarThickness = horizontal ? 22 : 36;
        ds.borderRadius = stacked ? (i === n - 1 ? 4 : 0) : 4;
        ds.borderSkipped = 'start';
        // 2px surface gap between adjacent fills (stack segments and neighbouring bars)
        ds.borderColor = c.surface;
        ds.borderWidth = stacked ? (horizontal ? { right: 2 } : { top: 2 }) : 0;
      }
      return ds;
    });
    var valueAxis = {
      beginAtZero: true, stacked: stacked,
      grid: { color: c.grid, drawTicks: false }, border: { display: false },
      ticks: { color: c.ink2, padding: 6, callback: axisFmt(spec.fmt), maxTicksLimit: 6, font: { size: 11 } }
    };
    if (!spec.fmt || spec.fmt === 'int') valueAxis.ticks.precision = 0;  // counts: no 0.5 ticks
    var peak = Math.max.apply(null, spec.series.map(function (s) { return Math.max.apply(null, s.values.map(Number).filter(isFinite).concat([0])); }));
    if (spec.fmt === 'pct' && !stacked && peak > 50) valueAxis.suggestedMax = 100;
    if (spec.fmt === 'rating') { valueAxis.max = 5; }
    var catAxis = {
      stacked: stacked, grid: { display: false }, border: { color: c.axis },
      ticks: { color: c.ink2, font: { size: 11 }, autoSkip: !horizontal, maxRotation: 0,
               callback: function (v) { var l = this.getLabelForValue(v); return l && l.length > 24 ? l.slice(0, 23) + '…' : l; } }
    };
    var chart = new window.Chart(canvas, {
      type: line ? 'line' : 'bar',
      data: { labels: spec.labels, datasets: datasets },
      options: {
        indexAxis: horizontal ? 'y' : 'x',
        maintainAspectRatio: false, responsive: true, animation: root.hasAttribute('data-force-light') ? false : { duration: 250 },
        interaction: { mode: 'index', intersect: false, axis: horizontal ? 'y' : 'x' },
        layout: { padding: { top: 4, right: 8 } },
        scales: horizontal ? { x: valueAxis, y: catAxis } : { x: catAxis, y: valueAxis },
        plugins: {
          legend: { display: false },  // an HTML legend sits above the chart for 2+ series
          tooltip: {
            backgroundColor: css('--chart-surface'), titleColor: c.ink, bodyColor: c.ink, borderColor: c.axis,
            borderWidth: 1, padding: 10, boxPadding: 4, usePointStyle: true,
            callbacks: { label: function (ctx) {
              var v = horizontal ? ctx.parsed.x : ctx.parsed.y;
              return (n > 1 ? ctx.dataset.label + ': ' : '') + (v === null || v === undefined ? '—' : valueFmt(v));
            } }
          }
        }
      }
    });
    charts.push({ chart: chart, spec: spec });
  }

  function restyle() {
    charts.forEach(function (o) {
      var c = colours(o.spec), ch = o.chart;
      ch.data.datasets.forEach(function (ds, i) {
        ds.backgroundColor = c.sets[i];
        ds.borderColor = o.spec.kind === 'line' ? c.sets[i] : c.surface;
      });
      ['x', 'y'].forEach(function (k) {
        var s = ch.options.scales[k];
        s.ticks.color = c.ink2;
        if (s.grid && s.grid.display !== false) s.grid.color = c.grid;
        if (s.border && s.border.display !== false) s.border.color = c.axis;
      });
      var t = ch.options.plugins.tooltip;
      t.backgroundColor = c.surface; t.titleColor = c.ink; t.bodyColor = c.ink; t.borderColor = c.axis;
      ch.update('none');
    });
  }

  document.querySelectorAll('canvas[data-chart]').forEach(build);
  new MutationObserver(restyle).observe(root, { attributes: true, attributeFilter: ['data-theme'] });
  window.addEventListener('beforeprint', function () { charts.forEach(function (o) { o.chart.resize(); }); });

  /* Editing a date switches the period selector to "Custom dates". */
  document.querySelectorAll('form[data-report-filters]').forEach(function (form) {
    var range = form.querySelector('select[name=range]');
    form.querySelectorAll('input[type=date]').forEach(function (inp) {
      inp.addEventListener('change', function () { if (range) range.value = 'custom'; });
    });
  });
})();
