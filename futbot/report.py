"""Summary of the futures paper trader: python -m futbot.report"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="data")
    a = ap.parse_args(argv)
    d = Path(a.dir)
    st = json.loads((d / "paper_state.json").read_text()) if (d / "paper_state.json").is_file() else {}
    trades = []
    if (d / "paper_trades.jsonl").is_file():
        trades = [json.loads(x) for x in (d / "paper_trades.jsonl").read_text().splitlines() if x]
    print(f"cash: {st.get('cash', 0):.2f}   open position: {bool(st.get('pos'))}")
    if st.get("pos"):
        p = st["pos"]
        print(f"  {'LONG' if p['side'] > 0 else 'SHORT'} {p['qty']} BTC @ {p['entry']:.2f}  "
              f"stop {p['stop']:.2f}  liquidation {p['liq_price']:.2f}")
    r = st.get("risk", {})
    if r.get("killed"):
        print("KILL SWITCH ON:", r.get("kill_reason"))
    if (d / "KILL").exists():
        print("KILL file present: no new entries")
    n = len(trades)
    if not n:
        print("no closed trades yet")
        return
    net = sum(t["net"] for t in trades)
    wins = sum(1 for t in trades if t["net"] > 0)
    print(f"closed trades: {n}  wins: {wins} ({wins / n:.0%})  net: {net:+.2f}  "
          f"avg R: {sum(t['r_multiple'] for t in trades) / n:+.2f}  "
          f"fees: {sum(t['fees'] for t in trades):.2f}  liquidations: {st.get('liquidations', 0)}")
    for t in trades[-10:]:
        print(" ", time.strftime("%m-%d %H:%M", time.gmtime(t["opened_ts"])),
              "LONG " if t["side"] > 0 else "SHORT", f"{t['entry']:.0f}->{t['exit']:.0f}",
              f"net {t['net']:+.2f}  R {t['r_multiple']:+.2f}", t["exit_reason"])


if __name__ == "__main__":
    main()
