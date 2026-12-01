"""💚20261129-2。既存の振り返りが読む目録の一時欠落を、通常の入口から確認する。"""
import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from keiba import cli, review
from keiba.live.collector import Collector
from tests.test_capture_window_shift import LIST, T
from tests.test_entry_point_20261128_r5 import MONTH, _review_files, _saved, _settled_month


def test_new_capture_does_not_hide_missing_index_rows_from_monthly_review(tmp_path):
    paths, root, tick, saved = _settled_month(tmp_path, "masked")
    out = paths.data_dir / "review"
    files = _review_files(paths) | {review.RESULTS_FILE: (out / review.RESULTS_FILE).read_bytes()}
    index = root / "snapshots.jsonl"
    rows = index.read_text(encoding="utf-8").splitlines(keepends=True)
    keep = [row for row in rows if json.loads(row).get("time_point") != "1h"]
    assert len(rows) - len(keep) == 4
    index.write_text("".join(keep), encoding="utf-8")

    # 別レースの取得は新しい4行。同じ月の目録の行数は戻るが、元の出馬表・オッズの4行は見えない。
    now = T("14:25") + timedelta(days=8)
    day = now.date().isoformat()
    col = Collector(root, now=lambda: now)
    col.state["races"][f"{day}|京都|11"] = {
        "race_date": day, "venue": "京都", "race_number": 11, "post_time": "15:40",
        "field_size": 8, "surface": "芝", "distance_m": 1600, "list_cname": LIST,
        "known_at": now.isoformat(),
    }
    col.state["refreshed_at"] = now.isoformat()
    col._write_state()
    class FrozenDate(date):
        @classmethod
        def today(cls):
            return now.date()

    with patch.object(Collector, "refresh"), patch("datetime.date", FrozenDate):
        report = tick(at=now)
        assert report["saved"] == 4
        after = index.read_text(encoding="utf-8").splitlines(keepends=True)
        assert len(after) == len(rows)
        assert review.shrunk(json.loads(files[review.MARKS_FILE])[MONTH], review.month_marks(paths)[MONTH]) == []
        state = Collector(root).state
        assert any("収集目録の行" in err for err in state["live_failures"]), report
        assert MONTH in state["review_months"]
        assert _review_files(paths) | {review.RESULTS_FILE: (out / review.RESULTS_FILE).read_bytes()} == files

        index.write_text("".join(rows + after[len(keep):]), encoding="utf-8")
        resumed = tick(at=now + timedelta(minutes=1))
    assert resumed["saved"] == 0 and not resumed.get("review_error"), resumed
    got = _saved(paths)
    assert got["races_with_result"] == saved["races_with_result"] == 1
    assert got["odds_gate"][0]["checked"] == 2 and got["odds_gate"][0]["passed"] == 2
    assert MONTH not in review.stale_months(paths)


@pytest.mark.parametrize("legacy", [False, True])
def test_range_review_keeps_previous_output_when_index_is_unavailable(tmp_path, legacy):
    paths, root, _, _ = _settled_month(tmp_path, "range")
    out = paths.data_dir / "review"
    args = SimpleNamespace(month=None, start=f"{MONTH}-01", end=f"{MONTH}-30")
    exported = [out / f"{args.start}_{args.end}.{ext}" for ext in ("json", "html")]
    cli.cmd_review(paths, args)
    sources = out / review.RESULTS_FILE
    current = sources.read_bytes()
    if legacy:
        metadata = json.loads(current)
        name = f"{args.start}_{args.end}"
        metadata.pop(name)
        metadata["_sources"].pop(name)
        sources.write_text(json.dumps(metadata), encoding="utf-8")
    keep = {path: path.read_bytes() for path in [*exported, sources]}
    assert json.loads(exported[0].read_text(encoding="utf-8"))["races_with_result"] == 1
    index = root / "snapshots.jsonl"
    offline = index.with_suffix(".offline")
    index.rename(offline)
    try:
        with pytest.raises(review.ReviewUnreadable):
            cli.cmd_review(paths, args)
        assert {path: path.read_bytes() for path in keep} == keep
    finally:
        offline.rename(index)
    cli.cmd_review(paths, args)
    assert {path: path.read_bytes() for path in exported} == {path: keep[path] for path in exported}
    assert sources.read_bytes() == current


def test_review_uses_one_catalog_read_for_formal_selection_and_aggregation(tmp_path, monkeypatch):
    paths, root, _, saved = _settled_month(tmp_path, "read-once")
    index = root / "snapshots.jsonl"
    actual = Path.read_text
    reads = 0

    def read(path, *args, **kwargs):
        nonlocal reads
        if path == index:
            reads += 1
            if reads > 1:
                raise FileNotFoundError("この読取りの間だけ目録に触れない")
        return actual(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    cli.cmd_review(paths, SimpleNamespace(month=MONTH, start=None, end=None))
    assert reads == 1
    assert _saved(paths) == saved


def test_review_keeps_output_when_previous_input_record_is_missing(tmp_path):
    paths, _, _, saved = _settled_month(tmp_path, "missing-input-record")
    out = paths.data_dir / "review"
    metadata = out / review.RESULTS_FILE
    keep = _review_files(paths)
    offline = metadata.with_suffix(".offline")
    metadata.rename(offline)
    try:
        with pytest.raises(review.ReviewUnreadable, match="入力の記録が見えない"):
            cli.cmd_review(paths, SimpleNamespace(month=MONTH, start=None, end=None))
        assert _review_files(paths) == keep
    finally:
        offline.rename(metadata)
    cli.cmd_review(paths, SimpleNamespace(month=MONTH, start=None, end=None))
    assert _saved(paths) == saved
