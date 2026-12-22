#!/usr/bin/env python3
"""What the model keys were charged today against what the running products logged.

Once, trials of three tasks spent about $34 in a day on the OpenRouter key of a
running companion, outside every working log, and the key's balance fell to
$2.67 while that companion's reserve was answering people. The owner noticed
it; the product did not. This check rides the `process` tick and wakes the product when

* today's charge on the companions' OpenRouter keys exceeds what their own call
  logs (`llm_calls`, the record the running services price every call into)
  account for by more than `unlogged_daily_usd`, or
* the OpenRouter balance the running products draw on is below `low_balance_usd`.

Each kind wakes the product at most once a UTC day; a failed reading is retried
every interval and wakes it once a day too. The charge comes from OpenRouter's
own per-key meter, which only OpenRouter has, so Gemini and DeepSeek spend is not
compared here.

The reading runs on the products' host with plain `python3`: it parses the key
of each product from that product's `.env` for the request and prints only
amounts. Hosts, products and thresholds are installation data (`spend_watch` in
`threads.json`, see `threads.example.json`).

Usage: spend_watch.py [--db PRODUCT=PATH ...] [--meter PRODUCT=JSON ...]
  prints the reading and what it would wake; the overrides read copies of the
  logs and a substituted meter instead of the live ones.
"""
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import product_memory  # noqa: E402

DEFAULTS = {"every_minutes": 60, "unlogged_daily_usd": 5.0, "low_balance_usd": 5.0}
TIMEOUT = 120

# Runs on the products' host: `python3 - '<json>'`.
REMOTE = r"""
import datetime as dt, json, sqlite3, sys, urllib.request as req
from pathlib import Path
conf = json.loads(sys.argv[1])
day = dt.datetime.now(dt.timezone.utc).date().isoformat()

def key(app):
    for line in Path(app, '.env').read_text().splitlines():
        if line.startswith('OPENROUTER_API_KEY='):
            return line.split('=', 1)[1].strip().strip('"').strip("'")
    raise SystemExit(f'{app}: no OpenRouter key')

def get(app, api):
    request = req.Request('https://openrouter.ai/api/v1/' + api, headers={'Authorization': 'Bearer ' + key(app)})
    return json.load(req.urlopen(request, timeout=20))['data']

out = {'day': day, 'products': {}}
for name, app in conf['products'].items():
    meter = conf.get('meter', {}).get(name) or {'usage_daily': get(app, 'key')['usage_daily']}
    db = conf.get('db', {}).get(name) or str(Path(app, 'bot_data', 'conversation_history.db'))
    with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as connection:
        logged = connection.execute(
            "select coalesce(sum(coalesce(json_extract(raw_usage_json, '$.cost'), cost_usd)), 0) "
            "from llm_calls where provider = 'OpenRouter' and started_at >= ?", [day]).fetchone()[0]
    out['products'][name] = {'charged': float(meter['usage_daily']), 'logged': round(float(logged), 6)}
balance = conf.get('meter', {}).get('balance')
if balance is None:
    credits = get(conf['products'][conf['balance_product']], 'credits')
    balance = credits['total_credits'] - credits['total_usage']
out['balance'] = round(float(balance), 4)
print(json.dumps(out))
"""


def config() -> dict:
    value = product_memory.installation().get("spend_watch")
    if not isinstance(value, dict) or not isinstance(value.get("products"), dict) or not value["products"]:
        raise ValueError("threads.json has no spend_watch.products")
    return {**DEFAULTS, **value}


def read(conf: dict, overrides: dict | None = None) -> dict:
    remote = {"products": conf["products"], "balance_product": conf.get("balance_product")
              or next(iter(conf["products"])), **(overrides or {})}
    command = ["python3", "-", json.dumps(remote)]
    for hop in reversed(conf.get("ssh") or []):
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", hop, "--", shlex.join(command)]
    result = subprocess.run(command, input=REMOTE, capture_output=True, text=True, timeout=TIMEOUT)
    if result.returncode != 0:
        raise RuntimeError((result.stderr.strip().splitlines() or ["no output"])[-1][:300])
    return json.loads(result.stdout)


def assess(reading: dict, conf: dict) -> dict:
    """The two findings of one reading, each None when there is nothing to say."""
    products = reading["products"]
    charged = round(sum(item["charged"] for item in products.values()), 4)
    logged = round(sum(item["logged"] for item in products.values()), 4)
    outside = {name: round(item["charged"] - item["logged"], 4) for name, item in products.items()
               if item["charged"] - item["logged"] > 0.005}
    unlogged = round(sum(outside.values()), 4)
    findings = {"unlogged": None, "low_balance": None}
    if unlogged > float(conf["unlogged_daily_usd"]):
        detail = ", ".join(f"{name} ${value:.2f}" for name, value in outside.items())
        findings["unlogged"] = (
            f"Расход вне рабочих журналов: за {reading['day']} (UTC) с ключей OpenRouter списано "
            f"${charged:.2f}, рабочие журналы продуктов объясняют ${logged:.2f}; разница ${unlogged:.2f} "
            f"больше порога ${float(conf['unlogged_daily_usd']):.2f} ({detail}). Найди, чьи прогоны тратят "
            f"ключ работающего продукта, и останови то, на что нет слова владельца")
    if reading["balance"] < float(conf["low_balance_usd"]):
        findings["low_balance"] = (
            f"Остаток OpenRouter ${reading['balance']:.2f} ниже порога ${float(conf['low_balance_usd']):.2f}: "
            f"на нём ответы работающих продуктов и их резерв. Скажи владельцу сумму и что её тратит")
    return {"charged": charged, "logged": logged, "unlogged": unlogged, "balance": reading["balance"],
            "findings": findings}


def due(moment: datetime, previous: dict | None, conf: dict) -> bool:
    if not previous or not previous.get("at"):
        return True
    return moment - datetime.fromisoformat(previous["at"]) >= timedelta(minutes=int(conf["every_minutes"]))


def maybe_check(moment: datetime, previous: dict | None) -> dict:
    """Check when due; otherwise hand back the previous record. `event` is what wakes the product."""
    previous = previous or {}
    try:
        conf = config()
    except ValueError as error:
        return {**previous, "action": "skip", "reason": str(error), "event": None}
    if not due(moment, previous, conf):
        return previous
    day = moment.astimezone(timezone.utc).date().isoformat()
    woke = {kind: when for kind, when in (previous.get("woke") or {}).items() if when == day}
    record = {"at": moment.isoformat(), "woke": woke, "event": None}
    try:
        result = assess(read(conf), conf)
    except Exception as error:  # the tick goes on; the next interval asks again
        reason = f"{type(error).__name__}: {error}"[:300]
        print(f"[spend_watch] {reason}", file=sys.stderr)
        record.update(action="fail", reason=reason)
        if "failure" not in woke:
            record["event"] = f"Сторож расходов не прочитал счётчики ключей: {reason}"
            woke["failure"] = day
        return record
    record.update(action="checked", **{key: result[key] for key in ("charged", "logged", "unlogged", "balance")})
    news = [text for kind, text in result["findings"].items() if text and kind not in woke]
    for kind, text in result["findings"].items():
        if text:
            woke[kind] = day
    if news:
        record["event"] = "; ".join(news)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", action="append", default=[], metavar="PRODUCT=PATH")
    parser.add_argument("--meter", action="append", default=[], metavar="PRODUCT=JSON")
    args = parser.parse_args()
    conf = config()
    overrides = {"db": dict(item.split("=", 1) for item in args.db),
                 "meter": {name: json.loads(value) for name, value in
                           (item.split("=", 1) for item in args.meter)}}
    reading = read(conf, overrides)
    result = assess(reading, conf)
    print(json.dumps({"reading": reading, **result}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
