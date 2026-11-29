# DEL-3 — wznowienie pracy

Ostatni potwierdzony GREEN: #4685, 6 testów kontrolera sesji na tymczasowych bazach. Rejestr i TaskManager zapisują uwierzytelnione pochodzenie przy ręcznej zgodzie. Nie ma jeszcze endpointu ani klienta aico.

Przygotowany, nieuruchomiony RED: `tests/test_worker_endpoint_routing.py`. Proponowany interfejs `WorkerEndpointRouter` jest kontraktem testu, nie istniejącą implementacją. Test używa atrap ASGI i nie otwiera portu. Następny etap po sprawdzeniu RED: routing bez fallbacku, następnie test przekazania zweryfikowanego pochodzenia do TaskManager. Nie traktować samego routingu jako pełnej autoryzacji ani izolacji.

Ustalenia: delegacja domyślnie wyłączona; rooty bez dodatkowej izolacji, wybrany katalog jest katalogiem roboczym; brak przenoszenia zgód/autopilota. Docelowo zakładka Delegacje zaraz za Zadaniami, decyzje nadal w Zadaniach. Bez startu workera, restartu lub zmian aktywnych baz. Uruchomienie testów dopiero na polecenie użytkownika.
