"""文章AI方式（まむ）とのやりとり。設計の3つ目の方式。

出す（export）：レース×時点ごとに、締切までに分かっていた情報だけの「入力の束」（JSON）を data/mam/outbox/ に書く。
  中身：レース条件、出走馬（取消を除く）、各馬の近4走・父・母の父・騎手・調教師、その時点の単勝・三連複オッズ（合格したときだけ）
  入れないもの：学習モデル・ルールの予想（独立させるため）、結果、締切後の情報
受け取る（import）：まむの予想（JSON。形は docs/requests/mam-format.md）を検証して、台帳に method="text_ai" で入れる
  - 返し先は data/mam/inbox/（outbox は入力の束の置き場なので、そこには置かない）。収集の見回りのたびに新しい中身だけ読む
  - 同じレース・時点で受け付け済みなら、同じ予想原本は「受け付け済み」、違う原本は断る（台帳は書き換えない）
  - 読んだ結果（受け付けた数・断った理由）は data/mam/inbox_results/<ファイル名> に書く。inbox のファイルは消さない・動かさない
  - 決めた形にない項目（例：trio_odds・win_prob）があれば、その予想は受け付けない（確率が黙って落ちるのを防ぐ）
  - 受付の期限は締切＋10分（official の正式の期限と同じ。取り込む時の時計で見る）。統合は締切までまむの予想を待つ
    （待ちは0分＝締切まで。2026-11-24 たかむね決定）。統合に入れるのは、締切までに inbox に置いた予想（ファイルの更新時刻）だけ
  - 材料待ち・台帳の一時的な失敗は断らずに保留し、次の見回りで同じ原本をやり直す（締切＋10分を過ぎたら断る）
  - 作成時刻（generated_at）が、その時点の締切より後なら受け付けない
  - 馬番は、その時点の出走馬（取消を除く）だけ
  - 三連複の確率があれば合計1に直して使う。無ければ順位から組を作るが、確率の裏づけが無いので配分は0円
  - 配分は学習モデルと同じ合格判定・同じ3配分。精算は wallet.run_live がまとめて行う
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path

from ..allocate import allocate
from ..ledger import Ledger, canonical, code_hash, sha
from .. import official
from .collector import DEADLINE_MIN, deadline, field_size_observation
from . import wallet
from .wallet import ALLOC_METHODS, _snapshots, live_tables

MAM_VERSION = "live-mam-v1"
SCHEMA_IN = "keiba-mam-input-v1"
SCHEMA_OUT = "keiba-mam-prediction-v1"


def _state(root: Path) -> dict:
    return json.loads((root / "state.json").read_text()) if (root / "state.json").exists() else {"races": {}}


def _packet_path(paths, rk: str, tp: str) -> Path:
    """まむに渡した入力の置き場所（export_packets が書くファイルと同じ名前）。"""
    return paths.data_dir / "mam" / "outbox" / f"{rk.replace('|', '_')}_{tp}.json"


def _rename_noreplace(src: Path, dst: Path) -> bool:
    """src を dst へ一度に移す。dst がもうあれば移さず False（上書きしない）。
    ハードリンクを作れない置き場のための道。OS がこの操作を持たなければ OSError（置かない）。"""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        fn = libc.renamex_np
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rc = fn(os.fsencode(src), os.fsencode(dst), 0x4)            # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        fn = libc.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rc = fn(-100, os.fsencode(src), -100, os.fsencode(dst), 1)  # AT_FDCWD・RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "上書きしない移動が使えない")
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err == errno.EEXIST:
        return False
    raise OSError(err, os.strerror(err))


def _write_complete(tmp: Path, text: str) -> None:
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)   # 権限は前の write_text と同じ（umask に従う）
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())


class _Stale(Exception):
    """置く直前に最新の状態で確かめ直したら、その入力はもう置けない。reason：late（締切を過ぎた）・changed（発走時刻や
    その時点のページが変わった。新しい状態で作り直す）・gone（レースや発走時刻が状態から消えた）。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _publish_once(paths, rk: str, tp: str, text: str, cutoff: datetime | None = None, clock=None, check=None) -> Path | None:
    """入力の束を、書き終えた形で一度だけ outbox に置く。同じ名前がもうあれば置かず None を返す。
    cutoff と clock（今の時刻を返す関数）を渡すと、正式な名前に置く直前に毎回時計を見直し、締切を過ぎていれば置かず None を返す。
    check（引数なしの関数）を渡すと、正式な名前に置く直前ごとに呼ぶ。置けないなら check が _Stale を上げ、置かずにそのまま上げる
    （見回りは最新の状態から締切とページを確かめ直す。別の見回りが発走時刻を変えても、古い締切の入力を置かない）。
    確かめ直しと置く操作のあいだは、リンク1回分だけ残る。
    書き出しが同時に2つ走っても（見回りと手動の mam export など）、先に置いた入力は入れ替わらない。
    まむが読んだ入力と、受付で確かめる入力（issued_roster）を同じものにするため。
    正式な名前に現れるのは、いつも書き終えた入力だけ（書く途中で止まっても、正式な名前には何も残らず、次の回に置き直せる）。
    1. ふつう：outbox の外（outbox-staging）で書き終えて、ハードリンクで置く
    2. 別のディスクなどでリンクできない：outbox の中の隠し名（.〜.part）で書き終えて、同じ場所でリンクで置く
    3. ハードリンクが使えない置き場：同じ隠し名から「上書きしない移動」で置く。それも使えなければ置かない（OSError）"""
    path = _packet_path(paths, rk, tp)
    stage = paths.data_dir / "mam" / "outbox-staging"   # 同じディスクの outbox の外
    stage.mkdir(parents=True, exist_ok=True)
    tag = f"{path.stem}.{os.getpid()}.{uuid.uuid4().hex}.part"
    tmp = stage / tag
    near = path.parent / f".{tag}"
    def late() -> bool:   # 置く直前の確かめ直し（見回りだけ。手の mam export は締切を問わない）
        if check is not None:
            check()   # 置けないなら _Stale を上げる（書きかけは finally で消す）
        return cutoff is not None and clock is not None and clock() >= cutoff

    try:
        _write_complete(tmp, text)
        if late():
            return None
        try:
            os.link(tmp, path)   # 同じ名前があれば失敗する（上書きしない）。置いた時には中身がそろっている
            return path
        except FileExistsError:
            return None
        except OSError:
            pass
        _write_complete(near, text)
        if late():
            return None
        try:
            os.link(near, path)
            return path
        except FileExistsError:
            return None
        except OSError:
            pass
        if late():
            return None
        return path if _rename_noreplace(near, path) else None
    finally:
        for f in (tmp, near):
            try:
                os.unlink(f)
            except FileNotFoundError:
                pass


def issued_roster(paths, rk: str, tp: str) -> list[int] | None:
    """そのレース・時点でまむに渡した入力（outbox。_publish_once が一度だけ置き、上書きしない）の出走馬。
    無い・読めない・別のレースのものは None（予想と出走馬を結び付けられない）。"""
    try:
        packet = json.loads(_packet_path(paths, rk, tp).read_text(encoding="utf-8"))
        if packet.get("race_key") != rk or packet.get("time_point") != tp:
            return None
        roster = [h["horse_number"] for h in packet["horses"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not roster or any(type(n) is not int for n in roster) or len(set(roster)) != len(roster):
        return None
    return sorted(roster)


def _fetched_before(fetched, dl: datetime) -> bool:
    try:
        return datetime.fromisoformat(fetched) <= dl
    except (TypeError, ValueError):   # 読めない時刻・タイムゾーンの無い時刻は、締切前と数えない
        return False


def _material(s, r: dict, tp: str):
    """そのレースの保存したページの記録 s（_snapshots の行）のうち、時点 tp の入力を作るのに読む行の番号（live_tables と同じ選び方）。
    読むのは、締切までに保存した最後の出馬表と、その時点（time_point が tp）の記録だけ。ほかの時点のページは読まない
    （締切を過ぎた24時間前のオッズのページが読めなくても、1時間前の入力は置ける）。
    入力を作れない（締切までの出馬表が無い・15分前で新しいオッズが無い）なら None。
    置けていない時点を数える unplaced と、その時点だけ読んで置く export_packets が、この同じ条件を使う。
    発走時刻・締切が分からなければ KeyError・TypeError・ValueError を上げる。"""
    dl = deadline(r["race_date"], r["post_time"], tp)
    if not len(s):
        return None
    before = s["fetched_at"].map(lambda x: _fetched_before(x, dl))
    cards = s[(s["kind"] == "card") & before]
    if not len(cards):
        return None
    at_tp = s[s["time_point"] == tp]
    if tp == "15m":   # 15分前は新しいオッズ（締切までの単勝・馬連のページ、または三連複のページ）が無ければ作らない
        win = at_tp["kind"].isin(["odds_win", "odds_first"]) & before[at_tp.index]
        if not (win | (at_tp["kind"] == "odds_trio")).any():
            return None
    return [cards.index[-1], *at_tp.index]


def _due_keys(paths, state: dict, snaps, now: datetime) -> set[tuple[str, str]]:
    """締切前なのに入力が置かれていない時点（レース×時点）を、状態と保存したページの記録だけから選ぶ（ページは読まない）。
    数えるのは export_packets が入力を作る時点と同じ条件（_material）。発走時刻・締切の分からない時点は数えない。
    snaps は呼ぶ時にまだ読んでいなければ None（締切の残るレースがあるときだけ読む）。"""
    root = paths.data_dir / "live"
    due = set()
    for rk, r in state.get("races", {}).items():
        if not r or not r.get("post_time"):
            continue
        open_tps = []
        for tp in ("24h", "1h", "15m"):
            try:
                dl = deadline(r["race_date"], r["post_time"], tp)
            except (KeyError, TypeError, ValueError):
                continue
            if now < dl and not _packet_path(paths, rk, tp).exists():
                open_tps.append(tp)
        if not open_tps:
            continue   # 締切を過ぎた・もう置いたレースは、ページの記録を見ない
        if snaps is None:
            snaps = _snapshots(root)
        s = snaps[snaps["race_key"] == rk] if len(snaps) else snaps
        due |= {(rk, tp) for tp in open_tps if _material(s, r, tp) is not None}
    return due


def unplaced(paths, now: datetime) -> set[tuple[str, str]]:
    """締切前なのに、まむへの入力がまだ置かれていない時点（レース×時点）。条件は _due_keys。
    取得済みの記録（state の taken）を書く前に止まっても、ページが保存されていれば数える。置き場を調べられないとき（OSError）はそのまま上げる。"""
    return _due_keys(paths, _state(paths.data_dir / "live"), None, now)


def _signature(snaps, rows) -> tuple:
    """その時点の入力に使うページの組（_material の行）を、索引の行番号ではなく中身（場所・ハッシュ）で表す。"""
    return tuple(sorted({(str(snaps.at[i, "path"]), str(snaps.at[i, "sha256"])) for i in rows}))   # 出馬表がその時点の記録にも入るので重ねない


def _make(root: Path, state: dict, snaps, rk: str, tp: str, held: dict | None = None):
    """(rk, tp) の入力を、その時点の入力に使うページ（_material）だけ読んで作る。live_tables もその時点だけ作る。
    作れなければ None（held に辞書を渡すと、ページが読めない・出馬表が使えない等の理由を入れる）。
    返す値：(レース, 締切, ページの組, 入力)。"""
    r = state.get("races", {}).get(rk)
    if not r:
        return None
    s = snaps[snaps["race_key"] == rk] if len(snaps) else snaps
    try:
        dl = deadline(r["race_date"], r["post_time"], tp)
        rows = _material(s, r, tp)
    except (KeyError, TypeError, ValueError):
        return None
    if rows is None:
        return None
    rows = sorted(set(rows))
    why = {}
    _, _, got = live_tables(root, dict(state, races={rk: r}), snaps.loc[rows], held=why, tps=(tp,))
    if (rk, tp) not in got:
        if held is not None:   # ページが読めない・出馬表が使えない・枠順の確定前など。見回りの結果に出す
            held[f"{rk}|{tp}"] = why.get(f"{rk}|{tp}") or why.get(rk) or "入力を作れない（枠順の確定前など）"
        return None
    return r, dl, _signature(snaps, rows), got[(rk, tp)]


def _recheck(root: Path, rk: str, tp: str, dl: datetime, sig: tuple, clock, expected_size: tuple):
    """置く直前の確かめ直し（_publish_once の check）。この順に見て、置けないなら _Stale を上げる（みに💚20261127-2 の案）：
    1. 最新の状態（state.json）：レースが消えた → gone、締切か締切までの頭数が作った時と違う → changed（本文から作り直す）
    2. 保存したページの記録（sig が None の手の mam export は見ない）：その時点のページが作った時と違う → changed
    3. 状態をもう一度読む：ページの記録を読む間に別の見回りが発走時刻を変えていたら changed
    4. 最後に時計（clock が None の手の mam export は見ない）：最新の締切を過ぎていたら late
    時計を最後にするので、時計を見た後に長い読み取りが入らない（見直しと置く操作のあいだは、リンク1回分だけ残る）。"""
    def check_state():
        r = _state(root).get("races", {}).get(rk)
        try:
            now_dl = deadline(r["race_date"], r["post_time"], tp)
        except (KeyError, TypeError, ValueError):
            raise _Stale("gone")
        if now_dl != dl or field_size_observation(r, dl) != expected_size:
            raise _Stale("changed")
        return r

    def check():
        r = check_state()
        if sig is not None:
            snaps = _snapshots(root)
            s = snaps[snaps["race_key"] == rk] if len(snaps) else snaps
            rows = _material(s, r, tp)
            if rows is None or _signature(snaps, rows) != sig:
                raise _Stale("changed")
            check_state()
        if clock is not None and clock() >= dl:
            raise _Stale("late")
    return check


def _packet_text(rk: str, tp: str, r: dict, dl: datetime, inp: dict) -> str:
    gate = inp["gate"]
    packet = {
        "schema": SCHEMA_IN, "race_key": rk, "time_point": tp,
        "deadline": dl.isoformat(timespec="minutes"),
        "race": {k: r.get(k) for k in ("race_date", "venue", "race_number", "post_time", "surface", "distance_m", "field_size", "race_name")}
        | ({"field_size": inp["field_size"]} if inp.get("field_size") is not None else {}),   # 名簿を照らした頭数（締切までに見えた値）
        "scratched_known": inp["scratched"],
        "horses": [{k: c.get(k) for k in ("horse_number", "waku", "horse_name", "sex", "age", "weight_carried",
                                          "jockey_name", "trainer_name", "sire", "dam", "damsire", "past_runs")}
                   for c in inp["card"]],
        "win_odds": inp["win"]["odds"] if inp["win"]["ok"] else None,
        "trio_odds": inp["trio"]["odds"] if gate.get("pass") else None,
        "odds_time": gate.get("odds_time") if gate.get("pass") else None,
        "source_snapshots": inp["snapshots"],
        "note": "締切までに分かっていた情報だけ。予想は締切までに返すこと（形は mam-format.md）",
    }
    return json.dumps(packet, ensure_ascii=False, indent=1)


REMAKE_LIMIT = 3   # 置く直前に変わっていたら作り直す回数の上限（変わり続けるときに止まらないように）


def export_packets(paths, now=None, only: set | None = None, held: dict | None = None) -> list[Path]:
    """まだ置いていない入力を置く。
    now を渡すと、締切を過ぎた時点は置かない（見回りはいつも渡す）。now に今の時刻を返す関数（Collector.now）を渡すと、
    正式な名前に置く直前ごとに、最新の状態（state.json・保存したページの記録）から締切とその時点のページを確かめ直す。
    締切を過ぎていれば置かず、発走時刻やページが変わっていれば新しい状態で作り直す（別の見回りが重なっても古い締切で置かない）。
    手で動かす mam export（now なし）は、締切は問わず、そのときあるページで置く。発走時刻が変わっていれば作り直す（入力の締切の欄を最新に合わせる）。
    only を渡すと、その時点（レース×時点）だけを、その時点の入力に使うページ（_material）だけ読んで置く。
    1つの時点のページが読めなくても、ほかの時点は置く。held に辞書を渡すと、入力を作れなかった時点と理由を入れる。
    手で動かす mam export は now を渡さない（締切を問わず置いて復旧できる）。"""
    if only is not None and not only:
        return []   # 置けていない時点が無い：ページも記録も読まない
    clock = now if callable(now) else (lambda: now) if now is not None else None
    root = paths.data_dir / "live"
    state = _state(root)
    snaps = _snapshots(root)
    if only is None:   # 手の mam export（と、置けていない時点を数えられなかった見回り）：全部を読む
        if clock is not None:
            # 見回り（置けていない時点を数えられなかった回）：ふだんと同じく、状態と記録だけから締切前で置けていない時点のキーを選び、
            # 本文・締切・ページの組は候補ごとに _make で同じ読み取りから作る（全時点は読まない。ほかの時点のページが読めなくても置ける。
            # ほかの候補を作り直して記録を読み直しても、本文と照らすページの組が食い違わない。みに💚20261127-4・-6 の案）
            todo = [(rk, tp, None) for rk, tp in sorted(_due_keys(paths, state, snaps, clock()))]
        else:
            # 手の mam export：全部を読み、候補ごとに本文を作った時の状態（レース）と入力をひと組で持つ（ページの変化は見ない）
            _, _, inputs = live_tables(root, state, snaps)
            keys = sorted(k for k in inputs if k[1] != "result")
            todo = [(rk, tp, (state["races"][rk], inputs[(rk, tp)])) for rk, tp in keys]
    else:
        todo = [(rk, tp, None) for rk, tp in sorted(only)]
    out_dir = paths.data_dir / "mam" / "outbox"
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for rk, tp, built in todo:
        for _ in range(REMAKE_LIMIT):
            if built is None:
                made = _make(root, state, snaps, rk, tp, held)
                if made is None:
                    break
                r, dl, sig, inp = made
                if clock is None:
                    sig = None   # 手の mam export は、作り直した後もページの変化は見ない（はじめの入力と同じ扱い）
            else:   # 手の mam export だけ
                r, inp = built   # 本文を作った時のレース（読み直した後の状態ではない）
                dl = deadline(r["race_date"], r["post_time"], tp)
                sig = None   # ページの変化は見ない（そのときあるページで置く）
            if clock is not None and clock() >= dl:
                break   # 締切を過ぎた時点は置かない（まむが答えても受け付けない）
            if _packet_path(paths, rk, tp).exists() or not wallet.input_ready(rk, tp, inp, r, wallet.prediction_clock()):
                break   # もう置いた・その時点の取得を待つ（一度書いた入力は書き直さない）
            if inp.get("roster_issue"):
                break   # 出馬表の名簿が途中まで：欠けた名簿の入力は固定しない（名簿が戻れば、その時点で出す。PR #15）
            try:   # 置く直前に、発走時刻・締切までの頭数・保存したページを確かめ直す
                expected_size = field_size_observation(r, dl)
                placed = _publish_once(paths, rk, tp, _packet_text(rk, tp, r, dl, inp),
                                       check=_recheck(root, rk, tp, dl, sig, clock, expected_size))
            except _Stale as stale:
                if stale.reason != "changed":
                    break   # 締切を過ぎた・レースが消えた
                state, snaps, built = _state(root), _snapshots(root), None   # 新しい状態で本文から作り直す
                continue
            if placed is not None:   # None：同時に動いた別の書き出しが先に置いた
                written.append(placed)
            break
    return written


PROB_MAX = 1e6  # p は合計1でなくてよいが、足して桁あふれしない範囲（百分率や点数でも足りる）
ALLOWED_KEYS = {"schema", "race_key", "time_point", "generated_at", "author", "ranking", "trios", "confidence", "comment"}
CONFIDENCE = {"A", "B", "C", "D", "Z"}
INDEX_NAME = "inbox_state.json"  # 読んだ中身の控え。inbox_results/ の外に置く（結果のファイル名とぶつからないように）


class Rejected(Exception):
    pass


class Held(Exception):
    """その時点の材料（出馬表・オッズ・そろった名簿）がまだ無い。inbox では断らずに保留し、材料を取り直した後の見回りで
    同じ原本を検証し直す（受付の期限＝締切＋10分を過ぎたら断る。みに💚20261202-1 重大2）。手の取り込みでは今までどおり断る。"""


def _transient(exc) -> bool:
    """台帳の一時的な失敗（ほかの書き手のロックなど）。断りに確定せず、次の見回りでやり直す（みに💚20261202-8 要修正1）。"""
    return isinstance(exc, sqlite3.OperationalError) and any(w in str(exc).lower() for w in ("locked", "busy"))


def _ledger_retry_reason(exc) -> str:
    return f"台帳が一時的に使えない（{type(exc).__name__}: {exc}）。次の見回りでやり直す"


def _horse(x, what) -> int:
    """馬番は整数だけ（mam-format.md 2章。文字列・真偽値・小数は断る）。"""
    if isinstance(x, bool) or not isinstance(x, int):
        raise Rejected(f"{what} は整数にする：{x!r}")
    return x


def _list(pred: dict, key: str) -> list:
    """ranking・trios：書かなければ空。書くなら配列（null も断る。null の trios を「確率なし」と読んで先に受け付けると、
    後から正しい予想を出し直せない。みに💚20261121-4）。"""
    if key not in pred:
        return []
    if not isinstance(pred[key], list):
        raise Rejected(f"{key} は配列にする（null・文字列は使えない）：{pred[key]!r}")
    return pred[key]


def _check_acceptance_time(limit: datetime, pending_kind: str | None):
    if wallet.prediction_clock() <= limit:
        return
    expiry = f"受付の期限（締切＋{official.GRACE_MINUTES}分）を過ぎた"
    if pending_kind == "held":
        raise Rejected(f"その時点の材料がそろわないまま、{expiry}")
    if pending_kind == "retry":
        raise Rejected(f"台帳のやり直しを待つ間に、{expiry}")
    raise Rejected(f"{expiry}時刻に取り込んだ")


def _validate(pred, state: dict, inputs: dict, pending_kind: str | None = None) -> tuple[dict, list]:
    if not isinstance(pred, dict):
        raise Rejected("予想が JSON のオブジェクトでない")
    if pred.get("schema") == SCHEMA_IN:
        raise Rejected("これは入力の束（outbox 用）。予想は keiba-mam-prediction-v1 の形で返す")
    if pred.get("schema") != SCHEMA_OUT:
        raise Rejected(f"schema が {SCHEMA_OUT} でない")
    extra = sorted(set(pred) - ALLOWED_KEYS)
    if extra:
        raise Rejected(f"決めた形にない項目がある：{', '.join(extra)}（使える項目は mam-format.md の2章）")
    rk, tp = pred.get("race_key"), pred.get("time_point")
    if not isinstance(rk, str) or not isinstance(tp, str) or rk not in state["races"] or tp not in DEADLINE_MIN:
        raise Rejected(f"知らないレースか時点：{rk!r} {tp!r}")
    r = state["races"][rk]
    if not isinstance(pred.get("generated_at"), str):
        raise Rejected("generated_at（タイムゾーン付きの文字列）が無い")
    try:
        gen = datetime.fromisoformat(pred["generated_at"])
    except ValueError:
        raise Rejected(f"generated_at が読めない：{pred['generated_at']!r}")
    if gen.tzinfo is None:
        raise Rejected("generated_at にタイムゾーンが無い")
    limit = official.save_limit(rk, tp, r.get("post_time"))
    if limit is None:
        raise Held("発走時刻が分からず、その時点の材料を確かめられない")
    _check_acceptance_time(limit, pending_kind)
    dl = deadline(r["race_date"], r["post_time"], tp)
    if gen > dl:
        raise Rejected(f"締切後の予想（締切 {dl:%H:%M}・作成 {gen.astimezone(dl.tzinfo):%H:%M}）")
    inp = inputs.get((rk, tp))
    if inp and inp.get("roster_changed"):
        raise Held("締切までに一覧の頭数が変わり、そろった名簿を取り直していない")
    if inp and inp.get("roster_issue"):
        raise Held(f"その時点の名簿がそろっていない：{inp['roster_issue']}")
    if not inp or not inp["captured"]:
        raise Held("その時点の材料（出馬表・オッズ）がそろっていない")
    for k in ("author", "comment"):
        if pred.get(k) is not None and not isinstance(pred[k], str):
            raise Rejected(f"{k} は文字列にする")
    conf = pred.get("confidence", "Z")
    if conf not in CONFIDENCE:
        raise Rejected(f"confidence は A/B/C/D/Z のどれか：{conf!r}")
    nums = {int(c["horse_number"]) for c in inp["card"]}
    ranking = [_horse(x, "ranking の馬番") for x in _list(pred, "ranking")]
    if len(set(ranking)) != len(ranking) or not set(ranking) <= nums:
        raise Rejected("ranking の馬番が出走馬と合わない・重複")
    trios, seen = [], set()
    for t in _list(pred, "trios"):
        if not isinstance(t, dict) or set(t) - {"combo", "p"} or not isinstance(t.get("combo"), str):
            raise Rejected("trios の各要素は {\"combo\": \"1-2-3\", \"p\": 0.1} の形にする")
        parts = t["combo"].split("-")
        if len(parts) != 3 or not all(x.isascii() and x.isdigit() for x in parts):
            raise Rejected(f"三連複の組は「馬番-馬番-馬番」の3頭：{t['combo']!r}")
        combo = sorted(int(x) for x in parts)
        if len(set(combo)) != 3 or not set(combo) <= nums:
            raise Rejected(f"三連複の組が出走馬と合わない：{t['combo']}")
        key = "-".join(map(str, combo))
        if key in seen:
            raise Rejected(f"同じ組が2回ある：{key}")
        seen.add(key)
        p = t.get("p")
        # p は必ず数で書く（null・書かないも断る。null を「確率なし」と読んで順位だけの予想として先に受け付けると、
        # 後から確率つきの予想を出し直せない。みに💚20261202-8 要修正5）。
        # 非数・無限大・負・合計0や桁あふれは、統合の計算が止まって、ほかのレースの予想も道連れになる
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0 <= p <= PROB_MAX:
            raise Rejected(f"p は0以上・{PROB_MAX:,.0f}以下の数（合計1でなくてよい。null・文字列は不可）：{t['combo']} {p!r}")
        trios.append((key, float(p)))
    if trios and not sum(p for _, p in trios) > 0:
        raise Rejected("trios の p の合計が0")
    if not ranking and not trios:
        raise Rejected("ranking か trios のどちらかが要る")
    return {"race": r, "nums": nums, "ranking": ranking, "trios": trios, "gen": gen, "save_limit": limit}, sorted(nums)


def _payload(paths, pred: dict, v: dict, nums: list, inputs: dict, received: str) -> dict:
    rk, tp = pred["race_key"], pred["time_point"]
    probs = {c: p for c, p in v["trios"] if p is not None}
    calibrated = bool(probs)
    if probs:
        total = sum(probs.values())
        probs = {c: p / total for c, p in probs.items()}
        ranked = sorted(probs, key=probs.get, reverse=True)
    else:
        order = v["ranking"] + [n for n in nums if n not in v["ranking"]]
        pos = {n: i for i, n in enumerate(order)}
        ranked = sorted(("-".join(map(str, c)) for c in combinations(sorted(nums), 3)),
                        key=lambda c: sum(pos[int(x)] for x in c.split("-")))
    gate = inputs[(rk, tp)]["gate"]
    odds = inputs[(rk, tp)]["trio"]["odds"] if gate.get("pass") else None
    issued = issued_roster(paths, rk, tp)
    return {
        "race_date": v["race"]["race_date"], "method_kind": "text_ai", "uses_post_race_odds": False,
        "horses": [{"n": n, "rank": (v["ranking"].index(n) + 1) if n in v["ranking"] else None} for n in nums],
        "trios": [{"combo": c, "p": round(probs[c], 6) if c in probs else None} for c in ranked[:20]],
        "trios_all": {c: round(p, 7) for c, p in probs.items()},
        # 全組そろいは、予想を作った時にまむが見ていた出走馬（渡した入力）で見る。渡した入力が分からなければ受付の時点の出走馬
        "complete": bool(probs) and set(probs) == {"-".join(map(str, c)) for c in combinations(issued or sorted(nums), 3)},
        # 統合で正式にするかは、これと統合の時の出走馬で決める
        "issued_horses": issued,
        "confidence": pred.get("confidence", "Z"),
        "allocation": {a: (lambda x: {"status": x.status if gate.get("pass") else "not_allocated_gate", "stakes": x.stakes,
                                      "total": x.total})(allocate(probs, odds, a, calibrated=calibrated)) for a in ALLOC_METHODS},
        "odds_gate": gate, "notes": [pred.get("comment") or ""][:1], "generated_at": pred["generated_at"],
        "period": "live", "submitted_by": pred.get("author") or "mam",
        # 届いた時刻。inbox と手の取り込みのどちらも、置いた時刻を取り込む時刻で切る。
        # 統合に入れるのは、これが締切までの予想だけ（みに💚20261202-1・-8 重大1）
        "received_at": received,
    }


def _accepted_hash(led: Ledger, rk, tp) -> str | None:
    """同じレース・時点で受け付け済みのまむの予想の、予想原本の指紋（受け付けた時の sha(canonical(予想))[:16]）。無ければ None。"""
    row = led.conn.execute("SELECT input_hash FROM predictions WHERE race_key=? AND time_point=? AND method='text_ai' AND version=?",
                           (rk, tp, MAM_VERSION)).fetchone()
    return row[0] if row else None


REPLACED = "同じレース・時点の予想を受け付け済み（台帳は書き換えないので、先の予想が残る）"


def _rollback(led: Ledger):
    try:
        led.conn.rollback()
    except sqlite3.Error:
        pass


def _import_data(paths, data, ctx, received: datetime | None = None, redo: dict | None = None, hold: bool = True) -> dict:
    """1件ずつ検証・記録する。1件の失敗（型の違いなど）で、ほかの予想を止めない。
    受け付け済みのレース・時点は、予想原本の指紋で見分ける（みに💚20261121-4）：同じ原本なら「受け付け済み」（読み直し・結果の
    書き込みのやり直し。今の出走馬・オッズ・時計では判定し直さないので、締切後に増えたページで断りに変わらない）、
    違う原本なら差し替えとして断る（確率を合計1に直すと同じになる別の中身も、原本が違うので断る）。
    指紋の確かめ直しと台帳への追加は、同じ書き込みの中で行う（手の取り込みと見回りが重なっても、受け付けるのは片方だけ。
    みに💚20261202-1 要修正5・-8 要修正4）。
    返す pending：材料待ち（held）と台帳の一時的な失敗（retry）。断りに確定せず、次の見回りで同じ原本をやり直す。
    received：届いた時刻（統合に入れるかを決める。省くと今の時計）。redo：やり直す予想の番号→前の種類（held/retry）。
    hold=False（手の取り込み）：材料待ちは今までどおり断る。"""
    state, inputs = ctx
    preds = data if isinstance(data, list) else [data]
    when = (received or wallet.prediction_clock()).isoformat()
    try:
        led = Ledger(paths.ledger_path)
    except sqlite3.OperationalError as exc:
        if not _transient(exc):
            raise
        led = None
        open_retry_reason = _ledger_retry_reason(exc)
    ok, already, rejected, pending = 0, 0, [], []
    try:
        for i, pred in enumerate(preds):
            if redo is not None and i not in redo:
                continue   # 前の見回りで決着した予想（受け付けた・断った）は、そのまま
            ident = {"race_key": pred.get("race_key") if isinstance(pred, dict) else None,
                     "time_point": pred.get("time_point") if isinstance(pred, dict) else None}
            if led is None:
                pending.append({"item": i, **ident, "kind": "retry", "reason": open_retry_reason})
                continue
            try:
                rk, tp = ident["race_key"], ident["time_point"]
                mine = sha(canonical(pred))[:16]
                prev = _accepted_hash(led, rk, tp) if isinstance(rk, str) and isinstance(tp, str) else None
                if prev is not None and prev == mine:
                    already += 1
                    continue
                # 差し替えも、形や締切の違いがあればその理由で断る
                pending_kind = redo.get(i) if redo is not None else None
                v, nums = _validate(pred, state, inputs, pending_kind)
                if prev is not None:
                    raise Rejected(REPLACED)
                payload = _payload(paths, pred, v, nums, inputs, when)
                code = code_hash()
                led.conn.execute("BEGIN IMMEDIATE")   # ここから台帳への追加まで、ほかの書き手を待たせる
                prev = _accepted_hash(led, rk, tp)
                if prev is None:
                    _check_acceptance_time(v["save_limit"], pending_kind)
                    led.add_prediction(rk, tp, "text_ai", MAM_VERSION, payload, mine, "mam", code)
                    led.commit()
                    ok += 1
                else:   # 確かめた後に、ほかの取り込みが先に受け付けた
                    _rollback(led)
                    if prev != mine:
                        raise Rejected(REPLACED)
                    already += 1
            except Rejected as exc:
                _rollback(led)
                rejected.append({**ident, "reason": str(exc)})
            except Held as exc:
                if not hold:
                    rejected.append({**ident, "reason": str(exc)})
                else:
                    pending.append({"item": i, **ident, "kind": "held",
                                    "reason": f"{exc}（材料を取り直した後の見回りで、同じ予想を検証し直す。締切＋10分を過ぎたら断る）"})
            except Exception as exc:
                _rollback(led)
                if _transient(exc):
                    pending.append({"item": i, **ident, "kind": "retry", "reason": _ledger_retry_reason(exc)})
                else:   # 想定外でも、その1件だけ断って続ける
                    rejected.append({**ident, "reason": f"検証できなかった（{type(exc).__name__}）"})
    finally:
        if led is not None:
            led.close()
    return {"accepted": ok, "already_accepted": already, "rejected": rejected, **({"pending": pending} if pending else {})}


def _load(root: Path):
    state = _state(root)
    _, _, inputs = live_tables(root, state, _snapshots(root))
    return state, inputs


def import_predictions(paths, file: Path, _ctx=None) -> dict:
    """ファイルを1つ取り込む（手で使う。見回りは import_inbox）。受付の期限は今の時計で見る（締切＋10分。official と同じ）。
    統合に入れるかは、置いた時刻（更新時刻とctimeの遅い方）が締切までかで見る（inbox と同じ）。
    材料待ちは断る（手の取り込みはやり直しの仕組みが無い）。台帳の一時的な失敗は pending に出る（もう一度実行する）。"""
    got = _read_stable(Path(file))
    if got is None:
        return {"accepted": 0, "already_accepted": 0, "rejected": [],
                "pending": [{"kind": "retry", "reason": "書き込み中のため、書き終わってから取り込む"}]}
    raw, placed_at = got
    data = json.loads(raw.decode("utf-8"))
    received = min(placed_at, wallet.prediction_clock())
    return _import_data(paths, data, _ctx or _load(paths.data_dir / "live"), received, hold=False)


def _placed_ns(st) -> int:
    """置いた時刻：更新時刻と変更の記録の時刻（ctime）の遅い方。ctime は改名・置き直し・時刻の書き換えで必ず今になり、
    あとから古くできない。締切前に書いたファイルを締切の後に inbox へ改名しても、締切後に置いたものとして扱う
    （みに💚20261202-13 の残り1。2026-12-02 たかむね決定「変更の記録も見る」）。"""
    return max(st.st_mtime_ns, st.st_ctime_ns)


def _read_stable(f: Path) -> tuple[bytes, datetime] | None:
    """1回開いて読んだバイト列と、その同じ版を置いた時刻。
    読む間に大きさ・更新時刻・ctimeが変わったら、次の見回りで読み直す。"""
    with f.open("rb") as fh:
        before = os.fstat(fh.fileno())
        raw = fh.read()
        after = os.fstat(fh.fileno())
    before_version = (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    after_version = (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    if before_version != after_version or len(raw) != after.st_size:
        return None
    seconds, nanoseconds = divmod(_placed_ns(after), 1_000_000_000)
    # 締切の1ナノ秒後も、締切より後として扱う。
    stamp = datetime.fromtimestamp(seconds, timezone.utc) + timedelta(microseconds=(nanoseconds + 999) // 1000)
    return raw, stamp.astimezone()


def _write_atomic(path: Path, text: str):
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _result(results: Path, name: str) -> dict | None:
    """前に書いた受付結果（読めない・形が違えば None）。"""
    try:
        rec = json.loads((results / name).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return rec if isinstance(rec, dict) and isinstance(rec.get("sha256"), str) and isinstance(rec.get("read_at"), str) else None


LIVE_NAME = "inbox_live_needed.json"   # 「予想・統合を動かす」印。控え・結果とは別のファイル（中身は使わない。あるかだけ見る）


def live_needed(paths) -> bool:
    """受け付けた・受け付け済みに戻した予想があり、見回りがまだ予想・統合を動かす印を保存していない（みに💚20261202-8 要修正2）。"""
    return (paths.data_dir / "mam" / LIVE_NAME).exists()


def _mark_live(mam: Path):
    if not (mam / LIVE_NAME).exists():
        _write_atomic(mam / LIVE_NAME, "{}\n")


def clear_live_needed(paths):
    """見回りが予想・統合を動かす印を保存した後に、印のファイルを消す（消す前に止まっても、もう一度動かすだけ）。"""
    (paths.data_dir / "mam" / LIVE_NAME).unlink(missing_ok=True)


def _received(prev: dict | None, placed_at: datetime, clock: datetime) -> datetime:
    """保留中の同じ原本は、最初の受付結果に残った到着時刻で扱う。"""
    if prev is not None:
        try:
            first = datetime.fromisoformat(prev.get("received_at"))
        except (TypeError, ValueError):
            pass
        else:
            if first.tzinfo is not None:
                return first
    return min(placed_at, clock)


def _remember_waiting(slots: dict, rec: dict | None):
    """レース・時点ごとに、保留中の予想が最初に届いた時刻を残す。"""
    if not rec or not isinstance(rec.get("pending"), list):
        return
    try:
        got = datetime.fromisoformat(str(rec.get("received_at")))
    except ValueError:
        return
    if got.tzinfo is None:
        return
    for item in rec["pending"]:
        if isinstance(item, dict):
            key = (item.get("race_key"), item.get("time_point"))
            if all(isinstance(k, str) for k in key):
                slots[key] = min(slots.get(key, got), got)


def waiting_slots(paths) -> dict:
    """この回に inbox を取り込んでいないときは、残っているファイルの受付結果から保留を読む。"""
    mam = paths.data_dir / "mam"
    out: dict = {}
    for f in (mam / "inbox").glob("*.json"):
        if not f.name.startswith(".") and f.is_file():
            _remember_waiting(out, _result(mam / "inbox_results", f.name))
    return out


def import_inbox(paths, flags: dict | None = None) -> dict:
    """data/mam/inbox/*.json のうち、まだ読んでいない中身（SHA-256）だけ取り込む。
    - 1回だけ読んだバイト列で、ハッシュ・解析・取り込みをする（読む間に書き換わったら、この回は読まない）
    - 1つのファイルの失敗（消えた・開けない・解析できない・結果を書けない）で、ほかのファイルを止めない（みに💚20261202-8 重大2）
    - 書きかけで読めないものは「読めない」と記録し、中身が変われば次の見回りで読み直す
    - 材料待ち・台帳の一時的な失敗の予想は、結果に pending として書き、次の見回りで同じ原本のその予想だけやり直す
    - 済んだかどうかは、結果のファイル（中身の SHA-256 つき）で見る。控え（data/mam/inbox_state.json）が別の中身を指していても、
      結果と inbox の中身が違えば読み直す（みに💚20261202-8 要修正3）。控えが壊れていたら、結果のファイルと台帳から作り直す
    - 受け付けた・受け付け済みに戻した予想があれば、印のファイル（data/mam/inbox_live_needed.json）を残す。見回りが予想・統合を動かす印を保存してから消す
      （受付の後で止まっても、次の見回りで統合が動く。みに💚20261202-1 要修正3・-8 要修正2）
    flags：見回りへ、予想・統合を動かす印（live_needed）と保留の到着時刻（waiting_slots）を渡す。
    受付結果を書けない回でも、同じ回の統合は保留を認識できる。"""
    mam = paths.data_dir / "mam"
    inbox, results, index_path = mam / "inbox", mam / "inbox_results", mam / INDEX_NAME
    waiting: dict = {}
    if flags is not None:
        flags["waiting_slots"] = waiting
    if not inbox.exists():
        return {"files": 0}
    try:
        index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
        if not isinstance(index, dict):
            raise ValueError
    except (OSError, ValueError, RecursionError):
        index = {}  # 作り直す。前に読んだ中身は結果のファイルから、受け付けた予想は台帳の指紋から戻る
    todo, busy, changed, live = [], 0, False, False
    for f in sorted(inbox.glob("*.json")):
        if f.name.startswith("."):
            continue
        try:
            if not f.is_file():
                continue
            got = _read_stable(f)
        except FileNotFoundError:
            continue   # 一覧の後に消えた・動いた
        except OSError:
            got = None   # 開けない（権限など）。次の見回りで読み直す
        if got is None:
            busy += 1
            if flags is not None:
                _remember_waiting(waiting, _result(results, f.name))
            continue
        raw, placed_at = got
        digest = hashlib.sha256(raw).hexdigest()
        rec = _result(results, f.name)
        ent = index.get(f.name) if isinstance(index.get(f.name), dict) else {}
        if rec is not None and rec["sha256"] == digest:
            pending = bool(rec.get("pending"))
            needs_index = (ent.get("sha256") != digest or ent.get("read_at") != rec["read_at"]
                           or bool(ent.get("pending")) != pending)
            if needs_index and (rec.get("accepted") or rec.get("already_accepted")):
                live = True
            if not pending:
                if needs_index:
                    index[f.name] = {"sha256": digest, "read_at": rec["read_at"]}   # 結果は書けて控えを書けなかった
                    changed = True
                continue
            todo.append((f, raw, digest, placed_at, rec))   # 材料待ち・一時的な失敗のやり直し
        elif ent.get("sha256") == digest and not ent.get("pending") and rec is None:
            continue   # 控えには済んだとあり、結果のファイルが無い・読めない：読み直さない（前の受付結果を今の状態で上書きしない）
        else:
            todo.append((f, raw, digest, placed_at, None))
    errors = []
    try:
        if live:
            _mark_live(mam)
        if changed:
            _write_atomic(index_path, json.dumps(index, ensure_ascii=False, indent=1))
    except OSError as exc:
        errors.append(f"{INDEX_NAME}: {exc!r}"[:300])
    if live and flags is not None:
        flags["live_needed"] = True
    if not todo:
        return {"files": 0, **({"busy": busy} if busy else {}), **({"errors": errors} if errors else {})}
    results.mkdir(parents=True, exist_ok=True)
    ctx = _load(paths.data_dir / "live")
    clock = wallet.prediction_clock()
    summary = {"files": len(todo), "accepted": 0, "already_accepted": 0, "rejected": 0, "unreadable": 0,
               **({"busy": busy} if busy else {})}
    for f, raw, digest, placed_at, prev in todo:
        received = _received(prev, placed_at, clock)
        rec = prev
        try:
            try:
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError) as exc:   # 壊れた JSON・UTF-8 でない・桁の多すぎる整数・深すぎる入れ子
                out = {"accepted": 0, "already_accepted": 0, "rejected": [],
                       "unreadable": f"JSON として読めない：{type(exc).__name__}: {str(exc)[:200]}"}
                summary["unreadable"] += 1
            else:
                redo = {x["item"]: x.get("kind") for x in prev["pending"]} if prev else None
                out = _import_data(paths, data, ctx, received, redo=redo)
                if prev:   # 前の見回りで決着した予想の結果は残し、やり直した分だけ足す
                    out = {"accepted": prev.get("accepted", 0) + out["accepted"],
                           "already_accepted": prev.get("already_accepted", 0) + out["already_accepted"],
                           "rejected": (prev.get("rejected") or []) + out["rejected"],
                           **({"pending": out["pending"]} if out.get("pending") else {})}
            if prev and not out.get("pending"):
                live = True   # 保留が決着した（受け付けた・断った）：保留のあいだ待っていた統合を動かす
            new_ok = out["accepted"] - (prev.get("accepted", 0) if prev else 0)
            new_already = out["already_accepted"] - (prev.get("already_accepted", 0) if prev else 0)
            summary["accepted"] += new_ok
            summary["already_accepted"] += new_already
            summary["rejected"] += len(out["rejected"]) - (len(prev.get("rejected") or []) if prev else 0)
            if out.get("pending"):
                summary["pending"] = summary.get("pending", 0) + len(out["pending"])
                if flags is not None:
                    flags["live_needed"] = True
            if new_ok or new_already:
                live = True
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            rec = {"file": f.name, "sha256": digest, "received_at": received.isoformat(), "read_at": now, **out}
            if live:
                _mark_live(mam)   # 結果と控えのどちらよりも先に、台帳に追加した予想の印を残す
            _write_atomic(results / f.name, json.dumps(rec, ensure_ascii=False, indent=1))
            index[f.name] = {"sha256": digest, "read_at": now, **({"pending": True} if out.get("pending") else {})}
            _write_atomic(index_path, json.dumps(index, ensure_ascii=False, indent=1))
        except Exception as exc:   # このファイルだけの失敗。ほかのファイルは続ける（次の見回りで、このファイルを読み直す）
            if _transient(exc):
                summary["pending"] = summary.get("pending", 0) + 1
            else:
                errors.append(f"{f.name}: {exc!r}"[:300])
        finally:
            if flags is not None:
                _remember_waiting(waiting, rec)
    if live:   # 結果を書けなかったファイルでも、受け付けた予想があれば印を残す
        try:
            _mark_live(mam)
        except OSError as exc:
            errors.append(f"{LIVE_NAME}: {exc!r}"[:300])
    if errors:
        summary["errors"] = errors
    if flags is not None and live:
        flags["live_needed"] = True
    return summary
