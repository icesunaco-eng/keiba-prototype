"""💚20261129-2。締切までの一覧頭数と、まむ入力の通常の復旧経路を合わせる。"""
import json
from contextlib import redirect_stdout
from datetime import timezone
from io import StringIO
from types import SimpleNamespace

from keiba import cli
from keiba.ledger import Ledger
from keiba.live import jra, mam, wallet
from keiba.live.collector import Collector
from tests.test_capture_window_shift import CARD, DAY, LIST, RK, T, _paths, ids
from tests.test_live_collector import FakeClient, INDEX, ODDS, race_list
from tests.test_live_wallet import card_html, trio_html, win_html


def _meeting(tmp_path, monkeypatch, *, field_size=8, horses=8):
    paths = _paths(tmp_path)
    root = paths.data_dir / "live"
    page = {"size": field_size, "horses": horses, "card_available": True, "list_available": True}
    clock = {"now": T("14:25")}

    def fetch(cname):
        if cname == jra.ENTRY_INDEX[1]:
            return INDEX
        if cname == LIST:
            if not page["list_available"]:
                raise TimeoutError("一覧を読めない")
            size = page["size"]
            return race_list(odds=True).replace("18頭", f"{size}頭" if size is not None else "")
        if cname == CARD:
            if not page["card_available"]:
                raise TimeoutError("出馬表を読めない")
            return card_html([ids(i) for i in range(page["horses"])])
        if cname == "pw15orl10/AA":
            return ODDS
        now = clock["now"]
        if cname == "pw151ou1/11":
            return win_html(n=page["horses"], time=f"{now:%H}時{now:%M}分")
        if cname == "pw156ou1/66":
            return trio_html(n=page["horses"], time=f"{now:%H}時{now:%M}分")
        raise AssertionError(cname)

    client = FakeClient(fetch)
    collector = Collector(root, client=client, now=lambda: clock["now"])
    collector.state["races"][RK] = {
        "race_date": DAY, "venue": "京都", "race_number": 11, "post_time": "15:40",
        "field_size": field_size, "surface": "芝", "distance_m": 1600, "list_cname": LIST,
        "known_at": T("09:00").isoformat(),
    }
    collector.state["refreshed_at"] = T("14:00").isoformat()
    collector.record_post_times()
    collector._write_state()
    real_init = Collector.__init__

    def init(self, folder):
        real_init(self, folder, client=client, now=lambda: clock["now"])

    monkeypatch.setattr(Collector, "__init__", init)
    monkeypatch.setattr(Collector, "check_notices", lambda *_: None)
    monkeypatch.setattr(cli, "_notify", lambda *_: None)
    monkeypatch.setattr(wallet, "prediction_clock", lambda: clock["now"])
    monkeypatch.setattr(Ledger, "_now", lambda _: clock["now"].astimezone(timezone.utc).isoformat())

    def tick(hm):
        clock["now"] = T(hm)
        output = StringIO()
        with redirect_stdout(output):
            cli.cmd_collect(paths, SimpleNamespace(action="tick"))
        return json.loads(output.getvalue().splitlines()[-1])

    return paths, root, page, clock, tick


def _fail_first_export(monkeypatch, clock):
    publish = mam._publish_once

    def once(*args, **kwargs):
        if clock["now"] == T("14:25"):
            raise OSError("まむ入力の置き場を一時的に使えない")
        return publish(*args, **kwargs)

    monkeypatch.setattr(mam, "_publish_once", once)


def test_corrected_field_size_requires_fresh_card_before_mam_publication(tmp_path, monkeypatch):
    paths, root, page, clock, tick = _meeting(tmp_path, monkeypatch)
    _fail_first_export(monkeypatch, clock)
    packet = mam._packet_path(paths, RK, "1h")
    tick("14:25")
    assert not packet.exists()
    original = wallet._snapshots(root)

    page.update(size=7, card_available=False)
    retry = tick("14:30")
    assert retry["errors"] == 1 and retry["saved"] == 0 and not packet.exists()
    assert len(wallet._snapshots(root)) == len(original)
    reply = tmp_path / "reply.json"
    reply.write_text(json.dumps({"schema": mam.SCHEMA_OUT, "race_key": RK, "time_point": "1h",
                                 "generated_at": T("14:31").isoformat(), "ranking": [8, 1, 2],
                                 "trios": [{"combo": "1-2-8", "p": 0.12}]}))
    clock["now"] = T("14:31")
    received = mam.import_predictions(paths, reply)
    assert received["accepted"] == 0 and "頭数が変わり" in received["rejected"][0]["reason"]

    page.update(horses=7, card_available=True)
    restored = tick("14:35")
    assert restored["saved"] == 4 and restored["mam_packets"] == 1
    published = json.loads(packet.read_text())
    assert published["race"]["field_size"] == len(published["horses"]) == 7
    assert not set(published["source_snapshots"]) & set(original.sha256)
    assert tick("14:41")["missed"] == 0


def test_correction_after_deadline_keeps_a_previously_checked_roster(tmp_path, monkeypatch):
    paths, _, page, clock, tick = _meeting(tmp_path, monkeypatch)
    _fail_first_export(monkeypatch, clock)
    packet = mam._packet_path(paths, RK, "1h")
    tick("14:25")
    assert not packet.exists()
    page.update(size=7, card_available=False)
    tick("14:45")
    cli.cmd_mam(paths, SimpleNamespace(action="export"))
    published = json.loads(packet.read_text())
    assert published["race"]["field_size"] == len(published["horses"]) == 8
    assert published["trio_odds"]


def test_unknown_captured_field_size_does_not_take_a_late_list_count(tmp_path, monkeypatch):
    paths, _, page, _, tick = _meeting(tmp_path, monkeypatch, field_size=None, horses=7)
    packet = mam._packet_path(paths, RK, "1h")
    tick("14:25")
    assert not packet.exists()
    page.update(size=7, card_available=False)
    tick("14:45")
    cli.cmd_mam(paths, SimpleNamespace(action="export"))
    assert not packet.exists()


def test_temporary_list_failure_keeps_the_already_checked_roster(tmp_path, monkeypatch):
    paths, root, page, clock, tick = _meeting(tmp_path, monkeypatch)
    _fail_first_export(monkeypatch, clock)
    packet = mam._packet_path(paths, RK, "1h")
    tick("14:25")
    state = json.loads((root / "state.json").read_text())
    observed = state["races"][RK]["field_size_history"]
    page["list_available"] = False
    retry = tick("14:30")
    assert retry["saved"] == 0 and retry["mam_packets"] == 1
    assert len(json.loads(packet.read_text())["horses"]) == 8
    state = json.loads((root / "state.json").read_text())
    assert state["races"][RK]["field_size_history"] == observed
