"""騎手が未定の馬の斤量「--.-kg」を読めず、レースごと止まった件（2026-12-25）。

2026-12-19 中京6R の1時間前の出馬表は、1頭が「--.-kg」「未定」だった。float(".") で例外になり、そのレースの予想・精算と
12月の月次の振り返りが止まった。しかも health.json は失敗0・警告0のままだった。実物の形を写した合成のHTMLで確かめる。
"""
import json
import types
from datetime import datetime

import pytest

from keiba import cli
from keiba.app import pages
from keiba.ledger import Ledger
from keiba.live import collector as c, jra, mam, wallet
from keiba.live.collector import JST, Collector
from tests.test_live_collector import CARD
from tests.test_live_wallet import RK, _setup, card_html, result_html

IDS = [f"H{h:04d}" for h in range(8)]


def undecided(page, nth=2):
    """nth 頭目（0から）を、騎手未定の実物の形にする。"""
    parts = page.split('<p class="weight">56.0<span>kg</span></p>')
    head, tail = '<p class="weight">56.0<span>kg</span></p>'.join(parts[:nth + 1]), parts[nth + 1:]
    return head + '<p class="weight">--.-<span>kg</span></p>' + '<p class="weight">56.0<span>kg</span></p>'.join(tail)


@pytest.mark.parametrize("text,want", [("55.0", 55.0), ("55", 55.0), ("--.-", None), (".", None), ("", None), ("未定", None)])
def test_weight_text(text, want):
    page = CARD.replace('<p class="weight">55.0<', f'<p class="weight">{text}<')
    row = jra.parse_card(page)[0]
    assert row["weight_carried"] == want and row["horse_number"] == 5   # 斤量だけが不明。馬は落とさない


@pytest.fixture
def ids(monkeypatch):
    orig = jra.parse_card

    def parse(page):
        rows = orig(page)
        for x in rows:
            x["horse_id"] = f"H{int(x['horse_number']) - 1:04d}"
        return rows
    monkeypatch.setattr(jra, "parse_card", parse)


@pytest.mark.parametrize("n", [1, 8])
def test_race_with_undecided_jockey_is_predicted_settled_and_reviewed(tmp_path, ids, n):
    from keiba.review import build_review
    page = card_html(IDS)
    for _ in range(n):   # 8：全頭が不明でも止まらない
        page = undecided(page, 0)
    assert page.count("--.-") == n
    paths, col = _setup(tmp_path, card=page)
    now = datetime(2025, 8, 30, 14, 32, tzinfo=JST)
    out = wallet.run_live(paths, now=now)
    assert out["predicted"] and not out.get("failed") and out["held"] == 0
    led = Ledger(paths.ledger_path, read_only=True)
    ml = [p for p in led.predictions() if p["method"] == "ml_lgbm"]
    led.close()
    assert ml and all(len(p["horses"]) == 8 for p in ml)   # 未定の馬も出走馬として入る
    json.dumps(ml, allow_nan=False)
    col._save(RK, "result", "result", "/r", "R", result_html([3, 1, 2, 4, 5, 6, 7, 8]))
    assert wallet.run_live(paths, now=datetime(2025, 8, 30, 16, 20, tzinfo=JST))["settled"]
    assert build_review(paths, "2025-08")["races_with_result"] == 1


def _tick(paths, monkeypatch, at, told):
    class Cl:
        count = 0
        def get(self, path, cname): return "<html></html>"
        def get_url(self, url): return "<html><body></body></html>"
    real = Collector
    with monkeypatch.context() as m:
        m.setattr(c, "Collector", lambda root: real(root, client=Cl(), now=lambda: at))
        m.setattr(wallet, "prediction_clock", lambda: at)
        m.setattr(mam, "export_packets", lambda p, **k: [])
        m.setattr(cli, "_notify", lambda *a, **k: told.append(a))
        cli.cmd_collect(paths, types.SimpleNamespace(action="tick"))
    return json.loads((paths.data_dir / "live" / "health.json").read_text())


def test_unreadable_race_is_shown_until_fixed_and_told_once(tmp_path, ids, monkeypatch):
    paths, col = _setup(tmp_path)
    for tp in ("24h", "1h", "15m", "result"):
        col.state["taken"][f"{RK}|{tp}"] = "x"
    col.state["live_pending"] = True
    col.state["review_months"] = ["2025-08"]
    col._write_state()
    good = jra.parse_card

    def bad(page):
        raise ValueError("could not convert string to float: '.'")
    told = []
    with monkeypatch.context() as m:
        m.setattr(jra, "parse_card", bad)
        h = _tick(paths, monkeypatch, datetime(2025, 8, 30, 14, 35, tzinfo=JST), told)   # 見つけた回にもう出る
        assert any(RK in w and "原本を読めない" in w for w in h["warnings"])
        assert any("月次の振り返り" in w for w in h["warnings"])
        for minute in (40, 45):
            h = _tick(paths, monkeypatch, datetime(2025, 8, 30, 14, minute, tzinfo=JST), told)
            assert any(RK in w for w in h["warnings"])
        h = _tick(paths, monkeypatch, datetime(2025, 9, 1, 12, 0, tzinfo=JST), told)   # 開催日を過ぎても、直るまで出す
        assert any(RK in w for w in h["warnings"])
    assert len([t for t in told if "原本を読めないレース" in t[0]]) == 1
    assert good is jra.parse_card
    h = _tick(paths, monkeypatch, datetime(2025, 9, 1, 13, 0, tzinfo=JST), told)
    assert h["warnings"] == []   # 直ったら消える
    assert json.loads((col.root / "state.json").read_text())["held_told"] == []


def test_one_time_point_hold_is_shown_only_until_race_day(tmp_path):
    clock = {"now": datetime(2025, 8, 30, 14, 0, tzinfo=JST)}
    col = Collector(tmp_path, client=None, now=lambda: clock["now"])
    (tmp_path / "held.json").write_text(json.dumps({f"{RK}|1h": "出馬表の表が0個", "_snapshots_bad_lines": 2}, ensure_ascii=False))
    assert len(col.live_warnings()) == 2
    clock["now"] = datetime(2025, 8, 31, 9, 0, tzinfo=JST)
    assert col.live_warnings() == ["収集の目録に読めない行がある：2"]
    (tmp_path / "held.json").write_text("{こわれ")
    assert col.live_warnings() == []


def test_banner_shows_live_warning():
    src = types.SimpleNamespace(mode="live", races={})
    ctx = {"health": {"checked_at": "2026-12-19T12:00:00+09:00", "errors": [], "warnings": ["2026-12-19|中京|6 の原本を読めない"]}}
    assert "中京" in pages._stale_banner(ctx, src)
