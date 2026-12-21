#!/usr/bin/env bash
URL="${1:-http://localhost:8000}"
curl -s -X POST "$URL/translate" \
  -H "Content-Type: application/json" \
  -d '{"language_from" : "en", "language_to" : "pl", "text" : "Hello world! It is a nice day!", "something" : "to pole pozostanie nie zmienione w odpowiedzi"}'
echo
