"""ポンプ試験モニタ（教育用モック・ランダムデータ版）

起動: python server.py  ->  http://127.0.0.1:8000/
標準ライブラリのみ使用。既定で 0.0.0.0 にバインドする（環境変数 HOST / PORT で変更可）。
Render等では PORT 環境変数で指定されたポートを使う。

- 試験データはCSVではなく、バックグラウンドのスレッドが一定周期でランダム生成する（メモリ上、再起動で消える）。
- 一定確率で生成レコードが壊れ（列欠落・数値不正）、その間は画面が HTTP 500 になる。次の周期で自動復旧する。
- マスターデータ（ポンプ台帳・ポンプ別基準値）は、画面からCSVをアップロードして差し替えられる。

環境変数（任意）:
  GEN_INTERVAL_SEC  生成周期（秒）          既定 3
  HISTORY_SIZE      保持する試験件数         既定 20
  FAIL_RATE         FAIL判定になる確率 0-1   既定 0.2
  FAULT_RATE        障害を注入する確率 0-1   既定 0.15（0で障害なし）
"""
import csv
import datetime
import html
import io
import json
import logging
import math
import os
import random
import re
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _env_number(name, default, cast, lo, hi):
    """環境変数を数値として読む。不正値は既定値に戻し、範囲 lo..hi に収める。"""
    try:
        value = cast(os.environ.get(name, default))
    except ValueError:
        value = cast(default)
    return min(max(value, lo), hi)


HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
GEN_INTERVAL_SEC = _env_number("GEN_INTERVAL_SEC", 3, float, 1, 3600)
HISTORY_SIZE = _env_number("HISTORY_SIZE", 20, int, 5, 200)
FAIL_RATE = _env_number("FAIL_RATE", 0.2, float, 0, 1)
FAULT_RATE = _env_number("FAULT_RATE", 0.15, float, 0, 1)

BASE_DIR = Path(__file__).resolve().parent
CSS_PATH = BASE_DIR / "style.css"
JS_PATH = BASE_DIR / "app.js"
# アップロードされたマスターの保存先（再起動後も残す）。無い場合は内蔵の既定値を使う
UPLOAD_PUMPS_PATH = BASE_DIR / "data" / "uploaded_pump_master.csv"
UPLOAD_LIMITS_PATH = BASE_DIR / "data" / "uploaded_pump_thresholds.csv"

# 試験レコードの項目
REQUIRED_COLUMNS = ["timestamp", "test_id", "pump_id", "flow_lpm", "pressure_kpa", "temperature_c", "status"]
NUMERIC_COLUMNS = ["flow_lpm", "pressure_kpa", "temperature_c"]

# マスターCSVの列
PUMP_COLUMNS = ["pump_id", "name", "location", "model"]
LIMIT_COLUMNS = ["pump_id", "flow_min_lpm", "pressure_min_kpa", "temp_max_c"]
MAX_PUMPS = 20
MAX_UPLOAD_BYTES = 64 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,20}$")
UPLOAD_HEADER = "X-Requested-With"
UPLOAD_HEADER_VALUE = "pump-app"

# 指標の表示情報。dir: "min" = 基準値以上が正常 / "max" = 基準値以下が正常
METRICS = {
    "flow": {"label": "流量", "unit": "L/min", "dir": "min", "col": "flow_lpm", "limit_key": "flow_min_lpm"},
    "pressure": {"label": "圧力", "unit": "kPa", "dir": "min", "col": "pressure_kpa", "limit_key": "pressure_min_kpa"},
    "temp": {"label": "温度", "unit": "℃", "dir": "max", "col": "temperature_c", "limit_key": "temp_max_c"},
}

# マスターは既定では持たない（アップロードは任意）。
# 台帳が未登録の間は汎用ポンプIDで生成し、基準値が未登録のポンプには共通の DEFAULT_LIMIT を使う
DEFAULT_LIMIT = {"flow_min_lpm": 110.0, "pressure_min_kpa": 240.0, "temp_max_c": 38.0}
GENERIC_PUMP_IDS = ["P-01", "P-02", "P-03", "P-04"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("pump_app")


# ---------------------------------------------------------------------------
# マスターデータ（ポンプ台帳・ポンプ別基準値）
# ---------------------------------------------------------------------------
def limits_for(limits, pump_id):
    """ポンプの基準値。未登録なら既定値。"""
    return limits.get(pump_id, DEFAULT_LIMIT)


def _read_master_csv(text, required):
    """マスターCSVを検証し、(行番号, 列→文字列) のリストを返す。不正なら ValueError。"""
    reader = csv.DictReader(io.StringIO(text))
    header = [h.strip() for h in (reader.fieldnames or [])]
    reader.fieldnames = header
    missing = [c for c in required if c not in header]
    if missing:
        raise ValueError(
            "必須列が不足しています: %s (CSVヘッダー: %s)" % (", ".join(missing), ", ".join(header) or "なし")
        )
    rows = []
    for line_no, row in enumerate(reader, start=2):
        if None in row:
            raise ValueError("%d行目: 列数がヘッダーより多いです" % line_no)
        if any(row[c] is None for c in required):
            raise ValueError("%d行目: 列数が不足しています" % line_no)
        rows.append((line_no, {c: row[c].strip() for c in required}))
        if len(rows) > MAX_PUMPS:
            raise ValueError("データ行が多すぎます（最大 %d 行）" % MAX_PUMPS)
    if not rows:
        raise ValueError("データ行がありません")
    return rows


def _check_id(value, line_no):
    if not ID_RE.match(value):
        raise ValueError("%d行目: pump_id は英数字・ハイフン・アンダースコアの20文字以内で指定してください" % line_no)
    return value


def parse_pumps(text):
    """ポンプ台帳CSVを {pump_id: {name, location, model}} に変換する。"""
    pumps = {}
    for line_no, row in _read_master_csv(text, PUMP_COLUMNS):
        pid = _check_id(row["pump_id"], line_no)
        if pid in pumps:
            raise ValueError("%d行目: pump_id %s が重複しています" % (line_no, pid))
        if not row["name"] or len(row["name"]) > 40:
            raise ValueError("%d行目: name は1〜40文字で指定してください" % line_no)
        if len(row["location"]) > 60 or len(row["model"]) > 40:
            raise ValueError("%d行目: location は60文字以内、model は40文字以内で指定してください" % line_no)
        pumps[pid] = {"name": row["name"], "location": row["location"], "model": row["model"]}
    return pumps


def parse_limits(text):
    """基準値CSVを {pump_id: {flow_min_lpm, pressure_min_kpa, temp_max_c}} に変換する。"""
    limits = {}
    for line_no, row in _read_master_csv(text, LIMIT_COLUMNS):
        pid = _check_id(row["pump_id"], line_no)
        if pid in limits:
            raise ValueError("%d行目: pump_id %s が重複しています" % (line_no, pid))
        values = {}
        for col in LIMIT_COLUMNS[1:]:
            try:
                number = float(row[col])
            except ValueError as e:
                raise ValueError("%d行目: %s を数値に変換できません" % (line_no, col)) from e
            if not math.isfinite(number) or not 0 < number <= 100000:
                raise ValueError("%d行目: %s は 0 より大きく 100000 以下の数値にしてください" % (line_no, col))
            values[col] = number
        limits[pid] = values
    return limits


def _to_csv(header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def pumps_to_csv(pumps):
    return _to_csv(PUMP_COLUMNS, [[pid, p["name"], p["location"], p["model"]] for pid, p in pumps.items()])


def limits_to_csv(limits):
    return _to_csv(LIMIT_COLUMNS, [[pid] + [lim[c] for c in LIMIT_COLUMNS[1:]] for pid, lim in limits.items()])


def _write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


class Master:
    """マスターデータの保持。リクエストスレッドと生成スレッドから使うため、ロックで保護する。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._pumps = {}
        self._limits = {}

    def snapshot(self):
        with self._lock:
            return dict(self._pumps), dict(self._limits)

    def load_saved(self):
        """アップロード済みのマスターがあれば読み込む。壊れていれば警告して既定値のまま使う。"""
        for path, parser, attr in (
            (UPLOAD_PUMPS_PATH, parse_pumps, "_pumps"),
            (UPLOAD_LIMITS_PATH, parse_limits, "_limits"),
        ):
            if not path.exists():
                continue
            try:
                parsed = parser(path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, ValueError):
                logger.warning("保存済みマスターを読めないため既定値を使います: %s", path.name, exc_info=True)
                continue
            with self._lock:
                setattr(self, attr, parsed)
            logger.info("保存済みマスターを読み込みました: %s", path.name)

    def replace_pumps(self, pumps):
        _write_atomic(UPLOAD_PUMPS_PATH, pumps_to_csv(pumps))  # 保存に失敗したらメモリは変えない
        with self._lock:
            self._pumps = pumps

    def replace_limits(self, limits):
        _write_atomic(UPLOAD_LIMITS_PATH, limits_to_csv(limits))
        with self._lock:
            self._limits = limits


# ---------------------------------------------------------------------------
# ランダムデータ生成・障害注入
# ---------------------------------------------------------------------------
def validate_record(raw):
    """生成レコードを検証し、数値列をfloatに変換した辞書を返す。不正なら ValueError。"""
    missing = [c for c in REQUIRED_COLUMNS if c not in raw]
    if missing:
        raise ValueError(
            "必須列が不足しています: %s (レコードの項目: %s)" % (", ".join(missing), ", ".join(raw))
        )
    rec = dict(raw)
    for col in NUMERIC_COLUMNS:
        try:
            rec[col] = float(raw[col])
        except (TypeError, ValueError) as e:
            raise ValueError("数値変換エラー: %s の値 %r を数値に変換できません" % (col, raw[col])) from e
    return rec


def judge(flow, pressure, temp, lim):
    ok = (
        flow >= lim["flow_min_lpm"]
        and pressure >= lim["pressure_min_kpa"]
        and temp <= lim["temp_max_c"]
    )
    return "PASS" if ok else "FAIL"


def make_record(pump_id, lim, ts, seq, anomaly):
    """基準値を基に値をばらつかせて1件生成する。anomaly なら1〜3指標を基準から外す。"""
    bad = set(random.sample(list(METRICS), random.randint(1, 3))) if anomaly else set()
    flow = lim["flow_min_lpm"] * (random.uniform(0.70, 0.97) if "flow" in bad else random.uniform(1.03, 1.20))
    pressure = lim["pressure_min_kpa"] * (random.uniform(0.75, 0.97) if "pressure" in bad else random.uniform(1.02, 1.12))
    temp = lim["temp_max_c"] * (random.uniform(1.03, 1.25) if "temp" in bad else random.uniform(0.88, 0.98))
    flow, pressure, temp = round(flow, 1), round(pressure, 1), round(temp, 1)
    return {
        "timestamp": ts.isoformat(timespec="seconds"),
        "test_id": "T-%04d" % seq,
        "pump_id": pump_id,
        "flow_lpm": flow,
        "pressure_kpa": pressure,
        "temperature_c": temp,
        "status": judge(flow, pressure, temp, lim),
        "limit": dict(lim),  # 生成時点の基準値（マスター差し替え後も、過去レコードの判定根拠を保つ）
    }


def corrupt(raw):
    """システム障害の再現: 項目の欠落・数値不正・欠損値のいずれかでレコードを壊す。"""
    kind = random.choice(["列欠落", "数値不正", "欠損値"])
    col = random.choice(NUMERIC_COLUMNS)
    bad = dict(raw)
    if kind == "列欠落":
        del bad[col]
    elif kind == "数値不正":
        bad[col] = random.choice(["N/A", "--", "###", "abc"])
    else:
        bad[col] = None
    return kind, col, bad


class Store:
    """生成した試験データの保持。壊れたレコードは履歴に入れず fault に置き、次の周期で正常レコードが来たら消す。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._rows = deque(maxlen=HISTORY_SIZE)
        self._fault = None
        self._seq = 0

    def next_seq(self):
        with self._lock:
            self._seq += 1
            return self._seq

    def add(self, rec):
        with self._lock:
            self._rows.append(rec)
            if self._fault is not None:
                self._fault = None
                logger.info("障害から復旧しました: %s を正常に生成しました", rec["test_id"])

    def set_fault(self, raw):
        with self._lock:
            self._fault = raw

    def get_rows(self):
        """履歴を返す。障害中は不正レコードの検証で ValueError になる（呼び出し側が500にする）。"""
        with self._lock:
            rows = list(self._rows)
            fault = self._fault
        if fault is not None:
            validate_record(fault)
        return rows


MASTER = Master()
STORE = Store()


def generate_once(ts, with_fault=True):
    """1周期分の生成。一定確率で障害を注入し、そうでなければ履歴に追加する。"""
    pumps, limits = MASTER.snapshot()
    pump_id = random.choice(list(pumps) or GENERIC_PUMP_IDS)
    rec = make_record(pump_id, limits_for(limits, pump_id), ts, STORE.next_seq(), random.random() < FAIL_RATE)
    if with_fault and random.random() < FAULT_RATE:
        kind, col, bad = corrupt(rec)
        STORE.set_fault(bad)
        logger.warning("障害を注入しました: 種別=%s 項目=%s ポンプ=%s（次の周期で復旧します）", kind, col, pump_id)
        return
    STORE.add(rec)


def prefill():
    """起動直後から画面にデータがあるよう、過去分を障害なしで生成する。"""
    now = datetime.datetime.now()
    for i in range(HISTORY_SIZE):
        generate_once(now - datetime.timedelta(seconds=GEN_INTERVAL_SEC * (HISTORY_SIZE - i)), with_fault=False)


def generator_loop(stop):
    while not stop.wait(GEN_INTERVAL_SEC):
        try:
            generate_once(datetime.datetime.now())
        except Exception:
            logger.exception("データ生成に失敗しました")


# ---------------------------------------------------------------------------
# 画面生成
# ---------------------------------------------------------------------------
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
    """折れ線グラフ用のセクション。描画はapp.jsが行う（JS無効時は hidden のまま）。
    基準線はレコード生成時点のポンプ別基準値（r["limit"]）で描く。"""
    points = [
        {
            "id": r["test_id"], "ts": r["timestamp"], "pump": r["pump_id"],
            "flow": r["flow_lpm"], "pressure": r["pressure_kpa"], "temp": r["temperature_c"],
            "status": r["status"],
            "limits": {key: r["limit"][info["limit_key"]] for key, info in METRICS.items()},
        }
        for r in rows
    ]
    metrics = {key: {"label": i["label"], "unit": i["unit"], "dir": i["dir"]} for key, i in METRICS.items()}
    # JSON を属性値に入れるため、引用符を含めてエスケープする
    return (
        '<section id="trend-section" hidden>'
        '<h2>推移グラフ</h2>'
        '<div class="chart" id="trend" data-points="%s" data-thresholds="%s"></div>'
        '</section>'
        % (
            html.escape(json.dumps(points, ensure_ascii=False), quote=True),
            html.escape(json.dumps(metrics, ensure_ascii=False), quote=True),
        )
    )


def fail_detail(r):
    """FAIL行の詳細文（生成時点のポンプ別基準値との差）。基準を外れた指標だけを列挙する。"""
    parts = []
    for info in METRICS.values():
        limit = r["limit"][info["limit_key"]]
        diff = r[info["col"]] - limit
        if info["dir"] == "min" and diff < 0:
            parts.append("%s %.1f %s 不足（基準 %.1f 以上）" % (info["label"], -diff, info["unit"], limit))
        elif info["dir"] == "max" and diff > 0:
            parts.append("%s %.1f %s 超過（基準 %.1f 以下）" % (info["label"], diff, info["unit"], limit))
    return " / ".join(parts) if parts else "基準値を満たしていません。"


def pump_label(pumps, pump_id):
    """台帳が未登録（空）の間はIDだけ表示する。台帳があるのに無いIDは注記を付ける。"""
    p = pumps.get(pump_id)
    if p:
        return "%s (%s)" % (p["name"], pump_id)
    return "%s（台帳に未登録）" % pump_id if pumps else pump_id


def render_master(pumps, limits):
    """マスターデータ（台帳＋基準値）の表とアップロード欄。アップロード操作の部品はapp.jsが生成する。"""
    body = []
    # 台帳があれば台帳のポンプ、無ければ基準値だけが登録されたポンプを表示する
    for pid in (pumps or limits):
        p = pumps.get(pid, {"name": "-", "location": "-", "model": "-"})
        lim = limits_for(limits, pid)
        body.append(
            '<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td>'
            '<td class="num">%.1f</td><td class="num">%.1f</td><td class="num">%.1f</td></tr>'
            % (
                esc(pid), esc(p["name"]), esc(p["location"]), esc(p["model"]),
                lim["flow_min_lpm"], lim["pressure_min_kpa"], lim["temp_max_c"],
            )
        )
    if body:
        table = (
            '<div class="table-wrap"><table class="master-table">'
            '<thead><tr><th>ポンプID</th><th>名称</th><th>設置場所</th><th>型式</th>'
            '<th class="num">流量下限(L/min)</th><th class="num">圧力下限(kPa)</th><th class="num">温度上限(℃)</th></tr></thead>'
            '<tbody>%s</tbody></table></div>' % "\n".join(body)
        )
    else:
        table = (
            '<p class="empty-master">未登録（任意です）。CSVをアップロードするまでは、汎用ポンプ（%s）を'
            '共通の基準値（流量 %.0f / 圧力 %.0f / 温度 %.0f）で生成します。</p>'
            % (esc(", ".join(GENERIC_PUMP_IDS)), DEFAULT_LIMIT["flow_min_lpm"],
               DEFAULT_LIMIT["pressure_min_kpa"], DEFAULT_LIMIT["temp_max_c"])
        )
    return (
        '<details id="master-section" class="master">'
        '<summary>マスターデータ（ポンプ台帳・基準値）</summary>'
        '<p class="hint">開いている間は自動更新を一時停止します。CSVはUTF-8で保存してください。'
        '台帳: <a href="/master/pumps.csv" download>pump_master.csv</a> / '
        '基準値: <a href="/master/limits.csv" download>pump_thresholds.csv</a>'
        '（現在の内容。未登録のときは見出しだけの雛形になります）</p>'
        '%s<div id="master-upload"></div>'
        '</details>' % table
    )


def render_page(rows, pumps, limits):
    count, avg_flow, max_pressure, fail_count = summarize(rows)
    max_flow = max((r["flow_lpm"] for r in rows), default=0.0) or 1.0
    now = datetime.datetime.now()

    table_rows = []
    bar_rows = []
    for r in rows:
        cls = "fail" if r["status"] == "FAIL" else "pass"
        detail = ' data-detail="%s"' % html.escape(fail_detail(r), quote=True) if cls == "fail" else ""
        table_rows.append(
            '<tr class="%s"%s><td>%s</td><td>%s</td><td>%s</td><td class="num">%.1f</td>'
            '<td class="num">%.1f</td><td class="num">%.1f</td>'
            '<td><span class="badge %s">%s</span></td></tr>'
            % (
                cls, detail, esc(r["timestamp"]), esc(r["test_id"]), esc(pump_label(pumps, r["pump_id"])),
                r["flow_lpm"], r["pressure_kpa"], r["temperature_c"], cls, esc(r["status"]),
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
<thead><tr><th data-type="text">日時</th><th data-type="text">試験ID</th><th data-type="text">ポンプ</th><th class="num" data-type="num">流量(L/min)</th><th class="num" data-type="num">圧力(kPa)</th><th class="num" data-type="num">温度(℃)</th><th data-type="text">判定</th></tr></thead>
<tbody>
%s
</tbody>
</table>
</div>

%s
%s
<p class="note">教育用モックです。データはランダム生成した架空のもので、実際の設備データではありません。</p>
</main>
</body>
</html>
""" % (
        now.isoformat(timespec="seconds"), now.strftime("%H:%M:%S"),
        count, avg_flow, max_pressure, fail_count, render_donut(count, fail_count),
        "\n".join(bar_rows), "\n".join(table_rows), render_trend(rows), render_master(pumps, limits),
    )


# 障害中は生成周期ごとに自動で再読込し、復旧したら通常画面に戻る（JS不要のmeta refresh）
ERROR_PAGE = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="%d">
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
<p>管理者に連絡してください。（一定時間後に自動で再読み込みします）</p></div>
</main>
</body>
</html>
""" % max(1, math.ceil(GEN_INTERVAL_SEC))

NOT_FOUND_PAGE = """<!DOCTYPE html>
<html lang="ja">
<head><meta charset="utf-8"><title>404 Not Found</title></head>
<body><h1>404 Not Found</h1><p>ページが見つかりません。</p></body>
</html>
"""


def rows_to_csv(rows):
    """検証済みの試験データをCSV文字列に変換する。"""
    return _to_csv(REQUIRED_COLUMNS, [[r[c] for c in REQUIRED_COLUMNS] for r in rows])


# ---------------------------------------------------------------------------
# HTTPハンドラ
# ---------------------------------------------------------------------------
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

    def _send_json(self, status, ok, message):
        self._send(status, "application/json; charset=utf-8", json.dumps({"ok": ok, "message": message}, ensure_ascii=False))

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
        elif path in ("/master/pumps.csv", "/master/limits.csv"):
            self._handle_master_download(path)
        else:
            logger.warning("404 Not Found: %s", path)
            self._send(404, "text/html; charset=utf-8", NOT_FOUND_PAGE)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path in ("/upload/pumps", "/upload/limits"):
            self._handle_upload(path.rsplit("/", 1)[1])
        else:
            logger.warning("404 Not Found (POST): %s", path)
            self.close_connection = True  # 未読の本文が残らないよう接続を閉じる
            self._send(404, "text/html; charset=utf-8", NOT_FOUND_PAGE)

    def _handle_index(self):
        try:
            rows = STORE.get_rows()
            pumps, limits = MASTER.snapshot()
            page = render_page(rows, pumps, limits)
        except Exception:
            # 詳細（スタックトレース）はサーバーログのみに出力する
            logger.exception("試験データの取得に失敗しました（画面）")
            self._send(500, "text/html; charset=utf-8", ERROR_PAGE)
            return
        self._send(200, "text/html; charset=utf-8", page)

    def _handle_download(self):
        try:
            body = rows_to_csv(STORE.get_rows())
        except Exception:
            # 画面と同様、詳細はサーバーログのみに出力する
            logger.exception("試験データの取得に失敗しました（ダウンロード）")
            self._send(500, "text/plain; charset=utf-8", "データを読み込めません。")
            return
        self._send(
            200, "text/csv; charset=utf-8", body,
            {"Content-Disposition": 'attachment; filename="pump_tests.csv"'},
        )

    def _handle_master_download(self, path):
        pumps, limits = MASTER.snapshot()
        if path == "/master/pumps.csv":
            body, name = pumps_to_csv(pumps), "pump_master.csv"
        else:
            body, name = limits_to_csv(limits), "pump_thresholds.csv"
        self._send(200, "text/csv; charset=utf-8", body, {"Content-Disposition": 'attachment; filename="%s"' % name})

    def _handle_upload(self, kind):
        """マスターCSVのアップロード。検証に成功した場合だけ差し替え、失敗時は既存のマスターを変えない。"""
        # 別オリジンのページからの送信を防ぐ（独自ヘッダーはプリフライトが必要になり、本サーバーは許可しない）
        if self.headers.get(UPLOAD_HEADER) != UPLOAD_HEADER_VALUE:
            self.close_connection = True
            self._send_json(403, False, "このリクエストは許可されていません。")
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_UPLOAD_BYTES:
            self.close_connection = True
            self._send_json(413 if length > MAX_UPLOAD_BYTES else 400, False,
                            "ファイルサイズは 1 バイト以上 %d KB 以下にしてください。" % (MAX_UPLOAD_BYTES // 1024))
            return
        raw = self.rfile.read(length)
        label = "ポンプ台帳" if kind == "pumps" else "基準値"
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            logger.warning("マスターのアップロードを拒否しました（%s）: UTF-8ではありません", label)
            self._send_json(400, False, "UTF-8として読み込めません。UTF-8で保存し直してください。")
            return
        try:
            if kind == "pumps":
                parsed = parse_pumps(text)
                MASTER.replace_pumps(parsed)
            else:
                parsed = parse_limits(text)
                MASTER.replace_limits(parsed)
        except (ValueError, csv.Error) as e:
            logger.warning("マスターのアップロードを拒否しました（%s）: %s", label, e)
            self._send_json(400, False, "%sCSVを取り込めません: %s" % (label, e))
            return
        except Exception:
            logger.exception("マスターの保存に失敗しました（%s）", label)
            self._send_json(500, False, "保存に失敗しました。")
            return
        logger.info("マスターを更新しました（%s）: %d 件", label, len(parsed))
        self._send_json(200, True, "%sを %d 件取り込みました。" % (label, len(parsed)))

    def log_message(self, format, *args):
        logger.info("%s - %s", self.address_string(), format % args)


def main():
    MASTER.load_saved()
    prefill()
    stop = threading.Event()
    threading.Thread(target=generator_loop, args=(stop,), name="generator", daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    logger.info("起動しました: http://%s:%d/ (Ctrl+C で停止)", "127.0.0.1" if HOST == "0.0.0.0" else HOST, PORT)
    logger.info("生成周期=%.0f秒 保持件数=%d FAIL率=%.2f 障害確率=%.2f", GEN_INTERVAL_SEC, HISTORY_SIZE, FAIL_RATE, FAULT_RATE)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("停止します")
    finally:
        stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
