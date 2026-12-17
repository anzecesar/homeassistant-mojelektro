#!/usr/bin/env python3
"""Seed custom_components/mojelektro/prices.json from the AGEN-RS comparator.

The Slovenian energy agency's "Primerjalnik stroškov oskrbe"
(https://www.agen-rs.si/primerjalnik) lists every supplier's standard
household price list. It has no documented API and shows yearly totals,
not unit prices, so this script asks it for a few made-up yearly
consumptions and solves the unit prices from the differences:

- the supplier's energy price: single tariff (ET), high (VT) and low (MT)
- the supplier's fixed monthly fee and other surcharges
- the regulated network charge (omrežnina): an energy price for each of
  the 5 time blocks and a power price per kW of contracted power
- the OVE/SPTE contribution, per kW of contracted power in each block
- the other contributions and excise duty, per kWh, and VAT

Every plan is then checked against one more, unrelated calculation; a plan
whose prices don't reproduce the comparator's total is left out.

Only fixed per-kWh plans are included: dynamic, multi-tariff,
self-sufficiency, conditional and special offers are not requested.

The output keeps the history already in the file: a plan's prices are
stored by the date they apply from, so a run never changes past costs.

Usage:
    python scripts/seed_prices.py                  # today and nearby months
    python scripts/seed_prices.py --date 2027-01-01 --date 2026-12-01
    python scripts/seed_prices.py --save-responses tests/fixtures/agen

Makes about 13 requests per date, one a second.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "custom_components" / "mojelektro" / "prices.json"

URL = "https://aplikacije.agen-rs.si/web/primerjalnikponudb/domov"
PORTLET = {
    "p_p_id": "Kalkulator_WAR_maloprodajnitrgportlet",
    "p_p_lifecycle": "2",
    "p_p_state": "normal",
    "p_p_mode": "view",
    "p_p_cacheability": "cacheLevelPage",
    "p_p_col_id": "column-1",
    "p_p_col_count": "2",
    "p_p_resource_id": "toolbarUrlCall",
}
REQUEST_SPACING = 1.0  # seconds between requests
SCHEMA_VERSION = 1
SOURCE = "AGEN-RS Primerjalnik stroškov oskrbe, https://www.agen-rs.si/primerjalnik"

# Made-up yearly consumption. Totals stay at or under 10,000 kWh: some
# plans are only offered up to a limit.
TOTAL = 10000.0
HALF = 5000.0
POWER = 5.0  # kW, contracted power in every block
POWER_STEP = 10.0  # kW added to one block to find its power price
CHECK = {  # an unrelated household, to check the solved prices
    "vt": 1830.0,
    "mt": 1370.0,
    "blocks": (410.0, 1120.0, 960.0, 540.0, 170.0),
    "power": (4.0, 5.0, 6.0, 7.0, 8.0),  # whole kW: decimals give HTTP 500
}
TOLERANCE = 0.06  # EUR a year; the comparator rounds each item to cents

# Supplier items that are not energy: solved as a fixed yearly amount plus
# an amount per kWh
SUPPLIER_EXTRAS = (
    "PAVSAL",
    "DRUGI_DODATEK",
    "ENERGIJSKI_DODATEK",
    "MOCNOSTNI_DODATEK",
)
PER_KWH_LEVIES = {
    "efficiency": "PRISPEVEK_ENRG_UC",
    "market_operator": "PRISPEVEK_DEL_OP_TRG",
    "excise": "TROSARINA",
}


@dataclass(frozen=True)
class Usage:
    """A yearly consumption to ask the comparator about."""

    vt: float
    mt: float
    blocks: tuple[float, ...]
    power: tuple[float, ...]

    @property
    def total(self) -> float:
        return self.vt + self.mt


def scenarios() -> dict[str, Usage]:
    """The consumptions the prices are solved from."""
    base_power = (POWER,) * 5

    def block_only(index: int, kwh: float = TOTAL) -> tuple[float, ...]:
        return tuple(kwh if i == index else 0.0 for i in range(5))

    result = {
        # everything in VT and in block 1
        "base": Usage(TOTAL, 0.0, block_only(0), base_power),
        # everything in MT
        "low": Usage(0.0, TOTAL, block_only(0), base_power),
        # half the consumption, for the fixed part of supplier items
        "half": Usage(HALF, 0.0, block_only(0, HALF), base_power),
    }
    for i in range(1, 5):
        result[f"block{i + 1}"] = Usage(TOTAL, 0.0, block_only(i), base_power)
    for i in range(5):
        power = tuple(POWER + POWER_STEP if j == i else POWER for j in range(5))
        result[f"power{i + 1}"] = Usage(TOTAL, 0.0, block_only(0), power)
    result["check"] = Usage(CHECK["vt"], CHECK["mt"], CHECK["blocks"], CHECK["power"])
    return result


def _number(value: float) -> str:
    return f"{value:g}"


def query(usage: Usage, day: date) -> dict[str, str]:
    """Query parameters for one calculation, as the comparator sends them."""
    params = {
        "consumptionType": "1",  # household
        "energyType": "1",  # electricity
        "usageChoice": "SIMPLE",
        "filter[start]": "0",
        "filter[limit]": "1000",
        "filter[filterState]": "[]",
        "filter[buttonState]": "eur",
        "filter[sortField]": "id",
        "filter[direction]": "asc",
        "filter[buttonStateActivity]": "false",
        "toolBarType": "CALCULATION",
        "isAutoFilling": "false",
        "dynamicPricesChoiceCheck": "false",
        "multiTariffChoiceCheck": "false",
        "selfSufficiencyChoiceCheck": "false",
        "ssNetMeteringChoiceCheck": "false",
        "ssStaticPricesChoiceCheck": "false",
        "ssDynamicPricesChoiceCheck": "false",
        "conditionalOffersCheck": "false",
        "conditionalOffersCheckList": "[]",
        "specialOffersCheck": "false",
        "specialOffersSelectedOptionList": "[]",
        "specialOffersDrugoList": "[]",
        "yearlyProfileId": "49",
        "yearlyEnergyOutput": "",
        "billingPowerElectricity": _number(usage.power[0]),
        "yearlyUsageElectricityLoad": _number(usage.total),
        "yearlyUsageElectricityVTSIMPLE": _number(usage.vt),
        "yearlyUsageElectricityMTSIMPLE": _number(usage.mt),
        "dateTime": day.strftime("%d.%m.%Y"),
    }
    for i in range(5):
        params[f"billingPowerElectricityCB{i + 1}SIMPLE"] = _number(usage.power[i])
        params[f"yearlyUsageElectricityCB{i + 1}SIMPLE"] = _number(usage.blocks[i])
    return params


def fetch(usage: Usage, day: date) -> dict:
    """Ask the comparator for one calculation; returns the trimmed answer."""
    url = URL + "?" + urllib.parse.urlencode({**PORTLET, **query(usage, day)})
    request = urllib.request.Request(
        url, headers={"User-Agent": "homeassistant-mojelektro price seeder"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return trim(json.load(response))


def trim(response: dict) -> dict:
    """Keep only what the prices are solved from."""
    offers = []
    for offer in response.get("calcCollection") or []:
        items = offer.get("kategorijeInPostavkeIzracunMap") or {}
        offers.append(
            {
                "offer_id": offer["ponudba"]["_PonudbeId"],
                "name": offer["ponudba"]["_Naziv"],
                "valid_from": offer["ponudba"]["_VeljaOd"],
                "supplier": offer["dobavitelj"]["_NazivKrajsi"],
                "method": offer["nacinObracuna"],
                "total": offer["znesekLetniBrezDDV"],
                "items": {
                    key: {
                        "amount": item.get("vrednostBrezDDV", 0.0),
                        "vat": item.get("vrednostDDV"),
                    }
                    for key, item in items.items()
                    if not item.get("jeKategorija")
                },
            }
        )
    return {"offers": offers}


# --- solving ---------------------------------------------------------------


class SolveError(Exception):
    """The answers don't add up."""


def _offers(response: dict) -> dict[tuple[int, str], dict]:
    return {(o["offer_id"], o["method"]): o for o in response["offers"]}


def _item(offer: dict, key: str) -> float:
    return float(offer["items"].get(key, {}).get("amount") or 0.0)


def _any_offer(responses: dict[str, dict], method: str) -> tuple[int, str]:
    """An offer present in every answer, to read the regulated items from."""
    common = None
    for response in responses.values():
        keys = {k for k in _offers(response) if k[1] == method}
        common = keys if common is None else common & keys
    if not common:
        raise SolveError("no plan appears in every answer")
    return min(common)


def solve_regulated(responses: dict[str, dict]) -> dict:
    """Network charges, contributions and excise duty, without VAT."""
    key = _any_offer(responses, "DVOTARIFNO")
    get = {name: _offers(r)[key] for name, r in responses.items()}

    network_power = []
    for i in range(5):
        diff = _item(get[f"power{i + 1}"], "OMREZNINA") - _item(
            get["base"], "OMREZNINA"
        )
        network_power.append(diff / (POWER_STEP * 12))
    ove = []
    for i in range(5):
        diff = _item(get[f"power{i + 1}"], "PRISPEVEK_OVE_SPTE") - _item(
            get["base"], "PRISPEVEK_OVE_SPTE"
        )
        ove.append(diff / (POWER_STEP * 12))

    power_cost = sum(p * POWER * 12 for p in network_power)
    block1 = (_item(get["base"], "OMREZNINA") - power_cost) / TOTAL
    network_energy = [block1]
    for i in range(2, 6):
        diff = _item(get[f"block{i}"], "OMREZNINA") - _item(get["base"], "OMREZNINA")
        network_energy.append(block1 + diff / TOTAL)

    levies = {
        name: _item(get["base"], item) / TOTAL for name, item in PER_KWH_LEVIES.items()
    }
    vat = get["base"]["items"].get("OMREZNINA", {}).get("vat")
    return {
        "vat": round(float(vat) / 100, 4) if vat is not None else 0.22,
        "network_energy": [round(v, 5) for v in network_energy],
        "network_power": [round(v, 5) for v in network_power],
        "ove_spte": [round(v, 5) for v in ove],
        **{name: round(v, 6) for name, v in levies.items()},
        "_ove_fixed": _item(get["base"], "PRISPEVEK_OVE_SPTE")
        - sum(v * POWER * 12 for v in ove),
    }


def solve_plan(responses: dict[str, dict], offer_id: int) -> dict:
    """A plan's own prices, without VAT."""

    def get(name: str, method: str) -> dict:
        return _offers(responses[name])[(offer_id, method)]

    single = _item(get("base", "ENOTARIFNO"), "ZNESEK_EE") / TOTAL
    high = _item(get("base", "DVOTARIFNO"), "ZNESEK_EE") / TOTAL
    low = _item(get("low", "DVOTARIFNO"), "ZNESEK_EE") / TOTAL

    monthly_fee = 0.0
    per_kwh = 0.0
    for item in SUPPLIER_EXTRAS:
        full = _item(get("base", "DVOTARIFNO"), item)
        half = _item(get("half", "DVOTARIFNO"), item)
        rate = (full - half) / (TOTAL - HALF)
        monthly_fee += (full - rate * TOTAL) / 12
        per_kwh += rate
    return {
        "offer_id": offer_id,
        "et": round(single, 5),
        "vt": round(high, 5),
        "mt": round(low, 5),
        "surcharge": round(per_kwh, 5),
        "monthly_fee": round(monthly_fee, 4),
    }


def predict(plan: dict, regulated: dict, usage: Usage, method: str) -> float:
    """A yearly total without VAT, as the comparator would calculate it."""
    if method == "ENOTARIFNO":
        energy = plan["et"] * usage.total
    else:
        energy = plan["vt"] * usage.vt + plan["mt"] * usage.mt
    supplier = energy + plan["surcharge"] * usage.total + plan["monthly_fee"] * 12
    network = sum(
        regulated["network_energy"][i] * usage.blocks[i]
        + regulated["network_power"][i] * usage.power[i] * 12
        for i in range(5)
    )
    ove = (
        sum(regulated["ove_spte"][i] * usage.power[i] * 12 for i in range(5))
        + regulated["_ove_fixed"]
    )
    levies = sum(regulated[name] for name in PER_KWH_LEVIES) * usage.total
    return supplier + network + ove + levies


def _slug(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _supplier_slug(supplier: str) -> str:
    """'PETROL d.d., Ljubljana' -> 'petrol', 'ECE d.o.o.' -> 'ece'."""
    name = supplier.split(",")[0]
    name = re.sub(r"\s+(d\.\s*o\.\s*o\.|d\.\s*d\.)\s*$", "", name, flags=re.I)
    return _slug(name)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _valid_from(text: str) -> str:
    """'Mar 1, 2025 12:00:00 AM' -> '2025-03-01'."""
    month, day, year = re.match(r"(\w{3}) (\d+), (\d{4})", text).groups()
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return date(int(year), months.index(month) + 1, int(day)).isoformat()


def solve(responses: dict[str, dict], day: date) -> tuple[dict, list[dict], list[str]]:
    """Solve one date's answers. Returns (regulated, plans, problems)."""
    regulated = solve_regulated(responses)
    plans: list[dict] = []
    problems: list[str] = []
    check = scenarios()["check"]
    offers_in_check = _offers(responses["check"])

    offer_ids = sorted(
        {
            offer_id
            for offer_id, method in _offers(responses["base"])
            if all(
                (offer_id, m) in _offers(r)
                for r in responses.values()
                for m in ("ENOTARIFNO", "DVOTARIFNO")
            )
        }
    )
    for offer_id in offer_ids:
        info = _offers(responses["base"])[(offer_id, "DVOTARIFNO")]
        label = f"{_clean(info['supplier'])}: {_clean(info['name'])} ({offer_id})"
        try:
            prices = solve_plan(responses, offer_id)
        except (KeyError, ZeroDivisionError) as err:
            problems.append(f"{label}: missing data ({err})")
            continue
        wrong = []
        for method in ("ENOTARIFNO", "DVOTARIFNO"):
            expected = offers_in_check[(offer_id, method)]["total"]
            got = predict(prices, regulated, check, method)
            if abs(got - expected) > TOLERANCE:
                wrong.append(f"{method} {got:.2f} != {expected:.2f}")
        if wrong:
            problems.append(f"{label}: prices don't add up: {', '.join(wrong)}")
            continue
        supplier = _clean(info["supplier"])
        name = _clean(info["name"])
        plans.append(
            {
                "id": f"{_supplier_slug(supplier)}-{_slug(name)}",
                "supplier": supplier,
                "name": name,
                "seen": day.isoformat(),
                "price": {
                    "valid_from": _valid_from(info["valid_from"]),
                    **prices,
                },
            }
        )
    del regulated["_ove_fixed"]
    regulated["valid_from"] = day.isoformat()
    return regulated, plans, problems


# --- merging ---------------------------------------------------------------


def _same(a: dict, b: dict, ignore: tuple[str, ...]) -> bool:
    return {k: v for k, v in a.items() if k not in ignore} == {
        k: v for k, v in b.items() if k not in ignore
    }


def merge(
    existing: dict | None, regulated: list[dict], plans: list[dict], today: date
) -> dict:
    """Add solved prices to the file's history."""
    existing = existing or {}
    periods = {p["valid_from"]: p for p in existing.get("regulated", [])}
    for period in regulated:
        periods[period["valid_from"]] = period
    merged_regulated: list[dict] = []
    for valid_from in sorted(periods):
        period = periods[valid_from]
        if merged_regulated and _same(merged_regulated[-1], period, ("valid_from",)):
            continue  # unchanged since the previous period
        merged_regulated.append(period)

    by_id = {
        p["id"]: dict(p, prices=list(p["prices"])) for p in existing.get("plans", [])
    }
    for plan in plans:
        entry = by_id.setdefault(
            plan["id"],
            {
                "id": plan["id"],
                "supplier": plan["supplier"],
                "name": plan["name"],
                "prices": [],
            },
        )
        entry.update(
            supplier=plan["supplier"],
            name=plan["name"],
            last_seen=max(entry.get("last_seen", ""), plan["seen"]),
        )
        price = plan["price"]
        prices = {p["valid_from"]: p for p in entry["prices"]}
        old = prices.get(price["valid_from"])
        if old and not _same(old, price, ("offer_id",)):
            print(
                f"warning: {plan['id']} changed prices from {price['valid_from']} "
                "without a new start date; the new prices replace the old ones",
                file=sys.stderr,
            )
        prices[price["valid_from"]] = price
        entry["prices"] = []
        for valid_from in sorted(prices):
            if entry["prices"] and _same(
                entry["prices"][-1], prices[valid_from], ("valid_from", "offer_id")
            ):
                continue  # the same prices again, e.g. a renewed offer
            entry["prices"].append(prices[valid_from])

    return {
        "version": SCHEMA_VERSION,
        "source": SOURCE,
        "updated": today.isoformat(),
        "note": "Prices in EUR without VAT. Generated by scripts/seed_prices.py.",
        "regulated": merged_regulated,
        "plans": sorted(by_id.values(), key=lambda p: (p["supplier"], p["name"])),
    }


# --- command line ----------------------------------------------------------


def default_dates(today: date) -> list[date]:
    """The 1st of the last three months, today, next month and next year."""
    days = {today}
    year, month = today.year, today.month
    for offset in range(-3, 2):
        y, m = divmod(month - 1 + offset, 12)
        days.add(date(year + y, m + 1, 1))
    days.add(date(today.year + 1, 1, 1))
    return sorted(days)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--date",
        action="append",
        type=date.fromisoformat,
        help="date to ask prices for (YYYY-MM-DD); repeat for more",
    )
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument(
        "--save-responses",
        type=Path,
        help="also write the trimmed answers to this directory",
    )
    parser.add_argument(
        "--from-responses",
        type=Path,
        help="solve saved answers instead of asking the comparator",
    )
    args = parser.parse_args(argv)
    today = date.today()
    days = args.date or default_dates(today)

    all_regulated: list[dict] = []
    all_plans: list[dict] = []
    failed = False
    for day in days:
        responses: dict[str, dict] = {}
        for name, usage in scenarios().items():
            saved = (args.from_responses or Path()) / f"{day.isoformat()}_{name}.json"
            if args.from_responses:
                responses[name] = json.loads(saved.read_text())
                continue
            print(f"{day} {name}", file=sys.stderr)
            responses[name] = fetch(usage, day)
            time.sleep(REQUEST_SPACING)
            if args.save_responses:
                args.save_responses.mkdir(parents=True, exist_ok=True)
                path = args.save_responses / saved.name
                path.write_text(
                    json.dumps(responses[name], ensure_ascii=False, indent=1) + "\n"
                )
        try:
            regulated, plans, problems = solve(responses, day)
        except SolveError as err:
            print(f"{day}: {err}", file=sys.stderr)
            failed = True
            continue
        for problem in problems:
            print(f"{day}: skipped {problem}", file=sys.stderr)
        print(f"{day}: {len(plans)} plans", file=sys.stderr)
        all_regulated.append(regulated)
        all_plans.extend(plans)

    if not all_regulated:
        return 1
    existing = json.loads(args.output.read_text()) if args.output.exists() else None
    result = merge(existing, all_regulated, all_plans, today)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(
        f"Wrote {len(result['plans'])} plans and {len(result['regulated'])} "
        f"regulated periods to {args.output}",
        file=sys.stderr,
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
