"""開催場別レース一覧の見出しの場所が変わった件（2026-12-14）。

12/6 の後、JRA の一覧では見出し（日付・回・場・日）が表の中（caption の h2）から、表のすぐ上の
<div class="race_list_header"> の h2 に移った。読取が日付を取れず、収集はエラー無しで新しい開催を
1つも足さなかった（12/12・13 は予想0件）。実物の形を写した合成のHTMLで、両方の形と、読めないときに
黙らないことを確かめる（実物のHTMLはコミットしない）。
"""
from datetime import datetime

from keiba.live import jra
from keiba.live.collector import JST, Collector
from tests.test_live_collector import INDEX, FakeClient, race_list

ROW = race_list(odds=True).split("<tbody>", 1)[1].split("</tbody>", 1)[0]


def new_race_list(title="2026年11月22日（日曜） 5回京都6日"):
    """2026-12 の実物と同じ並び：見出しは表の外の div、表の caption は「レース一覧」だけ。"""
    head = f'<div class="h3 race_list_header mt20"><div class="inner"><div class="main"><h2>{title}</h2></div></div></div>'
    return (f'<html><body><h2>緊急情報</h2>{head}<table class="basic" id="race_list">'
            f'<caption class="sr-only">レース一覧</caption><thead><tr><th class="race_num">レース番号</th></tr></thead>'
            f'<tbody>{ROW}</tbody></table><h2 class="title">JRAからのお知らせ</h2></body></html>')


def test_new_header_outside_table_is_read():
    m = jra.parse_race_list(new_race_list())
    assert (m["race_date"], m["kai"], m["venue"], m["nichi"]) == ("2026-11-22", 5, "京都", 6)
    assert [r["race_number"] for r in m["races"]] == [11]


def test_old_header_inside_table_still_read():
    m = jra.parse_race_list(race_list(odds=True))
    assert (m["race_date"], m["venue"]) == ("2026-11-22", "京都")


def test_unrelated_h2_is_not_taken_as_header():
    # 見出しの div が無いページ：ページの別の h2（緊急情報・お知らせ）を日付として読まない
    page = new_race_list().replace("race_list_header", "something_else")
    assert jra.parse_race_list(page).get("race_date") is None


def _col(tmp_path, page, clock):
    client = FakeClient(lambda c: INDEX if c.startswith("pw01dli") else page["list"])
    notes = []
    col = Collector(tmp_path, client=client, now=lambda: clock["now"])
    return col, client, notes


def test_refresh_adds_races_from_new_layout(tmp_path):
    clock = {"now": datetime(2026, 11, 20, 12, 0, tzinfo=JST)}
    col, _, _ = _col(tmp_path, {"list": new_race_list()}, clock)
    col.tick()
    assert "2026-11-22|京都|11" in col.state["races"]
    assert not col.state["refresh_failed"] and not col.state["refresh_unreadable"]


def test_unreadable_list_is_reported_once_and_not_refetched_every_tick(tmp_path):
    clock = {"now": datetime(2026, 11, 20, 12, 0, tzinfo=JST)}
    page = {"list": new_race_list().replace("race_list_header", "something_else")}
    col, client, _ = _col(tmp_path, page, clock)
    told = []
    notify = lambda title, body: told.append((title, body))
    col.tick(notify=notify)
    assert col.state["races"] == {}
    assert col.state["refresh_failed"] and "日付・場を読めない" in col.state["refresh_unreadable"][0]
    import json
    health = json.loads((tmp_path / "health.json").read_text())
    assert any("日付・場を読めない" in e for e in health["errors"])
    assert len(told) == 1 and "日付・場を読めない" in told[0][1]
    fetched = client.count
    for minutes in (5, 10, 15):   # 30分の間：取りに行かず、失敗は見せ続け、知らせ直さない
        clock["now"] = datetime(2026, 11, 20, 12, minutes, tzinfo=JST)
        col.tick(notify=notify)
        assert client.count == fetched and col.state["refresh_failed"]
        assert any("日付・場を読めない" in e for e in json.loads((tmp_path / "health.json").read_text())["errors"])
    assert len(told) == 1
    # 30分後に取り直し、読めるようになっていたら失敗が消えてレースが入る
    page["list"] = new_race_list()
    clock["now"] = datetime(2026, 11, 20, 12, 31, tzinfo=JST)
    col.tick(notify=notify)
    assert client.count > fetched
    assert "2026-11-22|京都|11" in col.state["races"]
    assert not col.state["refresh_failed"] and col.state["refresh_unreadable"] == []
    assert json.loads((tmp_path / "health.json").read_text())["errors"] == []


def test_list_with_no_race_rows_is_reported(tmp_path):
    clock = {"now": datetime(2026, 11, 20, 12, 0, tzinfo=JST)}
    empty = new_race_list().split("<tbody>")[0] + "<tbody></tbody></table></body></html>"
    col, _, _ = _col(tmp_path, {"list": empty}, clock)
    col.tick()
    assert "レースの行を読めない" in col.state["refresh_unreadable"][0]


# ---- 週末のレースが0件の見張り（2026-12-12・13 の再発防止） ----
from keiba.live.collector import empty_weekend


def test_empty_weekend_window():
    races_dec12 = {"2026-12-12|中山|1": {"race_date": "2026-12-12"}}
    thu = datetime(2026, 12, 10, 23, 0, tzinfo=JST)
    fri = datetime(2026, 12, 11, 9, 0, tzinfo=JST)
    sun_late = datetime(2026, 12, 13, 17, 0, tzinfo=JST)
    assert empty_weekend({}, thu) is None                       # 木曜まではまだ出馬表が出ていないことがある
    assert "12/12・12/13" in empty_weekend({}, fri)
    assert "12/12・12/13" in empty_weekend({}, datetime(2026, 12, 13, 16, 59, tzinfo=JST))
    assert empty_weekend({}, sun_late) is None
    assert empty_weekend(races_dec12, fri) is None              # 土曜か日曜のどちらかにあればよい
    assert empty_weekend({"x": {"race_date": "2026-12-05"}}, fri)   # 先週のレースだけでは足りない


def test_empty_weekend_is_warned_in_health_and_notified_once(tmp_path):
    import json
    clock = {"now": datetime(2026, 12, 11, 12, 0, tzinfo=JST)}
    blank = "<html><body>開催なし</body></html>"   # 一覧に開催のリンクが1つも無い（読み方の変わり方が別の形でも拾う）
    col = Collector(tmp_path, client=FakeClient(lambda c: blank), now=lambda: clock["now"])
    told = []
    col.tick(notify=lambda t, b: told.append(b))
    health = json.loads((tmp_path / "health.json").read_text())
    assert health["errors"] == [] and "今週末（12/12・12/13）" in health["warnings"][0]
    assert len(told) == 1 and "今週末" in told[0]
    for hour in (13, 18):
        clock["now"] = datetime(2026, 12, 11, hour, 0, tzinfo=JST)
        col.tick(notify=lambda t, b: told.append(b))
    assert len(told) == 1                                         # 同じ週末は1回だけ
    clock["now"] = datetime(2026, 12, 14, 9, 0, tzinfo=JST)      # 月曜：警告は消える
    col.tick(notify=lambda t, b: told.append(b))
    assert json.loads((tmp_path / "health.json").read_text())["warnings"] == []
    clock["now"] = datetime(2026, 12, 18, 9, 0, tzinfo=JST)      # 次の週末はまた知らせる
    col.tick(notify=lambda t, b: told.append(b))
    assert len(told) == 2 and "12/19・12/20" in told[1]


def test_races_page_shows_collect_problems_even_without_races(tmp_path):
    from keiba.app import pages
    from keiba.app.data import Source
    from keiba.app.store import Store
    from keiba.config import Paths
    paths = Paths(data_dir=tmp_path / "data")
    (paths.data_dir / "live").mkdir(parents=True)
    (paths.data_dir / "live" / "state.json").write_text('{"races": {}}')
    src, store = Source(paths, "live"), Store(tmp_path / "p.sqlite")
    ctx = {"mode": "live", "theme": "auto", "size": "normal", "token": "t"}
    ok = pages.races_page({**ctx, "health": {"checked_at": "2026-12-14T11:40:00+09:00", "errors": [], "warnings": []}},
                          src, store, {})
    assert "まだレースが無いよ" in ok and "収集で気になること" not in ok
    msg = "一覧 pw01drl1/43: 日付・場を読めない（ページの形が変わった可能性）"
    bad = pages.races_page({**ctx, "health": {"checked_at": "2026-12-14T11:40:00+09:00", "errors": [msg],
                                              "warnings": ["今週末（12/19・12/20）のレースが予定表に1つも無い"]}}, src, store, {})
    assert "収集で気になること" in bad and "日付・場を読めない" in bad and "ほか1件" in bad
    status = pages.status_page(ctx, src, store, {}, {"health": {"errors": [msg], "warnings": ["今週末"]}})
    assert "警告" in status and "今週末" in status and "日付・場を読めない" in status
