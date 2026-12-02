"""取りやめ・精算の反例。本物の入口（collect tick）から通す。"""
import json
import types
from datetime import datetime, timedelta
import pytest
from keiba.live import jra, collector as c, wallet, mam
from keiba.live.collector import Collector, JST
from keiba.ledger import Ledger
from tests.test_live_wallet import RK, _setup, result_html, card_html, win_html, trio_html
from tests.test_cancel_and_truncation import empty_result

FULL = result_html([3,1,2,4,5,6,7,8])
def news(title): return f'<html><body><ul><li><div class="news_line"><a href="/n"><div class="txt">{title}</div></a></div></li></ul></body></html>'

@pytest.fixture
def env(tmp_path, monkeypatch):
    orig = jra.parse_card
    monkeypatch.setattr(jra, "parse_card", lambda p: [dict(x, horse_id=f"H{int(x['horse_number'])-1:04d}") for x in orig(p)])
    paths, col = _setup(tmp_path)
    wallet.run_live(paths)
    return paths, col

def rows(paths):
    led = Ledger(paths.ledger_path, read_only=True); out = list(led.settlements()); led.close(); return out

def cancel(root, start=1, to=None):
    with open(root/"cancellations.jsonl","a") as f:
        f.write(json.dumps(dict(race_date="2025-08-30",venue="東京",from_race=start,to_race=to,title="取りやめ",found_at="2025-08-30T16:00:00+09:00"),ensure_ascii=False)+"\n")

def cli_tick(paths, monkeypatch, now, pages, notice):
    from keiba import cli
    class Cl:
        count = 0
        def get(self, path, cname): return pages.get(cname, "<html></html>")
        def get_url(self, url): return notice
    real = c.Collector
    monkeypatch.setattr(c, "Collector", lambda root: real(root, client=Cl(), now=lambda: now))
    monkeypatch.setattr(real, "refresh", lambda self, force=False: None)
    monkeypatch.setattr(c.jra, "parse_race_list", lambda p: {"races": []})
    monkeypatch.setattr(cli, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(mam, "export_packets", lambda p, **k: [])
    cli.cmd_collect(paths, types.SimpleNamespace(action="tick"))

def test_A_real_entry_point_settles_cancellation(env, monkeypatch):
    paths, col = env
    col.state["races"][RK].update(list_cname="L"); col._write_state()
    cli_tick(paths, monkeypatch, datetime(2025,8,30,16,15,tzinfo=JST), {}, news("本日【8月30日（土曜）】の東京競馬は第8レース以降を取りやめといたします"))
    assert (col.root/"cancellations.jsonl").exists()
    assert [s for s in rows(paths) if s["status"]=="refunded_void"]

def test_B_started_race_is_not_voided_by_midday_meeting_cancel(env):
    paths, col = env
    cancel(col.root)            # 「開催を中止」＝from 1。発走15:40、告知16:00、結果は16:10から
    wallet.run_live(paths)
    col._save(RK,"result","result","/x","c",FULL)
    wallet.run_live(paths)
    assert not [s for s in rows(paths) if s["status"]=="refunded_void"]

def test_C_app_waits_for_started_race(env):
    from keiba.app.data import Source
    paths, col = env
    cancel(col.root)
    assert not (Source(paths,"live").results.get(RK) or {}).get("cancelled")

def test_D_one_missing_month_does_not_block_others(tmp_path):
    col = Collector(tmp_path, client=None, now=lambda: datetime(2026,11,30,9,0,tzinfo=JST))
    for d in ("2026-11-30","2026-12-01"):
        col.state["races"][f"{d}|東京|1"] = dict(race_date=d,venue="東京",race_number=1,post_time="10:00")
    class Cl:
        count=0
        def get_url(self,url):
            if "202612" in url: raise OSError("404")
            return news("本日【11月30日（月曜）】の東京競馬は開催を中止します")
    col.client=Cl(); col.check_notices(lambda *_:None)
    assert c.load_cancellations(tmp_path/"cancellations.jsonl")

def test_E_settlement_retried_after_failure(env, monkeypatch):
    paths, col = env
    col.state["races"][RK].update(list_cname="L", result_links=[["/x","R"]]); col._write_state()
    real = wallet.run_live
    def boom(p, **kwargs): raise RuntimeError("database is locked")
    monkeypatch.setattr(wallet,"run_live",boom)
    cli_tick(paths, monkeypatch, datetime(2025,8,30,16,15,tzinfo=JST), {"R":FULL}, news("お知らせ"))
    monkeypatch.setattr(wallet,"run_live",real)
    monkeypatch.undo(); orig=jra.parse_card
    monkeypatch.setattr(jra, "parse_card", lambda p: [dict(x, horse_id=f"H{int(x['horse_number'])-1:04d}") for x in orig(p)])
    cli_tick(paths, monkeypatch, datetime(2025,8,30,16,20,tzinfo=JST), {"R":FULL}, news("お知らせ"))
    assert rows(paths)

def test_F_purchase_list_label(env, monkeypatch):
    from keiba.app import pages
    import inspect
    assert "返還（不成立）" not in inspect.getsource(pages)

def test_G_notice_snapshot_not_duplicated(tmp_path):
    t={"now":datetime(2026,11,22,9,0,tzinfo=JST)}
    col=Collector(tmp_path,client=None,now=lambda:t["now"])
    col.state["races"]["2026-11-22|東京|1"]=dict(race_date="2026-11-22",venue="東京",race_number=1)
    class Cl:
        count=0
        def get_url(self,url): return news("お知らせ")
    col.client=Cl(); col.check_notices()
    t["now"]=datetime(2026,11,22,10,0,tzinfo=JST); col.check_notices()
    assert (tmp_path/"snapshots.jsonl").read_text().count('"notice"')==1

def test_H_void_stake_matches_final_15m_allocation(env):
    paths, col = env
    cancel(col.root, 8)
    wallet.run_live(paths, now=datetime(2025,8,30,15,0,tzinfo=JST))
    col.now=lambda: datetime(2025,8,30,15,15,tzinfo=JST)
    other=trio_html("15時14分").replace('class="odds">2','class="odds">9')
    for k,p in (("card",card_html([f"H{h:04d}" for h in range(8)])),("odds_win",win_html()),("odds_trio",other)): col._save(RK,k,"15m","/x","c",p)
    wallet.run_live(paths, now=datetime(2025,8,30,15,20,tzinfo=JST))
    assert not rows(paths)
    wallet.run_live(paths, now=datetime(2025,8,30,15,41,tzinfo=JST))
    assert rows(paths)
    led=Ledger(paths.ledger_path,read_only=True); P={(p["method"],p["version"]):p for p in led.predictions() if p["time_point"]=="15m"}; led.close()
    assert P
    for s in rows(paths):
        p=P.get((s["method"],s["version"]))
        if p: assert s["stake"]==sum(p["allocation"][s["wallet"]]["stakes"].values())

def test_I_meeting_cancel_found_before_post_is_refunded(env):
    paths, col = env
    with open(col.root/"cancellations.jsonl","w") as f:
        f.write(json.dumps(dict(race_date="2025-08-30",venue="東京",from_race=1,to_race=None,found_at="2025-08-30T08:00:00+09:00"),ensure_ascii=False)+"\n")
    wallet.run_live(paths)
    assert [s for s in rows(paths) if s["status"]=="refunded_void"]

def test_J_meeting_cancel_after_post_refunds_after_window_with_empty_page(env):
    paths, col = env
    cancel(col.root)
    col._save(RK,"result","result","/x","c",empty_result(RK))
    wallet.run_live(paths, now=datetime(2025,8,30,21,0,tzinfo=JST))
    assert not rows(paths)
    wallet.run_live(paths, now=datetime(2025,8,30,21,41,tzinfo=JST))
    assert [s for s in rows(paths) if s["status"]=="refunded_void"]

def test_K_no_link_cancel_triggers_again_at_post(env, monkeypatch):
    paths, col = env
    col.state["races"][RK].update(list_cname="L"); col.state["live_pending"]=False; col._write_state()
    title=news("本日【8月30日（土曜）】の東京競馬は開催を中止します")
    real_run, before = wallet.run_live, datetime(2025,8,30,15,30,tzinfo=JST)
    monkeypatch.setattr(wallet, "run_live", lambda p, **kwargs: real_run(p, now=before, **kwargs))
    cli_tick(paths, monkeypatch, before, {}, title)
    assert not rows(paths)
    monkeypatch.undo(); orig=jra.parse_card
    monkeypatch.setattr(jra, "parse_card", lambda p: [dict(x, horse_id=f"H{int(x['horse_number'])-1:04d}") for x in orig(p)])
    cli_tick(paths, monkeypatch, datetime(2025,8,30,15,45,tzinfo=JST), {}, title)
    assert [s for s in rows(paths) if s["status"]=="refunded_void"]

def test_L_truncated_notice_list_is_retried(tmp_path):
    col=Collector(tmp_path,client=None,now=lambda:datetime(2026,11,22,9,0,tzinfo=JST))
    col.state["races"]["2026-11-22|東京|1"]=dict(race_date="2026-11-22",venue="東京",race_number=1)
    class Cl:
        count=0
        def get_url(self,url): return "<html><body>途中"
    col.client=Cl(); col.check_notices(lambda *_:None)
    assert "notices_at" not in col.state

def test_M_no_second_prediction_for_saved_time_point_or_after_limit(env, monkeypatch):
    paths, col = env
    monkeypatch.setattr(wallet, "code_hash", lambda: "ffffffff00000000")
    assert wallet.run_live(paths, now=datetime(2025,8,30,14,45,tzinfo=JST))["predicted"] == 0   # 正式な版を保存ずみ
    paths.ledger_path.unlink()
    assert wallet.run_live(paths, now=datetime(2025,8,30,14,51,tzinfo=JST))["predicted"] == 0   # 締切＋10分（14:50）を過ぎた
    assert wallet.run_live(paths, now=datetime(2025,8,30,14,50,tzinfo=JST))["predicted"] > 0    # ちょうどは可


def _reread_card(monkeypatch):
    monkeypatch.undo()
    orig = jra.parse_card
    monkeypatch.setattr(jra, "parse_card", lambda p: [dict(x, horse_id=f"H{int(x['horse_number'])-1:04d}") for x in orig(p)])


def test_N_1h_waits_for_its_own_capture(tmp_path, monkeypatch):
    """前日の出馬表しか無いうちに、1時間前の予想とまむへの入力を作って固定しない。"""
    _reread_card(monkeypatch)
    paths, col = _setup(tmp_path, at=(9, 0), tp="24h")
    early = datetime(2025, 8, 30, 9, 5, tzinfo=JST)
    monkeypatch.setattr(wallet, "prediction_clock", lambda: early)
    wallet.run_live(paths, now=early)
    mam.export_packets(paths)
    led = Ledger(paths.ledger_path, read_only=True)
    assert "1h" not in {p["time_point"] for p in led.predictions()}
    led.close()
    assert not list((paths.data_dir / "mam" / "outbox").glob("*_1h.json"))

    at = datetime(2025, 8, 30, 14, 30, tzinfo=JST)
    col.now = lambda: at
    col._save(RK, "card", "1h", "/x", "c", card_html([f"H{h:04d}" for h in range(8)]))
    wallet.run_live(paths, now=at)                          # オッズの途中で失敗：まだ固定しない
    led = Ledger(paths.ledger_path, read_only=True)
    assert "1h" not in {p["time_point"] for p in led.predictions()}
    led.close()

    col._save(RK, "odds_trio", "1h", "/x", "c", trio_html())
    monkeypatch.setattr(wallet, "prediction_clock", lambda: at)
    wallet.run_live(paths, now=at)
    mam.export_packets(paths)
    led = Ledger(paths.ledger_path, read_only=True)
    one = [p for p in led.predictions() if p["time_point"] == "1h" and p["method"] == "ml_lgbm"]
    led.close()
    assert one and one[0]["odds_gate"]["pass"]
    assert json.loads(next((paths.data_dir / "mam" / "outbox").glob("*_1h.json")).read_text())["trio_odds"]


def test_O_missed_capture_is_predicted_at_deadline(tmp_path, monkeypatch):
    _reread_card(monkeypatch)
    paths, col = _setup(tmp_path, at=(9, 0), tp="24h")
    col.state["live_pending"] = False
    col.state["taken"][f"{RK}|1h"] = "x"
    del col.state["taken"][f"{RK}|1h"]
    col.state["races"][RK]["list_cname"] = "L"
    col._write_state()
    late = datetime(2025, 8, 30, 14, 42, tzinfo=JST)
    monkeypatch.setattr(wallet, "prediction_clock", lambda: late)
    cli_tick(paths, monkeypatch, late, {}, news("お知らせ"))
    led = Ledger(paths.ledger_path, read_only=True)
    assert "1h" in {p["time_point"] for p in led.predictions()}
    led.close()


def test_P_review_reads_results_of_archived_races(env):
    from keiba.review import _results
    paths, col = env
    col._save(RK, "result", "result", "/x", "c", FULL)
    race = col.state["races"].pop(RK)
    col._write_state()
    (col.root / "races_archive.jsonl").write_text(json.dumps({"race_key": RK, **race}, ensure_ascii=False) + "\n")
    assert _results(paths)[0][RK]["actual"] == "1-2-3"


def test_Q_saved_early_version_does_not_block_the_real_1h(tmp_path, monkeypatch):
    """前の版が前日の材料で1時間前を保存ずみでも、材料を取った後に作り直し、それが正式になる（11/23 の22レースの形）。"""
    from keiba import official
    _reread_card(monkeypatch)
    paths, col = _setup(tmp_path, at=(9, 0), tp="24h")
    led = Ledger(paths.ledger_path)
    led._now = lambda: "2025-08-30T00:05:00+00:00"
    led.add_prediction(RK, "1h", "ml_lgbm", "live-oldoldol", {"trios": [], "horses": []}, "i", "m", "c")
    led.commit()
    led.close()
    at = datetime(2025, 8, 30, 14, 30, tzinfo=JST)
    col.now = lambda: at
    for kind, page in (("card", card_html([f"H{h:04d}" for h in range(8)])), ("odds_trio", trio_html())):
        col._save(RK, kind, "1h", "/x", "c", page)
    monkeypatch.setattr(Ledger, "_now", lambda self: "2025-08-30T05:31:00+00:00")
    wallet.run_live(paths, now=datetime(2025, 8, 30, 14, 31, tzinfo=JST))
    led = Ledger(paths.ledger_path, read_only=True)
    chosen = official.load(led.conn, col.root).shown[(RK, "ml_lgbm", "1h")]
    led.close()
    assert chosen != "live-oldoldol"


def test_R_taken_without_trio_waits_for_deadline_like_counting(tmp_path, monkeypatch):
    """「取得済み」でも三連複が無ければ締切まで待つ（数える側の下限と同じ。早く作ると正式にならず、作り直せない）。"""
    _reread_card(monkeypatch)
    paths, col = _setup(tmp_path, at=(9, 0), tp="24h")
    at = datetime(2025, 8, 30, 14, 30, tzinfo=JST)
    col.now = lambda: at
    col._save(RK, "card", "1h", "/x", "c", card_html([f"H{h:04d}" for h in range(8)]))
    col.state["taken"][f"{RK}|1h"] = at.isoformat()
    col._write_state()
    wallet.run_live(paths, now=at)
    led = Ledger(paths.ledger_path, read_only=True)
    assert "1h" not in {p["time_point"] for p in led.predictions()}
    led.close()


def test_S_mam_prediction_before_material_is_rejected(tmp_path, monkeypatch):
    _reread_card(monkeypatch)
    paths, col = _setup(tmp_path, at=(9, 0), tp="24h")
    early = datetime(2025, 8, 30, 9, 5, tzinfo=JST)
    monkeypatch.setattr(wallet, "prediction_clock", lambda: early)
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"schema": mam.SCHEMA_OUT, "race_key": RK, "time_point": "1h", "ranking": [1, 2, 3],
                             "generated_at": early.isoformat()}, ensure_ascii=False))
    out = mam.import_predictions(paths, f)
    assert not out["accepted"] and "材料" in out["rejected"][0]["reason"]


# ---- 💚20261124-2 止める①：同じ番号の枠に別の競走を組んだとき（2026-08-15 中京2Rの形） ----

def test_L_single_race_notice_with_substitute_settles_on_real_result(env):
    """「第2回中京競馬第7日第2競走の取りやめ」のように1つのレースだけのお知らせは、発走前に見つけていても返還にしない。
    同じ番号で別の競走を行い、本当の結果が出たらそれで精算する。"""
    paths, col = env
    with open(col.root / "cancellations.jsonl", "w") as f:
        f.write(json.dumps(dict(race_date="2025-08-30", venue="東京", from_race=11, to_race=11, kai=2, nichi=7,
                                title="第2回東京競馬第7日第11競走の取りやめ",
                                found_at="2025-08-30T09:00:00+09:00"), ensure_ascii=False) + "\n")
    wallet.run_live(paths, now=datetime(2025, 8, 30, 15, 41, tzinfo=JST))   # 発走直後・結果のリンクはまだ無い
    assert not rows(paths)
    wallet.run_live(paths, now=datetime(2025, 8, 30, 21, 41, tzinfo=JST))   # 窓が閉じても、ページが無いだけでは返還にしない
    assert not rows(paths)
    col._save(RK, "result", "result", "/x", "c", FULL)
    wallet.run_live(paths, now=datetime(2025, 8, 30, 21, 45, tzinfo=JST))
    got = rows(paths)
    assert got and not [s for s in got if s["status"] == "refunded_void"]
    assert [s for s in got if s.get("hits")]


def test_M_single_race_notice_app_waits_without_page(env):
    from keiba.app.data import Source
    paths, col = env
    cancel(col.root, 11, 11)
    assert not (Source(paths, "live").results.get(RK) or {}).get("cancelled")


def test_N_single_race_empty_page_is_not_reported_missed(env):
    """1つのレースの取りやめで、このレースの空の結果が出ているなら「取れなかった」に数えない（窓が閉じてから返還）。"""
    paths, col = env
    cancel(col.root, 11, 11)
    col.state["races"][RK].update(list_cname="L", result_links=[["/x", "R"]], known_at="2025-08-30T09:00:00+09:00")
    col.state["taken"].update({f"{RK}|1h": "x", f"{RK}|15m": "x"})

    class Cl:
        count = 0
        def get(self, path, cname): return empty_result(RK) if cname == "R" else "<html></html>"
    col.client = Cl()
    import keiba.live.jra as j
    orig = j.parse_race_list
    j.parse_race_list = lambda p: {"races": []}
    try:
        col.now = lambda: datetime(2025, 8, 30, 16, 0, tzinfo=JST)
        assert col.capture(RK, "result")[-1].get("incomplete")             # 窓の間は取り直す
        col.now = lambda: datetime(2025, 8, 30, 21, 41, tzinfo=JST)
        assert not [k for k in col.missed() if k.startswith(RK)]
    finally:
        j.parse_race_list = orig
    wallet.run_live(paths, now=datetime(2025, 8, 30, 21, 41, tzinfo=JST))
    assert [s for s in rows(paths) if s["status"] == "refunded_void"]


def test_O_single_race_cancel_settles_after_long_stop_and_archive(env, monkeypatch):
    """💚20261125-6 止める③：1レースだけの取りやめで空の結果を保存したあと、Macが8日止まり、再開の見回りで
    予定表から外れても、仮想財布の返還を書く（実購入と同じく300円…ここでは配分どおり全額）。"""
    paths, col = env
    cancel(col.root, 11, 11)
    col.now = lambda: datetime(2025, 8, 30, 16, 10, tzinfo=JST)
    col._save(RK, "result", "result", "/x", "c", empty_result(RK))
    wallet.run_live(paths, now=datetime(2025, 8, 30, 16, 15, tzinfo=JST))
    assert not rows(paths)                                             # 窓が閉じる前は待つ
    later = datetime(2025, 9, 7, 16, 0, tzinfo=JST)                    # 8日後に再開
    col.now = lambda: later
    monkeypatch.setattr(Collector, "refresh", lambda self, force=False: None)
    monkeypatch.setattr(Collector, "check_notices", lambda self, log=print: None)
    col.tick(log=lambda *_: None)
    assert RK not in col.state["races"] and RK in c.archived_keys(col.root / c.ARCHIVE_FILE)
    wallet.run_live(paths, now=later)
    got = [s for s in rows(paths) if s["race_key"] == RK]
    assert got and all(s["status"] in ("refunded_void", "not_allocated_gate", "no_bet", "not_allocated") or s["stake"] == 0 for s in got)
    assert [s for s in got if s["status"] == "refunded_void" and s["returned"] == s["stake"] > 0]
    n = len(rows(paths))
    wallet.run_live(paths, now=later + timedelta(days=1))
    assert len(rows(paths)) == n                                       # 二度書かない


def test_P_archived_race_with_real_result_settles_after_long_stop(env, monkeypatch):
    """長く止まる前に本当の結果を取れていて、精算の前に予定表から外れた場合も、本当の結果で精算する。"""
    paths, col = env
    col.now = lambda: datetime(2025, 8, 30, 16, 10, tzinfo=JST)
    col._save(RK, "result", "result", "/x", "c", FULL)
    later = datetime(2025, 9, 7, 16, 0, tzinfo=JST)
    col.now = lambda: later
    monkeypatch.setattr(Collector, "refresh", lambda self, force=False: None)
    monkeypatch.setattr(Collector, "check_notices", lambda self, log=print: None)
    col.tick(log=lambda *_: None)
    assert RK not in col.state["races"]
    wallet.run_live(paths, now=later)
    got = [s for s in rows(paths) if s["race_key"] == RK]
    assert got and not [s for s in got if s["status"] == "refunded_void"] and [s for s in got if s.get("hits")]
