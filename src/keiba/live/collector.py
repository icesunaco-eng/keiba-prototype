"""これからのレースの情報を、時刻つきで集める（5分ごとに tick を1回呼ぶ想定）。

1回の tick でやること：
  1. 30分に1回、JRAの出馬表の一覧から開催とレース（発走時刻・出馬表とオッズのリンク）を更新する
  2. 各レースについて、予想の時点の窓に入っていて、まだ取っていなければ取る
       24h ：締切は発走の24時間前。その15分前から締切まで   出馬表・単勝・三連複（未発売なら「オッズ未発表」と記録）
       1h  ：締切は発走の60分前。その15分前から締切まで     出馬表（馬体重入り）・単勝・三連複
       15m ：締切は発走の15分前。その15分前から締切まで     出馬表（取消の確認）・単勝・三連複
       result：発走の30分後〜6時間後     レース結果（払戻）
  3. 取ったページはそのまま保存し、snapshots.jsonl に「いつ・何を・どこに・ハッシュ」を1行足す

ページの中身の読取（オッズの表など）は保存とは別に行う。読み方を直しても、保存したページから読み直せる。
"""
from __future__ import annotations

import hashlib
import json
import uuid
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lxml import html as lxml_html

from . import jra

JST = timezone(timedelta(hours=9))
# 時点ごとの締切（発走の何分前か）。その時点の予想には、締切までに取ったページだけを使う（あいすとの取り決め）
DEADLINE_MIN = {"24h": 24 * 60, "1h": 60, "15m": 15}
CAPTURE_LEAD_MIN = 15  # 締切の15分前から締切までの間に取る（5分ごとの実行で3回の機会）
WINDOWS = {  # 発走からの相対（分）：[開始, 終了)
    **{tp: (-d - CAPTURE_LEAD_MIN, -d) for tp, d in DEADLINE_MIN.items()},
    "result": (30, 6 * 60),
}


def deadline(race_date: str, post_time: str, tp: str) -> datetime:
    post = datetime.fromisoformat(f"{race_date}T{post_time}:00+09:00")
    return post - timedelta(minutes=DEADLINE_MIN[tp])


REFRESH_MINUTES = 30


def empty_weekend(races: dict, now: datetime) -> str | None:
    """金曜0時〜日曜17時に、その週末（土・日）のレースが予定表に1つも無ければ知らせの文を返す。

    2026-12-12・13 は、一覧の読取が日付を取れず、エラー無しのまま週末のレースが0件だった。読み方がまた
    変わっても黙って週末を落とさないための見張り。開催の無い週（年末年始など）にも出るので、警告として扱う。"""
    now = now.astimezone(JST)
    wd = now.weekday()   # 月=0 … 金=4・土=5・日=6
    if wd < 4 or (wd == 6 and now.hour >= 17):
        return None
    sat = now.date() + timedelta(days=5 - wd)
    days = {sat.isoformat(), (sat + timedelta(days=1)).isoformat()}
    if any(r.get("race_date") in days for r in races.values()):
        return None
    return (f"今週末（{sat:%m/%d}・{sat + timedelta(days=1):%m/%d}）のレースが予定表に1つも無い"
            "（開催の無い週ならこのままでいい。開催があるなら一覧の読取を確かめて）")


ARCHIVE_FILE = "races_archive.jsonl"   # 予定表から外したレースの記録（追記だけ）
KEEP_FIELDS = ("post_time", "field_size", "race_name", "surface", "distance_m")   # 一覧の再取得で欠けても前の値を残す欄
ARCHIVE_FIELDS = ("race_date", "venue", "race_number", "race_name", "post_time", "field_size", "field_size_history",
                  "surface", "distance_m")
POST_FILE = "post_times.jsonl"   # 発走時刻がいつ分かった・変わったか（追記だけ）。締切はこの記録で決める
CANCEL_FILE = "cancellations.jsonl"   # JRAが発表したレースの取りやめ（追記だけ）
LIVE_RETRY_MINUTES = 30   # 同じ精算の失敗が続くときに、やり直す間隔
NOTICE_MINUTES = 30   # 取りやめのお知らせ（ニュースの月別一覧）を見に行く間隔
ODDS_TABS = {"win": ("単勝",), "trio": ("3連複", "３連複")}


def field_size_observation(race: dict, cutoff: datetime) -> tuple[datetime | None, int | None]:
    """締切までに確認した最後の一覧頭数。古い状態に観測の記録がなければ時刻は補わない。"""
    for stamp, size in reversed(race.get("field_size_history") or []):
        observed = datetime.fromisoformat(stamp)
        if observed <= cutoff:
            return observed, size
    return None, None


def _remember_field_size(race: dict, history, size, now: datetime):
    history = history or []
    if size and (not history or size != history[-1][1]):
        history = [*history, [now.isoformat(timespec="seconds"), size]]
    if history:
        race["field_size_history"] = history


def _ends_without_newline(path: Path) -> bool:
    """ファイルの最後が改行で終わっていないか（前回の追記が途中で止まったか）。OS の読取で最後の1バイトだけ見る。"""
    try:
        size = os.stat(path).st_size
    except FileNotFoundError:
        return False
    if size == 0:
        return False
    fd = os.open(path, os.O_RDONLY)
    try:
        os.lseek(fd, -1, os.SEEK_END)
        return os.read(fd, 1) != b"\n"
    finally:
        os.close(fd)


def write_atomic(path: Path, text: str):
    """一時ファイル（プロセスごとに別の名前）に書き終えてから置き換える。読む側（確認アプリ）が書く途中の半端な中身を読まない。"""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def append_lines(path: Path, lines: list[str]):
    """1行ずつの記録ファイル（JSON Lines）に追記する。前回の追記が途中で止まって最後が改行で終わっていなければ、
    先に改行を足してその行を閉じる（新しい行がくっつかないように。途中の行は読む側で飛ばす）。"""
    text = ("\n" if _ends_without_newline(path) else "") + "".join(x + "\n" for x in lines)
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        try:
            os.fsync(f.fileno())
        except (AttributeError, OSError, ValueError):
            pass


def read_jsonl(path: Path) -> tuple[list[dict], int]:
    """JSON Lines を読む。（読めた行, 読めなかった行の数）。途中で止まった行などは飛ばす。"""
    rows, bad = [], 0
    if not path.exists():
        return rows, bad
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            x = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(x, dict):
            rows.append(x)
        else:
            bad += 1
    return rows, bad


def result_issue(page: str, field_size) -> str | None:
    """結果のページがまだそろっていない理由（精算と同じ判定。払戻の欠けも含む）。そろっていれば None。"""
    from ..settle import result_snapshot_problem
    try:
        parsed = jra.parse_result(page)
    except Exception as exc:
        return f"結果のページを読めない：{exc!r}"
    return result_snapshot_problem(parsed, field_size)


def load_cancellations(path: Path) -> list[dict]:
    """取りやめの記録（cancellations.jsonl）。形のおかしい行は使わない。"""
    out = []
    for x in read_jsonl(path)[0]:
        if (isinstance(x.get("race_date"), str) and isinstance(x.get("venue"), str)
                and isinstance(x.get("from_race"), int) and not isinstance(x.get("from_race"), bool)
                and (x.get("to_race") is None or (isinstance(x["to_race"], int) and not isinstance(x["to_race"], bool)))):
            out.append(x)
    return out


def cancel_notice(rk: str, cancels: list[dict]) -> dict | None:
    """このレースを取りやめると発表したお知らせ（無ければ None）。rk は「日付|場|番号」。"""
    parts = rk.split("|")
    if len(parts) != 3 or not parts[2].isdigit():
        return None
    d, venue, num = parts[0], parts[1], int(parts[2])
    for c in cancels:
        if c["race_date"] == d and c["venue"] == venue and c["from_race"] <= num and (c["to_race"] is None or num <= c["to_race"]):
            return c
    return None


def race_post(rk: str, race: dict | None) -> datetime | None:
    """発走の日時。分からなければ None。"""
    try:
        return datetime.fromisoformat(f"{rk[:10]}T{(race or {})['post_time']}:00+09:00")
    except (KeyError, ValueError):
        return None


def race_started(rk: str, race: dict | None, now: datetime) -> bool:
    """発走時刻を過ぎたか（時刻が分からなければ、その日が終わったか）。仮想財布の返還は、ここから書く
    （精算は書き直せないので、15分前の最後の配分が決まる前には書かない）。"""
    post = race_post(rk, race)
    return now >= post if post else now.date().isoformat() > rk[:10]


def cancelled_result(rk: str, cancels: list[dict], parsed: dict | None, race: dict | None = None,
                     now: datetime | None = None) -> dict | None:
    """取りやめとして全額返還にしてよいなら、そのお知らせ。条件：
    1. JRAのお知らせがこのレースの取りやめを発表している
    2. 結果のページが無いか、最後まで届いたページに結果の行が1つも無い（行があれば、本当の結果を使う）
    3. 発走時刻を過ぎている
    4. お知らせの形で分ける：
       - はっきり言えるお知らせ＝「第8レース以降」のように番号から後を全部やめるもの、または発走前に見つけた「開催を中止」。
         後ろを全部やめるときは別の競走を組まないので、これだけで返還にする
       - それ以外（1つのレースだけの取りやめ・発走のあとに見つけた「開催を中止」）は、お知らせだけでは決めない。
         同じ番号の枠に別の競走を組み直すことがあり（例：2026-08-15 中京2R。2歳未勝利を取りやめ、同じ第2競走で
         3歳未勝利を実施した）、「開催を中止」は途中のレースの後にも出るため。
         結果の窓（発走の6時間後）が過ぎても、このレースの結果のページ（見出しの日付・場・番号が一致）が空のときだけ返還にする"""
    notice = cancel_notice(rk, cancels)
    if not notice:
        return None
    if parsed is not None and (parsed.get("page_incomplete") or parsed.get("rows")):
        return None
    now = now or datetime.now(JST)
    post = race_post(rk, race)
    if not race_started(rk, race, now):
        return None
    if clear_notice(notice, post):
        return notice
    closed = post is not None and now >= post + timedelta(minutes=WINDOWS["result"][1])
    return notice if closed and empty_page_of(rk, parsed) else None


def clear_notice(notice: dict, post: datetime | None) -> bool:
    """番号から後を全部取りやめる、はっきりしたお知らせか（1つのレースだけ・発走後に見つけた「開催を中止」は違う）。"""
    if notice.get("to_race") is not None:
        return False
    if notice["from_race"] > 1:
        return True
    try:
        return post is not None and datetime.fromisoformat(notice["found_at"]) < post
    except (KeyError, TypeError, ValueError):
        return False


def empty_page_of(rk: str, parsed: dict | None) -> bool:
    """最後まで届いた、このレースの結果のページ（見出しで確かめる）で、結果の行が1つも無い。"""
    return (parsed is not None and not parsed.get("page_incomplete") and not parsed.get("rows")
            and parsed.get("race_id") == rk)


def _earlier(stamp, than: datetime) -> bool:
    try:
        return datetime.fromisoformat(stamp) < than
    except (TypeError, ValueError):
        return False


def _later(stamp, than: datetime) -> bool:
    try:
        return datetime.fromisoformat(stamp) > than
    except (TypeError, ValueError):
        return False


def archived_keys(path: Path) -> set[str]:
    return {x["race_key"] for x in read_jsonl(path)[0] if isinstance(x.get("race_key"), str)}


def _now() -> datetime:
    return datetime.now(JST)


def _tab_links(page: str, words) -> list[tuple[str, str]]:
    """文字に words を含むリンク（オッズの券種タブなど）。"""
    doc = lxml_html.fromstring(page)
    out = []
    for a in doc.xpath("//a"):
        if any(w in re.sub(r"\s+", "", a.text_content()) for w in words):
            out += jra.links(lxml_html.tostring(a, encoding="unicode"))
    return out


class Collector:
    def __init__(self, root: Path, client: jra.Client | None = None, now=_now):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.client = client or jra.Client()
        self.now = now
        self.state_path = self.root / "state.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {"races": {}, "taken": {}}
        self.tick_warnings: list[str] = []

    # ---- 保存 ----
    def _save(self, race_key: str | None, kind: str, tp: str | None, path: str, cname: str, page: str,
              incomplete: str | None = None, extra: dict | None = None) -> dict:
        ts = self.now()
        sub = Path(*race_key.split("|")) if race_key else Path("_index")
        d = self.root / "snapshots" / sub
        d.mkdir(parents=True, exist_ok=True)
        body = page.encode("utf-8")
        rnd = getattr(self, "_round", None)
        # 取得の回の印も名前に入れる（同じ秒に2回取っても、前の回の原本を上書きしない）
        name = f"{ts.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}-{tp or 'x'}-{kind}{'-' + rnd if rnd else ''}.html"
        (d / name).write_bytes(body)
        rec = {"race_key": race_key, "kind": kind, "time_point": tp, "fetched_at": ts.isoformat(timespec="seconds"),
               "path": str((d / name).relative_to(self.root)), "sha256": hashlib.sha256(body).hexdigest(),
               "source": jra.BASE + path, "cname": cname}
        rec.update(extra or {})
        if incomplete:
            rec["incomplete"] = incomplete   # 途中のページ：原本は残すが、正式の材料には数えない（official.capture_records）
        if rnd:
            rec["capture_round"] = rnd   # 同じ取得の回の出馬表・オッズ・未発売の印をひと組にする（official.material_time）
        self._append_index(rec)
        if race_key:
            self._live_needed()   # 予想・精算がまだ（成功するまでやり直す）
        return rec

    def _append_index(self, rec: dict):
        """snapshots.jsonl に1行足す。前の書き込みが改行の前で切れていたら、先に改行を入れて次の行とつながらないようにする。"""
        append_lines(self.root / "snapshots.jsonl", [json.dumps(rec, ensure_ascii=False)])

    def _write_state(self):
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=1))
        tmp.replace(self.state_path)

    # ---- 取りやめのお知らせ ----
    def check_notices(self, log=print):
        """結果を待っているレースの月のニュース一覧を見て、取りやめのお知らせを cancellations.jsonl に足す。
        失敗しても収集は止めない（次の回にもう一度）。"""
        last = self.state.get("notices_at")
        now = self.now()
        if last and now - datetime.fromisoformat(last) < timedelta(minutes=NOTICE_MINUTES):
            return
        # 結果がまだのレース（予定表に残っている過去7日〜明日。Macが止まっていた日の分も含む）の月を見る
        tomorrow = (now + timedelta(days=1)).date().isoformat()
        days = {r["race_date"] for rk, r in self.state["races"].items()
                if isinstance(r.get("race_date"), str) and r["race_date"] <= tomorrow and f"{rk}|result" not in self.state["taken"]}
        # 前日に「明日【1日】の…」と出ることがあるので、前の日の月も見る
        months = sorted({x for d in days for x in (d[:7], (datetime.fromisoformat(d) - timedelta(days=1)).strftime("%Y-%m"))})
        if not months:
            return
        known = {(c["race_date"], c["venue"], c["from_race"], c["to_race"]) for c in load_cancellations(self.root / CANCEL_FILE)}
        seen = self.state.setdefault("notice_pages", {})
        read_any = False
        for ym in months:   # 月ごと：来月の一覧がまだ無くても、今月のお知らせは記録する
            try:
                path = f"/news/{ym.replace('-', '')}/"
                page = self.client.get_url(jra.BASE + path)
                if not jra.page_complete(page):
                    raise ValueError("一覧のページが最後まで届いていない")
                sha = hashlib.sha256(page.encode("utf-8")).hexdigest()
                if seen.get(ym) != sha:   # 中身が変わったときだけ保存する
                    self._save(None, "notice", None, path, "", page)
                    seen[ym] = sha
                new = []
                for c in jra.parse_cancellations(page, int(ym[:4]), int(ym[5:7])):
                    if c["race_date"] is None:   # 日付の無い形：回次・日次が同じ予定表のレースから日付を決める（無ければ次の回）
                        dates = {r["race_date"] for r in self.state["races"].values()
                                 if r.get("venue") == c["venue"] and r.get("kai") == c["kai"] and r.get("nichi") == c["nichi"]}
                        if len(dates) != 1:
                            continue
                        c = {**c, "race_date": dates.pop()}
                    key = (c["race_date"], c["venue"], c["from_race"], c["to_race"])
                    if key in known:
                        continue
                    known.add(key)
                    new.append(json.dumps({**c, "found_at": now.isoformat(timespec="seconds"), "source": jra.BASE + path,
                                           "sha256": sha}, ensure_ascii=False))
                if new:
                    append_lines(self.root / CANCEL_FILE, new)
                read_any = True
            except Exception as exc:
                log(f"{ym} の取りやめのお知らせを見られなかった（次の回にもう一度）：{exc!r}")
        if read_any:
            self.state["notices_at"] = now.isoformat(timespec="seconds")

    # ---- 開催とレースの更新 ----
    def refresh(self, force: bool = False):
        last = self.state.get("refreshed_at")
        if not force and last and self.now() - datetime.fromisoformat(last) < timedelta(minutes=REFRESH_MINUTES):
            # 前の更新で読めない開催があったら、取り直す回まで失敗のまま見せる（間の回で「直った」扱いにして
            # 30分ごとに知らせ直さない。health.json の errors にも出し続ける）
            if self.state.get("refresh_unreadable"):
                raise RuntimeError("; ".join(self.state["refresh_unreadable"]))
            return
        index = self.client.get(*jra.ENTRY_INDEX)
        failed, unreadable = [], []
        for path, cname in jra.links(index):
            if not cname.startswith("pw01drl"):
                continue
            try:
                page = self.client.get(path, cname)
                meeting = jra.parse_race_list(page)
                if not meeting.get("race_date") or not meeting.get("venue") or not meeting["races"]:
                    # 開催のページは取れたのに、日付・場・レースを読めない：黙って飛ばさず失敗として残す
                    # （2026-12-06〜13 に見出しの場所が変わり、エラー無しで新しい開催を1つも足せなかった）
                    what = "日付・場" if not meeting.get("race_date") or not meeting.get("venue") else "レースの行"
                    unreadable.append(f"一覧 {cname}: {what}を読めない（ページの形が変わった可能性）"[:200])
                    continue
                for r in meeting["races"]:
                    rk = f"{meeting['race_date']}|{meeting['venue']}|{r['race_number']}"
                    prev = self.state["races"].get(rk, {})
                    # 一覧の一部の欄だけ読めなかったとき（None）は、前に確かめた値（頭数・発走時刻など）を消さない
                    size = r.get("field_size")
                    r = {**r, **{k: prev[k] for k in KEEP_FIELDS if r.get(k) is None and prev.get(k) is not None}}
                    _remember_field_size(r, prev.get("field_size_history"), size, self.now())
                    self.state["races"][rk] = {**r, "race_date": meeting["race_date"], "venue": meeting["venue"],
                                               "kai": meeting.get("kai"), "nichi": meeting.get("nichi"), "list_cname": cname,
                                               "known_at": prev.get("known_at", self.now().isoformat(timespec="seconds"))}
            except Exception as exc:   # 1つの開催の失敗で、ほかの開催の更新を止めない
                failed.append(f"一覧 {cname}: {exc!r}"[:200])
        if failed:   # 更新ずみにせず、次の回にもう一度
            self._write_state()
            raise RuntimeError("; ".join(failed))
        # 読めない開催があっても、取り直しは30分ごとのまま（形が変わったページを5分ごとに取りに行かない）。
        # 読めた開催は上で足してある
        self.state["refreshed_at"] = self.now().isoformat(timespec="seconds")
        self.state["refresh_unreadable"] = unreadable
        self._write_state()
        if unreadable:
            raise RuntimeError("; ".join(unreadable))

    # ---- 取る ----
    def due(self) -> list[tuple[str, str]]:
        out = []
        now = self.now()
        for rk, r in self.state["races"].items():
            if not r.get("post_time"):
                continue
            post = datetime.fromisoformat(f"{r['race_date']}T{r['post_time']}:00+09:00")
            for tp, (a, b) in WINDOWS.items():
                if post + timedelta(minutes=a) <= now < post + timedelta(minutes=b):
                    taken = self.state["taken"].get(f"{rk}|{tp}")
                    changed, _ = field_size_observation(r, now) if tp != "result" else (None, None)
                    if taken and not (tp != "result" and
                                      (_earlier(taken, post + timedelta(minutes=a)) or
                                       (changed is not None and _earlier(taken, changed)))):
                        continue   # 時間帯か一覧頭数が変わった時点だけ、締切内に取り直す
                    out.append((rk, tp))
        return sorted(out, key=lambda x: (self.state["races"][x[0]]["post_time"], x[0]))

    def capture(self, rk: str, tp: str) -> list[dict]:
        # 取得の回の印：この回に保存する出馬表・オッズ・未発売の印に同じ値を付ける。材料がそろったかは、いちばん新しい回の
        # ひと組だけで見る（前の回の完全な組と、この回の途中の出馬表を混ぜない。予想・まむの入力も同じ組を使う）
        self._round = uuid.uuid4().hex[:12]
        try:
            return self._capture(rk, tp)
        finally:
            self._round = None

    def _capture(self, rk: str, tp: str) -> list[dict]:
        r = self.state["races"][rk]
        saved = []
        # 一覧を取り直す（オッズや結果のリンクは発売・確定後に出てくる）
        page = self.client.get("/JRADB/accessD.html", r["list_cname"])
        fresh = {x["race_number"]: x for x in jra.parse_race_list(page)["races"]}.get(r["race_number"], {})
        r.update({k: v for k, v in fresh.items() if v})
        _remember_field_size(r, r.get("field_size_history"), fresh.get("field_size"), self.now())
        if tp != "result" and not self._in_window(rk, r, tp):
            # 取り直した一覧で発走時刻が変わり、今はこの時点の取得の時間帯の外になった：取らずに、新しい時間帯で取る
            self._write_state()
            return saved
        if tp == "result":
            for path, cname in (r.get("result_links") or [])[:1]:
                page = self.client.get(path, cname)
                issue = result_issue(page, r.get("field_size"))
                cancels = load_cancellations(self.root / CANCEL_FILE)
                try:
                    parsed = jra.parse_result(page)
                except Exception:   # 読めないページ：今までどおり原本は保存してから止める（途中の印つき）
                    self._save(rk, "result", tp, path, cname, page, issue or "結果のページを読めない",
                               {"field_size": r.get("field_size")})
                    raise
                if issue and cancel_notice(rk, cancels) and empty_page_of(rk, parsed):
                    r["cancel_empty_page"] = True   # 取りやめのお知らせがあり、このレースの空の結果が出ている（「取れなかった」にしない）
                if issue and cancelled_result(rk, cancels, parsed, r, self.now()):
                    issue = None   # JRAが取りやめを発表し、結果の行も無い：取り直しをやめる（返還は精算の側で行う）
                # 途中までの結果（着順の空欄・払戻の欠けなど）は、目録にもその印を残す（そろった結果と途中の結果を記録で分ける。
                # 使う結果は wallet.pick_result が原本から選ぶので、印の無い前の版の記録も同じに扱える）
                saved.append(self._save(rk, "result", tp, path, cname, page, issue,
                                        {"field_size": r.get("field_size")}))
                if issue:
                    # 保存はするが「取得済み」にせず、窓の間は次の回に取り直す
                    return saved
        else:
            active = None   # この回の出馬表で取消でない馬番（三連複のページに全組が載っているかを見る）
            roster = None   # この回の出馬表の名簿が信用できない理由（予想・まむの発行と同じ wallet.roster_issue）
            state = None    # この回の出馬表の状態（wallet.card_state：ok／undrawn＝枠順の確定前／bad）
            if r.get("card_cname"):  # 出馬表は毎時点取る（取消を、その時点の締切までの情報で反映するため）
                from .wallet import card_state
                card_page = self.client.get("/JRADB/accessD.html", r["card_cname"])
                # 取ったときの一覧の頭数も残す（名簿の検査は、締切までに見えた頭数で行う。wallet.live_tables）
                saved.append(self._save(rk, "card", tp, "/JRADB/accessD.html", r["card_cname"], card_page,
                                        extra={"field_size": r.get("field_size")}))
                try:
                    card_all = jra.parse_card(card_page)
                    # 一覧の頭数と合わない・馬番の欠け・重複・読めない行・表の数や入れ子の問題（取消込みの全行で見る）
                    state, roster = card_state(card_all, r.get("field_size"))
                    if state == "undrawn":
                        roster = "出馬表の馬番がまだ無い（枠順の確定前）"   # 三連複の組は照らせない（未発売の印とは組める）
                    active = [c["horse_number"] for c in card_all
                              if not c.get("scratch") and c.get("horse_number") is not None] or None
                except Exception as exc:   # 出馬表が読めない回：名簿を照らせないので、この回の材料を途中にする
                    state, roster, active = "bad", f"出馬表を読めない（{type(exc).__name__}）", None
            odds_links = r.get("odds_links") or []
            if not odds_links:
                status = fresh.get("odds_status") if fresh else None   # 今回の一覧のこのレースの行の欄だけ（行が無ければ確かめていない）
                saved.append({"race_key": rk, "kind": "odds_unavailable", "time_point": tp,
                              "fetched_at": self.now().isoformat(timespec="seconds"), "odds_status": status,
                              "capture_round": self._round})
                if status != "未発表":
                    # 一覧のオッズの欄が無い・「未発表」と出ていない：未発売とは言えないので材料に数えず、時間帯の間は取り直す
                    saved[-1]["incomplete"] = (f"オッズの欄が「{status or '無い'}」（未発表と出ていない）" if fresh else
                                               "今回の一覧にこのレースの行が無い（未発表か確かめていない）")
                elif state == "bad":
                    # 未発売でも、同じ回の出馬表が読めない・途中まで（表が無い・入れ子・馬番の欠け・重複・頭数が一覧と
                    # 合わない、全部空でも行の数が一覧と合わない）なら、この回の材料はそろっていない（時間帯の間は取り直す）。
                    # 枠順の確定前（形に問題が無く、行の数が一覧の頭数と同じで馬番が全部空。前日の朝の1R など。本番の原本で
                    # 9時点）は、予想の側もこの時点の入力を作らないので、今までどおり未発売の印で数える
                    saved[-1]["incomplete"] = f"同じ回の出馬表が信用できない：{roster}"
                self._append_index(saved[-1])
            else:
                path, cname = odds_links[0]
                first = self.client.get(path, cname)
                saved.append(self._save(rk, "odds_first", tp, path, cname, first))
                for kind, words in ODDS_TABS.items():
                    tabs = [l for l in _tab_links(first, words) if l[1] != cname]
                    if tabs:
                        p2, c2 = tabs[0]
                        page2 = self.client.get(p2, c2)
                        issue = None
                        if kind == "trio":
                            issue = jra.trio_page_issue(page2, active)
                            if issue is None and roster:
                                # 同じ回の出馬表の名簿が途中まで（頭数が一覧と合わない・馬番の欠け・重複）：組を照らせず、
                                # この回の名簿で予想・まむの入力を作ると欠けた名簿で固定されるので、途中として時間帯の間は取り直す
                                issue = f"同じ回の出馬表の名簿が信用できず、三連複の組を照らせない：{roster}"
                            elif issue is None and not active:
                                # 同じ回の出馬表で名簿（取消でない馬番）が取れない（準備中・リンク欠け等）：載っている組を照らせない
                                issue = "同じ回の出馬表の名簿が無く、三連複の組を照らせない"
                        saved.append(self._save(rk, f"odds_{kind}", tp, p2, c2, page2, issue))
        if tp == "result" and not saved:
            return saved  # 結果のリンクがまだ無い。次の tick でもう一度
        if tp != "result":
            # その時点の材料（時間帯の中の出馬表と、その後の三連複オッズ・または未発売の印）がそろったかを、正式の判定と
            # 同じ関数で見る。そろわなければ（出馬表のリンクが欠けた・三連複のタブだけ欠けた・オッズが出馬表より先だった等）
            # 「取得済み」にせず、時間帯の間は次の回に取り直し、取れないまま時間帯が過ぎたら「取れなかった」に数える
            from .. import official
            dl = deadline(r["race_date"], r["post_time"], tp)
            if official.material_time(official.capture_records(self.root).get((rk, tp), []), dl) is None:
                return saved
        self.state["taken"][f"{rk}|{tp}"] = self.now().isoformat(timespec="seconds")
        self._write_state()
        return saved

    def _in_window(self, rk: str, r: dict, tp: str) -> bool:
        post = race_post(rk, r)
        a, b = WINDOWS[tp]
        return post is not None and post + timedelta(minutes=a) <= self.now() < post + timedelta(minutes=b)

    def missed(self) -> list[str]:
        """窓が過ぎたのに取れていない（Macが寝ていた・失敗したなど）。結果は6時間の窓が過ぎたら。"""
        out = []
        now = self.now()
        cancels = load_cancellations(self.root / CANCEL_FILE)
        for rk, r in self.state["races"].items():
            if not r.get("post_time") or cancelled_result(rk, cancels, None, r, now) or (
                    r.get("cancel_empty_page") and cancel_notice(rk, cancels)):   # 取りやめと言えるレースは「取れなかった」にしない
                continue
            post = datetime.fromisoformat(f"{r['race_date']}T{r['post_time']}:00+09:00")
            known = datetime.fromisoformat(r.get("known_at", self.state.get("refreshed_at") or now.isoformat()))
            for tp, (a, b) in WINDOWS.items():
                key = f"{rk}|{tp}"
                taken = self.state["taken"].get(key)
                if taken and tp != "result":
                    opens, closes = post + timedelta(minutes=a), post + timedelta(minutes=b)
                    changed, _ = field_size_observation(r, closes)
                    if _earlier(taken, opens) or _later(taken, closes) or (changed and _earlier(taken, changed)):
                        # 時間帯の外と、締切までに頭数が変わる前の取得は取り損ねとして扱う
                        taken = None
                if not taken and now >= post + timedelta(minutes=b) and known <= post + timedelta(minutes=a):
                    out.append(key)
        return out

    def mark_cancellations(self):
        """取りやめの精算ができるようになったレース（発走時刻を過ぎた・結果の窓が過ぎた）があれば、精算の待ちにする。
        新しく保存したページが無くても精算が動くように（取りやめたレースは結果のページが出ないことがある）。"""
        cancels = load_cancellations(self.root / CANCEL_FILE)
        now = self.now()
        due = []
        for rk, r in self.state["races"].items():
            if not cancel_notice(rk, cancels) or not race_started(rk, r, now):
                continue
            closed = not race_post(rk, r) or now >= race_post(rk, r) + timedelta(minutes=WINDOWS["result"][1])
            due.append(f"{rk}|{'closed' if closed else 'started'}")
        if set(due) - set(self.state.get("cancel_marked", [])):
            self._live_needed()
        self.state["cancel_marked"] = sorted(due)

    def mark_deadlines(self):
        """締切を過ぎた時点があれば予想の待ちにする（取れなかった時点・まむの予想が届かなかった時点は、締切で作る）。"""
        now = self.now()
        due = []
        for rk, r in self.state["races"].items():
            post = race_post(rk, r)
            if post and now < post:
                due += [f"{rk}|{tp}" for tp, m in DEADLINE_MIN.items() if now >= post - timedelta(minutes=m)]
                # 締切を過ぎた回にも、もう一度動かす。統合は締切ちょうどまでまむの予想を待つ（now <= 締切）ので、締切ちょうどの回で
                # 印を使い切ると、まむ無しの統合が作られない（みに💚20261202-1 要修正4）
                due += [f"{rk}|{tp}|past" for tp, m in DEADLINE_MIN.items() if now > post - timedelta(minutes=m)]
        if set(due) - set(self.state.get("deadline_marked", [])):
            self._live_needed()
        self.state["deadline_marked"] = sorted(due)

    def record_post_times(self):
        """発走時刻が初めて分かった・変わったときに post_times.jsonl へ足す。
        記録を始めた回は、それまでに保存した出馬表の分も足す。"""
        from .. import official
        now = self.now()
        seen = official.recorded_posts(self.root)
        new = []
        if not self.state.get("post_history_filled"):
            # 観測ごとに埋める（レースごとではない）：前回の穴埋めが途中で止まって一部の行だけ書けていても、
            # 欠けた観測を出馬表から足す。書けた行はもう一度書かない
            keys = {rk for rk, _ in official.capture_records(self.root)}
            for rk, obs in sorted(official.card_observations(self.root, keys).items()):
                have = set(seen.get(rk, []))
                kept: list = []
                for at, post in obs:
                    if not kept or kept[-1][1] != post:
                        kept.append((at, post))
                        if (at, post) not in have:
                            new.append({"race_key": rk, "post_time": post, "seen_at": at.isoformat(timespec="seconds")})
                seen[rk] = sorted(have | set(kept), key=lambda x: x[0])
        for rk, r in self.state["races"].items():
            post = r.get("post_time")
            if post and (not seen.get(rk) or seen[rk][-1][1] != post):
                new.append({"race_key": rk, "post_time": post, "seen_at": now.isoformat(timespec="seconds")})
        if new:
            append_lines(self.root / POST_FILE, [json.dumps(x, ensure_ascii=False) for x in new])
        self.state["post_history_filled"] = True

    def _live_needed(self):
        """予想・精算をすぐ動かす（新しい材料・締切・取りやめ）。やり直しの待ちは取り消す。"""
        self.state["live_pending"] = True
        self.state.pop("live_retry_at", None)

    def live_pending(self) -> bool:
        if not self.state.get("live_pending") or self.state.get("post_unrecorded"):
            return False   # 発走時刻の変更を記録できていない間は予想を作らない（作る側と数える側の締切がずれる）
        wait = self.state.get("live_retry_at")
        return not wait or self.now() >= datetime.fromisoformat(wait)

    def live_started(self, months=()) -> bool:
        """予想・精算を始める印を先に残す。返すのは、前の回の印が残っていたか（＝最後まで終わっていない）。
        months：この回が書くかもしれない月（今日の月）。始める印と同じ保存で live_months に残す。
        前の回が最後まで終わっていなければ、前の回の live_months を月次の書く予定（review_months）へ移す（同じ保存）。
        これで、始めた直後に止まって日や月をまたいで再開しても、その月の月次を書く。最後まで終わった回は移さないので、
        精算の無いふつうの回に毎回月次を作り直さない（精算した回の月は、精算の側から渡す）。"""
        before = bool(self.state.get("live_running"))
        if before:
            self.state["review_months"] = sorted(set(self.state.get("review_months") or [])
                                                 | set(self.state.get("live_months") or []))
        self.state["live_running"] = True
        self.state["live_months"] = sorted(set(months) | {self.now().strftime("%Y-%m")})
        self._write_state()
        return before

    def live_finished(self, failures: list[str], retry_now: bool = True, *, mam_waiting: bool = False) -> list[str]:
        """予想・精算の結果を残す（failures が空なら成功）。返すのは、まだ知らせていない失敗。
        同じ失敗は直るまで1回だけ知らせる。別の失敗は、前の失敗が続いていても知らせる。
        精算だけの同じ失敗が続くなら（台帳の壊れた行は直らない）、やり直しの間隔をあける。
        まむを待って統合を保留したときは、次の見回りでも統合を判定する。"""
        told = self.state.get("live_failures", [])
        new = [f for f in failures if f not in told]
        self.state["live_failures"] = (told + new)[-200:] if failures else []
        self.state["live_problems"] = list(failures)[:50]   # 今の失敗だけ（health.json の警告に出す。直ったら消える）
        self.state["live_pending"] = bool(failures) or mam_waiting
        self.state["live_running"] = bool(failures)
        if not failures:
            self.state.pop("live_months", None)   # 最後まで終わった（月次の書く予定は review_months に残っている）
        if failures and not new and not retry_now and not mam_waiting:
            self.state["live_retry_at"] = (self.now() + timedelta(minutes=LIVE_RETRY_MINUTES)).isoformat(timespec="seconds")
        else:
            self.state.pop("live_retry_at", None)
        self._write_state()
        return new

    def _held(self) -> dict:
        """予想・精算の側が読み取りで保留にしたレースと理由（held.json）。無い・読めないときは空。"""
        try:
            held = json.loads((self.root / "held.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return held if isinstance(held, dict) else {}

    def live_warnings(self) -> list[str]:
        """予想・精算・月次の側で続いている問題（health.json の warnings に出す）。
        2026-12-19 中京6R は、出馬表を読めずに予想も精算も月次も止まったのに、health.json は失敗0・警告0だった。
        レースごと読めないもの（月次も止まる）は直るまで、1つの時点だけの保留は開催日が過ぎるまで出す。"""
        today = self.now().date().isoformat()
        out = []
        for key, why in self._held().items():
            if key == "_snapshots_bad_lines":
                out.append(f"収集の目録に読めない行がある：{why}")
            elif key.count("|") == 2:
                out.append(f"{key} の原本を読めない（このレースの予想・精算と、その月の月次が止まる）：{why}"[:300])
            elif key[:10] >= today:
                out.append(f"{key} の入力を保留：{why}"[:300])
        for f in [*(self.state.get("live_problems") or []), *(self.state.get("review_problems") or [])]:
            if f not in out:
                out.append(str(f)[:300])
        return out

    def report_live(self, notify=None):
        """予想・精算の回の後に、続いている問題を health.json に書き足し、新しく保留になったレースを1回だけ知らせる。"""
        path = self.root / "health.json"
        try:
            health = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        health["warnings"] = [*self.tick_warnings, *self.live_warnings()]
        write_atomic(path, json.dumps(health, ensure_ascii=False, indent=1))
        held = {k: v for k, v in self._held().items() if k.count("|") == 2}
        told = self.state.get("held_told") or []
        new = [k for k in held if k not in told]
        if sorted(held) != sorted(told):   # 直ったレースは外す（また読めなくなったら知らせる）
            self.state["held_told"] = sorted(held)
            self._write_state()
        if new and notify:
            notify(f"原本を読めないレース {len(new)}件", "; ".join(f"{k}：{held[k]}" for k in new[:3])[:200])

    def tick(self, log=print, notify=None) -> dict:
        done, errors, refresh_error = [], [], None
        try:
            self.refresh()
        except Exception as exc:   # 一覧を更新できなくても、知っているレースの取得・予想・精算は続ける
            refresh_error = f"開催一覧の更新: {exc!r}"[:300]
            log(refresh_error)
        first_refresh_failure = bool(refresh_error) and not self.state.get("refresh_failed")
        self.state["refresh_failed"] = bool(refresh_error)
        for rk, tp in self.due():
            try:
                done += self.capture(rk, tp)
            except Exception as exc:  # 1レースの失敗で全体を止めない
                errors.append(f"{rk} {tp}: {exc!r}")
                log(errors[-1])
        try:
            self.record_post_times()
            self.state["post_unrecorded"] = False
        except Exception as exc:
            self.state["post_unrecorded"] = True
            errors.append(f"発走時刻の記録: {exc!r}"[:300])
            log(errors[-1])
        self.check_notices(log)
        missed = self.missed()
        notified = self.state.setdefault("missed_notified", [])
        new_missed = [k for k in missed if k not in notified]
        tell = errors + ([refresh_error] if first_refresh_failure else [])   # 一覧の更新の失敗は、続いている間1回だけ知らせる
        warnings = []
        weekend = empty_weekend(self.state["races"], self.now())
        if weekend:
            warnings.append(weekend)
            if self.state.get("empty_weekend_notified") != weekend[:20]:   # 同じ週末は1回だけ知らせる
                tell.append(weekend)
                self.state["empty_weekend_notified"] = weekend[:20]
        self.tick_warnings = list(warnings)   # この見回りで見つけた警告（report_live が書き直すときに残す）
        warnings += self.live_warnings()
        if refresh_error:
            errors.append(refresh_error)
        if (new_missed or tell) and notify:
            notify(f"取れなかった {len(new_missed)}件・失敗 {len(tell)}件", "; ".join((new_missed + tell)[:3]))
        self.state["missed_notified"] += new_missed
        if new_missed:   # 取り損ねは月次の「収集」に出るので、そのレースの月を月次の書く予定に足す（この回の状態と同じ保存）
            self.state["review_months"] = sorted(set(self.state.get("review_months") or [])
                                                 | {k[:7] for k in new_missed})
        health = {"checked_at": self.now().isoformat(timespec="seconds"), "missed": missed, "errors": errors,
                  "races_known": len(self.state["races"]), "taken": len(self.state["taken"]), "warnings": warnings}
        write_atomic(self.root / "health.json", json.dumps(health, ensure_ascii=False, indent=1))   # 画面が途中を読まない
        # 終わった開催は state から外す（7日より前）。外す前に、レースの情報（頭数・発走時刻など）を
        # races_archive.jsonl に1行ずつ追記して残す（確認アプリが、過去のレースの結果がそろっているかを確かめるのに使う）
        cutoff = (self.now() - timedelta(days=7)).date().isoformat()
        old = [k for k, v in self.state["races"].items() if v["race_date"] < cutoff]
        if old:
            try:
                append_lines(self.root / ARCHIVE_FILE, [
                    json.dumps({"race_key": rk, **{k: self.state["races"][rk].get(k) for k in ARCHIVE_FIELDS},
                                "archived_at": self.now().isoformat(timespec="seconds")}, ensure_ascii=False) for rk in old])
            except OSError as exc:   # 書けなければ予定表に残し、次の回にもう一度
                log(f"過去のレースの記録を書けなかった（予定表に残す）：{exc!r}")
            saved = archived_keys(self.root / ARCHIVE_FILE)
            gone = [rk for rk in old if rk in saved]
            for rk in gone:   # 記録を読み戻せたレースだけ予定表から外す
                self.state["races"].pop(rk)
            if gone:
                # 外したレースにまだ精算していない予想があるかもしれない（Macが長く止まっていた等）。
                # 精算は予定表から外したレースも見るので、この回に動かす（精算済みなら何も書かない）
                self._live_needed()
        self.mark_cancellations()
        self.mark_deadlines()
        self._write_state()
        return {"requests": self.client.count, "saved": len(done), "races_known": len(self.state["races"]),
                "missed": len(missed), "errors": len(errors)}
