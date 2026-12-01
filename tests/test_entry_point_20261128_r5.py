"""💚20261128-5（みにの受け入れ再検証）の指摘。収集はふつうの見回り（cli の collect tick）から通す。

止める1：原本が空・途中で切れる、収集の目録・予定表から外したレースの記録が一時的に見えないと、月次を欠けた中身で上書きする
止める2：完全な結果を保存した後に止まり、取り直しで途中の結果が来ると、画面・月次が後戻りする
直してから1：締切の後に一覧の頭数だけ直ると、締切までにそろわなかった名簿で手動のまむの入力を出す
"""
import json
from contextlib import redirect_stdout
from datetime import timedelta, timezone
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from keiba import cli, review
from keiba.app.data import Source
from keiba.ledger import Ledger
from keiba.live import collector as collector_module, jra, wallet
from keiba.live.collector import ARCHIVE_FILE, Collector
from tests.test_capture_window_shift import CARD, DAY, LIST, RK, T, _paths, ids
from tests.test_entry_point_20261125 import _mam_1h, _replay_trio_rows
from tests.test_entry_point_20261128 import _archive
from tests.test_live_collector import FakeClient, INDEX, ODDS, race_list
from tests.test_live_wallet import card_html, result_html, trio_html, win_html

MONTH = DAY[:7]


def _recs(root):
    return [json.loads(x) for x in (root / "snapshots.jsonl").read_text(encoding="utf-8").splitlines()]


def _replay_result(directory, field=8):
    """8頭のレース。14:25に1時間前の材料を取り、16:12から結果のページを返す。page["result"] を "complete"（全頭）・
    "partial"（3頭）で切り替え、page["payout"] で三連複の払戻を変える。"""
    paths = _paths(directory)
    clock = {"now": T("14:25")}
    page = {"result": None, "payout": "4,560", "field": field}
    told = []

    def fetch(name):
        now = clock["now"]
        if name == jra.ENTRY_INDEX[1]:
            return INDEX
        if name == LIST:
            return race_list(odds=True, result=page["result"] is not None).replace("18頭", f"{page['field']}頭")
        if name == CARD:
            return card_html([ids(i) for i in range(field)])
        if name.startswith("pw01sde"):
            order = list(range(1, field + 1))
            return result_html(order if page["result"] == "complete" else order[:3]).replace("4,560", page["payout"])
        if name == "pw15orl10/AA":
            return ODDS
        if name == "pw151ou1/11":
            return win_html(n=field, time=f"{now:%H}時{now:%M}分")
        if name == "pw156ou1/66":
            return trio_html(n=field, time=f"{now:%H}時{now:%M}分")
        raise AssertionError(name)
    client = FakeClient(fetch)
    root = paths.data_dir / "live"
    col = Collector(root, client=client, now=lambda: clock["now"])
    col.state["races"][RK] = {"race_date": DAY, "venue": "京都", "race_number": 11, "post_time": "15:40",
                              "field_size": field, "surface": "芝", "distance_m": 1600, "list_cname": LIST,
                              "known_at": T("09:00").isoformat()}
    col.state["refreshed_at"] = T("14:20").isoformat()
    col.record_post_times()
    col._write_state()

    def tick(hm=None, at=None):
        clock["now"] = at or T(hm)
        out = StringIO()
        with patch.object(collector_module, "Collector",
                          lambda folder: Collector(folder, client=client, now=lambda: clock["now"])), \
                patch.object(Collector, "check_notices", lambda self, log=print: None), \
                patch.object(cli, "_notify", lambda *a: told.append(a)), \
                patch.object(wallet, "prediction_clock", lambda: clock["now"]), \
                patch.object(Ledger, "_now", lambda _: clock["now"].astimezone(timezone.utc).isoformat(timespec="seconds")), \
                redirect_stdout(out):
            cli.cmd_collect(paths, SimpleNamespace(action="tick"))
        return json.loads(out.getvalue().splitlines()[-1])
    return paths, root, page, tick, clock


def _ev(paths):
    led = Ledger(paths.ledger_path, read_only=True)
    try:
        return [(s["stake"], s["returned"]) for s in led.settlements()
                if s["race_key"] == RK and s["method"] == "ml_lgbm" and s["wallet"] == "ev_weighted"]
    finally:
        led.close()


def _shown(paths):
    return Source(paths, "live").results.get(RK, {})


def _review_files(paths):
    out = paths.data_dir / "review"
    return {n: (out / n).read_bytes() for n in (f"{MONTH}.json", f"{MONTH}.html", review.MARKS_FILE)}


def _saved(paths):
    return json.loads((paths.data_dir / "review" / f"{MONTH}.json").read_text(encoding="utf-8"))


# ---- 原本の読み方：保存したときの SHA-256 と照らす ------------------------------------------------------------

def test_read_checks_the_saved_digest(tmp_path):
    import hashlib
    (tmp_path / "a.html").write_bytes(b"<p>x</p>\r\n<p>y</p>")
    rec = {"path": "a.html", "sha256": hashlib.sha256(b"<p>x</p>\r\n<p>y</p>").hexdigest()}
    assert wallet._read(tmp_path, rec) == "<p>x</p>\n<p>y</p>"          # 今までの read_text と同じ（改行をそろえる）
    assert wallet._read(tmp_path, {"path": "a.html"}) == "<p>x</p>\n<p>y</p>"   # 目録に SHA-256 が無い行は照らさない
    for broken in (b"", b"<p>x</p>\r\n<p"):
        (tmp_path / "a.html").write_bytes(broken)
        with pytest.raises(wallet.SnapshotDamaged):
            wallet._read(tmp_path, rec)
    assert issubclass(wallet.SnapshotDamaged, OSError)   # 読めない原本と同じ扱い（正式の判定・画面の例外処理もそのまま）


# ---- 止める1：空・途中切れの原本、目録・記録が一時的に見えない間は月次を書かない ----------------------------------

def _settled_month(tmp_path, name):
    """結果まで取り、精算と月次を書いた月（そのあと予定表から外した）。"""
    paths, root, page, tick, clock = _replay_result(tmp_path / name)
    tick("14:25")
    page["result"] = "complete"
    out = tick("16:12")
    assert out["live"]["settled"] > 0 and _ev(paths)
    review.write_review(paths, MONTH)
    _archive(root)
    review.write_review(paths, MONTH)
    saved = _saved(paths)
    assert saved["races_with_result"] == 1 and saved["comparison"]
    return paths, root, tick, saved


@pytest.mark.parametrize("broken", [b"", b"<html><body><table class='striped'><tbody><tr>"])
def test_damaged_result_original_keeps_the_month(tmp_path, broken):
    paths, root, tick, saved = _settled_month(tmp_path, f"dmg{len(broken)}")
    src = root / next(x for x in reversed(_recs(root)) if x["kind"] == "result")["path"]
    body = src.read_bytes()
    files = _review_files(paths)
    marks = json.loads((paths.data_dir / "review" / review.MARKS_FILE).read_text(encoding="utf-8"))
    marks[MONTH] = "v=2;" + marks[MONTH].split(";", 1)[1]        # 前の作り方の目印：書き直しの対象の月
    (paths.data_dir / "review" / review.MARKS_FILE).write_text(json.dumps(marks), encoding="utf-8")
    files = _review_files(paths)
    src.write_bytes(broken)
    try:
        for hm in ("16:30", "16:35"):                              # 続けて失敗しても、書き直しの予定に残る
            res = tick(hm)
            assert res["saved"] == 0
            assert any("SnapshotDamaged" in x for x in res.get("review_error", [])), res
            assert _review_files(paths) == files                     # 1バイトも変えない
            assert MONTH in Collector(root).state.get("review_months", [])
        with pytest.raises(review.ReviewUnreadable):
            review.write_review(paths, MONTH)                        # 手で動かす月次も書かない
        assert _review_files(paths) == files
    finally:
        src.write_bytes(body)
    res = tick("16:40")                                              # 原本が戻った、取得の無い回に書き直す
    assert res["saved"] == 0 and not res.get("review_error")
    assert _saved(paths) == saved
    assert MONTH not in review.stale_months(paths)


@pytest.mark.parametrize("which, how", [("snapshots.jsonl", "gone"), (ARCHIVE_FILE, "gone"), (ARCHIVE_FILE, "empty")])
def test_index_or_archive_missing_for_a_while_keeps_the_month(tmp_path, which, how):
    paths, root, tick, saved = _settled_month(tmp_path, f"idx-{which[:4]}-{how}")
    files = _review_files(paths)
    f = root / which
    body = f.read_bytes()
    hold = tmp_path / "hold"
    f.rename(hold)
    if how == "empty":
        f.write_bytes(b"")
    try:
        with pytest.raises(review.ReviewUnreadable, match="減っている"):
            review.write_review(paths, MONTH)
        assert _review_files(paths) == files
    finally:
        if f.exists():
            f.unlink()
        hold.rename(f)
    assert f.read_bytes() == body
    review.write_review(paths, MONTH)
    assert _saved(paths) == saved


def test_genuine_partial_result_waits_without_an_error(tmp_path):
    """対照：JRAから途中までの結果が届いた（保存したときの SHA-256 と同じ原本）。月次の失敗にせず結果待ち、
    次にそろった結果で精算と月次の結果に入る。目録の結果の行には途中の印が残る。"""
    paths, root, page, tick, clock = _replay_result(tmp_path / "gp")
    tick("14:25")
    page["result"] = "partial"
    res = tick("16:12")
    assert res["live"]["settled"] == 0 and not res.get("review_error")
    assert _recs(root)[-1]["kind"] == "result" and _recs(root)[-1]["incomplete"]
    assert _saved(paths)["races_with_result"] == 0
    assert _shown(paths).get("complete") is not True
    page["result"] = "complete"
    res = tick("16:17")
    assert res["live"]["settled"] > 0 and not res.get("review_error")
    assert "incomplete" not in _recs(root)[-1]
    assert _saved(paths)["races_with_result"] == 1 and len(_ev(paths)) == 1


def test_another_month_keeps_going_while_one_is_held(tmp_path):
    """11月の結果の原本が壊れている間も、ほかの月の月次はふつうに書く（11月は書かずに残す）。"""
    paths, root, tick, saved = _settled_month(tmp_path, "other")
    files = _review_files(paths)
    src = root / next(x for x in reversed(_recs(root)) if x["kind"] == "result")["path"]
    body = src.read_bytes()
    src.write_bytes(b"")
    try:
        with pytest.raises(review.ReviewUnreadable):
            review.write_review(paths, MONTH)
        review.write_review(paths, "2026-12")
        assert (paths.data_dir / "review" / "2026-12.json").exists()
        assert {k: v for k, v in _review_files(paths).items() if k != review.MARKS_FILE} == \
            {k: v for k, v in files.items() if k != review.MARKS_FILE}
        marks = json.loads((paths.data_dir / "review" / review.MARKS_FILE).read_text(encoding="utf-8"))
        assert marks[MONTH] == json.loads(files[review.MARKS_FILE])[MONTH]
    finally:
        src.write_bytes(body)


def test_month_marks_count_races_of_the_schedule_and_the_archive(tmp_path):
    paths, root, tick, saved = _settled_month(tmp_path, "k")
    assert ";k=1;" in review.month_marks(paths)[MONTH]
    assert review.shrunk("v=2;s=3;c=9;a=1;r=x", "v=3;s=3;c=9;a=1;k=1;r=y") == []   # 前の形の目印に無い数は比べない
    assert review.shrunk("v=3;s=3;c=9;a=1;k=1;r=x", "v=3;s=4;c=8;a=1;k=0;r=x") == ["c 9→8", "k 1→0"]


# ---- 止める2：完全な結果の後の途中の取り直しで、画面・月次を後戻りさせない ---------------------------------------

def _complete_then_stop(tmp_path, name):
    """16:12に完全な結果の原本と目録を保存した直後（取得済みの前）に止まり、16:13に手で月次を書いた。"""
    paths, root, page, tick, clock = _replay_result(tmp_path / name)
    tick("14:25")
    page["result"] = "complete"
    real = Collector._save

    def save(self, rk, kind, *a, **k):
        rec = real(self, rk, kind, *a, **k)
        if kind == "result":
            raise KeyboardInterrupt
        return rec
    with patch.object(Collector, "_save", save), pytest.raises(KeyboardInterrupt):
        tick("16:12")
    clock["now"] = T("16:13")
    review.write_review(paths, MONTH)
    before = _saved(paths)
    assert before["races_with_result"] == 1 and before["accuracy"]
    assert _shown(paths)["complete"] and list(_shown(paths)["payouts"].values()) == [4560]
    assert f"{RK}|result" not in Collector(root).state["taken"]
    return paths, root, page, tick, before


def test_partial_retry_after_a_complete_result_keeps_screen_and_month(tmp_path):
    paths, root, page, tick, before = _complete_then_stop(tmp_path, "cpc")
    page["result"] = "partial"
    res = tick("16:17")
    assert res["saved"] == 1 and _recs(root)[-1]["incomplete"]
    assert _shown(paths)["complete"] and list(_shown(paths)["payouts"].values()) == [4560]
    saved = _saved(paths)
    assert saved["races_with_result"] == 1 and saved["accuracy"] == before["accuracy"]
    assert _ev(paths) == []                                          # 新しい精算はしない（次にそろった結果を待つ）
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    _, _, inputs = wallet.live_tables(root, state, wallet._snapshots(root))
    assert inputs[(RK, "result")].get("newer_incomplete")
    page["result"], page["payout"] = "complete", "5,670"            # 訂正を含む、そろった結果
    res = tick("16:22")
    assert res["saved"] == 1 and res["live"]["settled"] > 0
    assert list(_shown(paths)["payouts"].values()) == [5670]
    assert len(_ev(paths)) == 1 and _saved(paths)["races_with_result"] == 1
    assert tick("16:27")["saved"] == 0 and len(_ev(paths)) == 1     # 精算は1回だけ


def test_partial_until_the_window_closes_keeps_the_complete_result(tmp_path):
    paths, root, page, tick, before = _complete_then_stop(tmp_path, "cpw")
    page["result"] = "partial"
    tick("16:17")
    assert tick("21:41")["saved"] == 0
    tick(at=T("21:41") + timedelta(days=8))                          # 予定表の整理の後も
    assert RK not in Collector(root).state["races"]
    assert _shown(paths)["complete"] and list(_shown(paths)["payouts"].values()) == [4560]
    assert _saved(paths)["races_with_result"] == 1
    assert _ev(paths) == []
    assert len([x for x in _recs(root) if x["kind"] == "result"]) == 2


def test_first_result_partial_is_still_waiting(tmp_path):
    """対照：最初の結果が途中なら、今までどおり結果待ち（画面はそろっていない・精算しない）。"""
    paths, root, page, tick, clock = _replay_result(tmp_path / "fp")
    tick("14:25")
    page["result"] = "partial"
    tick("16:12")
    tick("16:17")
    assert _shown(paths).get("complete") is not True and _ev(paths) == []
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    _, _, inputs = wallet.live_tables(root, state, wallet._snapshots(root))
    assert not inputs[(RK, "result")].get("newer_incomplete")


# ---- 直してから1：名簿は、出馬表を取ったときの一覧の頭数で照らす ---------------------------------------------

def test_list_count_corrected_after_deadline_does_not_issue_a_manual_mam_input(tmp_path):
    """14:25に一覧8頭・出馬表7頭（名簿がそろわない）。締切14:40の後、14:45に一覧だけ7頭に直り、出馬表は取り直せない。
    14:46の手動の書き出しでも、締切までにそろわなかった名簿でまむの入力を出さない。"""
    paths, root, client, tick, told = _replay_trio_rows(tmp_path / "late", "card_short_always")
    tick("14:00")
    tick("14:25")
    cards = [x for x in _recs(root) if x["kind"] == "card" and x["time_point"] == "1h"]
    assert cards and cards[-1]["field_size"] == 8                   # 取ったときの一覧の頭数を残す
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state["races"][RK]["field_size"] = 7                             # 締切の後に一覧の頭数だけ直った
    (root / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    _, _, inputs = wallet.live_tables(root, state, wallet._snapshots(root))
    assert inputs[(RK, "1h")]["roster_issue"] and "一覧 8" in inputs[(RK, "1h")]["roster_issue"]
    assert _mam_1h(paths) is None


def test_roster_checked_before_deadline_stays_after_the_list_changes(tmp_path):
    """対照：締切までにそろった名簿（8頭・一覧8頭）は、後で一覧の頭数が変わっても取り消さない。"""
    paths, root, client, tick, told = _replay_trio_rows(tmp_path / "keep", "display_row")
    tick("14:00")
    tick("14:25")
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    _, _, inputs = wallet.live_tables(root, state, wallet._snapshots(root))
    assert not inputs[(RK, "1h")]["roster_issue"]
    state["races"][RK]["field_size"] = int(state["races"][RK]["field_size"]) - 1
    _, _, later = wallet.live_tables(root, state, wallet._snapshots(root))
    assert not later[(RK, "1h")]["roster_issue"] and later[(RK, "1h")]["gate"] == inputs[(RK, "1h")]["gate"]
    assert later[(RK, "1h")]["field_size"] == inputs[(RK, "1h")]["field_size"]   # まむの入力に書く頭数も締切までの値


def test_card_record_without_field_size_uses_the_list(tmp_path):
    """前の版の目録（出馬表の行に頭数が無い）は、今までどおり今の一覧の頭数で照らす。"""
    paths, root, client, tick, told = _replay_trio_rows(tmp_path / "old", "card_short_always")
    tick("14:00")
    tick("14:25")
    lines = []
    for x in _recs(root):
        x.pop("field_size", None)
        lines.append(json.dumps(x, ensure_ascii=False))
    (root / "snapshots.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state["races"][RK]["field_size"] = 7
    _, _, inputs = wallet.live_tables(root, state, wallet._snapshots(root))
    assert not inputs[(RK, "1h")]["roster_issue"]


def test_lost_index_hidden_by_new_records_still_keeps_the_month(tmp_path):
    """目録の一部（結果の行）が消え、同じ月の新しい記録で行の数が前より増えていても、前に結果がそろっていたレースの結果が
    見えなければ月次を書かない（件数だけでは見分けられない形。結果がそろったレースの一覧で見る）。"""
    paths, root, tick, saved = _settled_month(tmp_path, "hide")
    files = _review_files(paths) | {review.RESULTS_FILE: (paths.data_dir / "review" / review.RESULTS_FILE).read_bytes()}
    assert json.loads(files[review.RESULTS_FILE])[MONTH] == [RK]
    f = root / "snapshots.jsonl"
    body = f.read_bytes()
    keep = [x for x in body.decode("utf-8").splitlines() if '"kind": "result"' not in x]
    f.write_text("\n".join(keep + keep) + "\n", encoding="utf-8")     # 結果の行が消え、ほかの行がその分より多く足された
    try:
        assert review.shrunk(json.loads(files[review.MARKS_FILE])[MONTH], review.month_marks(paths)[MONTH]) == []
        with pytest.raises(review.ReviewUnreadable, match="結果が見えない"):
            review.write_review(paths, MONTH)
        assert _review_files(paths) | {review.RESULTS_FILE: (paths.data_dir / "review" / review.RESULTS_FILE).read_bytes()} == files
    finally:
        f.write_bytes(body)
    review.write_review(paths, MONTH)
    assert _saved(paths) == saved
