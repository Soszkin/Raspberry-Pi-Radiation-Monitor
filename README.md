**Polski** | [English](README.en.md)

# ☢️ Raspberry Pi Radiation Monitor (µSv/h & CPM)

System monitorowania promieniowania jonizującego (tła) w czasie rzeczywistym zlokalizowany w Warszawie (Kabaty). Projekt wykorzystuje Raspberry Pi do zliczania impulsów z licznika Geigera i przesyłania danych do chmury InfluxDB, z wizualizacją w profesjonalnym dashboardzie Grafana.

![Wykres](images/Chart.png)

## ⚙️ Architektura Systemu
* **Hardware:** Raspberry Pi + Gravity: Geiger Counter Module (SEN0463).
* **Baza Danych:** InfluxDB 2.x (lokalnie) + InfluxDB Cloud (Serverless).
* **MQTT:** odczyty w JSON, np. dla Node-RED (opcjonalnie).
* **Alerty:** Telegram (opcjonalnie).
* **Wizualizacja:** Grafana Cloud (Public Dashboard).
* **Język:** Python 3.9+.

## 🛠️ Kroki instalacji

### 1. Przygotowanie Raspberry Pi
1.  Zainstaluj **Raspberry Pi OS (64-bit)** używając [Raspberry Pi Imager](https://www.raspberrypi.com/software/).
2.  Skonfiguruj dostęp SSH i połącz się z siecią.
3.  Zaktualizuj system, zainstaluj biblioteki i pobierz projekt:
    ```bash
    sudo apt update && sudo apt upgrade -y
    sudo apt install -y git python3-rpi-lgpio python3-requests python3-paho-mqtt
    git clone https://github.com/Soszkin/Raspberry-Pi-Radiation-Monitor.git ~/geiger
    ```
    Pakiet `python3-rpi-lgpio` zastępuje `python3-rpi.gpio`, którego wykrywanie zboczy nie działa na nowych jądrach. Wymagane jest `paho-mqtt` 2.x (Debian 13 lub nowszy).

### 2. Lokalna baza InfluxDB (opcjonalnie)
Lokalne archiwum może działać bezpośrednio na Raspberry Pi albo w kontenerze, np. na serwerze QNAP. Poniżej wariant z Container Station.

1. Przygotowanie Container Station
Otwórz Container Station na swoim QNAP.

Kliknij Explore i wyszukaj obraz influxdb. Wybierz oficjalny obraz (najlepiej wersję 2.x).

Kliknij Install, wybierz tryb Bridge lub Host (zalecany Bridge z mapowaniem portu 8086:8086).

2. Konfiguracja Wolumenów (Ważne!)
Aby dane nie zniknęły po restarcie kontenera, w ustawieniach Advanced Settings > Storage zmapuj folder na QNAP:

`/var/lib/influxdb2` -> Twój folder na QNAP (np. `/share/Docker/influxdb/data`)

`/etc/influxdb2` -> Twój folder na QNAP (np. `/share/Docker/influxdb/config`)

Program sam zapisuje każdy pomiar do obu baz, więc nie włączaj dodatkowo replikacji InfluxDB dla tego bucketu.

### 3. Konfiguracja InfluxDB Cloud
1.  Załóż darmowe konto na [InfluxDB Cloud](https://www.influxdata.com/products/influxdb-cloud/).
2.  Stwórz **Bucket** o nazwie `radiation`.
3.  Wygeneruj **API Token** (All Access lub Read/Write) i skopiuj go wraz z **Organization ID** oraz **URL instancji**.

### 4. Konfiguracja Projektu (Bezpieczeństwo)
Projekt wykorzystuje plik `.env` do przechowywania danych dostępowych, aby nie publikować ich w kodzie źródłowym.
1.  Utwórz plik na podstawie wzoru i ogranicz do niego dostęp:
    ```bash
    cd ~/geiger
    cp .env.example .env
    chmod 600 .env
    nano .env
    ```
2.  Uzupełnij adresy i tokeny. Pusty `INFLUX_LOCAL_URL`, `INFLUX_CLOUD_URL`, `MQTT_HOST` lub `TELEGRAM_BOT_TOKEN` wyłącza daną funkcję.
3.  Plik `.env` jest na liście `.gitignore`, więc nie trafi na GitHub.

![Wykres InfluxDB](images/InfluxDB.png)

## 🔄 Automatyczny start (Systemd)
Aby skrypt uruchamiał się automatycznie po każdym restarcie Raspberry Pi:

1.  Jeśli Twój użytkownik lub katalog jest inny niż `pi` i `/home/pi/geiger`, popraw plik `geiger.service`.
2.  Zainstaluj i uruchom usługę:
    ```bash
    sudo cp geiger.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now geiger.service
    journalctl -u geiger -f
    ```

## 📡 Co mierzy i wysyła program
Pomiar co 10 s: `cpm` i `usvh` z ostatnich 60 s oraz `cpm_10m` i `usvh_10m`, czyli średnia z 10 minut. Pierwszy odczyt pojawia się po pełnej minucie od startu, a średnia po 10 minutach.

* **InfluxDB:** measurement `radiation`. Gdy baza nie odpowiada, pomiary czekają w pamięci (domyślnie do 24 h) i są dosyłane z właściwym czasem. Restart programu czyści ten bufor.
* **MQTT:** temat `sensors/radiation`, np. `{"usvh": 0.1325, "cpm": 20, "usvh_10m": 0.1361, "cpm_10m": 20.9}`. Temat `sensors/radiation/status` podaje `online` lub `offline`.
* **Telegram:** przekroczenie progu promieniowania (sprawdzane co 1 s: `ALERT_USVH` z ostatnich 60 s lub co najmniej `ALERT_FAST_PULSES` impulsów w 10 s), brak impulsów przez 5 minut, wysoka temperatura CPU oraz powrót do normy.

Impulsy są zliczane na zegarze monotonicznym, więc zmiana czasu letni/zimowy nie zaburza odczytu.

## 📊 Wizualizacja w Grafanie
Skonfiguruj źródło danych InfluxDB (SQL/Flight) i utwórz panele:
* **Stat Panel (Aktualna dawka):**
    * Query: `SELECT time, usvh FROM "radiation" ORDER BY time DESC LIMIT 1`
    * Unit: `suffix:µSv/h`, Decimals: `4`.
* **Time Series (Wykres 24h):**
    * Ustaw zakres na 24h w "Query Options" (`Relative time: 24h`).
    * Włącz "Time range picker" w ustawieniach Public Dashboard, aby pozwolić użytkownikom na zmianę skali czasu.

![Budowa wykresu Grafana](images/Grafana.png)

## 🔌 Hardware & Credits
Projekt bazuje na:
* **DFRobot Gravity: Geiger Counter Module** – [Dokumentacja techniczna (Wiki)](https://wiki.dfrobot.com/sen0463/#tech_specs).
    * Współczynnik konwersji: $1\ \mu\text{Sv/h} \approx 153{,}8 \text{ CPM}$ (tuba M4011), ustawiany w `.env` jako `CPM_PER_USVH`.
* **Inspiracja:** [Build your own Geiger Counter with Raspberry Pi](https://billroth.net/2023/01/24/build-your-own-geiger-counter-with-raspberry-pi/) autorstwa Billa Rotha.

## 📈 Demo
Mój aktualny odczyt na żywo (Kabaty): https://radiationkabaty.grafana.net/public-dashboards/44a4e6f2495d4533bd06e54599e5985e?from=now-24h&to=now&timezone=Europe%2FWarsaw

