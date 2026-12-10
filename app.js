/* ポンプ試験モニタ - クライアント側スクリプト
   JS無効でも画面は読めること（プログレッシブエンハンスメント）。
   操作UI（フィルタ・検索・ソート）はここで生成し、サーバーのHTMLには含めない。 */
(function () {
  "use strict";

  /* ---- 表のフィルタ・検索・ソート ---- */
  function initTable() {
    var wrap = document.querySelector(".table-wrap");
    var table = wrap && wrap.querySelector("table");
    if (!table) { return; }

    var tbody = table.tBodies[0];
    var rows = Array.prototype.slice.call(tbody.rows);
    /* 親行 -> 詳細行（FAIL行のみ）。並べ替え・絞り込み時に親行へ追従させる */
    var details = new Map();
    var headers = Array.prototype.slice.call(table.tHead.rows[0].cells);
    var total = rows.length;
    var state = { status: "all", query: "", sortCol: -1, sortDir: "asc" };

    /* ツールバー */
    var bar = document.createElement("div");
    bar.className = "toolbar";
    bar.innerHTML =
      '<label class="field"><span>判定</span>' +
      '<select class="js-status">' +
      '<option value="all">すべて</option>' +
      '<option value="pass">PASS</option>' +
      '<option value="fail">FAIL</option>' +
      "</select></label>" +
      '<label class="field grow"><span>試験ID検索</span>' +
      '<input class="js-query" type="search" placeholder="例: P-003" autocomplete="off"></label>' +
      '<span class="count" aria-live="polite"></span>';
    wrap.parentNode.insertBefore(bar, wrap);

    var statusSel = bar.querySelector(".js-status");
    var queryInput = bar.querySelector(".js-query");
    var countEl = bar.querySelector(".count");

    /* 該当なしメッセージ */
    var empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "該当するデータがありません";
    empty.hidden = true;
    wrap.appendChild(empty);

    /* ソート可能な見出しをボタン化 */
    headers.forEach(function (th, i) {
      var label = th.textContent;
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sort-btn";
      btn.textContent = label;
      th.textContent = "";
      th.appendChild(btn);
      th.setAttribute("aria-sort", "none");
      btn.addEventListener("click", function () { sortBy(i); });
    });

    /* FAIL行の詳細展開（クリック / Enter / Space） */
    rows.forEach(function (r) {
      var text = r.getAttribute("data-detail");
      if (!text) { return; }
      var dr = document.createElement("tr");
      dr.className = "detail-row";
      dr.hidden = true;
      var td = document.createElement("td");
      td.colSpan = headers.length;
      td.textContent = "詳細: " + text;
      dr.appendChild(td);
      details.set(r, dr);
      r.classList.add("expandable");
      r.tabIndex = 0;
      r.setAttribute("role", "button");
      r.setAttribute("aria-expanded", "false");
      function toggle() {
        var open = r.getAttribute("aria-expanded") !== "true";
        r.setAttribute("aria-expanded", String(open));
        dr.hidden = !open || r.hidden;
      }
      r.addEventListener("click", toggle);
      r.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
      });
      r.parentNode.insertBefore(dr, r.nextSibling);
    });

    function placeDetails() {
      rows.forEach(function (r) {
        var dr = details.get(r);
        if (dr) { tbody.insertBefore(dr, r.nextSibling); }
      });
    }

    function cellValue(row, col) {
      var text = row.cells[col].textContent.trim();
      if (headers[col].getAttribute("data-type") === "num") {
        var n = parseFloat(text);
        return isNaN(n) ? 0 : n;
      }
      return text;
    }

    function sortBy(col) {
      state.sortDir = state.sortCol === col && state.sortDir === "asc" ? "desc" : "asc";
      state.sortCol = col;
      var dir = state.sortDir === "asc" ? 1 : -1;
      rows.sort(function (a, b) {
        var x = cellValue(a, col);
        var y = cellValue(b, col);
        return x < y ? -dir : x > y ? dir : 0;
      });
      rows.forEach(function (r) { tbody.appendChild(r); });
      placeDetails();
      headers.forEach(function (th, i) {
        th.setAttribute(
          "aria-sort",
          i === col ? (state.sortDir === "asc" ? "ascending" : "descending") : "none"
        );
      });
    }

    function applyFilter() {
      var q = state.query.toLowerCase();
      var shown = 0;
      rows.forEach(function (r) {
        var okStatus = state.status === "all" || r.classList.contains(state.status);
        var okQuery = q === "" || r.cells[1].textContent.toLowerCase().indexOf(q) !== -1;
        var visible = okStatus && okQuery;
        r.hidden = !visible;
        var dr = details.get(r);
        if (dr) { dr.hidden = !visible || r.getAttribute("aria-expanded") !== "true"; }
        if (visible) { shown += 1; }
      });
      countEl.textContent = shown + " / " + total + " 件";
      empty.hidden = shown !== 0;
    }

    statusSel.addEventListener("change", function () {
      state.status = statusSel.value;
      applyFilter();
    });
    queryInput.addEventListener("input", function () {
      state.query = queryInput.value.trim();
      applyFilter();
    });

    applyFilter();
  }

  /* ---- 推移グラフ（SVG折れ線・基準線・ツールチップ） ---- */
  var SVG_NS = "http://www.w3.org/2000/svg";

  function svgEl(name, attrs) {
    var el = document.createElementNS(SVG_NS, name);
    Object.keys(attrs || {}).forEach(function (k) { el.setAttribute(k, attrs[k]); });
    return el;
  }

  function initTrend() {
    var section = document.getElementById("trend-section");
    var host = document.getElementById("trend");
    if (!section || !host) { return; }

    var points, limits;
    try {
      points = JSON.parse(host.getAttribute("data-points"));
      limits = JSON.parse(host.getAttribute("data-thresholds"));
    } catch (e) {
      return; /* データが読めなければ非表示のまま */
    }
    if (!points.length) { return; }

    var keys = Object.keys(limits);
    var current = keys[0];

    /* タブ */
    var tabs = document.createElement("div");
    tabs.className = "tabs";
    tabs.setAttribute("role", "group");
    tabs.setAttribute("aria-label", "表示する指標");
    var tabBtns = {};
    keys.forEach(function (k) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "tab";
      b.textContent = limits[k].label;
      b.addEventListener("click", function () { current = k; draw(); });
      tabs.appendChild(b);
      tabBtns[k] = b;
    });

    var stage = document.createElement("div");
    stage.className = "trend-stage";
    var tip = document.createElement("div");
    tip.className = "tooltip";
    tip.hidden = true;
    var legend = document.createElement("p");
    legend.className = "trend-legend";
    host.appendChild(tabs);
    host.appendChild(stage);
    host.appendChild(legend);
    section.hidden = false;

    var W = 720, H = 300, M = { l: 52, r: 16, t: 16, b: 34 };

    function draw() {
      var info = limits[current];
      keys.forEach(function (k) { tabBtns[k].setAttribute("aria-pressed", String(k === current)); });

      /* 基準値はレコードごと（ポンプ別）。全点で同じ値なら単一の基準線として扱う */
      var lims = points.map(function (p) { return p.limits[current]; });
      var uniform = lims.every(function (v) { return v === lims[0]; });
      var vals = points.map(function (p) { return p[current]; });
      var lo = Math.min.apply(null, vals.concat(lims));
      var hi = Math.max.apply(null, vals.concat(lims));
      var pad = (hi - lo) * 0.12 || 1;
      lo -= pad; hi += pad;

      var n = points.length;
      function x(i) { return M.l + (n === 1 ? (W - M.l - M.r) / 2 : i * (W - M.l - M.r) / (n - 1)); }
      function y(v) { return M.t + (hi - v) * (H - M.t - M.b) / (hi - lo); }

      var svg = svgEl("svg", {
        "class": "trend-svg", viewBox: "0 0 " + W + " " + H, role: "img",
        "aria-label": info.label + "の推移（" + info.unit + "）。基準値は" + (uniform ? String(lims[0]) : "ポンプごとに異なります")
      });

      /* 横グリッドと目盛 */
      for (var g = 0; g <= 4; g++) {
        var gv = lo + (hi - lo) * g / 4;
        svg.appendChild(svgEl("line", { "class": "grid", x1: M.l, x2: W - M.r, y1: y(gv), y2: y(gv) }));
        var gt = svgEl("text", { "class": "axis", x: M.l - 8, y: y(gv) + 4, "text-anchor": "end" });
        gt.textContent = gv.toFixed(1);
        svg.appendChild(gt);
      }

      /* 基準線（ポンプ別に値が違う場合は点ごとの階段状） */
      if (uniform) {
        svg.appendChild(svgEl("line", {
          "class": "limit", x1: M.l, x2: W - M.r, y1: y(lims[0]), y2: y(lims[0])
        }));
      } else {
        var ld = lims.map(function (v, i) { return (i ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1); }).join(" ");
        svg.appendChild(svgEl("path", { "class": "limit limit-step", d: ld }));
      }
      /* 折れ線 */
      var d = points.map(function (p, i) { return (i ? "L" : "M") + x(i).toFixed(1) + " " + y(p[current]).toFixed(1); }).join(" ");
      svg.appendChild(svgEl("path", { "class": "line", d: d }));

      /* 基準値ラベルは折れ線より手前に描き、縁取りで線と重なっても読めるようにする */
      var lt = svgEl("text", { "class": "limit-label", x: M.l + 6, y: y(lims[0]) - 6, "text-anchor": "start" });
      lt.textContent = uniform
        ? "基準 " + (info.dir === "min" ? "≧ " : "≦ ") + lims[0] + " " + info.unit
        : "基準（ポンプ別）" + (info.dir === "min" ? "≧" : "≦");
      svg.appendChild(lt);

      /* X軸ラベル（試験ID）と点 */
      points.forEach(function (p, i) {
        var xt = svgEl("text", { "class": "axis", x: x(i), y: H - 10, "text-anchor": "middle" });
        xt.textContent = p.id;
        svg.appendChild(xt);

        var fail = p.status === "FAIL";
        var cx = x(i), cy = y(p[current]);
        /* FAILは色に加えて形（ひし形）でも区別する */
        var mark = fail
          ? svgEl("rect", { "class": "pt fail", x: cx - 6, y: cy - 6, width: 12, height: 12, transform: "rotate(45 " + cx + " " + cy + ")" })
          : svgEl("circle", { "class": "pt pass", cx: cx, cy: cy, r: 5 });
        mark.setAttribute("tabindex", "0");
        mark.setAttribute("aria-label", p.id + " " + p.pump + " " + p[current].toFixed(1) + " " + info.unit + " " + p.status);
        function show() {
          tip.hidden = false;
          tip.textContent = p.id + " [" + p.pump + "]：" + p[current].toFixed(1) + " " + info.unit + "（" + p.status + "）\n基準 " +
            (info.dir === "min" ? "≧ " : "≦ ") + p.limits[current] + "\n" + p.ts;
          tip.style.left = (cx / W * 100) + "%";
          tip.style.top = (cy / H * 100) + "%";
        }
        mark.addEventListener("mouseenter", show);
        mark.addEventListener("focus", show);
        mark.addEventListener("mouseleave", function () { tip.hidden = true; });
        mark.addEventListener("blur", function () { tip.hidden = true; });
        svg.appendChild(mark);
      });

      stage.textContent = "";
      stage.appendChild(svg);
      stage.appendChild(tip);
      tip.hidden = true;
      legend.textContent = "● PASS　◆ FAIL　点線＝その試験の基準値（ポンプ別基準値マスターに基づく判定）";
    }

    draw();
  }

  /* ---- マスターデータのCSVアップロード（台帳・基準値） ---- */
  function initMasterUpload() {
    var host = document.getElementById("master-upload");
    if (!host) { return; }
    var kinds = [
      { path: "/upload/pumps", label: "ポンプ台帳CSV", cols: "pump_id, name, location, model" },
      { path: "/upload/limits", label: "基準値CSV", cols: "pump_id, flow_min_lpm, pressure_min_kpa, temp_max_c" }
    ];
    kinds.forEach(function (k) {
      var box = document.createElement("div");
      box.className = "upload-box";
      var title = document.createElement("label");
      title.className = "upload-title";
      title.textContent = k.label + "（列: " + k.cols + "）";
      var input = document.createElement("input");
      input.type = "file";
      input.accept = ".csv,text/csv";
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "button";
      btn.textContent = "アップロード";
      var msg = document.createElement("p");
      msg.className = "upload-msg";
      msg.setAttribute("role", "status");
      title.appendChild(input);
      box.appendChild(title);
      box.appendChild(btn);
      box.appendChild(msg);
      host.appendChild(box);

      function show(ok, text) {
        msg.textContent = text;
        msg.className = "upload-msg " + (ok ? "ok" : "ng");
      }
      btn.addEventListener("click", function () {
        var file = input.files && input.files[0];
        if (!file) { show(false, "ファイルを選択してください。"); return; }
        btn.disabled = true;
        show(true, "送信中…");
        file.text().then(function (body) {
          return fetch(k.path, {
            method: "POST",
            headers: { "Content-Type": "text/csv; charset=utf-8", "X-Requested-With": "pump-app" },
            body: body
          });
        }).then(function (res) {
          return res.json().then(function (j) { return { ok: res.ok && j.ok, message: j.message }; });
        }).then(function (r) {
          show(r.ok, r.message);
          /* 成功したら反映のため少し待って再読込（マスター表・以降の判定が更新される） */
          if (r.ok) { window.setTimeout(function () { window.location.reload(); }, 800); }
        }).catch(function () {
          show(false, "アップロードに失敗しました。");
        }).then(function () { btn.disabled = false; });
      });
    });
  }

  /* ---- テーマ切替・自動更新（設定はlocalStorageに保存） ---- */
  function load(key) {
    try { return window.localStorage.getItem(key); } catch (e) { return null; }
  }
  function save(key, value) {
    try { window.localStorage.setItem(key, value); } catch (e) { /* 保存不可でも動作は続ける */ }
  }

  /* ちらつき防止のため、テーマだけはDOM構築前に適用する */
  if (load("pump-theme") === "dark") {
    document.documentElement.setAttribute("data-theme", "dark");
  }

  function initHeaderTools() {
    var tools = document.querySelector(".header-tools");
    if (!tools) { return; }
    var refreshBtn = tools.querySelector(".button");

    /* ダークモード切替 */
    var themeBtn = document.createElement("button");
    themeBtn.type = "button";
    themeBtn.className = "link-btn";
    function renderTheme() {
      var dark = document.documentElement.getAttribute("data-theme") === "dark";
      themeBtn.textContent = dark ? "ライト" : "ダーク";
      themeBtn.setAttribute("aria-pressed", String(dark));
      themeBtn.setAttribute("aria-label", "ダークモード");
    }
    themeBtn.addEventListener("click", function () {
      var dark = document.documentElement.getAttribute("data-theme") === "dark";
      if (dark) { document.documentElement.removeAttribute("data-theme"); }
      else { document.documentElement.setAttribute("data-theme", "dark"); }
      save("pump-theme", dark ? "light" : "dark");
      renderTheme();
    });
    renderTheme();

    /* 自動更新: 間隔選択（オフ/5/10/30秒）。ページ全体を再読み込みする */
    var sel = document.createElement("select");
    sel.className = "auto-select";
    sel.setAttribute("aria-label", "自動更新の間隔");
    [["0", "自動更新: オフ"], ["3", "3秒ごと"], ["5", "5秒ごと"], ["10", "10秒ごと"], ["30", "30秒ごと"]].forEach(function (o) {
      var op = document.createElement("option");
      op.value = o[0];
      op.textContent = o[1];
      sel.appendChild(op);
    });
    /* 初回（未設定）は、ランダム生成の変化が見えるよう3秒ごとを既定にする */
    var saved = load("pump-refresh");
    sel.value = ["0", "3", "5", "10", "30"].indexOf(saved) !== -1 ? saved : "3";

    var timer = null;
    function schedule() {
      if (timer) { window.clearTimeout(timer); timer = null; }
      var sec = parseInt(sel.value, 10);
      /* マスター欄を開いている間は、入力中に画面が消えないよう自動更新しない */
      var master = document.getElementById("master-section");
      if (master && master.open) { return; }
      if (sec > 0) { timer = window.setTimeout(function () { window.location.reload(); }, sec * 1000); }
    }
    var masterEl = document.getElementById("master-section");
    if (masterEl) { masterEl.addEventListener("toggle", schedule); }
    sel.addEventListener("change", function () { save("pump-refresh", sel.value); schedule(); });

    tools.insertBefore(sel, refreshBtn);
    tools.insertBefore(themeBtn, refreshBtn);
    schedule();
  }

  document.addEventListener("DOMContentLoaded", function () {
    document.documentElement.classList.add("js");
    initHeaderTools();
    initTable();
    initTrend();
    initMasterUpload();
  });
})();
