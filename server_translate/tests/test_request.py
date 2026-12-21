"""Prosty klient testowy (tylko biblioteka standardowa).

Użycie:
    .venv/bin/python tests/test_request.py [http://localhost:8000]
"""
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"


def post(payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{BASE}/translate",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


payload = {
    "language_from": "en",
    "language_to": "pl",
    "text": "Hello world! It is a nice day! Nice to meet you. Goodbye!",
    "something": "to pole pozostanie nie zmienione w odpowiedzi",
}
status, body = post(payload)
print(status, json.dumps(body, ensure_ascii=False, indent=2))

assert status == 200
assert body["text"] != payload["text"], "tekst nie został przetłumaczony"
assert {k: v for k, v in body.items() if k != "text"} == {
    k: v for k, v in payload.items() if k != "text"
}, "pozostałe pola zostały zmienione"
print("OK")
