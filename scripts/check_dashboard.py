"""Verify the dashboard and run each panel query through Grafana."""

import base64
import json
import os
import sys
from decimal import Decimal
from urllib.request import Request, urlopen


def verify_fixture(panels):
    """Assert actual values from Grafana, including the legacy and V2 clocks."""
    if set(panels) != set(range(1, 11)):
        raise AssertionError("Missing or unexpected dashboard panels")
    assert [row["campus-ai"] for row in panels[1]] == [1]
    legacy_prices = [
        Decimal(str(v))
        for row in panels[2]
        for name, v in row.items()
        if name.startswith("CI product (USD, ")
    ]
    assert legacy_prices == [Decimal("19.95"), Decimal("24.50")], legacy_prices
    assert {(r["market"], r["topic"], r["kind"]) for r in panels[3]} == {
        ("campus-ai", "CI feed", "feed"),
        ("child-art-ai", "CI product", "watch"),
    }
    assert all(r["enabled"] and r["last_sync"] and not r["last_error"] for r in panels[3])
    old = sorted((r["market"], r["label"], r["evidence_grade"], r["evidence_url"]) for r in panels[4])
    new = sorted((r["market"], r["label"], r["grade"], r["url"]) for r in panels[5])
    assert old == new and len(old) == 3
    assert ("campus-ai", "Fixture lesson", "C", "http://fixture:8080/lesson") in old
    assert len({r["source_hash"] for r in panels[5]}) == 3
    assert [Decimal(str(r["price"])) for r in panels[6]] == legacy_prices[::-1]
    assert Decimal(str(panels[6][0]["delta"])) == Decimal("4.55") and panels[6][1]["delta"] is None
    assert len(panels[7]) == 2 and all(r["mode"] == "dual" and not r["paused"] for r in panels[7])
    assert not panels[8] and not panels[9]
    assert len(panels[10]) == 1 and panels[10][0]["target"] == "http://fixture:8080/product.html"
    print("Verified Grafana fixture values, evidence parity and USD price delta 4.55")


def check(url, fixture=False, uid="markettide"):
    auth = base64.b64encode(("admin:" + os.environ["GRAFANA_PASSWORD"]).encode()).decode()

    def fetch(path, data=None):
        req = Request(
            url + path,
            headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"},
            data=json.dumps(data).encode() if data else None,
        )
        with urlopen(req, timeout=30) as response:
            return json.load(response)

    board = fetch("/api/dashboards/uid/" + uid)["dashboard"]
    print(uid)
    panels = {}
    for panel in board["panels"]:
        query = panel["targets"][0]
        record = fetch("/api/ds/query", {"from": "now-365d", "to": "now", "queries": [query]})["results"]["A"]
        if record.get("error") or not record.get("frames"):
            raise RuntimeError(f"Panel {panel['id']} failed: {record.get('error')}")
        rows = sum(len(f["data"]["values"][0]) for f in record["frames"] if f["data"]["values"])
        print(f"Panel {panel['id']} returned {rows} rows")
        if fixture:
            items = []
            for frame in record["frames"]:
                fields = [f["name"] for f in frame["schema"]["fields"]]
                items.extend(
                    dict(zip(fields, row, strict=True)) for row in zip(*frame["data"]["values"], strict=True)
                )
            panels[panel["id"]] = items
    if fixture and uid == "markettide":
        verify_fixture(panels)
    if fixture and uid == "mt-prices":
        assert [Decimal(str(row["price"])) for row in panels[2]] == [Decimal("24.50"), Decimal("19.95")]
        assert Decimal(str(panels[2][0]["delta"])) == Decimal("4.55")


if __name__ == "__main__":
    for uid in ("markettide", "mt-art", "mt-campus", "mt-themes", "mt-signals", "mt-prices", "mt-health"):
        check(sys.argv[1].rstrip("/"), "--fixture" in sys.argv[2:], uid)
