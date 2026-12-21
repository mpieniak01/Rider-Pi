# Sterowanie ręczne: parametry urządzenia i zamiar operatora

Rider-Pi przechowuje kalibrację i profile. Klienci odczytują
GET /api/calibration/controls w kanonicznej kopercie API v1,
koperta rodziny rider.calibration v1; wewnątrz dane rider.manual_settings v2.
Zapis pozostaje na tym samym URL przez POST.
Nie powstaje druga kopia konfiguracji na PC ani w Venom.

## Opis parametrów

Addytywne parameter_schema.version=1 zawiera direction_fields oraz
value_fields. Każde pole deklaruje type, unit, display_unit,
display_factor, minimum, maximum, display_precision, meaning;
krok ma exclusive_minimum=true. Wartość widoczna = wartość API ×
display_factor. Zapis dzieli przez ten sam czynnik dokładnie raz.
Jednostki API pozostają stałe: poziom polecenia 0–1, sekundy i poziom/s.
Procent nie oznacza prędkości w m/s ani procentu maksimum profilu.
Pole units pozostaje aliasem legacy tylko dla siły polecenia.

Granice w opisie oznaczają możliwości techniczne; minimum/maksimum w
directions oznaczają kalibrację danego profilu. Zero oznacza brak ruchu,
również gdy minimum niezerowego polecenia jest większe od zera.
constraints opisują zależności; ostateczną walidację wykonuje Pi.
Klient nie wykonuje tekstu reguł jako kodu. Nieznane dodatkowe pola są
tolerowane; nieznana wersja opisu lub tryb nie uprawnia do ruchu.

## Zamiar ruchu

control_modes.version=1 ogłasza obsługiwane tryby, kierunki, endpoint,
odstęp odnowień, timeout i semantykę zatrzymania. Komenda:
action=move, direction=forward|backward|left|right,
mode=pulse|hold|release, device_settings=true, settings_revision.
Pozostają obowiązkowe: source=manual, execution_context=panel,
generation, seq, request_id, ts, ttl_ms. Klient nie przesyła vx/yaw/duration
razem z device_settings.

- Brak mode oznacza pulse, zgodny z dotychczasowymi klientami.
- Pulse używa czasu i siły kierunku z kalibracji.
- Hold używa siły kierunku i wygładzania z Pi. Odnawiany co 150 ms;
  brak odnowienia przez 500 ms kończy ruch bez rozbrojenia operatora.
  Timeout nie jest czasem impulsu i nie przycina siły rampą końca impulsu.
- Release wyznacza cel zero, wyhamowuje i pozostawia uzbrojenie.
  Najpóźniej po 500 ms następuje twarde zatrzymanie; bardzo wolne
  wygładzanie nie może wydłużyć tego ograniczenia.
- STOP natychmiast zatrzymuje, rozbraja i unieważnia generację.
- Hold/release są dostępne tylko w sesji operator/manual/panel.
  Nie rozszerzają uprawnień testów ani autonomii.

Ostatnia poprawna sekwencja zastępuje cel; nie ma kolejki jazdy do
odtworzenia. Przeciwne kierunki przechodzą przez zero i przerwę nawrotu.
Panel ma jedno żądanie w toku i jeden najnowszy zamiar. Przed faktycznym
wysłaniem ponownie sprawdza aktualność gestu, rewizji i generacji;
STOP unieważnia także żądania czekające na negocjację kontraktu.
Puszczenie, pointercancel, utrata capture/fokusu i ukrycie strony kończą
przytrzymanie. Zanik strony/sieci jest ograniczony watchdogiem Pi.

## Sterowanie proporcjonalne

Używaj osi analogowych tylko po odczycie `control_modes.analog_hold_version=1`
z bieżącego urządzenia. Starsze wersje mogą pominąć dodatkowe pola i ruszyć
z pełną prędkością profilu. Wymagane są ręczne ARM operatora i związany
`panel_id`. Polecenie analogowe nie uzbraja napędu ani nie przejmuje panelu.

Dodanie `"analog":{"vx":0.5,"yaw":-0.25}` do polecenia hold w przód zadaje
połowę nastawy jazdy do przodu i ćwierć nastawy skrętu w lewo. Obie liczby
muszą być skończone i mieścić się w [-1, 1]. Każda niezerowa oś respektuje
minimum danego kierunku. Wyłączony kierunek blokuje całe polecenie.
SDK zaokrągla poziomy wyjściowe do dyskretnych wartości.

- Dodatnie i ujemne vx wymagają odpowiednio forward i backward. Dodatnie yaw oznacza skręt w prawo.
- Przy niezerowym `vx` usuń pole `turn_mode`, również po obrocie w miejscu. W przeciwnym razie polecenie zwróci `invalid_turn_mode`.
- Zerowe vx wymaga left lub right zgodnie ze znakiem yaw i `turn_mode=in_place`.
- Po wycentrowaniu wyślij release bez pola analog. Globalny STOP natychmiast
  rozbraja napęd. Nadal obowiązują dotychczasowe czasy odnowień, rampy i TTL.

## Gesty, wersje i potwierdzenia

Kliknięcie krótsze niż 180 ms: jeden impuls. Przytrzymanie: hold;
puszczenie: release. Mysz, dotyk oraz strzałki/WASD korzystają z tej samej
obsługi na sterowaniu i kalibracji. Edycja pól nie przechwytuje klawiszy ruchu.
Nowy kierunek zastępuje poprzedni; puszczenie starego klawisza nie kończy
nowszego zamiaru.

Wersja koperty, wersja kontraktu, wersja opisu i rewizja ustawień są
odrębne. Stan wykonawcy podaje manual_settings.revision zastosowanego
zapisu oraz intent_mode, target i output. Zapis konfiguracji jest
dozwolony wyłącznie w bezruchu, również przy uzbrojonym robocie.
Potwierdzenie SDK nie jest dowodem fizycznego wykonania.

Nowe granice istniejących parametrów nie wymagają zmian w kliencie
czytającym opisy. Nowa funkcja/typ parametru może wymagać nowego widoku.

## Weryfikacja

Testy celowe używają tylko atrapy wykonawcy i przeglądarki WSL.
Fizyczne próby ruchu wymagają osobnej zgody operatora.

Obecny zakres czasu panelu: 0.01–1.0 s; początkowy impuls 0.25 s.
Odczytuj aktualny parameter_schema zamiast utrwalać granice w kliencie.
Przy ogłoszonej własności panelu polecenia zawierają też związany panel_id.
[Własność panelu](../manual-panel-authority.md) · [Krzywe](../motion-curves.md).
