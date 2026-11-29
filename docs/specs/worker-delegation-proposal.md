---
type: Specification
title: Delegacja do zewnętrznego workera — propozycja v1
description: Projekt kontraktu karty zlecenia i pochodzenia próśb o zgodę.
status: draft
tags: [sklr, delegation, approvals, sqlite]
---
# Delegacja do zewnętrznego workera — propozycja v1

## Stan implementacji

Kod integruje `task_origins`, kolejkę, przypięty launcher, endpoint i panel. Zakres sprawdzonych prób, w tym osobny odbiór `research` na Windows, opisują [CURRENT](../plan/CURRENT.md) i [backlog](../plan/backlog.md).

## Cel i zakres

Panel sklr pokazuje zlecenie od momentu zatwierdzonego startu oraz wiarygodne powiązanie prośby workera o zgodę z tym zleceniem. `delegate` i aico nadal odpowiadają za brief, model, budżet, Px, proces i raport. sklr nie importuje aico, nie uruchamia arbitralnej komendy na żądanie modelu i nie pobiera automatycznie pełnej historii ani raportów workera.

Uzupełnia [kontrakt plików i zatwierdzeń](files-and-approvals.md). Nie zmienia WorkSession, autopilota, roots, retencji zadań ani reguł panelu. Etykieta jest informacją audytową, nie uprawnieniem do zapisu, obejścia pauzy, zaufania lub zatwierdzenia.

## Tożsamość i stan zlecenia

- Serwer wiąże zlecenie z konkretnym zatwierdzonym zadaniem startowym i bieżącym zakresem sesji. Rekord startu powstaje po przejściu bramki wykonania, nie z samej prośby modelu. Klient nie może sam przypisać sobie identyfikatora, etykiety ani cudzego zadania startowego.
- Karta sklr pokazuje identyfikator, nazwę workera, fazę, ostatnią aktualizację oraz zużycie tokenów, jeśli zgłoszono je jako metrykę. Nie pokazuje procentu ukończenia. Faza czekania na zgodę i odnośnik do prośby wynikają z kolejki sklr, nie z dowolnego ID zgłoszonego przez workera. Nieaktualny stan nie jest dowodem sukcesu. Dane pochodzące od klienta renderować jako tekst i ograniczyć ich rozmiar.

### Transport v1 — propozycja do odbioru

- Oznaczony start `start_worker(root, brief, model="flash", *, mode="write", subpath=None)` dopuszcza dokładnie `flash` i `pro`. Błędny wybór nie tworzy zadania. Jedno mapowanie serwerowe wyznacza argument modelu dla przypiętego launchera i etykietę `DeepSeek Flash` lub `DeepSeek Pro`; brief i dane od workera nie mają na nią wpływu. Panel pokazuje etykietę nadawcy w oczekującym zgłoszeniu zapisu i jego szczegółach, bez zmiany wpisów historycznych. Nie dotyczy zwykłego wywołania `delegate`.

- Wyłącznie jawnie włączony przez użytkownika adapter do przypiętej wersji launchera. Start wymaga ręcznego `Allow` albo nadanego przez serwer `auto_allow` na podstawie osobnego checkboxa dla startu workerów. Kolejka sprawdza w RAM źródło decyzji, więc `trust` znormalizowane do `allow` nie wystarcza. Bez zatwierdzonego uruchomienia nie powstaje karta ani poświadczenie. Niezgodna wersja wskazanego launchera blokuje start w tym trybie.
- Po sprawdzeniu decyzji i aktualnej sesji sklr nadaje własny identyfikator zlecenia oraz losowe poświadczenie. Identyfikator sklr nie zastępuje lokalnego `job_id` aico; transport nie przyjmuje dowolnego identyfikatora klienta jako źródła etykiety. Poświadczenie trafia do prywatnego środowiska zatwierdzonego launchera, a launcher przekazuje je wyłącznie procesowi workera, nie Px. Worker usuwa je ze środowiska po odczycie i podaje tylko w nagłówku klienta do przypiętego lokalnego endpointu workera, bez proxy i przekierowań. Bez sekretu w briefie, argumentach procesu, URL, narzędziach modelu, logach, stdout, podglądzie zgody ani SQLite. Ten mechanizm nie izoluje od złośliwego kodu działającego z tymi samymi uprawnieniami systemowymi; chroni przed przypisywaniem etykiet przez treść modelu i pomyleniem zleceń.
- Worker wysyła poświadczenie przy każdym lokalnym żądaniu MCP, ponieważ aico otwiera kolejne połączenia. Endpoint workera odrzuca brak, błędne, wygasłe lub cofnięte poświadczenie bez przejścia na zwykły tryb. Aico nie ponawia odrzuconego żądania przez zwykły endpoint. Zwykły endpoint nie przyznaje etykiety workera. Nie ograniczamy w ten sposób lokalnych procesów, które już mają dostęp do zwykłego endpointu.
- W RAM trzymaj powiązanie poświadczenia z serwerowym ID, zadaniem startowym, etykietą i zakresem sesji. Wygaszenie według monotonicznego zegara; koniec pracy, cofnięcie powiązania i restart unieważniają je bez wznowienia lub ponowienia. Po zmianie zakresu lub pauzie worker nie może składać nowych próśb; rejestr nie zastępuje istniejących bramek przy przyjęciu zadania ani przy zapisie. Nie przenosi zgody głównego agenta ani jego budżetu autopilota na workera.
- Przy przyjęciu prośby `TaskManager` używa pochodzenia wyłącznie z uwierzytelnionego kontekstu serwera. Weryfikacja przynależności i aktualności przy zgłoszeniu oraz zapis zadania z pochodzeniem muszą mieć jednoznaczną kolejność względem cofnięcia powiązania; nie wystarczy sprawdzenie nagłówka na początku żądania. Etykieta nie zmienia zasad decyzji w panelu.
- `get_task(task_id)` na `/worker/mcp` odczytuje wyłącznie status zapisu `file_write` z pochodzeniem zgodnym z identyfikatorem uwierzytelnionego workera. Zadanie startowe i zapis muszą należeć do aktualnej aktywnej sesji, a root zapisu musi odpowiadać poświadczeniu. Odpowiedź zawiera tylko `success: true` oraz `data.task_id` i `data.status`. `done` potwierdza wykonanie zapisu. Status `queued` oznacza, że zapis nadal oczekuje na wykonanie.
- Brak zadania, obce pochodzenie, inny root lub brak aktualnego powiązania zapisu z sesją dają tę samą odmowę bez danych zadania. Brak aktywnej sesji albo nieważne poświadczenie na wejściu odrzuca całe żądanie. Odczyt sprawdza ważność poświadczenia ponownie przed ujawnieniem statusu.

### Tryb research

- `mode="write"` wymaga jawnego roota `rw`. `mode="research"` wymaga jawnego roota aktywnej sesji i istniejącego względnego `subpath`, np. `docs/plan`. Panel pokazuje tryb i zatwierdzany katalog. Serwer przypina tożsamość katalogu do zatwierdzonego startu i poświadczenia w RAM oraz sprawdza ją ponownie przed uruchomieniem i zwróceniem treści.
- `/worker/mcp` dla poświadczenia research udostępnia `read_file(filepath, start_line=None, end_line=None)` z włącznie liczonym zakresem linii od 1 i `search_code(query, subpath="", context_lines=0)` z dosłownym dopasowaniem bez rozróżniania wielkości liter. Argumenty i zwracane ścieżki są względne wobec zatwierdzonego katalogu. Ścieżki bezwzględne, `..`, symlinki, junctiony i wykluczone katalogi są odrzucane. Bezpośrednie wywołania narzędzi zapisu, statusu lub innych narzędzi nie mają dostępu do tego katalogu. Sesja, termin poświadczenia i zakres muszą być aktualne także przy udostępnianiu wyniku.
- Maskowanie działa przed wyborem linii i dopasowaniem. Serwer stosuje limity znaków i plików, a wyszukiwanie także limit trafień i kooperacyjny limit czasu. Wynik podaje `truncated` oraz w wyszukiwaniu `partial`, przyczynę skrócenia i informacje o pominiętych plikach. Odpowiedź workera wskazuje `ścieżka:linia` i braki. Aico zapisuje ją jako `report.md` w istniejącym katalogu zlecenia.

### Stan analizy i raport dla agenta głównego

- Po zatwierdzonym uruchomieniu przypiętego launchera sklr odczytuje pierwszy rekord ze stdout tego procesu do końca linii albo EOF. Budżet wynosi 2 s i 8 KiB. Odczyt potwierdzenia odbywa się poza blokadami kolejki i sesji. Powiązanie wymaga JSON z `ok: true` oraz `job_id` w formacie `YYYYMMDD_HHMMSS_abcdef` stosowanym przez sklr dla katalogów delegacji. Identyfikator Aico przypisujemy w RAM do konkretnego `task_id` w aktualnej sesji. Restart kończy dostęp do powiązania. Błędny albo brakujący rekord daje `unconfirmed`. Worker mógł wystartować i sklr nie ponawia startu.
- Agent główny używa poufnego `get_task(task_id, include_report=False)`. `data.status` nadal opisuje zadanie kolejki. Po zleceniu startu `done` oznacza wykonanie żądania startu. `data.worker_result.confirmation` przyjmuje `pending`, `confirmed` albo `unconfirmed`. Przy odmowie zakresu sesji całe `worker_result` ma postać `{"state":"denied"}`. Sprawdzenie sesji obejmuje aktywną sesję i dokładną rewizję powiązania zadania, także przed zwróceniem artefaktów.
- Po potwierdzeniu `worker_result.job` i `worker_result.report` zwracają osobno `state` (`available`, `unavailable` lub `not_configured`). Gdy `job` jest dostępny, zwracamy pola `status` i `phase` z metadanych bez mapowania wartości. Raport może być dostępny przy `unreported` i `finished`. Gdy `include_report=True` i raport jest dostępny, `report` zawiera również `content`, `masked` i `truncated`. Agent podaje wyłącznie `task_id` i opcjonalną flagę treści.
- Opcjonalne `worker_jobs_dir` w konfiguracji sklr wskazuje istniejący, zaufany lokalny katalog zleceń Aico jako ścieżkę bezwzględną. Administrator ustawia dostęp systemowy do tego katalogu. Sklr przypina tożsamość katalogu i odczytuje tylko `job.json` oraz `report.md` danego `job_id`; odrzuca symlinki i junctiony. Limity to 16 KiB metadanych, 256 KiB pliku raportu i 80 000 znaków odpowiedzi po maskowaniu. Raport trafia wyłącznie do poufnej odpowiedzi MCP.
- Agent wywołuje `start_worker(...)` i zachowuje `task_id`. Przy ręcznym `awaiting_approval` może raz użyć `wait_task(task_id, seconds=6)` i zatrzymuje się, jeśli decyzja nadal czeka. Po zgodzie używa `get_task(task_id)` do sprawdzenia startu i analizy, a po udostępnieniu raportu wywołuje `get_task(task_id, include_report=True)`.

## Historia i zgodność SQLite

- Trwałe pochodzenie zapisujemy jako osobny rekord w `task_origins` w tej samej bazie co zadania, identyfikowany przez `task_id`; zapis nowego zadania workera i jego pochodzenia ma być atomowy. Brak trwałego powiązania klienta ze zleceniem nie może pozostawić wykonywalnego zadania opisanego jako zweryfikowane.
- Wyłącznie addytywne utworzenie nowej tabeli, idempotentne; bez `ALTER` tabeli `tasks`, przepisywania jej rekordów, backfillu i Alembica. Nie dodawać pól do wyniku używanego przez starsze `SELECT * FROM tasks` / `Task(**d)`. Stare rekordy i prośby bez wiarygodnego źródła pokazujemy jako „Nieoznaczone”; „Agent główny” tylko jeśli serwer umie to potwierdzić. Dane źródłowe przechowują minimum potrzebne do historii, bez sekretów i briefów.
- Retencja nowych powiązań nie może usuwać zadań. Uwzględnić osierocone powiązania po retencji starszego sklr. Restart nie odtwarza aktywnych delegacji; istniejące reguły `interrupted` pozostają.

## Etapy i kryteria odbioru

1. **Magazyn i zgodność:** test przed implementacją na tymczasowej bazie starego schematu z przykładowymi decyzjami i rekordami; sprawdzić zachowanie ID, treści, decyzji i statusów podczas inicjalizacji magazynu, idempotencję, atomowość zapisu i odczyt istniejących rekordów wcześniejszą wersją. Test restartu runtime jest odrębny (aktywne zadania mogą przejść w `interrupted`).
2. **Rejestr i transport:** najpierw testy izolowanego rejestru z atrapą zegara: dwa niezależne zlecenia, nieznane poświadczenie, wygaśnięcie, cofnięcie i nowy rejestr po restarcie. Potem testy adapterów na atrapach bez uruchamiania BMF ani Px: brak zgody lub niezgodna wersja nie dostają poświadczenia, klient nie może podmienić pochodzenia, endpoint workera nie ma fallbacku, pauza/cofnięcie nie zostawiają okna przy przyjęciu, sekret nie wchodzi w logi i dane zadań, a zwykłe ręczne zgody zachowują działanie.
3. **Panel:** karta staje się widoczna po dopuszczeniu startu bez dodatkowego wywołania BMF, wskazuje oczekującą zgodę i końcową fazę; etykieta zapisanej prośby przetrwa restart. Dotychczasowe zgody i widok historii działają także bez workera.
4. **Odbiór i wdrożenie:** najpierw testy na atrapach, potem próba aktualizacji i powrotu do starszej wersji na spójnej lokalnej kopii SQLite WAL, poza repozytorium. Backup przez mechanizm SQLite lub po bezpiecznym zamknięciu serwera, nie samotna kopia otwartego `tasks.db`. Osobno uzgodnić backup, restart i smoke na Windows przy pustej kolejce aktywnych zadań. Nie uznawać testów na kopii za wdrożenie.
