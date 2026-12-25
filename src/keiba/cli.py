"""keiba コマンド。

  keiba ingest     正規の表（races/runners/payouts）を作る
  keiba features   時点つき特徴の表を作る
  keiba evaluate   時間順の検証＋封印期間の評価。予想を台帳に保存し、検証Aの参考買い目で精算する
  keiba report     iPhone幅のHTMLレポートを作る
  keiba verify     台帳の中身がハッシュと一致するか確かめる
  keiba collect tick      これからのレースの出馬表・オッズ・結果をJRA公式から時刻つきで集める（5分ごとに呼ぶ）
  keiba collect install   上を5分ごとに動かす launchd の設定ファイルを書く（読み込みは表示するコマンドで）
  keiba live run          集めたページで予想・配分・精算（tick が新しいページを取ったときにも自動で動く）
  keiba live check        週末の合格判定：三連複オッズを正しく読めたか（時点ごと）
  keiba live wallets      仮想の財布（方式×配分）の成績
  keiba review [--month YYYY-MM]  月次の振り返り（data/review/<月>.html・.json）
  keiba mam export        まむ（文章AI方式）への入力の束を data/mam/outbox/ に書く
  keiba mam import [file] まむの予想を検証して台帳に入れる。file を省くと data/mam/inbox/ の新しい中身を読む
                          時刻は3つ：予想の作成（generated_at）は締切まで／取り込みは締切＋10分まで（取り込んだ時刻）／
                          統合（市場＋学習＋まむ）に入るのは締切までに inbox に置いた予想だけ（置いた時刻＝ファイルの更新・改名の遅い方）
  keiba app [--port 8765] [--open] [--notify] [--lan] [--remote-port 8766 --remote-name 名前.ts.net]  確認アプリ（予想を見る・購入を記録する。ふだんはこのMacの中だけ）
  keiba all        上を順に全部
"""
from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager

import pandas as pd

from .config import load_paths


def _tables(paths):
    t = paths.tables_dir
    return (pd.read_parquet(t / "races.parquet"), pd.read_parquet(t / "runners.parquet"),
            pd.read_parquet(t / "payouts.parquet"))


def cmd_ingest(paths, args):
    from .ingest.build import build
    report = build(paths, pdf_workers=args.workers)
    print(json.dumps(report, ensure_ascii=False, indent=1, default=str))


def cmd_features(paths, args):
    from .features.asof import build_features
    races, runners, _ = _tables(paths)
    from .models.rule_v1 import build_utilities
    feat = build_features(races, runners)
    feat = feat.merge(build_utilities(races, runners), on=["runner_key", "race_key"], how="left")
    from .models.rule_v1 import COMPARISON_VARIANTS
    for v in COMPARISON_VARIANTS:
        feat = feat.merge(build_utilities(races, runners, v).drop(columns=["is_flat"]), on=["runner_key", "race_key"], how="left")
    feat.to_parquet(paths.tables_dir / "features.parquet", index=False)
    print(f"特徴 {feat.shape[0]:,}行 × {feat.shape[1]}列 → {paths.tables_dir / 'features.parquet'}")


def cmd_evaluate(paths, args):
    from .evaluate import EvalConfig, run_evaluation
    from .ledger import Ledger
    races, runners, payouts = _tables(paths)
    feat = pd.read_parquet(paths.tables_dir / "features.parquet")
    cfg = EvalConfig(first_month=args.first_month, holdout_start=args.holdout_start)
    led = Ledger(paths.ledger_path)
    result, rows = run_evaluation(feat, races, runners, payouts, led, cfg)
    led.close()
    out = paths.data_dir / "eval"
    out.mkdir(parents=True, exist_ok=True)
    (out / "metrics.json").write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    rows.drop(columns=["horse_p_top3"]).to_csv(out / "race_scores.csv", index=False)
    for s in result["summary"]:
        print(f"{s['period']:12s} {s['time_point']:3s} {s['method']:10s} races={s['races']:5d} "
              f"logloss={s['trio_logloss']} hit@10={s['hit@10']} ref10_roi={s['ref_top10_equal']['roi']}")
    print(f"版 {result['version']} → {out / 'metrics.json'}")


def cmd_report(paths, args):
    from .report.html import build_report
    index = build_report(paths.ledger_path, paths.report_dir, paths.tables_dir / "build_report.json", args.version)
    print(f"レポート → {index}")


def cmd_verify(paths, args):
    from .ledger import Ledger
    led = Ledger(paths.ledger_path, read_only=True)
    print(json.dumps(led.verify(), ensure_ascii=False))
    led.close()


def _notify(title: str, body: str):
    """Mac の通知センターに出す（手元だけ。外部には送らない）。"""
    import subprocess
    t = title.replace('"', "'")
    b = body.replace('"', "'")
    subprocess.run(["osascript", "-e", f'display notification "{b}" with title "keiba 収集" subtitle "{t}"'], check=False)


def cmd_live(paths, args):
    from .live.wallet import odds_check, run_live, wallet_summary
    if args.action == "run":
        print(json.dumps(run_live(paths), ensure_ascii=False))
    elif args.action == "check":
        df = odds_check(paths)
        from .live.collector import write_atomic
        out = paths.data_dir / "live" / "odds_check.csv"
        write_atomic(out, df.to_csv(index=False))   # 確認アプリが書く途中を読まない
        print(df.to_string(index=False) if len(df) else "まだ判定するページがない")
        if len(df):
            print(f"合格 {int(df['pass'].sum())} / {len(df)}（1h・15m）→ {out}")
    else:
        w = wallet_summary(paths)
        print(w.to_string(index=False))
        print(w.attrs.get("note", ""))


@contextmanager
def _tick_lock(root):
    """見回りと手動の inbox 一括取り込みで、受付結果と控えの書き込みを共有する。"""
    import fcntl
    root.mkdir(parents=True, exist_ok=True)
    with (root / "tick.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def cmd_mam(paths, args):
    from .live.mam import export_packets, import_inbox, import_predictions
    if args.action == "export":
        files = export_packets(paths)
        print(f"まむへの入力 {len(files)} 件 → {paths.data_dir / 'mam' / 'outbox'}")
    elif args.file:
        print(json.dumps(import_predictions(paths, args.file), ensure_ascii=False, indent=1))
    else:
        with _tick_lock(paths.data_dir / "live") as acquired:
            if not acquired:
                print(json.dumps({"skipped": "見回りか inbox の取り込みがまだ動いている"}, ensure_ascii=False))
                return
            print(json.dumps(import_inbox(paths), ensure_ascii=False))
            print(f"結果 → {paths.data_dir / 'mam' / 'inbox_results'}")


def cmd_review(paths, args):
    from datetime import date
    from .review import write_review
    if args.start or args.end:
        print(f"期間の振り返り（8週の点検など） → {write_review(paths, None, args.start, args.end)}")
        return
    month = args.month or date.today().strftime("%Y-%m")
    print(f"月次の振り返り → {write_review(paths, month)}")


def _write_reviews(paths, col, months: set) -> list[str]:
    """月次の振り返りを書く。書く月は、書き始める前に状態（review_months）へ残し、HTML・JSON・目印まで書けた月だけ外す
    （ほかの出力が月次を書いている間は待たずに残し、次の見回りで書く）
    （精算の無い月も、書き込みの失敗・途中の停止のあと次の見回りで書き直す）。精算の行数と月次の目印が食い違う月
    （精算の直後に止まった等）も見つけて足す。返すのは書けなかった月の失敗の文（次の見回りでまた書く）。"""
    from .review import ReviewBusy, stale_months, write_review
    try:
        stale = set(stale_months(paths))
    except Exception:   # 台帳を読めない回（書き込み中の鍵など）は、残っている月と渡した月だけ書く
        stale = set()
    todo = sorted(set(col.state.get("review_months") or []) | set(months) | stale)
    if not todo:
        return []
    col.state["review_months"] = todo
    col._write_state()
    failed, left = [], []
    for month in todo:
        try:
            write_review(paths, month, wait=False)
        except ReviewBusy:
            # 手で動かす keiba review などが月次を書いている：収集の鍵を持ったまま待たない（次の見回りが止まる）。
            # 失敗ではないので知らせず、この月は残して次の見回りで書く
            left.append(month)
        except Exception as exc:   # 1つの月が書けなくても、ほかの月は書く
            failed.append(f"{month} の月次の振り返り：{exc!r}"[:200])
            left.append(month)
    col.state["review_months"] = left
    col._write_state()
    return failed


def _due(paths, col, out: dict):
    """締切前なのに置けていない時点（mam.unplaced）。調べられなければ None（締切前の全部を対象にする）。
    数えるのにかかった時間を mam_check_seconds に残す（ページは読まない。締切の残るレースの記録だけ見る）。"""
    import time
    from .live.mam import unplaced
    start = time.monotonic()
    try:
        return unplaced(paths, col.now())
    except Exception:
        return None   # 調べられない（置き場の権限など）：締切前の全部を対象に書き出しを試し、失敗を知らせる
    finally:
        out["mam_check_seconds"] = round(time.monotonic() - start, 2)


def _place(paths, col, due, out: dict) -> int:
    """置けていない時点だけを、その時点のページだけ読んで置く。now に時計（col.now）を渡し、正式な名前に置く直前にも締切を見直す。
    置くものが無くても書き出しは呼ぶ（中身を読まずにすぐ戻る。予想・精算の後の書き出しの位置を変えない）。
    入力を作れなかった時点と理由は mam_held に出す（締切までは毎回やり直す）。"""
    from .live.mam import export_packets
    held = {}
    try:
        return len(export_packets(paths, now=col.now, only=due, held=held))
    finally:
        if held:
            out["mam_held"] = {k: v[:120] for k, v in held.items()}


def _republish(paths, col, out: dict):
    """この回は書き出していない（新しいページが無い・予想が失敗した）が、締切前なのに置けていない入力があれば、その時点だけ置く。
    前の回が途中で止まった・置き場やページが一時的に使えなかった・見回りが重なった、のどれでも、置けるまで毎回見る。"""
    import time
    start = time.monotonic()
    due = _due(paths, col, out)
    if due == set():
        return
    try:
        out["mam_packets"] = _place(paths, col, due, out)
    except Exception as exc:  # 収集は止めない。次の回にまたやり直す
        out["mam_error"] = repr(exc)
        _notify("まむへの入力を置けない", repr(exc)[:120])
    out["mam_retry_seconds"] = round(time.monotonic() - start, 2)   # 置き直しにかかった時間（数える時間・入力を作れない時点の読み直しも含む）


def _take_inbox(paths, col, out: dict):
    """まむの返し先（data/mam/inbox/）の新しい中身を取り込む。失敗しても収集は止めない（次の回に同じ中身を読み直す）。
    受け付けた・受け付け済みに戻した予想があれば、予想・統合を動かす印を立てる（新しいページが無い回でも、統合が動く）。
    取り込みは印のファイル（data/mam/inbox_live_needed.json）も残す。見回りの状態に印を保存してからそのファイルを消すので、
    受付の後・印の保存の前に止まっても、次の回でこの印を拾ってやり直す（みに💚20261202-1 要修正3・-8 要修正2）。
    この回に分かった保留は、受付結果の保存が一時的に失敗しても統合へ渡す。"""
    from .live import mam
    try:
        flags: dict = {}
        got = mam.import_inbox(paths, flags)
        err = "; ".join(got.get("errors") or [])[:300] or None
    except Exception as exc:
        got, err, flags = {}, repr(exc)[:300], {}
    if err:
        out["mam_inbox_error"] = err
        if col.state.get("mam_inbox_told") != err:   # 同じ失敗は直るまで1回だけ知らせる（5分ごとに知らせない）
            col.state["mam_inbox_told"] = err
            col._write_state()
            _notify("まむの予想の取り込みに失敗", err[:120])
    shown = {k: v for k, v in got.items() if k != "errors"}
    if shown.get("files") or shown.get("busy"):
        out["mam_inbox"] = shown
    told = not err and col.state.pop("mam_inbox_told", None) is not None
    need = flags.get("live_needed") or mam.live_needed(paths)
    if need:
        col._live_needed()
    if told or need:
        col._write_state()
    if need:
        try:
            mam.clear_live_needed(paths)
        except OSError:
            pass   # 消せなければ、次の回にもう一度動かすだけ
    return flags.get("waiting_slots")


def cmd_collect(paths, args):
    from .live.collector import Collector
    from .live.wallet import prediction_clock, run_live
    root = paths.data_dir / "live"
    if args.action == "tick":
        with _tick_lock(root) as acquired:
            if not acquired:
                print(json.dumps({"skipped": "前の見回りがまだ動いている"}, ensure_ascii=False))
                return
            col = Collector(root)
            out = col.tick(notify=_notify)
            inbox_scan_started = prediction_clock()
            # この回に取り込んだ予想と保留を、同じ回の統合で使う。
            inbox_waiting = _take_inbox(paths, col, out)
            if col.live_pending():   # 新しいページ・取りやめ・前の回の失敗のどれかがある
                from datetime import date as _date
                # 前の回が最後まで終わっていない（途中で止まった・失敗した）か。今日の月を、始める印と同じ保存で月次の書く予定に足す
                col.state["review_problems"] = []   # 月次の失敗は、この回の結果（live_finished）に入る
                interrupted = col.live_started({_date.today().strftime("%Y-%m")})
                try:
                    out["live"] = run_live(paths, inbox_scan_started=inbox_scan_started, inbox_waiting=inbox_waiting)
                    out["mam_packets"] = _place(paths, col, _due(paths, col, out), out)   # 締切前で置けていない時点だけ。締切を過ぎた時点は置かない
                    months: set = set()
                    if out["live"].get("settled") or interrupted:
                        # 前の回が精算を書いた後に止まっていると、この回の精算は0件でも月次は古いまま
                        from datetime import date, timedelta
                        days = [date.today(), *([date.today() - timedelta(days=1)] if interrupted else [])]
                        # 精算を書いたレースの月も（長く止まった後に予定表から外れたレースなど、前の月のことがある）
                        months = {x.strftime("%Y-%m") for x in days} | set(out["live"].get("months") or [])
                    review_failed = _write_reviews(paths, col, months)
                    failed = out["live"].get("failed")   # 一部のレース・方式だけの失敗：ほかは書けている。次の回にやり直す
                    new = col.live_finished((failed or []) + review_failed, out["live"].get("retry_now", True),
                                            mam_waiting=out["live"].get("mam_waiting", False))
                    if new:
                        _notify("予想・精算の一部に失敗", "; ".join(new)[:120])
                except Exception as exc:  # 予想の失敗で収集を止めない（次の回にやり直す）
                    out["live_error"] = repr(exc)
                    if col.live_finished([repr(exc)[:200]]):
                        _notify("予想・精算に失敗", repr(exc)[:120])
            else:
                # 予想・精算は動かさない回でも、精算が増えたのに古いままの月次があれば書き直す
                failed = _write_reviews(paths, col, set())
                if (col.state.get("review_problems") or []) != failed:
                    col.state["review_problems"] = failed
                    col._write_state()
                if failed:
                    out["review_error"] = failed
                    told = col.state.get("review_told", [])
                    new = [f for f in failed if f not in told]
                    col.state["review_told"] = (told + new)[-50:]
                    col._write_state()
                    if new:
                        _notify("月次の振り返りを書けない", "; ".join(new)[:120])
                elif col.state.pop("review_told", None) is not None:
                    col._write_state()
            col.report_live(notify=_notify)   # 予想・精算・月次の側で続いている問題も health.json と画面に出す
            if "mam_packets" not in out:
                _republish(paths, col, out)   # 締切前なのに置けていない入力があれば、その時点だけ置く
            print(json.dumps(out, ensure_ascii=False))
    elif args.action == "install":
        import os
        from pathlib import Path
        from .config import REPO_ROOT
        label = "com.heroines.keiba-collect"
        plist = Path("~/Library/LaunchAgents").expanduser() / f"{label}.plist"
        root.mkdir(parents=True, exist_ok=True)
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{label}</string>
<key>ProgramArguments</key><array><string>{REPO_ROOT / 'bin' / 'keiba'}</string><string>collect</string><string>tick</string></array>
<key>StartInterval</key><integer>300</integer>
<key>StandardOutPath</key><string>{root / 'collect.log'}</string>
<key>StandardErrorPath</key><string>{root / 'collect.log'}</string>
</dict></plist>
""", encoding="utf-8")
        print(f"書いた：{plist}")
        print(f"動かす：launchctl bootstrap gui/{os.getuid()} {plist}")
        print(f"止める：launchctl bootout gui/{os.getuid()}/{label}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="keiba", description="三連複予想の検証（実購入はしない）")
    ap.add_argument("--paths", help="keiba.json の場所（既定 ~/.heroines/keiba.json）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ingest")
    p.add_argument("--workers", type=int, default=6)
    sub.add_parser("features")
    for name in ("evaluate", "all"):
        p = sub.add_parser(name)
        p.add_argument("--first-month", default="2025-05-01")
        p.add_argument("--holdout-start", default="2026-08-16")
        if name == "all":
            p.add_argument("--workers", type=int, default=6)
            p.add_argument("--version", default=None)
    p = sub.add_parser("report")
    p.add_argument("--version", default=None)
    sub.add_parser("verify")
    p = sub.add_parser("collect")
    p.add_argument("action", choices=["tick", "install"])
    p = sub.add_parser("mam")
    p.add_argument("action", choices=["export", "import"])
    p.add_argument("file", nargs="?")
    p = sub.add_parser("review")
    p.add_argument("--month", default=None)
    p.add_argument("--from", dest="start", default=None, help="期間の始め YYYY-MM-DD（8週の点検など）")
    p.add_argument("--to", dest="end", default=None, help="期間の終わり YYYY-MM-DD")
    p = sub.add_parser("live")
    p.add_argument("action", choices=["run", "check", "wallets"])
    p = sub.add_parser("app")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--open", action="store_true", help="起動したらブラウザで開く")
    p.add_argument("--store", default=None, help="購入記録の保存先（試すとき用。既定 data/app/purchases.sqlite）")
    p.add_argument("--mode", choices=["live", "check"], default="live", help="最初に見るデータ（check＝検証データ。画面の確認用）")
    p.add_argument("--notify", action="store_true", help="自信度Aと、買い目に取消馬が残るレースを発走20分前からMacに通知")
    p.add_argument("--lan", action="store_true", help="同じWi-FiのiPhoneから開けるようにする（.env の KEIBA_APP_PASSPHRASE が要る）")
    p.add_argument("--remote-port", type=int, default=None,
                   help="外から用の入口の番号（127.0.0.1 だけ。Tailscale の serve で中継する。合言葉が要る。例 8766）")
    p.add_argument("--remote-name", default=None, help="外から開く Tailscale の名前（例 mac.tailXXXX.ts.net）")
    args = ap.parse_args(argv)
    paths = load_paths(args.paths)
    if args.cmd == "app":
        from .app.server import serve
        serve(paths, args.port, args.open, args.store, args.mode, args.lan, args.notify,
              remote_port=args.remote_port, remote_name=args.remote_name)
        return 0
    if args.cmd == "all":
        for f in (cmd_ingest, cmd_features, cmd_evaluate, cmd_report, cmd_verify):
            f(paths, args)
    else:
        {"ingest": cmd_ingest, "features": cmd_features, "evaluate": cmd_evaluate,
         "report": cmd_report, "verify": cmd_verify, "collect": cmd_collect, "live": cmd_live, "review": cmd_review, "mam": cmd_mam}[args.cmd](paths, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
