"""💚20261129-2: 取得した結果の払戻が後の回で欠ける場合の回帰。"""

from unittest.mock import patch

from keiba.app.store import settle_purchase
from keiba.live import wallet
from keiba.live.collector import Collector
from tests import test_entry_point_20261128_r5 as fixture


def test_retry_without_payout_keeps_verified_result_until_complete_again(tmp_path):
    paths, root, page, tick, before = fixture._complete_then_stop(tmp_path, "missing-payout")
    purchase = {"kind": "buy", "total": 100, "stakes": {"1-2-3": 100}}
    result_html = fixture.result_html

    def unpaid_result(order):
        return result_html(order).replace('class="yen">4,560円', 'class="yen">')

    # JRAのページは8頭の着順がそろっている。払戻だけ未掲載で、一時的な途中結果になる。
    with patch.object(fixture, "result_html", unpaid_result):
        partial = tick("16:17")
    assert partial["saved"] == 1
    assert "払戻がまだそろっていない" in fixture._recs(root)[-1]["incomplete"]
    shown = fixture._shown(paths)
    assert shown["complete"] and shown["payouts"] == {"1-2-3": 4560}
    assert settle_purchase(purchase, shown)["returned"] == 4560
    assert fixture._saved(paths)["accuracy"] == before["accuracy"]
    assert partial["live"]["settled"] == 0 and fixture._ev(paths) == []
    state = Collector(root).state
    _, _, inputs = wallet.live_tables(root, state, wallet._snapshots(root))
    assert inputs[(fixture.RK, "result")]["newer_incomplete"]

    page["payout"] = "5,670"
    recovered = tick("16:22")
    assert recovered["live"]["settled"] > 0
    assert fixture._shown(paths)["payouts"] == {"1-2-3": 5670}
    assert len(fixture._ev(paths)) == 1
    assert tick("16:27")["saved"] == 0 and len(fixture._ev(paths)) == 1
