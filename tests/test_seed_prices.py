"""Tests for scripts/seed_prices.py, on answers saved from the AGEN-RS comparator.

tests/fixtures/agen holds the comparator's answers for 17 Dec 2026, trimmed
to three plans: GEN-I's fixed plan (3491), Energija plus' plan whose
single-tariff price differs from VT/MT (717), and GEN-I's plan with an
extra monthly charge (3505).
"""

from datetime import date
import importlib.util
import json
from pathlib import Path
import sys

import pytest

from custom_components.mojelektro.prices import PriceList

from .conftest import FIXTURES

ROOT = Path(__file__).parent.parent
spec = importlib.util.spec_from_file_location(
    "seed_prices", ROOT / "scripts" / "seed_prices.py"
)
seed = importlib.util.module_from_spec(spec)
sys.modules["seed_prices"] = seed  # dataclasses look the module up
spec.loader.exec_module(seed)

DAY = date(2026, 12, 17)


def responses() -> dict[str, dict]:
    return {
        name: json.loads((FIXTURES / "agen" / f"{DAY}_{name}.json").read_text())
        for name in seed.scenarios()
    }


def test_solves_regulated_prices() -> None:
    regulated, _, _ = seed.solve(responses(), DAY)
    assert regulated == {
        "valid_from": "2026-12-17",
        "vat": 0.22,
        "network_energy": [0.02217, 0.01998, 0.01717, 0.01805, 0.01299],
        "network_power": [0.89208, 1.09233, 0.289, 0.02433, 0.00167],
        "ove_spte": [0.2585, 0.51708, 0.0, 0.0, 0.0],
        "efficiency": 0.0008,
        "market_operator": 0.00013,
        "excise": 0.00153,
    }


def test_solves_plan_prices() -> None:
    _, plans, problems = seed.solve(responses(), DAY)
    assert problems == []
    by_offer = {p["price"]["offer_id"]: p for p in plans}
    assert set(by_offer) == {3491, 717, 3505}

    fixed = by_offer[3491]
    assert fixed["id"] == "gen-i-fiksni-cenik-elektrike-za-dom-100-jedrska-energija"
    assert fixed["supplier"] == "GEN-I, d.o.o."
    assert fixed["name"] == "Fiksni cenik elektrike za dom (100% jedrska energija)"
    assert fixed["price"] == {
        "valid_from": "2025-10-23",
        "offer_id": 3491,
        "et": 0.1139,
        "vt": 0.1139,
        "mt": 0.1139,
        "surcharge": 0.0,
        "monthly_fee": 1.99,
    }
    assert by_offer[717]["price"]["et"] == 0.11378
    assert by_offer[717]["price"]["vt"] == 0.11382
    # the extra charge is a fixed 0.82 EUR a month
    assert by_offer[3505]["price"]["monthly_fee"] == 2.81
    assert by_offer[3505]["price"]["surcharge"] == 0.0


def test_skips_plans_that_dont_add_up() -> None:
    answers = responses()
    for offer in answers["check"]["offers"]:
        if offer["offer_id"] == 3491:
            offer["total"] += 1
    _, plans, problems = seed.solve(answers, DAY)
    assert {p["price"]["offer_id"] for p in plans} == {717, 3505}
    assert len(problems) == 1
    assert "(3491): prices don't add up" in problems[0]


def test_output_is_a_valid_price_list() -> None:
    regulated, plans, _ = seed.solve(responses(), DAY)
    result = seed.merge(None, [regulated], plans, DAY)
    price_list = PriceList(result)
    assert price_list.updated == DAY
    assert len(price_list.plans) == 3


def test_merge_keeps_history() -> None:
    regulated, plans, _ = seed.solve(responses(), DAY)
    plan = plans[0]
    older = dict(plan["price"], valid_from="2024-01-01", vt=0.2)
    existing = {
        "regulated": [dict(regulated, valid_from="2026-01-01", excise=0.001)],
        "plans": [dict(plan, prices=[older], last_seen="2025-01-01")],
    }
    same_again = dict(regulated, valid_from="2026-12-20")

    result = seed.merge(existing, [regulated, same_again], plans, DAY)

    # a period that changes nothing is dropped
    assert [r["valid_from"] for r in result["regulated"]] == [
        "2026-01-01",
        "2026-12-17",
    ]
    merged = next(p for p in result["plans"] if p["id"] == plan["id"])
    assert [p["valid_from"] for p in merged["prices"]] == [
        "2024-01-01",
        plan["price"]["valid_from"],
    ]
    assert merged["last_seen"] == "2026-12-17"


def test_merge_records_when_a_plan_was_listed() -> None:
    regulated, plans, _ = seed.solve(responses(), DAY)
    earlier = [dict(p, seen="2026-11-01") for p in plans[:1]]
    result = seed.merge(None, [regulated], earlier, DAY)
    assert result["plans"][0]["last_seen"] == "2026-11-01"


def test_merge_drops_repeated_prices() -> None:
    regulated, plans, _ = seed.solve(responses(), DAY)
    plan = plans[0]
    renewed = dict(plan, price=dict(plan["price"], valid_from="2027-01-01", offer_id=9))
    result = seed.merge(None, [regulated], [plan, renewed], DAY)
    merged = next(p for p in result["plans"] if p["id"] == plan["id"])
    assert merged["prices"] == [plan["price"]]


def test_merge_warns_about_changed_prices(capsys: pytest.CaptureFixture) -> None:
    regulated, plans, _ = seed.solve(responses(), DAY)
    plan = plans[0]
    existing = {
        "regulated": [regulated],
        "plans": [dict(plan, prices=[dict(plan["price"], vt=0.5)])],
    }
    result = seed.merge(existing, [regulated], plans, DAY)
    merged = next(p for p in result["plans"] if p["id"] == plan["id"])
    assert merged["prices"] == [plan["price"]]
    assert "without a new start date" in capsys.readouterr().err


def test_default_dates() -> None:
    assert seed.default_dates(DAY) == [
        date(2026, 9, 1),
        date(2026, 10, 1),
        date(2026, 11, 1),
        date(2026, 12, 1),
        date(2026, 12, 17),
        date(2027, 1, 1),
    ]


def test_query_uses_whole_numbers() -> None:
    params = seed.query(seed.scenarios()["check"], DAY)
    assert params["dateTime"] == "17.12.2026"
    assert params["billingPowerElectricityCB1SIMPLE"] == "4"
    assert params["yearlyUsageElectricityLoad"] == "3200"


def test_from_saved_responses(tmp_path: Path) -> None:
    output = tmp_path / "prices.json"
    assert (
        seed.main(
            [
                "--date",
                DAY.isoformat(),
                "--from-responses",
                str(FIXTURES / "agen"),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert len(PriceList(json.loads(output.read_text())).plans) == 3
