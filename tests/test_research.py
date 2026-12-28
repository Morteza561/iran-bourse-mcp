from unittest.mock import AsyncMock

import pytest

from iran_bourse_mcp import codal_reports, flow_archive
from iran_bourse_mcp.research import bounds


@pytest.mark.parametrize(
    "kind,name,ids",
    [
        ("income", "صورت سود و زیان", (1, 13)),
        ("balance", "صورت وضعیت مالی", (0, 14)),
        ("cashflow", "صورت جریان های نقدی", (9, 15)),
    ],
)
def test_scope(kind, name, ids):
    options = [dict(name=name + " تلفیقی", sheet=ids[1]), dict(name=name, sheet=ids[0])]
    for group in (False, True):
        assert codal_reports.pick_sheet(options, kind, group) == ids[group]
    assert codal_reports.pick_sheet(options[1:], kind, True) is None


async def test_cached_batch(tmp_path, monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_FLOW_DB", str(tmp_path / "data.db"))
    api = AsyncMock()
    row = dict(
        insCode="1",
        buy_I_Value=80,
        sell_I_Value=50,
        buy_N_Value=20,
        sell_N_Value=50,
        buy_I_Count=2,
        sell_I_Count=1,
    )
    api.client_type_history_all.return_value = [
        dict(row, recDate=20261200 + i) for i in range(1, 22)
    ]
    dates = [f"2026-12-{i:02}" for i in range(21, 0, -1)]
    a = await flow_archive.history(api, "1", dates)
    assert a["summary"]["flow5_pct"] == 30 and a["summary"]["percap_ratio"] == 1
    assert a == await flow_archive.history(api, "1", dates)
    api.client_type_history_all.assert_awaited_once()
    with pytest.raises(ValueError):
        flow_archive.session(dict(row, recDate=20261201, sell_N_Value=0), "1")
    b = await flow_archive.history(api, "1", ["2026-12-22", *dates[:5]])
    assert not b["summary"] and b["missing"] == ["2026-12-22"]


def test_partial():
    assert bounds({"a": 50, "b": None}, {"a": 80, "b": 20}) == (40, 60, 80)
    with pytest.raises(ValueError):
        bounds({}, {"bad": -1})
    assert not flow_archive.summarize([{"value_rial": None}] * 5)
