Dodałem test obciążeniowy tests/stress_test.py. Tak jak poprzedni test, używa tylko biblioteki standardowej.

Jak działa:

Odpala fale coraz większej liczby równoległych klientów (domyślnie 4 → 16 → 32 → 64 → 128 → 256). Każda fala trwa 20 s i każdy klient wysyła zapytania bez przerwy.
Zapytania są mieszane i ciężkie:
krótkie, średnie i długie teksty oraz bardzo długie („huge”, kilkadziesiąt akapitów),
tłumaczenia przez angielski jako język pośredni (X→en→Y), jeśli są zainstalowane modele,
„tłusty” JSON: 500 dodatkowych pól i lista 5000 liczb,
tekst z polskimi znakami, emoji i japońskim,
celowo błędne zapytania: zepsuty JSON, brakujące pola i nieznany język. Test sprawdza, czy serwer odpowiada na nie kodem 400 lub 422.
Przy odpowiedziach 200 test sprawdza, czy tekst się zmienił, a pozostałe pola wróciły bez zmian.
Po każdej fali wypisuje liczbę zapytań na sekundę, czasy odpowiedzi (mediana, 95. i 99. percentyl, maksimum), czasy dla każdego rodzaju zapytania i przyczyny błędów.
Zatrzymuje się, gdy serwer zaczyna się krztusić. Domyślnie jest to ponad 5% błędów albo 95. percentyl czasu odpowiedzi powyżej 10 s.
Uruchomienie:


.venv/bin/python tests/stress_test.py
.venv/bin/python tests/stress_test.py --levels 2,8,32,128 --duration 30 --timeout 60 --seed 1
Krótki przebieg na Twoim serwerze (uruchomiłem go na chwilę na porcie 8765, a potem zatrzymałem): serwer krztusi się już przy 4 klientach.

Robi ok. 0,4 zapytania na sekundę.
Jedno bardzo długie zapytanie trwało 28 s, a długie zajmują średnio ok. 9 s.
Błędów nie było, serwer jest po prostu bardzo wolny.
Wyższych poziomów nie testowałem. Spodziewam się, że przy 32 i więcej klientach pojawią się timeouty.

Jest zainstalowana tylko para en–pl, więc zapytania przez angielski jako język pośredni na razie tłumaczą zwykłe en→pl. Ten wariant zacznie działać po zainstalowaniu kolejnego języka.

Jedna uwaga: faza może trwać dłużej niż --duration, bo test czeka, aż skończą się zapytania, które są jeszcze w toku.