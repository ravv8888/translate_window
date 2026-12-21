Tłumaczenia idą teraz naprawdę równolegle, do 8 naraz, i klienci nie dostają cudzych odpowiedzi. Wcześniej wątki już były, ale wszystkie czekały w jednej kolejce do modelu. Przy 48 równoczesnych zapytaniach czas spadł z 4,5 s do 2,4 s, a nowy test izolacji przeszedł.

Co było nie tak: asyncio.to_thread tworzył wątki, ale Argos domyślnie robi jeden translator CTranslate2 z inter_threads=1. Wszystkie wątki stały więc w kolejce do jednego modelu. Pomiar to potwierdził: 48 zapytań naraz było nawet wolniejsze niż po kolei (×0.9).

Zmiany w app.py:

Równoległość w CTranslate2: przed importem Argosa ustawiam ARGOS_INTER_THREADS (ile tłumaczeń naraz) i ARGOS_INTRA_THREADS (ile wątków CPU na jedno tłumaczenie). Domyślnie jest to 8 × 2, bo procesor ma 8 rdzeni i 16 wątków. Można to zmienić zmiennymi TRANSLATE_WORKERS i TRANSLATE_THREADS.
Własna pula wątków: każde tłumaczenie w toku ma swój wątek, a pula ogranicza ich liczbę do 8. Nadmiarowe zapytania czekają w kolejce i nie blokują serwera.
Ładowanie modeli przy starcie: Argos ładuje model przy pierwszym użyciu i nie chroni tego przed wieloma wątkami naraz. Gdyby pierwsze zapytania przyszły jednocześnie, kilka wątków ładowałoby ten sam model. Teraz wszystkie modele ładują się przy starcie, jeden po drugim.
Brak mylenia klientów: każde zapytanie ma tylko własne dane, a wynik wraca wyłącznie do zapytania, które go zleciło. Klienci nie dzielą żadnego stanu. Sprawdziłem też wewnętrzny cache Argosa (CachedTranslation): kluczem jest sam tekst akapitu, więc nie może podać cudzego tłumaczenia.
Brak drogi między językami: jeśli oba języki są zainstalowane, ale nie da się między nimi przetłumaczyć, serwer zwraca 422. Wcześniej kończyło się to błędem 500.
/health pokazuje teraz liczbę równoległych tłumaczeń i wątków.
Nowy test tests/test_concurrency.py: tłumaczy 16 różnych tekstów po kolei, żeby mieć wzorce. Potem wysyła je wszystkie naraz, każdy 3 razy, i sprawdza, czy każdy klient dostał dokładnie swoje tłumaczenie i swój request_id.

Wyniki przed i po (krótkie przebiegi po 10 s):

przed	po
48 zapytań naraz	4,5 s	2,4 s
stress test, 4 klientów	0,40 zapytań/s	0,62 zapytań/s
krótkie zapytanie, 4 klientów	1,1 s	0,13 s
średnie zapytanie, 4 klientów	2,5 s	0,8 s
32 klientów	nie mierzone	1,7 zapytań/s, 2 timeouty na 62 zapytania
Co dalej ogranicza serwer:

Procesor: przy pełnym obciążeniu wszystkie rdzenie są zajęte, a różne ustawienia wątków dają podobną łączną przepustowość. Przy 32 klientach krótkie zapytania czekają ok. 11 s w kolejce za długimi.
Bardzo długie zapytania: jedno takie wciąż trwa ok. 24 s, bo Argos tłumaczy akapity jeden po drugim. Można by rozdzielać akapity jednego tekstu na kilka wątków. Przyspieszy to długie teksty, ale przy dużym ruchu jeden długi tekst zajmie wszystkie wątki. Mogę to dodać, jeśli chcesz.