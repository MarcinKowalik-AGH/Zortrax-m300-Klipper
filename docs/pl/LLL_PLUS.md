# M300 + LLL PLUS / MDM — R1, kandydat do kwalifikacji

Bazą jest v1.0.4, R16.19. Nie wymaga nowego firmware głównego MCU ani ponownego flashowania sprawdzonego F072. Zewnętrzny napęd ma osobną instancję Klippy z tym samym standardowym firmware USB. Jest to świadome oddzielenie: obecne zabezpieczenia M300 obserwują wszystkie silniki; zwykły manual_stepper w głównej instancji mógłby unieważniać pozycję lub kolidować ze wspólnym enable. Nie zmieniamy tych zabezpieczeń.

## Pliki i opcje

W głównym printer.cfg, przed SAVE_CONFIG (domyślnie wszystkie wyłączone):
    # [include m300_lll_common.cfg]
    # [include m300_lll_buffer.cfg]
    # [include m300_mdm.cfg]

Wspólny plik wymagany dla dowolnej opcji. Bufor i MDM mają niezależne sekcje, makra i wpisy OLED (Klipper i Zortrax/Material). Wyłączenie include usuwa opcję po RESTART. Runtime ENABLE/DISABLE nie wymaga zmiany cfg; po restarcie nie ma automatycznego uzbrojenia. MDM-only: w oddzielnej konfiguracji sidecar wyłączyć drive.cfg. Nie dodawać sidecar printer.cfg do głównego Klippera. Fluidd: zachować dwie grupy Klipper i ZORTRAX M300; nowe makra M300_* należą do ZORTRAX M300.

## Standalone sidecar — próba kontrolowana, nie instalacja produkcyjna

Po zweryfikowaniu źródła i testów skopiować m300_lll_policy.py i m300_lll_local.py do extras używanych przez osobną instancję. Utworzyć ~/lll-plus/run (mode 0700), skopiować host/lll-sidecar/{printer,drive}.cfg do osobnego katalogu; zamienić @SERIAL@ na rzeczywistą ścieżkę USB F072. Uruchomić osobną instancję z osobnymi -I, -a i -l: 
    ~/klippy-env/bin/python ~/klipper/klippy/klippy.py ~/lll-plus/sidecar/printer.cfg -I ~/lll-plus/run/console -a ~/lll-plus/run/klippy.sock -l ~/lll-plus/run/klippy.log

Nie uruchamiać razem z wcześniejszą diagnostyką tego samego portu. Dedykowaną usługę systemd dodać po przejściu prób. Główny Klippy łączy się z prywatnym Unix socket; brak heartbeat przez maks. 1 s zatrzymuje planowanie, pozostać może tylko jedna ograniczona porcja ruchu. Fizyczne odłączenie 24 V jest awaryjnym stopem.

## Materiał

Standardowe LOAD/UNLOAD/CHANGE, grzanie, potwierdzenia, parking, anulowanie, ochrona temperatur i ruchów pozostają własnością M300. Podczas WAIT_INSERT operator może podawać krótkimi odcinkami, a po dojściu do MDM wkłada filament do ekstrudera i potwierdza istniejący kreator. Po kwalifikacji AUTO bufor reaguje na Hall podczas LOADING/PURGING, UNLOADING i druku. Nie wstrzykuje E do drukarki. Po UNLOAD pozostały odcinek do szpuli wycofuje operator; długość PTFE i finalny automatyczny rewind nie są jeszcze zmierzone. MDM sprawdza obecność przed Start/Resume i załadunkiem; podczas rzeczywistego druku monitor ruchu porównuje przejścia enkodera z wykonanym netto E (po osobnej kwalifikacji). Błąd w druku prosi natywny PAUSE, nie wznawia automatycznie.

## Stan kwalifikacji i bramki

Potwierdzone fizycznie: standardowy MCU F072 przez USB, 8 wejść, TMC UART, napęd 150 mm / 150 mm (18.86, 50:17, 0.250 A). Niepotwierdzone: fizyczna kolejność stref Hall i właściwy kierunek reakcji, polaryzacja PB7 w każdej fazie, kierunki przycisków, mm/zbocze MDM i próg poślizgu, opóźnienie zatrzymania, maksymalny bezpieczny przepływ, zachowanie podczas START/PAUSE/RESUME/UNLOAD i utraty USB. Z tego powodu auto_qualified=False, buttons_enabled=False, motion_qualified=False. Manual max 20 mm przed kwalifikacją. Przed zmianą któregokolwiek gate na True przeprowadzić testy z bezpiecznym, zamontowanym układem, bez aktywnego wydruku. W szczególności sprawdzić, czy bufor rzeczywiście wypełnia luz w kierunku, który wynika ze stref; sprawdzić zapas mechaniczny przy jednej porcji i utracie linku; wymusić odłączenie USB, brak filamentu i zacięcie; policzyć zbocza na 150 mm; sprawdzić opcje wyłączone i MDM-only. Nie publikować jako wydanie VERIFIED przed testami kodu, Klippy i sprzętu. To kandydat R1, nie release.

## Fluidd

Po aktualizacji hosta i web skrypt setup_fluidd.py --apply przywraca grupy zachowując obce ustawienia i tworząc kopię. W razie błędu raportuje FLUIDD_GROUPS_REPAIR_REQUIRED niezależnie od instalacji hosta. Ręczna naprawa w istniejącym checkout orange-pi: python3 M300_HOST/setup_fluidd.py --apply. Odświeżyć Fluidd.

R1.1: dodano latched link epoch, 0,6 s filtr obecności MDM w druku, blokowanie równoległego ruchu ręcznego podczas startu/procedur, brak aktywnych przycisków po wyłączeniu automatyki, zachowanie plików sidecar w ścieżce dystrybucji. Testy policy: 4 testy jednostkowe uruchomione na kopii o SHA Git zgodnej z repozytorium. Runtime, pełna regresja M300 i testy sprzętowe nadal niepotwierdzone.

## Aktualizacja R1.2 — uporządkowanie konfiguracji istniejącej drukarki

Próbny instalator źródłowy, osobny checkout, nie używać aktualizatora produkcyjnego orange-pi do tego kandydata. Przed instalacją drukarka Ready, bez druku i ruchu, oba cele grzałek 0, diagnostyka USB zakończona. Nie trzeba flashować żadnego MCU.

    git clone --branch codex/m300-lll-plus-r1 https://github.com/MarcinKowalik-AGH/Zortrax-m300-Klipper.git ~/m300-lll-r1
    cd ~/m300-lll-r1
    python3 install-lll-option.py --mode both
    python3 install-lll-option.py --mode both --apply

Warianty: none, buffer, mdm, both. Bez --apply tylko plan. Wariant none usuwa aktywne include opcji i zatrzymuje usługę pomocniczą. Instalator rozpoznaje trzy konkretne moduły bazowe v1.0.4 z orange-pi, odmawia nadpisania innych lokalnych wersji, zabezpiecza zmieniane pliki i próbuje wycofać zmiany, jeżeli sidecar lub M300 nie osiągnie Ready. Nie nadpisuje istniejących plików kalibracji, ustawień ani PID; usuwa wyłącznie sześć znanych duplikatów usług, gdy ich parametry są identyczne lub deklaracja w operations jest pusta. Tworzy osobny m300-lll.service. Wszystkie funkcje ruchu automatycznego pozostają nieuzbrojone, gate auto_qualified i motion_qualified domyślnie False. To instalacja do kontrolowanych prób, nie produkcyjne wydanie. Testy: cztery warianty planu na rzeczywistym lokalnym archiwum konfiguracyjnym, idempotencja, niezmienione 41 makr, zachowanie SAVE_CONFIG bajt w bajt. Żadne dane identyfikacyjne drukarki z archiwum nie są publikowane. Nie przeprowadzono uruchomienia instalatora systemd na drukarce ani pełnej regresji CI i kwalifikacji ruchu. Po zmianie ręcznych include w printer.cfg wykonać RESTART i setup_fluidd.py --apply, aby przywrócić podział makr.

## R1.3 — zgodność z oficjalnymi wydaniami M300

Instalator R1.2 porównywał sumę Git całego pliku wyłącznie z v1.0.4. Oficjalne v1.0.2/v1.0.3 mają inne menu OLED. R1.3 stosuje wyłącznie sześć jednoznacznych kontekstów integracji LLL (trzy w menu, jeden w procedurze materiałowej, dwa w kontroli druku) na istniejących plikach. Nie wymienia całego menu ani nie narzuca nowej wersji Fan test. Przed zapisem kompiluje wejście i wynik Pythonem oraz sprawdza idempotencję; niejednoznaczny kontekst przerywa plan z rzeczywistą sumą SHA256 i Git blob. Menu v1.0.3/v1.0.4 oraz R1.2 przeszły porównanie kontekstów i powtórne zastosowanie. To walidacja źródeł, nie test fizyczny. Po aktualizacji checkout wykonać ponownie `python3 install-lll-option.py --mode both`. Nie używać --force. Tryb próbny, gate automatyki nadal False.

## R1.4 — kolejność restartu hosta i diagnostyka

R1.3 uruchamiał usługę pomocniczą po zatrzymaniu głównego Klippera, przez co wydłużał przerwę heartbeat. R1.4 najpierw przygotowuje opcjonalne moduły i sprawdza rozbrojoną usługę LLL przy działającym M300 (`LLL_SIDECAR_READY_MAIN_STILL_RUNNING`), następnie zatrzymuje główną usługę tylko na podmianę plików. Przy błędzie startu zachowuje diagnostykę aktualnej sesji przed rollbackiem. Przy dokładnym błędzie odmowy konfiguracji MCU zatrzymanego przez shutdown umożliwia operatorowi, po sprawdzeniu przyczyny i bezpieczeństwa sprzętu, samodzielny FIRMWARE_RESTART z Fluidd; instalator nie wysyła resetu automatycznie ani nie omija zabezpieczeń. W razie innego błędu lub abortu przywraca poprzednie pliki i raportuje, czy poprzedni host wrócił do Ready. Nie jest to dowód, że konkretny shutdown z poprzedniej próby był spowodowany heartbeat — wymagany log głównego Klippera.

## R1.5 — przywrócenie istniejącego mechanizmu M300 reconnect

W dostarczonym cfg brakowało sekcji `[m300_lifecycle]`. Jej kod (identyczny w v1.0.2–v1.0.4) zawiera kontrolowany startup recovery: jedno żądanie natywnego restartu dla poprzedniej skonfigurowanej sesji/heartbeat, bez automatycznego kasowania innych przyczyn. R1.5 wymaga włączonego lifecycle i zgodnego ABI, przed instalacją opcji. Naprawa: `python3 repair-m300-reconnect.py --apply`, dopiero po RECONNECT_READY / RECONNECT_READY_ALREADY_CONFIGURED: `python3 install-lll-option.py --mode both --apply`. Naprawa dodaje tylko sekcję w aktywnym m300_services.cfg, z prywatną kopią zapasową. Stan Ready musi pochodzić z bieżącego PID. Czeka na wewnętrzny restart lifecycle; nie proponuje kasowania nierozpoznanych błędów. W razie RECONNECT_NOT_READY zachować wynik startup_reconnect. Nie ma flashowania, zmian progów, automatycznego ruchu ani ponownego resetowania innego błędu. Walidacja lokalna: Python compile nowego modułu i skryptu naprawy, cztery testy na archiwum konfiguracji (zachowanie parametrów, idempotencja, odrzucenie wyłączonego lifecycle, błędnej metody restartu i ABI). Fizyczne odzyskanie MCU jeszcze niezweryfikowane.
