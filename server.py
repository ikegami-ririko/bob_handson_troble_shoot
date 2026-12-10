"""ポンプ試験データ表示Webアプリ（教育用モック）

起動: python server.py  ->  http://127.0.0.1:8000/
標準ライブラリのみ使用。既定で 0.0.0.0 にバインドする（環境変数 HOST / PORT で変更可）。
Render等では PORT 環境変数で指定されたポートを使う。
"""
import csv
import datetime
import html
import io
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
BASE_DIR = Path(__file__).resolve().parent
CSV_PATH = BASE_DIR / "data" / "pump_tests.csv"
CSS_PATH = BASE_DIR / "style.css"
JS_PATH = BASE_DIR / "app.js"

REQUIRED_COLUMNS = ["timestamp", "test_id", "flow_lpm", "pressure_kpa", "temperature_c", "status"]
NUMERIC_COLUMNS = ["flow_lpm", "pressure_kpa", "temperature_c"]
# 旧列名 -> 現行列名（CSVの列名変更に対応するための別名）
COLUMN_ALIASES = {"flow_rate_lpm": "flow_lpm"}

# グラフに描く基準線（表示専用の仮値。PASS/FAIL判定はCSVの status 列に従う）
# dir: "min" = 基準値以上が正常 / "max" = 基準値以下が正常
THRESHOLDS = {
    "flow": {"label": "流量", "unit": "L/min", "limit": 110.0, "dir": "min"},
    "pressure": {"label": "圧力", "unit": "kPa", "limit": 240.0, "dir": "min"},
    "temp": {"label": "温度", "unit": "℃", "limit": 38.0, "dir": "max"},
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("pump_app")


def load_rows(path):
    """CSVを読み込み、必須列を検証して数値列をfloatに変換した行のリストを返す。"""
    with open(path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        reader.fieldnames = [COLUMN_ALIASES.get(c, c) for c in (reader.fieldnames or [])]
        header = reader.fieldnames
        missing = [c for c in REQUIRED_COLUMNS if c not in header]
        if missing:
            raise ValueError(
                "必須列が不足しています: %s (CSVヘッダー: %s)" % (", ".join(missing), ", ".join(header))
            )
        rows = []
        for line_no, row in enumerate(reader, start=2):
            try:
                for col in NUMERIC_COLUMNS:
                    row[col] = float(row[col])
            except (TypeError, ValueError) as e:
                raise ValueError("数値変換エラー: %d行目 (%s)" % (line_no, e)) from e
            rows.append(row)
    return rows


def summarize(rows):
    count = len(rows)
    avg_flow = sum(r["flow_lpm"] for r in rows) / count if count else 0.0
    max_pressure = max((r["pressure_kpa"] for r in rows), default=0.0)
    fail_count = sum(1 for r in rows if r["status"] == "FAIL")
    return count, avg_flow, max_pressure, fail_count


def esc(value):
    return html.escape(str(value))


def render_donut(count, fail_count):
    """PASS/FAIL比率のドーナツ（SVG）と凡例を返す。JS無効でも表示できるようサーバー側で生成する。"""
    pass_count = count - fail_count
    radius = 44.0
    circ = 2 * 3.141592653589793 * radius
    pass_len = circ * pass_count / count if count else 0.0
    fail_len = circ * fail_count / count if count else 0.0
    pct = round(pass_count / count * 100) if count else 0
    return (
        '<div class="ratio">'
        '<svg class="donut" viewBox="0 0 120 120" role="img" aria-label="判定比率 PASS率 %d%%（PASS %d件、FAIL %d件）">'
        '<circle class="donut-track" cx="60" cy="60" r="%.0f"/>'
        '<circle class="donut-pass" cx="60" cy="60" r="%.0f" stroke-dasharray="%.2f %.2f" transform="rotate(-90 60 60)"/>'
        '<circle class="donut-fail" cx="60" cy="60" r="%.0f" stroke-dasharray="%.2f %.2f" '
        'stroke-dashoffset="%.2f" transform="rotate(-90 60 60)"/>'
        '<text class="donut-pct" x="60" y="62" text-anchor="middle">%d%%</text>'
        '<text class="donut-sub" x="60" y="80" text-anchor="middle">PASS率</text>'
        '</svg>'
        '<ul class="ratio-legend">'
        '<li><span class="badge pass">PASS</span><b>%d</b>件</li>'
        '<li><span class="badge fail">FAIL</span><b>%d</b>件</li>'
        '</ul></div>'
        % (
            pct, pass_count, fail_count,
            radius,
            radius, pass_len, circ - pass_len,
            radius, fail_len, circ - fail_len, -pass_len,
            pct, pass_count, fail_count,
        )
    )


def render_trend(rows):
    """折れ線グラフ用のセクション。描画はapp.jsが行う（JS無効時は hidden のまま）。"""
    points = [
        {
            "id": r["test_id"], "ts": r["timestamp"], "flow": r["flow_lpm"],
            "pressure": r["pressure_kpa"], "temp": r["temperature_c"], "status": r["status"],
        }
        for r in rows
    ]
    # JSON を属性値に入れるため、引用符を含めてエスケープする
    return (
        '<section id="trend-section" hidden>'
        '<h2>推移グラフ</h2>'
        '<div class="chart" id="trend" data-points="%s" data-thresholds="%s"></div>'
        '</section>'
        % (
            html.escape(json.dumps(points, ensure_ascii=False), quote=True),
            html.escape(json.dumps(THRESHOLDS, ensure_ascii=False), quote=True),
        )
    )


def fail_detail(r):
    """FAIL行の詳細文（基準値との差）。基準を外れた指標だけを列挙する。表示専用の目安。"""
    values = {"flow": r["flow_lpm"], "pressure": r["pressure_kpa"], "temp": r["temperature_c"]}
    parts = []
    for key, info in THRESHOLDS.items():
        diff = values[key] - info["limit"]
        if info["dir"] == "min" and diff < 0:
            parts.append("%s %.1f %s 不足（基準 %.0f 以上）" % (info["label"], -diff, info["unit"], info["limit"]))
        elif info["dir"] == "max" and diff > 0:
            parts.append("%s %.1f %s 超過（基準 %.0f 以下）" % (info["label"], diff, info["unit"], info["limit"]))
    return " / ".join(parts) if parts else "基準値内ですが、CSVの判定は FAIL です。"


def render_page(rows):
    count, avg_flow, max_pressure, fail_count = summarize(rows)
    max_flow = max((r["flow_lpm"] for r in rows), default=0.0) or 1.0
    now = datetime.datetime.now()

    table_rows = []
    bar_rows = []
    for r in rows:
        cls = "fail" if r["status"] == "FAIL" else "pass"
        detail = ' data-detail="%s"' % html.escape(fail_detail(r), quote=True) if cls == "fail" else ""
        table_rows.append(
            '<tr class="%s"%s><td>%s</td><td>%s</td><td class="num">%.1f</td>'
            '<td class="num">%.1f</td><td class="num">%.1f</td>'
            '<td><span class="badge %s">%s</span></td></tr>'
            % (
                cls, detail, esc(r["timestamp"]), esc(r["test_id"]), r["flow_lpm"],
                r["pressure_kpa"], r["temperature_c"], cls, esc(r["status"]),
            )
        )
        width = r["flow_lpm"] / max_flow * 100
        bar_rows.append(
            '<div class="bar-row"><span class="bar-label">%s</span>'
            '<div class="bar-track"><div class="bar %s" style="width:%.1f%%"></div></div>'
            '<span class="bar-value">%.1f</span></div>'
            % (esc(r["test_id"]), cls, width, r["flow_lpm"])
        )

    return """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ポンプ試験モニタ（デモ）</title>
<link rel="stylesheet" href="/style.css">
<script src="/app.js" defer></script>
</head>
<body>
<header class="app-header">
<div class="app-header-inner">
<h1>ポンプ試験モニタ（デモ）</h1>
<div class="header-tools">
<span class="updated">最終更新: <time id="updated" datetime="%s">%s</time></span>
<a class="link-btn" href="/download.csv" download>CSV</a>
<a class="button" href="/">更新</a>
</div>
</div>
</header>
<main>
<h2>サマリー</h2>
<div class="summary">
<div class="card"><span class="label">試験件数</span><span class="value">%d<span class="unit">件</span></span></div>
<div class="card"><span class="label">平均流量</span><span class="value">%.1f<span class="unit">L/min</span></span></div>
<div class="card"><span class="label">最大圧力</span><span class="value">%.1f<span class="unit">kPa</span></span></div>
<div class="card"><span class="label">異常件数</span><span class="value">%d<span class="unit">件</span></span></div>
</div>

<div class="grid-2">
<section class="col">
<h2>判定比率</h2>
%s
</section>
<section class="col">
<h2>流量グラフ</h2>
<div class="chart">
%s
</div>
</section>
</div>

<h2>データ一覧</h2>
<div class="table-wrap">
<table>
<thead><tr><th data-type="text">日時</th><th data-type="text">試験ID</th><th class="num" data-type="num">流量(L/min)</th><th class="num" data-type="num">圧力(kPa)</th><th class="num" data-type="num">温度(℃)</th><th data-type="text">判定</th></tr></thead>
<tbody>
%s
</tbody>
</table>
</div>

%s
<p class="note">教育用モックです。実際の設備データではありません。</p>
</main>
</body>
</html>
""" % (
        now.isoformat(timespec="seconds"), now.strftime("%H:%M:%S"),
        count, avg_flow, max_pressure, fail_count, render_donut(count, fail_count),
        "\n".join(bar_rows), "\n".join(table_rows), render_trend(rows),
    )


ERROR_PAGE = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ポンプ試験モニタ（デモ）</title>
<link rel="stylesheet" href="/style.css">
</head>
<body>
<header class="app-header">
<div class="app-header-inner">
<h1>ポンプ試験モニタ（デモ）</h1>
<a class="button" href="/">更新</a>
</div>
</header>
<main>
<div class="error"><p>データを読み込めません。</p>
<p>管理者に連絡してください。</p></div>
</main>
</body>
</html>
"""

NOT_FOUND_PAGE = """<!DOCTYPE html>
<html lang="ja">
<head><meta charset="utf-8"><title>404 Not Found</title></head>
<body><h1>404 Not Found</h1><p>ページが見つかりません。</p></body>
</html>
"""


def rows_to_csv(rows):
    """検証済みの行を、現行列名のCSV文字列に変換する（旧列名のCSVでも出力は現行列名）。"""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(REQUIRED_COLUMNS)
    for r in rows:
        writer.writerow([r[c] for c in REQUIRED_COLUMNS])
    return buf.getvalue()


class Handler(BaseHTTPRequestHandler):
    def _send(self, status, content_type, body, extra_headers=None):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._handle_index()
        elif path == "/style.css":
            self._send(200, "text/css; charset=utf-8", CSS_PATH.read_text(encoding="utf-8"))
        elif path == "/app.js":
            self._send(200, "text/javascript; charset=utf-8", JS_PATH.read_text(encoding="utf-8"))
        elif path == "/download.csv":
            self._handle_download()
        else:
            logger.warning("404 Not Found: %s", path)
            self._send(404, "text/html; charset=utf-8", NOT_FOUND_PAGE)

    def _handle_index(self):
        try:
            rows = load_rows(CSV_PATH)
            page = render_page(rows)
        except Exception:
            # 詳細（スタックトレース・ファイルパス）はサーバーログのみに出力する
            logger.exception("CSVの読み込みに失敗しました: %s", CSV_PATH)
            self._send(500, "text/html; charset=utf-8", ERROR_PAGE)
            return
        self._send(200, "text/html; charset=utf-8", page)

    def _handle_download(self):
        try:
            body = rows_to_csv(load_rows(CSV_PATH))
        except Exception:
            # 画面と同様、詳細はサーバーログのみに出力する
            logger.exception("CSVの読み込みに失敗しました（ダウンロード）: %s", CSV_PATH)
            self._send(500, "text/plain; charset=utf-8", "データを読み込めません。")
            return
        self._send(
            200, "text/csv; charset=utf-8", body,
            {"Content-Disposition": 'attachment; filename="pump_tests.csv"'},
        )

    def log_message(self, format, *args):
        logger.info("%s - %s", self.address_string(), format % args)


def main():
    server = HTTPServer((HOST, PORT), Handler)
    logger.info("起動しました: http://%s:%d/ (Ctrl+C で停止)", "127.0.0.1" if HOST == "0.0.0.0" else HOST, PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("停止します")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
