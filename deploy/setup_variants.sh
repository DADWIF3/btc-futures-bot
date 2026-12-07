#!/usr/bin/env bash
# Starts one extra PAPER bot per strategy variant, beside the main bot
# (btc-futures-paper, which runs config.toml). For each variant it picks the
# settings the rolling test would trade next (backtest --best-now on the
# latest candles), writes config.NAME.toml and starts btc-futures-paper@NAME.
# Run from the repo folder:  bash deploy/setup_variants.sh
set -euo pipefail
cd "$(dirname "$0")/.."
DIR="$(pwd)"
PY="$DIR/.venv/bin/python"
BARS=data/hl_4h.csv
[ -f "$BARS" ] || "$PY" -m futbot.data --interval 4h --out "$BARS"

declare -A VARIANTS=(
  [breakout_chop]="breakout + chop filter"
  [trend_chop]="trend + chop filter"
  [combo_chop]="combo + chop filter"
)
sed "s#/home/ubuntu/btc-futures-bot#$DIR#g; s#^User=ubuntu#User=$(id -un)#" \
  deploy/btc-futures-paper@.service | sudo tee /etc/systemd/system/btc-futures-paper@.service >/dev/null
sudo systemctl daemon-reload
for name in "${!VARIANTS[@]}"; do
  {
    echo "# ${VARIANTS[$name]}: written by deploy/setup_variants.sh on $(date -u +%F)"
    echo 'extends = "config.toml"'
    echo
    echo '[futures]'
    echo "data_dir = \"data/$name\""
    echo
    "$PY" -m futbot.backtest --bars "$BARS" --best-now "${VARIANTS[$name]}" | grep -v '^#'
  } > "config.$name.toml"
  echo "== $name"; cat "config.$name.toml"
  sudo systemctl enable --now "btc-futures-paper@$name"
done
sleep 5
systemctl --no-pager --plain list-units 'btc-futures-paper*'
