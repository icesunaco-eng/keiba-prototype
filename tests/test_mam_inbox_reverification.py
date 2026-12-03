"""再検証で見つかった受付・統合の境界を、作業用の見回りと台帳で確かめる。"""
import io
import json
import os
import sqlite3
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from keiba import cli
from keiba.ledger import Ledger
from keiba.live import jra, mam, wallet
from keiba.live.collector import Collector, JST
from tests.test_live_wallet import ALL56, GOOD, RK, RK2, _inbox, _int_rows, _put, _result, _rows_of, _setup, _two_races


@pytest.mark.parametrize("entry", ["inbox", "manual"])
def test_arrival_in_the_fraction_after_cutoff_is_excluded_from_integration(tmp_path, monkeypatch, entry):
    paths, _ = _two_races(tmp_path, monkeypatch)
    inbox = tmp_path / "mam" / "inbox"
    inbox.mkdir(parents=True)
    placed = "2025-08-30T14:40:00.250000+09:00"
    f = _put(inbox, "a.json", dict(GOOD, trios=ALL56), when=placed)
    got = mam.import_inbox(paths) if entry == "inbox" else mam.import_predictions(paths, f)
    assert got["accepted"] == 1
    wallet.run_live(paths)
    integrated = _int_rows(paths)[(RK, "1h", "int_market_ml_mam")]
    assert "mam" not in integrated["inputs_used"]
    assert not integrated["formal_probability"]
    assert all(a["total"] == 0 for a in integrated["allocation"].values())
    row, = _rows_of(paths, "text_ai")
    assert datetime.fromisoformat(row["received_at"]) == datetime.fromisoformat(placed)


def test_manual_import_gets_bytes_and_mtime_from_same_open_file(tmp_path, monkeypatch):
    paths, _, inbox, _ = _inbox(tmp_path)
    reply = _put(inbox, "a.json", GOOD, when="2025-08-30T14:40:01+09:00")
    other_inbox = tmp_path / "replacement_inbox"
    other_inbox.mkdir()
    _put(other_inbox, reply.name, dict(GOOD, comment="別原本"), when="2025-08-30T14:39:59+09:00")
    real_open = Path.open

    class ReplacingAfterRead:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *exc):
            return self.stream.__exit__(*exc)

        def fileno(self):
            return self.stream.fileno()

        def read(self):
            data = self.stream.read()
            # 親ディレクトリを付け替え、開いているファイルのctimeを変えずに同じパスで別原本を見せる。
            os.replace(inbox, tmp_path / "old_inbox")
            os.replace(other_inbox, inbox)
            return data

    def open_with_replacement(path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        return ReplacingAfterRead(stream) if path == reply and mode == "rb" else stream

    monkeypatch.setattr(Path, "open", open_with_replacement)
    assert mam.import_predictions(paths, reply)["accepted"] == 1
    row, = _rows_of(paths, "text_ai")
    assert row["notes"] == [""]
    assert datetime.fromisoformat(row["received_at"]) == datetime.fromisoformat("2025-08-30T14:40:01+09:00")


@pytest.mark.parametrize("missing", ["all_snapshots", "trio_odds", "complete_roster"])
def test_known_race_waits_for_real_material_even_after_cutoff(tmp_path, missing):
    paths, col, inbox, results = _inbox(tmp_path)
    snapshots = col.root / "snapshots.jsonl"
    original = snapshots.read_text()
    if missing == "all_snapshots":
        snapshots.write_text("")
    elif missing == "trio_odds":
        snapshots.write_text("".join(line for line in original.splitlines(keepends=True)
                                    if json.loads(line)["kind"] != "odds_trio"))
    else:
        race = col.state["races"][RK]
        race["field_size"] += 1
        col._write_state()
    _put(inbox, "a.json", GOOD, when="2025-08-30T14:39:00+09:00")

    got = mam.import_inbox(paths)  # 締切後・受付期限内の14:45
    assert got.get("pending") == 1 and got["accepted"] == got["rejected"] == 0, got
    assert _result(results, "a.json")["pending"][0]["kind"] == "held"

    if missing == "complete_roster":
        race["field_size"] -= 1
        col._write_state()
    else:
        snapshots.write_text(original)
    assert mam.import_inbox(paths)["accepted"] == 1


def test_lock_retry_keeps_the_first_arrival_of_unchanged_bytes(tmp_path, monkeypatch):
    paths, _, inbox, results = _inbox(tmp_path)
    f = _put(inbox, "a.json", GOOD, when="2025-08-30T14:39:30+09:00")
    real = Ledger.add_prediction

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Ledger, "add_prediction", locked)
    assert mam.import_inbox(paths)["pending"] == 1
    first = _result(results, "a.json")
    monkeypatch.setattr(Ledger, "add_prediction", real)
    _put(inbox, f.name, GOOD, when="2025-08-30T14:41:00+09:00")

    assert mam.import_inbox(paths)["accepted"] == 1
    row, = _rows_of(paths, "text_ai")
    assert row["received_at"] == _result(results, "a.json")["received_at"] == first["received_at"]


def test_cutoff_plus_ten_is_checked_after_acquiring_the_write_lock(tmp_path, monkeypatch):
    paths, _, inbox, results = _inbox(tmp_path)
    _put(inbox, "a.json", GOOD, when="2025-08-30T14:39:30+09:00")
    clock = datetime(2025, 8, 30, 14, 49, 59, tzinfo=JST)
    monkeypatch.setattr(wallet, "prediction_clock", lambda: clock)
    real = mam._accepted_hash

    def after_waiting_for_lock(led, rk, tp):
        nonlocal clock
        if led.conn.in_transaction:
            clock = datetime(2025, 8, 30, 14, 50, 0, 1, tzinfo=JST)
        return real(led, rk, tp)

    monkeypatch.setattr(mam, "_accepted_hash", after_waiting_for_lock)
    got = mam.import_inbox(paths)
    assert got["accepted"] == 0 and got["rejected"] == 1, got
    assert "受付の期限" in _result(results, "a.json")["rejected"][0]["reason"]
    assert not _rows_of(paths, "text_ai")


def test_stop_after_partial_receipt_keeps_the_integration_signal(tmp_path, monkeypatch):
    paths, col = _two_races(tmp_path, monkeypatch)
    inbox = tmp_path / "mam" / "inbox"
    inbox.mkdir(parents=True)
    _put(inbox, "a.json", [GOOD, dict(GOOD, race_key=RK2)], when="2025-08-30T14:39:00+09:00")
    real_add = Ledger.add_prediction
    lock_both = True

    def lock_one(led, rk, *args):
        if lock_both or rk == RK2:
            raise sqlite3.OperationalError("database is locked")
        return real_add(led, rk, *args)

    monkeypatch.setattr(Ledger, "add_prediction", lock_one)
    assert mam.import_inbox(paths)["pending"] == 2
    lock_both = False
    col.state["live_pending"] = False
    col._write_state()
    write = mam._write_atomic

    class Stopped(BaseException):
        pass

    def stop_after_receipt(path, text):
        write(path, text)
        if path.parent.name == "inbox_results":
            raise Stopped

    monkeypatch.setattr(mam, "_write_atomic", stop_after_receipt)
    with pytest.raises(Stopped):
        cli._take_inbox(paths, col, {})
    monkeypatch.setattr(mam, "_write_atomic", write)
    rec = _result(inbox.parent / "inbox_results", "a.json")
    assert rec["accepted"] == 1 and len(rec["pending"]) == 1
    assert not json.loads(col.state_path.read_text()).get("live_pending")

    restarted = Collector(col.root, now=col.now)
    cli._take_inbox(paths, restarted, {})
    assert json.loads(col.state_path.read_text()).get("live_pending")


def test_unreadable_index_does_not_stop_new_replies(tmp_path, monkeypatch):
    paths, _, inbox, results = _inbox(tmp_path)
    _put(inbox, "a.json", dict(GOOD, schema="invalid"))
    assert mam.import_inbox(paths)["rejected"] == 1
    old = _result(results, "a.json")
    _put(inbox, "z.json", GOOD)
    read = Path.read_text

    def unreadable_index(path, *args, **kwargs):
        if path.name == mam.INDEX_NAME:
            raise PermissionError("一時的に控えを開けない")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable_index)
    assert mam.import_inbox(paths)["accepted"] == 1
    assert _result(results, "a.json") == old
    assert _result(results, "z.json")["accepted"] == 1


def test_receipt_and_index_recovery_sets_the_integration_signal_once(tmp_path):
    paths, _, inbox, results = _inbox(tmp_path)
    _put(inbox, "a.json", GOOD)
    assert mam.import_inbox(paths)["accepted"] == 1
    mam.clear_live_needed(paths)
    index_path = inbox.parent / mam.INDEX_NAME
    index = json.loads(index_path.read_text())
    index["a.json"]["read_at"] = "2025-08-30T14:30:00+09:00"
    index_path.write_text(json.dumps(index))

    assert mam.import_inbox(paths) == {"files": 0}
    assert mam.live_needed(paths)
    rec = _result(results, "a.json")
    assert json.loads(index_path.read_text())["a.json"]["read_at"] == rec["read_at"]
    mam.clear_live_needed(paths)
    assert mam.import_inbox(paths) == {"files": 0}
    assert not mam.live_needed(paths)


def test_receipt_decode_failure_does_not_stop_new_replies(tmp_path, monkeypatch):
    paths, _, inbox, results = _inbox(tmp_path)
    _put(inbox, "a.json", dict(GOOD, schema="invalid"))
    assert mam.import_inbox(paths)["rejected"] == 1
    _put(inbox, "z.json", GOOD)
    (results / "a.json").write_text("壊れた控え")
    loads = json.loads

    def too_deep(raw, *args, **kwargs):
        if raw == "壊れた控え":
            raise RecursionError("受付結果の入れ子が深すぎる")
        return loads(raw, *args, **kwargs)

    monkeypatch.setattr(json, "loads", too_deep)
    assert mam.import_inbox(paths)["accepted"] == 1
    assert _result(results, "z.json")["accepted"] == 1


def test_manual_inbox_cannot_replace_a_receipt_during_collect_tick(tmp_path, monkeypatch):
    paths, _, inbox, results = _inbox(tmp_path)
    _put(inbox, "a.json", GOOD)
    monkeypatch.setattr(Collector, "tick", lambda *args, **kwargs: {"saved": 0})
    monkeypatch.setattr(wallet, "run_live", lambda *args, **kwargs: {"settled": 0})
    monkeypatch.setattr(cli, "_due", lambda *args: set())
    real = mam._write_atomic
    manual = io.StringIO()
    ran_manual = False

    def interleave(path, text):
        nonlocal ran_manual
        if path.parent == results and not ran_manual:
            ran_manual = True
            _put(inbox, "a.json", dict(GOOD, comment="別原本"))
            with redirect_stdout(manual):
                cli.cmd_mam(paths, SimpleNamespace(action="import", file=None))
        return real(path, text)

    monkeypatch.setattr(mam, "_write_atomic", interleave)
    cli.cmd_collect(paths, SimpleNamespace(action="tick"))
    assert "skipped" in json.loads(manual.getvalue().splitlines()[0])
    assert _result(results, "a.json")["accepted"] == 1

    cli.cmd_collect(paths, SimpleNamespace(action="tick"))
    assert "受け付け済み" in _result(results, "a.json")["rejected"][0]["reason"]
    assert len(_rows_of(paths, "text_ai")) == 1


def test_quiet_tick_does_not_finalize_before_scanning_the_cutoff(tmp_path, monkeypatch):
    paths, _ = _two_races(tmp_path, monkeypatch)
    inbox = tmp_path / "mam" / "inbox"
    inbox.mkdir(parents=True)
    clock = datetime(2025, 8, 30, 14, 39, 59, tzinfo=JST)
    monkeypatch.setattr(wallet, "prediction_clock", lambda: clock)
    monkeypatch.setattr(cli, "_notify", lambda *args: None)
    mam.export_packets(paths, now=lambda: clock)

    def quiet(col, notify):
        col.now = lambda: clock
        col.mark_deadlines()
        col._live_needed()
        col._write_state()
        return {"saved": 0}

    read = mam.import_inbox
    crossed = False

    def cross_cutoff_during_tick(paths, flags):
        nonlocal clock, crossed
        got = read(paths, flags)
        if not crossed:
            crossed = True
            _put(inbox, "a.json", dict(GOOD, trios=ALL56), when="2025-08-30T14:40:00+09:00")
            clock = datetime(2025, 8, 30, 14, 40, 1, tzinfo=JST)
        return got

    monkeypatch.setattr(Collector, "tick", quiet)
    monkeypatch.setattr(mam, "import_inbox", cross_cutoff_during_tick)
    cli.cmd_collect(paths, SimpleNamespace(action="tick"))
    key = (RK, "1h", "int_market_ml_mam")
    assert key not in _int_rows(paths)
    cli.cmd_collect(paths, SimpleNamespace(action="tick"))
    assert _int_rows(paths)[key]["formal_probability"]


@pytest.mark.real_ctime
def test_inbox_reader_retries_when_only_ctime_changes(tmp_path, monkeypatch):
    reply = tmp_path / "a.json"
    reply.write_bytes(b"{}")
    stat = reply.stat()
    changed = SimpleNamespace(st_size=stat.st_size, st_mtime_ns=stat.st_mtime_ns,
                              st_ctime_ns=stat.st_ctime_ns + 1)
    with monkeypatch.context() as m:
        stats = iter((stat, changed))
        m.setattr(mam.os, "fstat", lambda fd: next(stats))
        assert mam._read_stable(reply) is None
    assert mam._read_stable(reply)[0] == b"{}"


@pytest.fixture
def quiet_held_reply(tmp_path, monkeypatch, capsys):
    """14:40 締切の1レース。追加取得のない見回りで、まむの行だけ一時的に台帳へ書けない。"""
    parse_card = jra.parse_card
    monkeypatch.setattr(jra, "parse_card",
                        lambda page: [dict(c, horse_id=f"H{int(c['horse_number']) - 1:04d}") for c in parse_card(page)])
    paths, _ = _setup(tmp_path)
    clock = datetime(2025, 8, 30, 14, 35, tzinfo=JST)
    monkeypatch.setattr(wallet, "prediction_clock", lambda: clock)
    monkeypatch.setattr(Ledger, "_now", lambda self: clock.astimezone(timezone.utc).isoformat(timespec="seconds"))
    monkeypatch.setattr(cli, "_notify", lambda *args: None)
    assert mam.export_packets(paths, now=lambda: clock)
    inbox = tmp_path / "mam" / "inbox"
    inbox.mkdir()
    reply = _put(inbox, "a.json", dict(GOOD, trios=ALL56), when="2025-08-30T14:39:30+09:00")
    results = tmp_path / "mam" / "inbox_results"

    def quiet(col, notify):
        col.now = lambda: clock
        col.mark_deadlines()
        col._write_state()
        return {"saved": 0}

    monkeypatch.setattr(Collector, "tick", quiet)
    add_prediction = Ledger.add_prediction
    env = SimpleNamespace(paths=paths, reply=reply, results=results, locked=True,
                          key=(RK, "1h", "int_market_ml_mam"))

    def add_with_lock(self, rk, tp, method, *args):
        if method == "text_ai" and env.locked:
            raise sqlite3.OperationalError("database is locked")
        return add_prediction(self, rk, tp, method, *args)

    monkeypatch.setattr(Ledger, "add_prediction", add_with_lock)

    def tick(at):
        nonlocal clock
        clock = datetime.fromisoformat(f"2025-08-30T{at}+09:00")
        cli.cmd_collect(paths, SimpleNamespace(action="tick"))
        return json.loads(capsys.readouterr().out.splitlines()[-1])

    env.tick = tick
    return env


def test_an_ongoing_hold_at_the_five_minute_boundary_keeps_an_integration(quiet_held_reply):
    env = quiet_held_reply
    assert env.tick("14:40:00")["mam_inbox"]["pending"] == 1
    assert env.key not in _int_rows(env.paths)
    env.tick("14:45:00")
    env.tick("14:50:00.001000")  # 次回は呼び出しの時点で受付期限を1 ms過ぎている。
    row = _int_rows(env.paths).get(env.key)
    assert row is not None
    assert "mam" not in row["inputs_used"] and not row["formal_probability"]
    assert any("保留" in reason for reason in row["reasons"])


def test_a_pending_reply_holds_integration_even_if_its_receipt_cannot_be_written(quiet_held_reply, monkeypatch):
    env = quiet_held_reply
    write_atomic = mam._write_atomic

    def fail_receipt(path, body):
        if path.parent == env.results:
            raise OSError("受付結果を保存できない")
        write_atomic(path, body)

    with monkeypatch.context() as m:
        m.setattr(mam, "_write_atomic", fail_receipt)
        first = env.tick("14:41:00")
    assert first["mam_inbox"]["pending"] == 1 and first["mam_inbox_error"]
    assert not (env.results / env.reply.name).exists()
    assert env.key not in _int_rows(env.paths)
    env.locked = False
    second = env.tick("14:44:00")
    assert second["saved"] == 0 and second["mam_inbox"]["accepted"] == 1
    assert _int_rows(env.paths)[env.key]["formal_probability"]


def test_a_lock_opening_the_ledger_keeps_the_reply_pending(quiet_held_reply, monkeypatch):
    env = quiet_held_reply
    env.locked = False
    with closing(Ledger(env.paths.ledger_path)):
        pass
    connect = sqlite3.connect
    take = cli._take_inbox

    def take_during_lock(*args):
        with closing(connect(env.paths.ledger_path, timeout=0)) as writer, monkeypatch.context() as m:
            writer.execute("BEGIN EXCLUSIVE")
            m.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, timeout=0, **kw))
            return take(*args)

    with monkeypatch.context() as m:
        m.setattr(cli, "_take_inbox", take_during_lock)
        assert env.tick("14:41:00")["mam_inbox"]["pending"] == 1
    receipt = _result(env.results, env.reply.name)
    assert receipt["pending"][0]["kind"] == "retry"
    assert datetime.fromisoformat(receipt["received_at"]) == datetime.fromisoformat("2025-08-30T14:39:30+09:00")
    assert env.key not in _int_rows(env.paths)
    assert env.tick("14:44:00")["mam_inbox"]["accepted"] == 1
    assert _int_rows(env.paths)[env.key]["formal_probability"]


@pytest.mark.parametrize("change", ["busy", "removed", "rejected_replacement"])
def test_a_waiting_slot_is_revisited_when_the_inbox_file_changes(quiet_held_reply, monkeypatch, change):
    env = quiet_held_reply
    assert env.tick("14:41:00")["mam_inbox"]["pending"] == 1
    assert env.key not in _int_rows(env.paths)
    if change == "busy":
        read_stable = mam._read_stable
        monkeypatch.setattr(mam, "_read_stable", lambda f: None if f == env.reply else read_stable(f))
    elif change == "removed":
        env.reply.rename(env.reply.with_suffix(".moved"))
    else:
        _put(env.reply.parent, env.reply.name, dict(GOOD, schema="unknown"))

    assert env.tick("14:46:00")["saved"] == 0
    row = _int_rows(env.paths).get(env.key)
    assert row is not None
    assert "mam" not in row["inputs_used"] and not row["formal_probability"]


def test_a_reply_accepted_after_the_integration_cutoff_stays_out_of_it(quiet_held_reply):
    """2026-12-03 たかむね決定「5分前を統合の期限にする」：統合に入るのは受付期限の5分前の回までに受け付けた予想だけ。
    その後、受付期限（締切＋10分）までに受け付けた予想は、まむの予想として残るが、確定した統合は作り直さない（みに💚20261203-1 止める5）。"""
    env = quiet_held_reply
    assert env.tick("14:41:00")["mam_inbox"]["pending"] == 1
    assert env.key not in _int_rows(env.paths)
    env.tick("14:45:01")   # 統合の確定時刻（14:45）を過ぎてもまだ保留：まむ無しで確定する
    first = _int_rows(env.paths)[env.key]
    assert "mam" not in first["inputs_used"] and any("統合の確定時刻" in r for r in first["reasons"])
    env.locked = False
    late = env.tick("14:49:59")   # 受付期限の前なので、まむの予想としては受け付ける
    assert late["mam_inbox"]["accepted"] == 1
    reply, = _rows_of(env.paths, "text_ai")
    assert reply["received_at"]
    assert _int_rows(env.paths)[env.key] == first   # 確定した統合はそのまま（まむ入りに作り直さない）
