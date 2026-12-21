"""Test równoległości i izolacji klientów (tylko biblioteka standardowa).

1. Tłumaczy N różnych tekstów po kolei -> tłumaczenia wzorcowe + czas sekwencyjny.
2. Wysyła te same teksty naraz (każdy kilka razy, w losowej kolejności).
3. Sprawdza, że każdy klient dostał DOKŁADNIE swoje tłumaczenie i swoje pola
   (request_id), oraz ile razy szybciej poszło równolegle.

Użycie:
    .venv/bin/python tests/test_concurrency.py [http://localhost:8000] [--texts 16] [--repeat 3]
"""
import argparse
import json
import random
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SENTENCES = [
    "The quick brown fox jumps over the lazy dog.",
    "Machine translation has improved dramatically over the last decade.",
    "Please make sure that all the documents are signed before Friday.",
    "I would like to order a large pizza with extra cheese and mushrooms.",
    "The weather forecast predicts heavy rain and strong winds tomorrow.",
    "She has been working on this project for almost three years now.",
    "If you have any questions, do not hesitate to contact our support team.",
    "The museum is closed on Mondays, but open late on Thursdays.",
    "Researchers discovered a new species of frog in the rainforest.",
    "Despite the delays, the train arrived at the station on time.",
    "Neural networks require a lot of data and computational power.",
    "My grandmother grows tomatoes, cucumbers and beans in her garden.",
]


def post(base: str, payload: dict, timeout: float = 300) -> dict:
    req = urllib.request.Request(
        f"{base}/translate", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?", default="http://localhost:8000")
    ap.add_argument("--texts", type=int, default=16, help="liczba różnych tekstów")
    ap.add_argument("--repeat", type=int, default=3, help="ile razy wysłać każdy tekst")
    args = ap.parse_args()

    rnd = random.Random(42)
    texts = [" ".join(rnd.sample(SENTENCES, 6)) for _ in range(args.texts)]

    # Rozgrzewka: pierwsze żądanie może ładować model, nie chcemy go mierzyć.
    post(args.url, {"language_from": "en", "language_to": "pl", "text": "Hello."})

    # 1. Wzorce, sekwencyjnie.
    t0 = time.perf_counter()
    reference = [
        post(args.url, {"language_from": "en", "language_to": "pl", "text": t})["text"]
        for t in texts
    ]
    t_seq = time.perf_counter() - t0
    print(f"sekwencyjnie : {len(texts)} tekstów w {t_seq:.2f}s "
          f"({t_seq / len(texts):.2f}s / tekst)")

    # 2. Wszystko naraz.
    jobs = [(i, f"{i}-{r}") for i in range(len(texts)) for r in range(args.repeat)]
    rnd.shuffle(jobs)

    def run(job):
        i, rid = job
        body = post(args.url, {"language_from": "en", "language_to": "pl",
                               "text": texts[i], "request_id": rid})
        return i, rid, body

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        results = list(ex.map(run, jobs))
    t_par = time.perf_counter() - t0
    # Czas, jaki zajęłoby to sekwencyjnie, to t_seq * repeat.
    speedup = t_seq * args.repeat / t_par
    print(f"równolegle   : {len(jobs)} żądań w {t_par:.2f}s  -> przyspieszenie ×{speedup:.1f}")

    # 3. Izolacja klientów.
    wrong = [
        (rid, body) for i, rid, body in results
        if body.get("request_id") != rid or body.get("text") != reference[i]
    ]
    for rid, body in wrong[:5]:
        print(f"  ZŁA ODPOWIEDŹ dla {rid}: {json.dumps(body, ensure_ascii=False)[:200]}")
    assert not wrong, f"{len(wrong)}/{len(jobs)} klientów dostało cudzą lub inną odpowiedź"
    print(f"izolacja     : wszystkie {len(jobs)} odpowiedzi trafiły do właściwych klientów")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
