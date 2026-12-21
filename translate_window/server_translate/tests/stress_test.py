"""Test obciążeniowy serwera tłumaczeń (tylko biblioteka standardowa).

Zwiększa stopniowo liczbę równoległych klientów i zasypuje serwer mieszanką
coraz cięższych zapytań: długie teksty, tłumaczenia przez pivot (X->en->Y),
ogromne payloady z dodatkowymi polami, unicode, a do tego trochę śmieci
(zły JSON, brakujące pola, nieznane języki). Po każdej fazie wypisuje
statystyki i wskazuje moment, w którym serwer zaczyna się krztusić.

Użycie:
    .venv/bin/python tests/stress_test.py
    .venv/bin/python tests/stress_test.py --url http://localhost:8000 \
        --levels 4,16,64,128,256 --duration 20 --timeout 60
"""
import argparse
import json
import random
import statistics
import string
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

SENTENCES = [
    "The quick brown fox jumps over the lazy dog.",
    "Machine translation has improved dramatically over the last decade.",
    "Please make sure that all the documents are signed before Friday.",
    "I would like to order a large pizza with extra cheese and mushrooms.",
    "The weather forecast predicts heavy rain and strong winds tomorrow.",
    "Our server should handle thousands of requests without breaking a sweat.",
    "She has been working on this project for almost three years now.",
    "If you have any questions, do not hesitate to contact our support team.",
    "The museum is closed on Mondays, but open late on Thursdays.",
    "Researchers discovered a new species of frog in the rainforest.",
    "Despite the delays, the train arrived at the station on time.",
    "Neural networks require a lot of data and computational power.",
]


# --------------------------------------------------------------------------- #
# Generatory payloadów
# --------------------------------------------------------------------------- #
def text_of(n_sentences: int) -> str:
    return " ".join(random.choice(SENTENCES) for _ in range(n_sentences))


def make_payload(langs: list[str]) -> tuple[str, bytes, dict | None]:
    """Zwraca (rodzaj, ciało żądania, oczekiwany payload albo None)."""
    pivot_pairs = [(a, b) for a in langs for b in langs if a != b and "en" not in (a, b)]
    kind = random.choices(
        ["short", "medium", "long", "huge", "pivot", "fat_json", "unicode",
         "bad_json", "missing", "unknown_lang"],
        weights=[20, 20, 15, 5, 10, 8, 7, 5, 5, 5],
    )[0]

    lang_to = random.choice([l for l in langs if l != "en"] or ["en"])
    p: dict = {"language_from": "en", "language_to": lang_to}

    if kind == "short":
        p["text"] = text_of(random.randint(1, 3))
    elif kind == "medium":
        p["text"] = text_of(random.randint(10, 30))
    elif kind == "long":
        p["text"] = "\n\n".join(text_of(15) for _ in range(random.randint(5, 15)))
    elif kind == "huge":
        p["text"] = "\n\n".join(text_of(20) for _ in range(random.randint(30, 60)))
    elif kind == "pivot":
        if pivot_pairs:
            p["language_from"], p["language_to"] = random.choice(pivot_pairs)
        p["text"] = text_of(random.randint(10, 40))  # tekst EN, ale i tak mieli model
    elif kind == "fat_json":
        p["text"] = text_of(5)
        p["meta"] = {
            f"k{i}": "".join(random.choices(string.ascii_letters, k=200))
            for i in range(500)
        }
        p["list"] = list(range(5000))
    elif kind == "unicode":
        p["text"] = " ".join(
            random.choice(SENTENCES) + " 🚀🔥 zażółć gęślą jaźń 日本語 ñ"
            for _ in range(random.randint(5, 20))
        )
    elif kind == "bad_json":
        return kind, b'{"language_from": "en", "text": "oops', None
    elif kind == "missing":
        return kind, json.dumps({"language_from": "en", "text": 123}).encode(), None
    elif kind == "unknown_lang":
        p["language_to"] = "xx"
        p["text"] = text_of(2)
        return kind, json.dumps(p).encode(), None

    p["request_id"] = random.randint(0, 10**9)
    return kind, json.dumps(p).encode(), p


EXPECTED_ERROR = {"bad_json": 400, "missing": 400, "unknown_lang": 422}


# --------------------------------------------------------------------------- #
# Wykonanie pojedynczego żądania
# --------------------------------------------------------------------------- #
def send(base: str, timeout: float, langs: list[str]) -> dict:
    kind, body, expected = make_payload(langs)
    req = urllib.request.Request(
        f"{base}/translate", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    t0 = time.perf_counter()
    status, resp, err = None, None, None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, resp = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, resp = e.code, e.read()
    except TimeoutError:
        err = "timeout"
    except urllib.error.URLError as e:
        err = "timeout" if isinstance(e.reason, TimeoutError) else f"conn:{type(e.reason).__name__}"
    except Exception as e:  # noqa: BLE001 - zbieramy wszystko do statystyk
        err = type(e).__name__
    dt = time.perf_counter() - t0

    ok = False
    if err is None:
        if kind in EXPECTED_ERROR:
            ok = status == EXPECTED_ERROR[kind]
            if not ok:
                err = f"oczekiwano {EXPECTED_ERROR[kind]}, jest {status}"
        elif status == 200:
            try:
                data = json.loads(resp)
                same = {k: v for k, v in data.items() if k != "text"} == {
                    k: v for k, v in expected.items() if k != "text"
                }
                ok = same and isinstance(data.get("text"), str) and data["text"] != ""
                if not ok:
                    err = "zmienione pola / pusty tekst"
            except Exception:  # noqa: BLE001
                err = "niepoprawna odpowiedź JSON"
        else:
            err = f"HTTP {status}"
    return {"kind": kind, "ok": ok, "err": err, "dt": dt, "bytes": len(body)}


# --------------------------------------------------------------------------- #
# Faza obciążenia
# --------------------------------------------------------------------------- #
def run_phase(base: str, workers: int, duration: float, timeout: float,
              langs: list[str]) -> list[dict]:
    results: list[dict] = []
    lock = threading.Lock()
    stop_at = time.perf_counter() + duration

    def worker():
        while time.perf_counter() < stop_at:
            r = send(base, timeout, langs)
            with lock:
                results.append(r)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for _ in range(workers):
            ex.submit(worker)
    return results


def pct(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * p))]


def report(workers: int, results: list[dict], wall: float) -> dict:
    lat = [r["dt"] for r in results]
    ok_lat = [r["dt"] for r in results if r["ok"]]
    fails = [r for r in results if not r["ok"]]
    fail_rate = len(fails) / len(results) if results else 1.0
    mb = sum(r["bytes"] for r in results) / 1e6

    print(f"\n=== {workers} równoległych klientów — {len(results)} żądań w {wall:.1f}s ===")
    print(f"  przepustowość : {len(results) / wall:7.2f} req/s   wysłano {mb:.1f} MB")
    print(f"  sukcesy       : {len(results) - len(fails)}  błędy: {len(fails)} ({fail_rate:.1%})")
    if lat:
        print(f"  latencja [s]  : p50={pct(lat, .5):.2f}  p95={pct(lat, .95):.2f}  "
              f"p99={pct(lat, .99):.2f}  max={max(lat):.2f}  "
              f"śr={statistics.mean(lat):.2f}")
    by_kind: dict[str, list[float]] = {}
    for r in results:
        by_kind.setdefault(r["kind"], []).append(r["dt"])
    print("  wg rodzaju    : " + "  ".join(
        f"{k}={len(v)}×{statistics.median(v):.2f}s" for k, v in sorted(by_kind.items())
    ))
    if fails:
        print("  przyczyny     : " + ", ".join(
            f"{e}×{n}" for e, n in Counter(r["err"] for r in fails).most_common(6)
        ))
    return {"workers": workers, "fail_rate": fail_rate,
            "p95": pct(ok_lat, .95) if ok_lat else float("inf"),
            "rps": len(results) / wall}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--levels", default="4,16,32,64,128,256",
                    help="liczby równoległych klientów w kolejnych fazach")
    ap.add_argument("--duration", type=float, default=20, help="czas fazy [s]")
    ap.add_argument("--timeout", type=float, default=60, help="timeout żądania [s]")
    ap.add_argument("--choke-p95", type=float, default=10.0,
                    help="p95 [s], powyżej którego uznajemy, że serwer się krztusi")
    ap.add_argument("--choke-errors", type=float, default=0.05,
                    help="odsetek błędów, powyżej którego serwer się krztusi")
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()
    random.seed(args.seed)

    try:
        with urllib.request.urlopen(f"{args.url}/health", timeout=5) as r:
            langs = json.loads(r.read())["languages"]
    except Exception as e:  # noqa: BLE001
        print(f"Serwer pod {args.url} nie odpowiada: {e}")
        return 2
    if "en" not in langs or len(langs) < 2:
        print(f"Potrzebny jest co najmniej model en->X, zainstalowane: {langs}")
        return 2
    print(f"Języki na serwerze: {', '.join(langs)}")

    summary = []
    choked_at = None
    for workers in (int(x) for x in args.levels.split(",")):
        t0 = time.perf_counter()
        results = run_phase(args.url, workers, args.duration, args.timeout, langs)
        s = report(workers, results, time.perf_counter() - t0)
        summary.append(s)
        if s["fail_rate"] > args.choke_errors or s["p95"] > args.choke_p95:
            choked_at = workers
            print(f"\n>>> Serwer krztusi się przy {workers} klientach "
                  f"(błędy {s['fail_rate']:.1%}, p95 {s['p95']:.2f}s)")
            break

    print("\n=== Podsumowanie ===")
    print(f"{'klienci':>8} {'req/s':>8} {'p95 [s]':>8} {'błędy':>7}")
    for s in summary:
        print(f"{s['workers']:>8} {s['rps']:>8.2f} {s['p95']:>8.2f} {s['fail_rate']:>7.1%}")
    best = max(summary, key=lambda s: s["rps"])
    print(f"\nNajwyższa przepustowość: {best['rps']:.2f} req/s przy {best['workers']} klientach")
    if choked_at is None:
        print("Serwer wytrzymał wszystkie poziomy — zwiększ --levels lub --duration.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
