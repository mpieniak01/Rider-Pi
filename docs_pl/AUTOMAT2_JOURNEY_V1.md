# Automat2 — kontrakt podróży v1

Tryb podróży jest osobnym opt-in dla integracji Venom. `POST /api/navigation/trial`
zachowuje dziesięciosekundową zgodę i dotychczasową obsługę operatora. Nowa podróż
nie jest automatycznym odnawianiem trial ani okresowym ARM.

## Start i wymagania

`POST /api/navigation/journey` przyjmuje pola trial: `request_id`, `generation`,
`ts`, `ttl_ms` (do 500 ms), `config_revision`, `settings_revision`,
`operator_consent:true`, `operator_plan`, `source:manual`, `execution_context:panel`.
Dodatkowo wymagane są `journey_version:1`, `operator_control_version:1` oraz
niepusty `panel_id`. Identyfikator żądania nie zawiera białych znaków.

Start wymaga `navigation_journey_version:1` w świeżym stanie wykonawcy i obsługi
kontraktu przez Venom. Polityka musi pozwalać na jazdę oraz mieć
`avoidance.enabled:true`, `protocol_version:3`, `sweep_verified:true` i aktualny
odbiór modelu/strefy. Zachowane są geometrie `image` i `ground`; wybrany `ground`
wymaga rzeczywistych `fx`, `fy`, `radius_ratio` oraz bieżącego potwierdzenia.
Brak kalibracji nie jest uzupełniany automatycznie. Pi udostępnia maksymalną
znormalizowaną siłę polecenia 1 i pojedynczy impuls do 500 ms, także dla omijania.
Ruch używa zapisanych nastaw i krótszych deadline decyzji; wartości domyślne
nie są podnoszone automatycznie.

Przygotowanie korzysta z tej samej transakcji co trial. Ścieżka zimna rezerwuje
kamerę, zwalnia starego producenta, konfiguruje jazdę, uzyskuje pojedynczą zgodę
i potwierdza nowego workera. Zgodny ciepły producent S14 zachowuje capture,
transport i zapotrzebowanie modelu. Ponowne użycie wymaga świeżych
`warm_navigation_version:1`, `warm_ready:true`, zgodnej rewizji polityki oraz
potwierdzonej przez host natywnej sesji kamery, epoki transportu i rewizji pipeline.
Brak lub niezgodność gotowości prowadzą do ścieżki zimnej.
`preparation.warm_reused` i osobne czasy faz pokazują faktycznie wybrany tor.

STOP lub nowsza generacja przerywają przygotowanie. Odtworzenie request_id nie
uruchamia ponownie misji. Postęp przygotowania dodaje `journey_version:1`.

## Zgoda wykonawcy i świeżość

Wewnętrzne ARM używa `arming_mode:journey`, `owner:navigation`,
`journey_version:1`, `journey_id` równego identyfikatorowi żądania podróży,
`operator_control_version:1` i `panel_id`, bez `lease_s`. Tylko jawny panel może
je przyznać. Bootstrap ma watchdog 5 s. Potem każdy zaakceptowany cel NAV, również
ZERO, odnawia wyłącznie krótki watchdog niezależnej pętli sprzężenia zwrotnego.

Każdy cel ma identyfikator misji, poprawne generation/operation/sequence, krótki
TTL i oba Pi-local deadlines decyzji oraz feedback (do 500 ms). Ich walidacja nie
przedłuża zgody; następuje to dopiero po przyjęciu celu przez controller.
Impuls kończy się we własnym terminie. Oczekiwanie na następną świeżą decyzję
utrzymuje ZERO; utrata feedback kończy zgodę. GET, Refresh, podgląd, ponowne
połączenie i odtworzone ARM nie odnawiają podróży.

## Klatki, omijanie i postęp

Metadata klatki i odpowiedź Venom zawierają dokładnie:
`journey:{version:1,id:<id misji>,maneuver_epoch:<liczba całkowita>}`.
Początkowy epoch wynosi 0. Host dodaje `host_session`, nonce procesu; zmiana nonce
w trwającej misji kończy jazdę. Ramki trial i obserwacji nie zawierają journey.

Omijanie używa istniejących dowodów v3: wolny sektor i chroniony tor skrętu,
aktualny model/strefa, seria potwierdzeń i ograniczona liczba korekt. Po korekcie
nie używa się zdjęcia sprzed ruchu lub okresu ustalania obrazu. Pi zwiększa epoch
o 1 i zeruje lokalny budżet korekt dopiero po trzech zaakceptowanych świeżych GO
z klatek przechwyconych po zakończeniu korekty i okresie ustalania. GO bez
wcześniejszej korekty nie zeruje budżetu. Przeszkoda/niepewność przerywa serię.
Krótkie oczekiwanie na świeży feedback zachowuje serię, ale nigdy stary ruch.

Venom przyjmuje krok epoch +1 tylko po swoim potwierdzeniu przejazdu po korekcie.
Skok, cofnięcie, obcy identyfikator albo brak dokładnego echo kończą misję.
Nieskuteczne korekty kończą się STOP; nie odnawiają budżetu przez upływ czasu.

## STOP i stan

STOP, ESTOP, utrata decyzji, zmiana konfiguracji i ręczne przejęcie kończą podróż.
`navigation_resume` nie wznawia jej. Ręczna korekta wymaga nowej jawnej ręcznej
zgody; prawo podróży nie zmienia się w nieograniczone ARM manual. Wersjonowany
[gest kierunku](OPERATOR_CONTROL_V1.md#jawna-interwencja-kierunkowa) wnosi nową
zgodę ręczną w tej samej transakcji wykonawcy. Osobne kliknięcie przejęcia/ARM
nie jest wymagane. Gest nie kasuje ESTOP.

Sprawny producent S14 pozostaje obserwatorem po końcu misji, ręcznym przejęciu
lub błędzie transportu. Wynik misji jest archiwizowany przed zastąpieniem
bieżącego wiersza obserwacją. Nowy jawny Start musi zapisać nowy zgodny zamiar
usługi, generację i identyfikator podróży. Zachowany proces tworzy nowy run ID,
pustą zgodę decyzji i kwalifikację trzech klatek po tej granicy. Stare GO, ACK,
zamiar, ARM i callback nie wznawiają misji. Zmiana konfiguracji/źródła i jawne
OFF kamery zachowują zimny cykl. Restart procesu nie odtwarza misji.

Wątek capture i watchdog serializują przejścia lifecycle oraz publikację statusu
wspólnym mutexem reentrant. Uprawnienie jest odczytywane wewnątrz tej transakcji,
więc opóźniony stary odczyt nie kończy nowej misji. Lifecycle nie czeka na mutex
lease, trzymając własny mutex: callback lease może wejść do lifecycle. Błąd
tożsamości zatrzymuje przechwycony lease dopiero po zwolnieniu mutexa lifecycle.
Terminalny STOP zachowuje pierwotny run/generation; stara odpowiedź nie opisuje
statusu nowej epoki.

`GET /api/navigation/status` publikuje `journey`:
`{version:1,id,active,state,reason,elapsed_s,maneuver_epoch}`.
Stany to `qualifying`, `forward`, `steer_left`, `steer_right`, `waiting`, `blocked`,
`stopped`, `failed`. Zakończony wynik pozostaje w statusie i archiwum ostatniego
przebiegu. Safety publikuje oddzielny stan zgody `journey` z tym samym id i flagą
active oraz krótki `lease_remaining_s`; źródłem stanu manewru jest runner.

To reaktywna jazda z obrazu, bez SLAM, odometrii, gwarancji dotarcia do celu i
pomiaru centymetrów z pojedynczej kamery. Testy programowe używają wyłącznie
atrap. Fizyczny odbiór kilku przeszkód, pochylenia, łączności i STOP należy do
operatora po przygotowaniu przestrzeni i kabla; ACK nie dowodzi przebytej drogi.

## Transport decyzji i odtwarzanie podglądu

Runner utrzymuje jedno połączenie HTTP do wybranego Venom dla kolejnych klatek,
zarówno JPEG, jak i native reference. Każdy POST jest wysyłany tylko raz. Błąd
połączenia zamyka socket; obserwacja może ponowić analizę nowego przechwycenia,
a nie odtworzyć polecenie. Po 2 s bezczynności oraz po zakończeniu runnera
połączenie jest zamykane. Przekierowania i zmiana originu są odrzucane.
Odpowiedź pozostaje ograniczona do 16 KiB. `decision_transport` w statusie
podaje wyłącznie liczniki `connections` i `requests`, bez adresów i poświadczeń.

To optymalizacja transportu, nie zmiana zgody: oryginalne capture/feedback
deadlines, maksymalna prędkość i czas impulsu pozostają bez zmian. Odbiór
obserwacji na prawdziwej kamerze nie zastępuje fizycznego testu podróży operatora.


### Anulowanie przygotowania po interwencji operatora

Zmiana generacji lub właściciela przez świeży manual/STOP unieważnia
przygotowanie także wtedy, gdy równolegle upłynął jego budżet. Taki wynik to
`navigation_trial_cancelled` (HTTP 409), a nie `navigation_trial_prepare_timeout`
(HTTP 504). Koniec starej operacji nie może ponownie uzbroić robota, wyłączyć
kamery wybranej przez nowego właściciela ani odebrać mu sterowania.
Bez interwencji przekroczenie budżetu nadal jest błędem 504; nie zwiększono
TTL, prędkości ani czasu impulsu. Błędy walidacji wejścia i backendu zachowują
własne kody; anulowanie nie maskuje braku wymaganych możliwości wykonawcy.

## Rekonesans v1

Panel Automat2 pozwala wybrać Rekonesans i ustawić czas od 15 do 120 sekund.
Żądanie `POST /api/navigation/journey` zawiera zwykłe pola i jawną zgodę
podróży oraz dodatkowy obiekt `"recon": {"version": 1, "duration_s": 45}`.
Limit biegnie od ARM na Pi. Wykonawca stosuje limit niezależnie od krótszego
watchdoga klatek. Zwykła podróż przesyła dotychczasowe pola bez `recon`.

Obie strony muszą zgłosić `navigation_recon_version: 1`. Potrzebny jest
zaakceptowany profil jazdy v3 z geometrią kolizji w trybie `image` i wyborem
`steer` lub `auto`. Obrys łuku i przednia strefa muszą być obserwowalne w
ustawieniu kamery. Obrót w miejscu pozostaje częścią istniejącego omijania w
trybie `auto` po kwalifikacji osobnego obrysu.

Po czterech zatwierdzonych impulsach prosto Pi zatrzymuje jazdę do oceny
kolejnego kierunku. Na rozpoznanym widoku Pi preferuje stronę jeszcze
niewybraną w tej misji. Przy pierwszej wizycie lub niepewnym dopasowaniu wybiera
stronę z mniejszą liczbą korekt w sesji. Klatka zawiera `recon: {version, scan_id, side}`. Venom odsyła dokładnie
te pola, a Pi sprawdza dowody trzech świeżych klatek dla wybranej strony.
Pierwsze dwie wnoszą polecenia zerowe. Trzecia może zezwolić na pojedynczy łuk.
Po korekcie Pi odczekuje koniec zezwolenia i co najmniej 100 ms przed przyjęciem
nowej obserwacji do ruchu. Jeśli łuk pozostaje niedostępny, Pi sprawdza drugą
stronę. Może wrócić do jazdy prosto przy potwierdzonym korytarzu. Przeszkoda na
torze nadal podlega dotychczasowemu omijaniu Automat2.

`journey.recon` w statusie zawiera `version`, `duration_s`, `phase`
(`advance`, `scan`, `settling`), `scan_id`, `side`, `segments`, `turns`,
`places` i `revisits`. Liczniki opisują serie impulsów, zgłoszone łuki,
zapamiętane widoki z wybraną stroną i rozpoznane powroty. Venom zwraca
opcjonalne `recon_place: {version: 1, id}` po dopasowaniu cech obrazu w dwóch
kolejnych, różnych klatkach. Obie strony trzymają najwyżej 12 widoków jednej
misji. Słaby lub niejednoznaczny obraz pomija pamięć. Identyfikator widoku
zmienia kolejność sprawdzania stron. Każdy łuk nadal wymaga pełnych dowodów
przejezdności.

Osiągnięcie limitu daje `completed` z `recon_time_limit`. Pi kończy misję
jako `blocked` z `recon_no_safe_exit` po pięciu kolejnych świeżych wskazaniach
przeszkody bez dopuszczalnego manewru, również w bliskiej strefie ochronnej.
Przerwa w obserwacji lub ustalanie obrazu po manewrze przerywa tę serię.

Pi odrzuca drugi start ruchu konfliktujący z Rekonesansem przed zmianą
zasobów. STOP i ręczne przejęcie zachowują pierwszeństwo. Podgląd może
współdzielić ten sam strumień. Zmiana profilu kamery jest blokowana podczas
aktywnego rekonesansu, a jawne wyłączenie kamery kończy misję. Plan A* do HOME
pozostaje dostępny w podglądzie lokalnego Navigatora, jeśli został wcześniej opublikowany.
