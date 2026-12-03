"""確認アプリのサーバー（Python の標準ライブラリだけ）。

  - ふだんは 127.0.0.1 にだけつなぐ（家のネットワークには出さない）。Host がこのMac以外なら断る
  - --lan のときだけ同じWi-Fiから開ける。合言葉（.env の KEIBA_APP_PASSPHRASE）が無いと起動しない。
    このMac以外からは合言葉を入れるまで何も見せない（5回まちがえると10分止める）
  - --remote-port と --remote-name のときだけ、外から用の入口を 127.0.0.1 の別の番号に作る（Tailscale の serve が中継する。
    2026-12-03 たかむね決定）。この入口は、どこから来ても（中継は 127.0.0.1 から来るので）合言葉を入れるまで何も見せない。
    Host は --remote-name（Tailscale の名前）か 127.0.0.1 のその番号だけ受け、送信の Origin は https://その名前 だけ受ける
  - 書き込み（購入記録・メモ・設定）は POST で、起動ごとに作る合言葉（token）が合うときだけ受け付ける
  - 予想の台帳は読取専用。書き込むのは data/app/purchases.sqlite（追記専用）だけ
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import threading
import time
import traceback
from contextlib import ExitStack
from pathlib import Path
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import pages
from .data import ALLOC_LABEL, METHOD_TABS, MODES, TIME_POINTS, Cache, LedgerBusy, valid_race_key
from .store import InputError, Store

HOST = "127.0.0.1"
MAX_BODY = 64 * 1024
MIN_PASSPHRASE = 10
LOGIN_LIMIT, LOGIN_LOCK_SEC = 5, 600
LOGIN_COOKIE_AGE = 30 * 24 * 60 * 60
REMOTE_AUTH_COOKIE = "__Host-keiba-app-auth"
REMOTE_LOGIN_KEY = "remote"   # 外から用の入口は中継で全部 127.0.0.1 から来るので、合言葉の失敗回数は入口全体で数える
_DNS_NAME = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def read_passphrase(repo_root: Path) -> str:
    """環境変数か、リポジトリの .env（git には上げない）から読む。"""
    v = os.environ.get("KEIBA_APP_PASSPHRASE", "")
    env = repo_root / ".env"
    if not v and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("KEIBA_APP_PASSPHRASE="):
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
    return v


def remote_hosts(name: str, port: int) -> list[str]:
    """外から用の入口で受ける Host：Tailscale の名前（443 は番号を付けない形も）と、中継が書き換えた場合の 127.0.0.1 の番号。"""
    name = (name or "").strip().lower().rstrip(".")
    if not _DNS_NAME.fullmatch(name):
        raise ValueError(f"--remote-name は Tailscale の名前（例：mac.tailXXXX.ts.net）で書いてね：{name!r}")
    return [name, f"{name}:443", f"127.0.0.1:{port}"]


def lan_address() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))   # 送信はしない（経路の決定だけ）
            return s.getsockname()[0]
    except OSError:
        return None


APP_ID = "keiba-confirm-app"

CMP_CACHE_PAIRS = 20   # 覚えておく新旧比較の組の数


class App:
    def __init__(self, paths, store_path=None, default_mode="live", passphrase: str | None = None,
                 *, lan: bool | None = None, remote_name: str | None = None):
        self.paths = paths
        self.default_mode = default_mode if default_mode in MODES else "live"
        self.cache = Cache(paths)
        self.store = Store(store_path or paths.data_dir / "app" / "purchases.sqlite", protect=(paths.ledger_path,))
        self.token = secrets.token_urlsafe(24)
        self.lan = bool(passphrase) if lan is None else (lan and bool(passphrase))   # 同じWi-Fiから開けるか（--lan）
        self.remote_name = remote_name   # 外から用の入口（Tailscale）の名前。無ければ None
        self.passphrase = passphrase or ""
        # 同じWi-Fiのログイン用。既存のクッキーを引き続き受ける。
        self.auth_value = hmac.new(self.passphrase.encode(), b"keiba-app-login-v1", hashlib.sha256).hexdigest() if self.lan else ""
        self.failures: dict[str, list[float]] = {}
        self._fail_lock = threading.Lock()   # 合言葉の失敗回数は、同時のログインでも取りこぼさない
        self._cmp_cache: dict = {}

    def _sign_remote_expiry(self, expires: str) -> str:
        message = f"keiba-app-remote-login-v1:{self.remote_name}:{expires}".encode()
        return hmac.new(self.passphrase.encode(), message, hashlib.sha256).hexdigest()

    def new_remote_session(self) -> str:
        expires = str(int(time.time()) + LOGIN_COOKIE_AGE)
        return f"{expires}.{self._sign_remote_expiry(expires)}"

    def accepts_remote_session(self, value: str) -> bool:
        expires, _, signature = value.partition(".")
        if len(expires) > 12 or not expires.isascii() or not expires.isdecimal() or not signature.isascii():
            return False
        return time.time() < int(expires) and hmac.compare_digest(signature, self._sign_remote_expiry(expires))

    def compare(self, va: str, vb: str) -> dict:
        from .data import version_compare
        lp = self.paths.ledger_path
        key = (va, vb, lp.stat().st_mtime_ns if lp.exists() else 0)
        if key not in self._cmp_cache:
            try:
                out = version_compare(lp, va, vb)
            except sqlite3.OperationalError as exc:
                # 収集が台帳を書いている間：同じ2つの版の前の結果があればそれを出し、無ければ「読み込み中」
                old = next((v for k, v in self._cmp_cache.items() if k[:2] == (va, vb)), None)
                if old is None:
                    raise LedgerBusy(str(exc)) from exc
                return {**old, "stale": "台帳の書込み中だったので、前に計算した比較を表示中"}
            # 版の組ごとに最新の1つを残す（複数のタブで別の組を開いていても、書込み中に前の比較を出せるように）
            self._cmp_cache = {k: v for k, v in self._cmp_cache.items() if k[:2] != (va, vb)}
            self._cmp_cache[key] = out
            while len(self._cmp_cache) > CMP_CACHE_PAIRS:
                self._cmp_cache.pop(next(iter(self._cmp_cache)))
        return self._cmp_cache[key]

    def locked(self, ip: str) -> bool:
        now = time.time()
        with self._fail_lock:
            self.failures[ip] = [t for t in self.failures.get(ip, []) if now - t < LOGIN_LOCK_SEC]
            return len(self.failures[ip]) >= LOGIN_LIMIT

    def try_login(self, ip: str, given: str) -> str:
        """'ok' / 'ng' / 'locked'。判定と回数の記録を1つのロックの中で行う（同時に何回送っても上限を超えない）。"""
        now = time.time()
        with self._fail_lock:
            fails = [t for t in self.failures.get(ip, []) if now - t < LOGIN_LOCK_SEC]
            if len(fails) >= LOGIN_LIMIT:
                self.failures[ip] = fails
                return "locked"
            if hmac.compare_digest(given.encode(), self.passphrase.encode()):
                self.failures.pop(ip, None)
                return "ok"
            fails.append(now)
            self.failures[ip] = fails
            return "ng"

    def extra_status(self) -> dict:
        root = self.paths.data_dir / "live"
        out = {}
        f = root / "health.json"
        if f.exists():
            try:
                out["health"] = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                out["health"] = {"errors": ["health.json が読めない"]}
        oc = root / "odds_check.csv"
        if oc.exists():
            import csv
            from datetime import datetime
            rows = list(csv.DictReader(oc.open(encoding="utf-8")))
            out["odds"] = {"total": len(rows), "pass": sum(r.get("pass") == "True" for r in rows),
                           "file_time": f"{datetime.fromtimestamp(oc.stat().st_mtime):%m/%d %H:%M}"}
        return out

    def metrics(self) -> dict | None:
        f = self.paths.data_dir / "eval" / "metrics.json"
        try:
            return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
        except ValueError:
            return None


GET_ROUTES = {
    "/races": pages.races_page, "/race": pages.race_page, "/race/horses": pages.horses_page,
    "/race/compare": pages.compare_page, "/race/timeline": pages.timeline_page, "/race/check": pages.check_page,
    "/buy/new": pages.buy_form,
    "/history": pages.history_page, "/history/detail": pages.history_detail_page, "/note/edit": pages.note_form,
    "/results": pages.results_page, "/results/methods": pages.results_methods_page,
    "/results/conditions": pages.results_conditions_page, "/results/skips": pages.results_skips_page,
    "/improve": pages.improve_page, "/improve/history": pages.improve_history_page,
    "/menu": pages.menu_page, "/purchases": pages.purchases_page, "/settings": pages.settings_page, "/about": pages.about_page,
}


def make_handler(app: App, port: int, extra_hosts=(), *, remote: bool = False):
    """remote：外から用の入口（Tailscale の中継）。どこから来ても合言葉が要り、Host は extra_hosts だけ受ける。"""
    if remote and not app.passphrase:
        raise ValueError("外から用の入口には合言葉が要る")
    if remote and not app.remote_name:
        raise ValueError("外から用の入口には Tailscale の名前が要る")
    allowed_hosts = set(extra_hosts) if remote else {f"127.0.0.1:{port}", f"localhost:{port}", *extra_hosts}
    login_ok = remote or app.lan

    class Handler(BaseHTTPRequestHandler):
        server_version = "keiba-app"

        def log_message(self, fmt, *args):  # 端末を静かにする（エラーだけ出す）
            pass

        # ---- 共通 ----
        def _cookies(self) -> dict:
            c = SimpleCookie(self.headers.get("Cookie", ""))
            return {k: v.value for k, v in c.items()}

        def _ctx(self) -> dict:
            c = self._cookies()
            return {"mode": c.get("mode") if c.get("mode") in MODES else app.default_mode,
                    "theme": c.get("theme") if c.get("theme") in ("auto", "light", "dark") else "auto",
                    "size": c.get("size") if c.get("size") in ("normal", "large") else "normal",
                    "refresh": c.get("refresh") if c.get("refresh") in ("on", "off") else "on",
                    "token": app.token, "lan": app.lan, "tailnet": bool(app.remote_name), "remote": remote}

        def _host_ok(self) -> bool:
            if "Tailscale-Funnel-Request" in self.headers:
                return False
            # Serve の中継先を間違えても、このMacからの直接の通信として受け付けない。
            if not remote and "X-Forwarded-Host" in self.headers:
                return False
            hosts = self.headers.get_all("Host", [])
            return len(hosts) == 1 and hosts[0].lower() in allowed_hosts

        def _local(self) -> bool:
            # 外から用の入口は、中継（Tailscale の serve）が 127.0.0.1 からつなぐので、このMacの中とはみなさない
            return not remote and self.client_address[0] in ("127.0.0.1", "::1")

        def _authed(self) -> bool:
            if self._local():
                return True
            if not login_ok:
                return False
            cookies = self._cookies()
            if remote:
                return app.accepts_remote_session(cookies.get(REMOTE_AUTH_COOKIE, ""))
            return hmac.compare_digest(cookies.get("auth", "").encode(), app.auth_value.encode())

        def _origin_ok(self) -> bool:
            if remote:
                origins = self.headers.get_all("Origin", [])
                return len(origins) == 1 and origins[0].lower() == f"https://{app.remote_name}"
            origin = self.headers.get("Origin")
            return not origin or origin.lower().partition("://")[2] in allowed_hosts

        def _login_key(self) -> str:
            return REMOTE_LOGIN_KEY if remote else self.client_address[0]

        def _send(self, status: int, body: str, ctype: str = "text/html; charset=utf-8", headers: dict | None = None):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")  # no-referrer だとフォームの Origin が null になる
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'")
            for k, v in (headers or {}).items():
                for one in (v if isinstance(v, list) else [v]):
                    self.send_header(k, one)
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, to: str, cookies: list[str] | None = None):
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", to)
            self.send_header("Content-Length", "0")
            for c in cookies or []:
                self.send_header("Set-Cookie", c)
            self.end_headers()

        def _deny(self, msg="このMacの中からだけ使えるよ"):
            self._send(HTTPStatus.FORBIDDEN, msg, "text/plain; charset=utf-8")

        # ---- GET ----
        def do_GET(self):
            if not self._host_ok():
                return self._deny()
            u = urlparse(self.path)
            q = {k: v[-1] for k, v in parse_qs(u.query).items()}
            ctx = self._ctx()
            if not self._authed():
                if not login_ok:
                    return self._deny()
                return self._send(200 if u.path == "/login" else 401, pages.login_page(ctx))
            try:
                if u.path in ("/", ""):
                    return self._redirect("/races")
                if u.path == "/favicon.ico":
                    return self._send(HTTPStatus.NO_CONTENT, "")
                if u.path == "/app-id":   # 起動スクリプトが「このアプリが動いているか」を見分ける印
                    return self._send(200, APP_ID, "text/plain; charset=utf-8")
                src = app.cache.get(ctx["mode"])
                if src.stale:
                    ctx["stale"] = src.stale
                if u.path == "/purchases.csv" and src.stale:   # 古いデータのCSVは出さない（精算の状態が古いままになる）
                    raise LedgerBusy(src.stale)
                if u.path == "/purchases.csv":
                    return self._send(200, "﻿" + pages.purchases_csv(src, app.store), "text/csv; charset=utf-8",
                                      {"Content-Disposition": 'attachment; filename="keiba-purchases.csv"'})
                if u.path == "/status":
                    return self._send(200, pages.status_page(ctx, src, app.store, q, app.extra_status()))
                if u.path == "/improve/compare":
                    return self._send(200, pages.improve_compare_page(ctx, src, app.store, q, app.metrics()))
                if u.path == "/improve/versions":
                    return self._send(200, pages.improve_versions_page(ctx, src, app.store, q, app.compare))
                if u.path == "/login":
                    return self._redirect("/races")
                if u.path in ("/races", "/race"):
                    ctx["health"] = app.extra_status().get("health")
                fn = GET_ROUTES.get(u.path)
                if not fn:
                    return self._send(404, pages.layout(ctx, "見つからない", pages.empty("ページが見つからないよ", ""), None, "/races"))
                self._send(200, fn(ctx, src, app.store, q))
            except LedgerBusy:
                # 起動直後で、収集が台帳を書いている最中：少し待ってから自動で読み直す
                body = pages.layout(ctx, "読み込み中", pages.empty("いま収集が台帳を書いているところだよ", "数秒〜1分ほどで自動で読み直すね。"),
                                    None, "/races").replace("<head>", '<head><meta http-equiv="refresh" content="10">', 1)
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, body)
            except Exception:
                traceback.print_exc()
                self._send(500, pages.layout(ctx, "エラー", pages.empty("表示できなかったよ", "端末にくわしい内容を出したよ。"), None, "/races"))

        # ---- POST ----
        def do_POST(self):
            if not self._host_ok() or not self._origin_ok():
                return self._deny()
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "too large", "text/plain")
            form = parse_qs(self.rfile.read(n).decode("utf-8"), keep_blank_values=True)
            one = {k: v[-1] for k, v in form.items()}
            if urlparse(self.path).path == "/login":
                return self._post_login(one)
            if not self._authed():
                return self._deny() if not login_ok else self._redirect("/login")
            if not secrets.compare_digest(one.get("token", ""), app.token):
                return self._deny("画面が古いみたい。ページを開き直してから、もう一度送ってね")
            ctx = self._ctx()
            u = urlparse(self.path)
            try:
                if u.path == "/buy":
                    return self._post_buy(ctx, form, one)
                if u.path == "/buy/void":
                    e = app.store.entry(one.get("entry", ""))
                    if not e:
                        return self._send(404, "not found", "text/plain")
                    app.store.add(e["race_key"], "void", {}, e["memo"], e["method"], e["time_point"], e["data_mode"], e["entry_id"])
                    return self._redirect(pages.url("/history/detail", rk=e["race_key"]))
                if u.path == "/note":
                    rk = one.get("rk", "")
                    if not valid_race_key(rk):
                        return self._send(400, "rk", "text/plain")
                    app.store.set_note(rk, one.get("text", ""))
                    return self._redirect(pages.url("/history/detail", rk=rk))
                if u.path == "/settings":
                    cookies = []
                    for key, ok in (("mode", MODES), ("theme", ("auto", "light", "dark")), ("size", ("normal", "large")),
                                    ("refresh", ("on", "off"))):
                        if one.get(key) in ok:
                            cookies.append(f"{key}={one[key]}; Path=/; Max-Age=31536000; SameSite=Strict; HttpOnly")
                    return self._redirect("/menu", cookies)
                if u.path == "/improve/decision":
                    va, vb, d = one.get("a", ""), one.get("b", ""), one.get("decision", "")
                    if d not in pages.DECISIONS or not va or not vb:
                        return self._send(400, pages.layout(ctx, "判断", pages.empty("どれか1つ選んでね", ""), "improve",
                                                            pages.url("/improve/versions", a=va, b=vb)))
                    from datetime import datetime
                    text = f"{pages.DECISIONS[d]}（{datetime.now():%Y-%m-%d %H:%M}）" + (f"\n{one['memo'].strip()}" if one.get("memo", "").strip() else "")
                    app.store.set_note(pages.decision_key(va, vb), text)
                    return self._redirect(pages.url("/improve/versions", a=va, b=vb))
                return self._send(404, "not found", "text/plain")
            except LedgerBusy:
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, pages.layout(ctx, "保存していないよ", pages.empty(
                    "いま収集が台帳を書いているところだよ", "記録はまだ保存していないよ。少し待ってから、もう一度送ってね。"), None, "/races"))
            except Exception:
                traceback.print_exc()
                self._send(500, pages.layout(ctx, "エラー", pages.empty("保存できなかったよ", "端末にくわしい内容を出したよ。"), None, "/races"))

        def _post_login(self, one):
            ctx = self._ctx()
            if not login_ok:
                return self._redirect("/races")
            result = app.try_login(self._login_key(), one.get("passphrase", ""))
            if result == "locked":
                return self._send(429, pages.login_page(ctx, "まちがいが続いたので、10分待ってからもう一度ね"))
            if result == "ok":
                attrs = f"Path=/; Max-Age={LOGIN_COOKIE_AGE}; SameSite=Strict; HttpOnly"
                if remote:
                    cookie = f"{REMOTE_AUTH_COOKIE}={app.new_remote_session()}; {attrs}; Secure"
                else:
                    cookie = f"auth={app.auth_value}; {attrs}"
                return self._redirect("/races", [cookie])
            time.sleep(0.5)
            return self._send(401, pages.login_page(ctx, "合言葉がちがうよ"))

        def _post_buy(self, ctx, form, one):
            rk = one.get("rk", "")
            kind = one.get("kind", "buy")
            combos, yens = form.get("combo", []), form.get("yen", [])
            rows = list(zip(combos, yens))
            stakes: list[tuple[str, str]] = []
            fm = one.get("fm") if one.get("fm") in MODES else None      # フォームを開いたときのモード
            as_mode = one.get("as_mode") if one.get("as_mode") in MODES else None   # 確認で本人が選んだモード
            mode = as_mode or ctx["mode"]
            src = app.cache.get(ctx["mode"])
            if not src.races.get(rk) and fm:
                src = app.cache.get(fm)
            if not one.get("entry") and not as_mode and fm and fm != ctx["mode"]:
                # 別のタブで表示を切り替えた後に、前に開いたフォームを送った：黙って入れず、どちらに入れるか確認する
                q = {"rk": rk, "m": one.get("m"), "tp": one.get("tp"), "kind": kind}
                body = pages.buy_form(ctx, src, app.store, q, "",
                                      {"kind": kind, "rows": rows, "memo": one.get("memo", ""), "fm": fm, "confirm": True})
                return self._send(HTTPStatus.CONFLICT, body)
            try:
                if not valid_race_key(rk):
                    raise InputError("レースが分からない")
                for c, y in rows:
                    if not c.strip() and not y.strip():
                        continue
                    if not c.strip():
                        raise InputError(f"金額 {y} の組が空だよ")
                    if not y.strip():
                        raise InputError(f"{c} の金額が空だよ")
                    stakes.append((c.strip(), y.strip()))
                app.store.add(rk, kind, stakes, one.get("memo", ""), one.get("m") or None, one.get("tp") or None,
                              mode, one.get("entry") or None)
            except InputError as exc:
                q = {"rk": rk, "m": one.get("m"), "tp": one.get("tp"), "kind": kind, "entry": one.get("entry")}
                body = pages.buy_form(ctx, src, app.store, q, str(exc), {"kind": kind, "rows": rows, "memo": one.get("memo", ""),
                                                                       "fm": as_mode or fm})
                return self._send(HTTPStatus.BAD_REQUEST, body)
            # 確認で表示とちがうモードを選んで保存したら、保存した記録が見えるように表示もそのモードに切り替える
            switch = ([f"mode={mode}; Path=/; Max-Age=31536000; SameSite=Strict; HttpOnly"]
                      if as_mode and as_mode != ctx["mode"] else None)
            if one.get("back") == "race":   # 戻り先は、送られた文字ではなく決まった画面からサーバーが組み立てる
                tab = one.get("tab") if one.get("tab") in METHOD_TABS else "ml"
                tp = one.get("tp") if one.get("tp") in TIME_POINTS else None
                a = one.get("a") if one.get("a") in ALLOC_LABEL else None
                return self._redirect(pages.url("/race", rk=rk, m=tab, tp=tp, a=a, saved="skip"), switch)
            return self._redirect(pages.url("/history/detail", rk=rk), switch)

    return Handler


def notify_loop(app: App, stop: threading.Event, interval: int = 60, lead_min: int = 20, sender=None):
    """自信度Aで買い目のあるレースと、買い目に取消馬が残っているレースを、発走の少し前にMacの通知で知らせる。

    理由（自信度A・取消）ごとに1回。同じ周回で両方なら1つの通知にまとめる。自信度Aを知らせた後に取消が分かったら、
    取消をあらためて知らせる（取消馬の番号が増えたときも）。
    """
    from .checks import now_jst, post_datetime, pre_publish_check
    from .data import MAIN_WALLET, allocation_of
    sent: set = set()

    def send(title, text):
        esc = lambda x: x.replace("\\", "\\\\").replace('"', '\\"')
        subprocess.run(["osascript", "-e", f'display notification "{esc(text)}" with title "{esc(title)}"'],
                       check=False, timeout=10, capture_output=True)
    sender = sender or send
    while not stop.is_set():
        try:
            src = app.cache.get("live")
            now = now_jst()
            for rk, r in src.races.items():
                post = post_datetime(r)
                if not post or not (0 < (post - now).total_seconds() <= lead_min * 60):
                    continue
                if (src.results.get(rk) or {}).get("cancelled"):   # JRAが取りやめを発表したレースは知らせない
                    continue
                tp = src.latest_tp(rk)
                p = src.pick(rk, "ml", tp)[1] if tp else None
                if not p:
                    continue
                stakes = allocation_of(p, MAIN_WALLET["live"]).get("stakes") or {}
                bad = [i for i in pre_publish_check(p, stakes, r, src.names.get(rk), src.scratched_now.get(rk))
                       if i["ok"] is False and i["label"].startswith("取消")]
                title = f"{r['venue']}{r['race_number']}R {r.get('post_time') or ''}"
                lines, keys = [], []
                if bad:
                    key = (rk, "scratch", bad[0]["detail"])   # 残っている取消馬が変われば、もう一度知らせる
                    if key not in sent:
                        lines.append("買い目に取消馬が残っているよ（" + bad[0]["detail"].replace("残っている：", "") + "）。確認アプリで見てね")
                        keys.append(key)
                if p.get("confidence") == "A" and stakes and (rk, "A") not in sent:
                    lines.append(f"自信度A・三連複 {len(stakes)}点 ¥{sum(stakes.values()):,}")
                    keys.append((rk, "A"))
                if lines:
                    sender(title, "／".join(lines))
                    sent.update(keys)
        except Exception:
            traceback.print_exc()
        stop.wait(interval)


def _listen(host: str, port: int, handler) -> ThreadingHTTPServer:
    try:
        return ThreadingHTTPServer((host, port), handler)
    except OSError as exc:
        raise SystemExit(f"確認アプリの入口 {host}:{port} を開けなかったよ（{exc}）") from None


def serve(paths, port: int = 8765, open_browser: bool = False, store_path=None, default_mode: str = "live",
          lan: bool = False, notify: bool = False, remote_port: int | None = None, remote_name: str | None = None):
    passphrase = None
    extra_hosts: list[str] = []
    host = HOST
    r_hosts: list[str] = []
    if (remote_port is None) != (remote_name is None):
        raise SystemExit("外から開くには --remote-port と --remote-name の両方が要るよ")
    if remote_port is not None:
        if remote_port == port or not 1024 <= remote_port <= 65535:
            raise SystemExit(f"--remote-port は {port} 以外の 1024〜65535 の番号にしてね")
        try:
            r_hosts = remote_hosts(remote_name, remote_port)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        remote_name = r_hosts[0]
    if lan or remote_port is not None:
        passphrase = read_passphrase(Path(__file__).resolve().parents[3])
        if len(passphrase) < MIN_PASSPHRASE:
            raise SystemExit(f"--lan・外から開くには合言葉が要るよ：~/keiba-prototype/.env に KEIBA_APP_PASSPHRASE=（{MIN_PASSPHRASE}文字以上）を書いてね")
    if lan:
        ip = lan_address()
        extra_hosts = [f"{x}:{port}" for x in (ip, f"{socket.gethostname().split('.')[0]}.local") if x]
        host = "0.0.0.0"
    app = App(paths, store_path, default_mode, passphrase, lan=lan, remote_name=remote_name)
    with ExitStack() as cleanup:
        cleanup.callback(app.store.close)
        httpd = _listen(host, port, make_handler(app, port, extra_hosts))
        cleanup.callback(httpd.server_close)
        remote_httpd = None
        if remote_port is not None:
            remote_httpd = _listen(HOST, remote_port, make_handler(app, remote_port, r_hosts, remote=True))
            cleanup.callback(remote_httpd.server_close)
        addr = f"http://127.0.0.1:{port}/"
        print(f"確認アプリ：{addr}（止めるときは Ctrl+C）")
        if lan:
            print("同じWi-FiのiPhoneから：" + "、".join(f"http://{x}/" for x in extra_hosts) + "（合言葉が要る）")
        elif remote_httpd is None:
            print("このMacの中だけ（家のネットワークには出していない）")
        if remote_httpd is not None:
            print(f"外から（Tailscale でつないだ自分の端末から）：https://{remote_name}/（合言葉が要る。"
                  f"中継の入口は http://127.0.0.1:{remote_port}/。Mac で `tailscale serve --bg http://127.0.0.1:{remote_port}` が要る）")
            threading.Thread(target=remote_httpd.serve_forever, daemon=True).start()
            cleanup.callback(remote_httpd.shutdown)
        print(f"購入記録の保存先：{app.store.path}")
        stop = threading.Event()
        cleanup.callback(stop.set)
        if notify:
            threading.Thread(target=notify_loop, args=(app, stop), daemon=True).start()
            print("通知：自信度Aのレースと、買い目に取消馬が残るレースを、発走20分前からMacに出すよ")
        if open_browser:
            import webbrowser
            webbrowser.open(addr)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
