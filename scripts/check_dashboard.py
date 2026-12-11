"""Verify the dashboard and run each panel query through Grafana."""
import base64
import json
import os
import sys
from urllib.request import Request, urlopen

def check(url):
    auth = base64.b64encode(("admin:" + os.environ["GRAFANA_PASSWORD"]).encode()).decode()
    def fetch(path, data=None):
        req = Request(url + path, headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"},
                      data=json.dumps(data).encode() if data else None)
        with urlopen(req, timeout=30) as response:
            return json.load(response)
    board = fetch("/api/dashboards/uid/markettide")["dashboard"]
    for panel in board["panels"]:
        query = panel["targets"][0]
        record = fetch("/api/ds/query", {"from":"now-365d","to":"now","queries":[query]})["results"]["A"]
        if record.get("error") or not record.get("frames"):
            raise RuntimeError(f"Panel {panel['id']} failed: {record.get('error')}")
        rows = sum(len(f["data"]["values"][0]) for f in record["frames"] if f["data"]["values"])
        print(f"Panel {panel['id']} returned {rows} rows")

if __name__ == "__main__":
    check(sys.argv[1].rstrip("/"))
