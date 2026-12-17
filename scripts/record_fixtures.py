"""Record real Moj Elektro API responses as test fixtures.

Reads MOJELEKTRO_TOKEN and MOJELEKTRO_METER_ID from .env (never committed),
fetches the data the tests need and writes it to tests/fixtures/, with the
meter ID, GSRNs, names, addresses and contract numbers replaced by fake ones.

The API allows 5 requests a second, so requests are spaced out. Run it from
the repository root:

    python scripts/record_fixtures.py
"""

from __future__ import annotations

from datetime import date, timedelta
import json
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
API_BASE = "https://api.informatika.si/mojelektro/v1"

# Days of history recorded: the 60-day statistics backfill plus a margin
HISTORY_DAYS = 70
# The API refuses ranges where start and end are more than 35 days apart
MAX_RANGE_DAYS = 35

FAKE_METER_ID = "3-12345678"
FAKE_GSRN_PREFIX = "38300000000000"  # + 4 digits

READING_TYPES_15MIN = (
    "32.0.2.4.1.2.12.0.0.0.0.0.0.0.0.3.72.0",  # A+
    "32.0.2.4.19.2.12.0.0.0.0.0.0.0.0.3.72.0",  # A-
)
READING_TYPES_DAILY = (
    "32.0.4.1.1.2.12.0.0.0.0.0.0.0.0.3.72.0",  # A+ T0
    "32.0.4.1.1.2.12.0.0.0.0.1.0.0.0.3.72.0",  # A+ T1
    "32.0.4.1.1.2.12.0.0.0.0.2.0.0.0.3.72.0",  # A+ T2
    "32.0.4.1.19.2.12.0.0.0.0.0.0.0.0.3.72.0",  # A- T0
    "32.0.4.1.19.2.12.0.0.0.0.1.0.0.0.3.72.0",  # A- T1
    "32.0.4.1.19.2.12.0.0.0.0.2.0.0.0.3.72.0",  # A- T2
)

# Keys holding personal data, replaced wherever they appear
PERSONAL_KEYS = {
    "naslov": "Testna ulica 1, 1000 Ljubljana",
    "davcnaSt": "12345678",
    "maticnaSt": "1234567000",
    "kontaktSms": "+38640000000",
    "kontaktEmail": "test@example.com",
    "stPogodbeOUporabiSistema": "1000000-1",
    "stevilkaSzP": 1000000,
    "tovarniskaStevilkaMkn": "10000000",
    "rtp": "RTP TEST",
    "sn": "SN TEST",
    "tp": "TP TEST",
    "nn": "NN TEST",
}
# Objects whose 'naziv' is a person's name (a supplier's name is kept)
PERSON_OBJECTS = {"lastnik", "naslovnik", "placnikAliProdajalec"}


def load_env() -> dict[str, str]:
    env_file = ROOT / ".env"
    if not env_file.exists():
        sys.exit("Missing .env: copy .env.example to .env and fill it in.")
    values = {}
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    for key in ("MOJELEKTRO_TOKEN", "MOJELEKTRO_METER_ID"):
        if not values.get(key):
            sys.exit(f"{key} is not set in .env")
    return values


class Recorder:
    def __init__(self, token: str, meter_id: str) -> None:
        self.token = token
        self.meter_id = meter_id
        # Real identifier -> fake one, filled in as identifiers are seen
        self.replacements: dict[str, str] = {meter_id: FAKE_METER_ID}
        # Personal strings seen, which must not appear in any fixture
        self.personal: set[str] = {token}
        self.manifest: list[dict] = []

    def get(self, path: str, params: list[tuple[str, str]] | None = None):
        time.sleep(0.5)  # stay under the 5 requests/second limit
        url = f"{API_BASE}/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url, headers={"accept": "application/json", "X-API-TOKEN": self.token}
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as err:
            body = err.read()
            try:
                return err.code, json.loads(body) if body else None
            except ValueError:
                return err.code, body.decode(errors="replace")

    def fake_gsrn(self, gsrn: str) -> str:
        if gsrn not in self.replacements:
            count = sum(1 for v in self.replacements.values() if v.startswith("383"))
            self.replacements[gsrn] = f"{FAKE_GSRN_PREFIX}{count + 1:04d}"
        return self.replacements[gsrn]

    def scrub(self, value, key: str | None = None, parent: str | None = None):
        """Replace identifiers and personal data, recursively."""
        if isinstance(value, dict):
            return {k: self.scrub(v, k, key) for k, v in value.items()}
        if isinstance(value, list):
            return [self.scrub(v, key, parent) for v in value]
        if value in (None, "") or isinstance(value, bool):
            return value
        if key is not None and key.lower().startswith("gsrn"):
            return self.fake_gsrn(str(value))
        if key in PERSONAL_KEYS:
            self.personal.add(str(value))
            return PERSONAL_KEYS[key]
        if key == "naziv" and (parent in PERSON_OBJECTS or parent is None):
            self.personal.add(str(value))
            return "TESTNI UPORABNIK"
        if isinstance(value, str):
            for real, fake in self.replacements.items():
                value = value.replace(real, fake)
        return value

    def save(self, name: str, path: str, params, status: int, body) -> None:
        body = self.scrub(body)
        # Readings are long, so they are written one block per line
        indent = None if path == "meter-readings" else 1
        text = json.dumps(body, ensure_ascii=False, indent=indent, sort_keys=True)
        if indent is None:
            text = text.replace('{"intervalReadings"', '\n{"intervalReadings"')
        text += "\n"
        (FIXTURES / f"{name}.json").write_text(text)
        query = [(k, self.scrub(v)) for k, v in (params or [])]
        self.manifest.append(
            {
                "file": f"{name}.json",
                "path": self.scrub(path),
                "query": query,
                "status": status,
            }
        )
        print(f"{status} {name}")

    def record(self, name: str, path: str, params=None, expect: int = 200):
        status, body = self.get(path, params)
        if status != expect:
            sys.exit(f"{path}: expected HTTP {expect}, got {status}: {body}")
        self.save(name, path, params, status, body)
        return body

    def check_clean(self) -> None:
        """Fail if anything personal or real made it into a fixture."""
        secrets = {s for s in self.personal | set(self.replacements) if len(s) >= 4}
        for file in FIXTURES.glob("*.json"):
            text = file.read_text()
            for secret in secrets:
                if secret in text:
                    sys.exit(f"{file.name} still contains personal data")


def readings_params(meter_id, start: date, end: date, reading_types):
    return [
        ("usagePoint", meter_id),
        ("startTime", start.isoformat()),
        ("endTime", end.isoformat()),
        *(("option", f"ReadingType={rt}") for rt in reading_types),
    ]


def main() -> None:
    env = load_env()
    meter_id = env["MOJELEKTRO_METER_ID"]
    recorder = Recorder(env["MOJELEKTRO_TOKEN"], meter_id)
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for old in FIXTURES.glob("*.json"):
        old.unlink()

    today = date.today()
    first = today - timedelta(days=HISTORY_DAYS)
    middle = today - timedelta(days=MAX_RANGE_DAYS)

    mesto = recorder.record("merilno_mesto", f"merilno-mesto/{meter_id}")
    gsrn = next(
        tocka["gsrn"]
        for tocka in mesto.get("merilneTocke", [])
        if tocka.get("vrsta") == "OMTO"
    )
    recorder.record("merilna_tocka", f"merilna-tocka/{gsrn}")

    # 15-minute data: endTime is exclusive, so these two ranges meet exactly
    for start, end in ((first, middle), (middle, today)):
        recorder.record(
            f"meter_readings_15min_{start}_{end}",
            "meter-readings",
            readings_params(meter_id, start, end, READING_TYPES_15MIN),
        )
    # Daily registers: endTime is inclusive
    for start, end in ((first, middle - timedelta(days=1)), (middle, today)):
        recorder.record(
            f"meter_readings_daily_{start}_{end}",
            "meter-readings",
            readings_params(meter_id, start, end, READING_TYPES_DAILY),
        )
    # What the API answers when a range is too long
    recorder.record(
        "error_invalid_interval",
        "meter-readings",
        readings_params(
            meter_id, today - timedelta(days=MAX_RANGE_DAYS + 1), today,
            READING_TYPES_15MIN,
        ),
        expect=400,
    )

    (FIXTURES / "recording.json").write_text(
        json.dumps(
            {
                "recorded_on": today.isoformat(),
                "meter_id": FAKE_METER_ID,
                "responses": recorder.manifest,
            },
            indent=1,
        )
        + "\n"
    )
    recorder.check_clean()
    print(f"Recorded {len(recorder.manifest)} responses on {today}")


if __name__ == "__main__":
    main()
