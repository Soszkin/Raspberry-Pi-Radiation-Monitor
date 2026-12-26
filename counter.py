#!/usr/bin/env python3
"""Licznik Geigera na Raspberry Pi: InfluxDB (lokalny + Cloud), MQTT, alerty Telegram.

Na podstawie projektu Billa Rotha:
https://billroth.net/2023/01/24/build-your-own-geiger-counter-with-raspberry-pi/

Konfiguracja: plik .env obok skryptu (wzor: .env.example).
"""

import json
import logging
import math
import os
import signal
import socket
import threading
import time
from collections import deque

import requests

log = logging.getLogger("geiger")

OKNO_CPM = 60          # s, okno biezacego odczytu
OKNO_SREDNIEJ = 600    # s, okno sredniej 10-minutowej
OKNO_SZYBKIE = 10      # s, okno szybkiego alarmu
OKNO_POWROTU = 30      # s, okno decydujace o powrocie do normy
CO_ILE_ALARM = 1       # s, sprawdzanie progow
CO_ILE_POMIAR = 10     # s, zapis do InfluxDB i MQTT
CO_ILE_TEMP = 60       # s
CO_ILE_LOG = 60        # s
PORCJA = 500           # najwiecej punktow w jednym zapisie do InfluxDB
HTTP_TIMEOUT = (5, 10)  # s: polaczenie, odpowiedz


# ---------------------------------------------------------------- konfiguracja

def wczytaj_env(sciezka):
    """Prosty odczyt KLUCZ=wartosc. Zmienne srodowiskowe maja pierwszenstwo."""
    dane = {}
    try:
        with open(sciezka, encoding="utf-8") as f:
            for linia in f:
                linia = linia.strip()
                if not linia or linia.startswith("#") or "=" not in linia:
                    continue
                klucz, wartosc = linia.split("=", 1)
                wartosc = wartosc.strip()
                if len(wartosc) >= 2 and wartosc[0] == wartosc[-1] and wartosc[0] in "'\"":
                    wartosc = wartosc[1:-1]
                dane[klucz.strip()] = wartosc
    except FileNotFoundError:
        pass
    dane.update(os.environ)
    return dane


class Konfiguracja:
    def __init__(self, env):
        def tekst(klucz, domyslnie=""):
            return env.get(klucz, "").strip() or domyslnie

        def liczba(klucz, domyslnie):
            return float(tekst(klucz, str(domyslnie)))

        self.gpio_pin = int(liczba("GPIO_PIN", 16))           # numeracja BOARD
        self.cpm_na_usvh = liczba("CPM_PER_USVH", 153.8)      # M4011 (SEN0463)
        if self.cpm_na_usvh <= 0:
            raise ValueError("CPM_PER_USVH musi byc wieksze od 0")

        self.influx = [
            {
                "nazwa": nazwa,
                "url": tekst(p + "_URL").rstrip("/"),
                "token": tekst(p + "_TOKEN"),
                "org": tekst(p + "_ORG"),
                "bucket": tekst(p + "_BUCKET"),
            }
            for nazwa, p in (("lokalny", "INFLUX_LOCAL"), ("cloud", "INFLUX_CLOUD"))
            if tekst(p + "_URL")
        ]
        self.bufor_punktow = int(liczba("BUFFER_HOURS", 24) * 3600 / CO_ILE_POMIAR)

        self.mqtt_host = tekst("MQTT_HOST")
        self.mqtt_port = int(liczba("MQTT_PORT", 1883))
        self.mqtt_user = tekst("MQTT_USER")
        self.mqtt_haslo = tekst("MQTT_PASSWORD")
        self.mqtt_temat = tekst("MQTT_TOPIC", "sensors/radiation")

        self.tg_token = tekst("TELEGRAM_BOT_TOKEN")
        self.tg_chat = tekst("TELEGRAM_CHAT_ID")

        self.prog_usvh = liczba("ALERT_USVH", 0.5)
        self.szybki_impulsy = int(liczba("ALERT_FAST_PULSES", 20))  # 0 = wylaczony
        self.prog_temp = liczba("ALERT_TEMP", 70)
        self.prog_temp_powrot = liczba("ALERT_TEMP_RECOVER", 65)
        self.przerwa_alertow = liczba("ALERT_COOLDOWN", 300)
        self.cisza = liczba("SILENCE_ALERT", 300)


# ---------------------------------------------------------------------- pomiar

class Licznik:
    """Zlicza impulsy na zegarze monotonicznym (odporny na zmiane czasu i NTP)."""

    def __init__(self, start):
        self.start = start
        self.ostatni = start
        self._impulsy = deque()
        self._blokada = threading.Lock()

    def impuls(self, teraz):
        with self._blokada:
            self._impulsy.append(teraz)
            self.ostatni = teraz

    def pomiar(self, teraz):
        """Zwraca (cpm, srednia_10m, impulsy_10s, impulsy_30s).

        cpm i srednia sa None, dopoki ich okno nie jest pelne.
        """
        with self._blokada:
            while self._impulsy and self._impulsy[0] <= teraz - OKNO_SREDNIEJ:
                self._impulsy.popleft()
            wszystkie = len(self._impulsy)
            cpm = szybkie = powrot = 0
            for t in reversed(self._impulsy):
                if t <= teraz - OKNO_CPM:
                    break
                cpm += 1
                if t > teraz - OKNO_SZYBKIE:
                    szybkie += 1
                if t > teraz - OKNO_POWROTU:
                    powrot += 1
        dziala = teraz - self.start
        return (
            cpm if dziala >= OKNO_CPM else None,
            wszystkie * 60 / OKNO_SREDNIEJ if dziala >= OKNO_SREDNIEJ else None,
            szybkie,
            powrot,
        )


def temperatura_cpu():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read()) / 1000
    except (OSError, ValueError) as e:
        log.warning("Brak odczytu temperatury CPU: %s", e)
        return None


# -------------------------------------------------------------------- InfluxDB

def czekaj_na_zegar(limit=120):
    """RasPI 4 nie ma RTC: po starcie poczekaj na NTP, zeby nie zapisac zlego czasu."""
    if not os.path.isdir("/run/systemd/timesync"):
        return
    koniec = time.monotonic() + limit
    while time.monotonic() < koniec:
        if os.path.exists("/run/systemd/timesync/synchronized"):
            return
        time.sleep(1)
    log.warning("Zegar niezsynchronizowany po %d s, zapisuje mimo to", limit)


class ZapisInflux(threading.Thread):
    """Jeden watek na baze. Przy awarii trzyma punkty w pamieci i ponawia."""

    def __init__(self, cel, bufor):
        super().__init__(daemon=True, name="influx-" + cel["nazwa"])
        self.cel = cel
        self.bufor = bufor
        self.kolejka = deque()
        self.warunek = threading.Condition()
        self.w_toku = 0
        self.koniec = False
        self.dziala = None
        self.sesja = requests.Session()
        self.sesja.headers["Authorization"] = "Token " + cel["token"]

    def dodaj(self, pola, chwila):
        with self.warunek:
            if len(self.kolejka) >= self.bufor:
                self.kolejka.popleft()
            self.kolejka.append([pola, chwila, None])
            self.warunek.notify()

    def zakoncz(self, limit):
        with self.warunek:
            self.koniec = True
            self.warunek.notify()
        self.join(limit)

    def run(self):
        czekaj_na_zegar()
        opoznienie = 5
        while True:
            with self.warunek:
                while not self.kolejka and not self.koniec:
                    self.warunek.wait()
                if not self.kolejka:
                    return
                porcja = [self.kolejka.popleft()
                          for _ in range(min(PORCJA, len(self.kolejka)))]
            wynik, czekaj = self.wyslij(porcja)
            if wynik:
                opoznienie = 5
                continue
            with self.warunek:
                self.kolejka.extendleft(reversed(porcja))
                while len(self.kolejka) > self.bufor:
                    self.kolejka.popleft()
                if self.koniec:
                    log.warning("InfluxDB %s: niewyslane punkty: %d",
                                self.cel["nazwa"], len(self.kolejka))
                    return
                do_kiedy = time.monotonic() + max(opoznienie, czekaj)
                while not self.koniec and time.monotonic() < do_kiedy:
                    self.warunek.wait(do_kiedy - time.monotonic())
            opoznienie = min(opoznienie * 2, 300)

    def wyslij(self, porcja):
        """Zwraca (zalatwione, ile_sekund_czekac)."""
        linie = []
        for punkt in porcja:
            if punkt[2] is None:
                # Czas ustalany raz, wiec ponowienie nadpisze punkt, a nie zdubluje.
                punkt[2] = int(time.time() - (time.monotonic() - punkt[1]))
            linie.append("radiation %s %d" % (punkt[0], punkt[2]))
        try:
            r = self.sesja.post(
                self.cel["url"] + "/api/v2/write",
                params={"org": self.cel["org"], "bucket": self.cel["bucket"],
                        "precision": "s"},
                data="\n".join(linie).encode(),
                timeout=HTTP_TIMEOUT,
            )
        except requests.RequestException as e:
            self.stan(False, type(e).__name__)
            return False, 0
        if r.status_code in (200, 204):
            self.stan(True, "")
            return True, 0
        self.stan(False, "HTTP %d %s" % (r.status_code, r.text[:200].strip()))
        if r.status_code in (400, 413, 422):
            log.error("InfluxDB %s: odrzucono %d punktow", self.cel["nazwa"], len(porcja))
            return True, 0
        try:
            return False, min(float(r.headers.get("Retry-After", 0)), 3600)
        except ValueError:
            return False, 0

    def stan(self, dziala, opis):
        if dziala != self.dziala:
            if dziala:
                log.info("InfluxDB %s: zapis dziala", self.cel["nazwa"])
            else:
                log.error("InfluxDB %s: blad zapisu (%s), buforuje",
                          self.cel["nazwa"], opis)
            self.dziala = dziala


# ------------------------------------------------------------------------ MQTT

class WysylkaMqtt:
    """Jedno stale polaczenie; <temat>/status = online/offline (retained)."""

    def __init__(self, k):
        import paho.mqtt.client as mqtt
        self.temat = k.mqtt_temat
        self.status = k.mqtt_temat + "/status"
        self.klient = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id="geiger-" + socket.gethostname())
        if k.mqtt_user:
            self.klient.username_pw_set(k.mqtt_user, k.mqtt_haslo)
        self.klient.will_set(self.status, "offline", qos=1, retain=True)
        self.klient.on_connect = self._polaczono
        self.klient.on_disconnect = self._rozlaczono
        self.klient.reconnect_delay_set(1, 60)
        self.klient.connect_async(k.mqtt_host, k.mqtt_port, keepalive=60)
        self.klient.loop_start()

    def _polaczono(self, klient, dane, flagi, kod, wlasciwosci):
        if kod.is_failure:
            log.error("MQTT: broker odmowil (%s)", kod)
            return
        log.info("MQTT: polaczono")
        klient.publish(self.status, "online", qos=1, retain=True)

    def _rozlaczono(self, klient, dane, flagi, kod, wlasciwosci):
        if kod.is_failure:
            log.warning("MQTT: rozlaczono (%s), ponawiam", kod)

    def wyslij(self, dane):
        if self.klient.is_connected():
            self.klient.publish(self.temat, json.dumps(dane))

    def zakoncz(self):
        if self.klient.is_connected():
            self.klient.publish(self.status, "offline", qos=1,
                                retain=True).wait_for_publish(2)
        self.klient.disconnect()
        self.klient.loop_stop()


# -------------------------------------------------------------------- Telegram

class Telegram(threading.Thread):
    """Wysyla w tle i ponawia do skutku. Nie loguje adresu, bo zawiera token."""

    def __init__(self, token, chat):
        super().__init__(daemon=True, name="telegram")
        self.url = "https://api.telegram.org/bot%s/sendMessage" % token
        self.chat = chat
        self.kolejka = deque(maxlen=20)
        self.sygnal = threading.Event()

    def wyslij(self, tekst):
        self.kolejka.append(tekst + time.strftime("\n\nCzas: %Y-%m-%d %H:%M:%S"))
        self.sygnal.set()

    def run(self):
        opoznienie = 5
        while True:
            self.sygnal.wait()
            self.sygnal.clear()
            while self.kolejka:
                tekst = self.kolejka[0]
                if self._probuj(tekst):
                    opoznienie = 5
                    if self.kolejka and self.kolejka[0] is tekst:
                        self.kolejka.popleft()
                else:
                    time.sleep(opoznienie)
                    opoznienie = min(opoznienie * 2, 300)

    def _probuj(self, tekst):
        try:
            r = requests.post(self.url, data={"chat_id": self.chat, "text": tekst},
                              timeout=HTTP_TIMEOUT)
        except requests.RequestException as e:
            log.error("Telegram: %s, ponowie", type(e).__name__)
            return False
        if r.status_code == 200:
            log.info("Telegram: wyslano")
            return True
        log.error("Telegram: HTTP %d, ponowie", r.status_code)
        return False


# ---------------------------------------------------------------------- alerty

def ocena_dawki(usvh):
    if usvh < 0.3:
        return "🟢 Naturalne tło (norma)"
    if usvh < 1:
        return "🟡 Podwyższony – zachowaj ostrożność"
    if usvh < 10:
        return "🟠 Wysoki – ogranicz ekspozycję"
    return "🔴 NIEBEZPIECZNY – natychmiast opuść teren!"


def ocena_temp(temp):
    if temp >= 85:
        return "🔴 KRYTYCZNA – CPU throttluje!"
    if temp >= 80:
        return "🟠 Bardzo wysoka – ryzyko throttlingu"
    return "🟡 Wysoka – obserwuj"


class Alerty:
    def __init__(self, k, wyslij):
        self.k = k
        self.wyslij = wyslij
        self.ostatni = {}
        self.aktywne = set()
        self.powrot_dawki = -math.inf

    def _alarm(self, rodzaj, teraz, tekst):
        self.aktywne.add(rodzaj)
        if teraz - self.ostatni.get(rodzaj, -math.inf) >= self.k.przerwa_alertow:
            self.ostatni[rodzaj] = teraz
            log.warning("ALARM: %s", rodzaj)
            self.wyslij(tekst)

    def _powrot(self, rodzaj, tekst):
        if rodzaj in self.aktywne:
            self.aktywne.remove(rodzaj)
            log.info("Powrot do normy: %s", rodzaj)
            self.wyslij(tekst)

    def dawka(self, teraz, usvh, usvh_10m, impulsy_10s, impulsy_30s):
        """Alarm z 60 s (prog ALERT_USVH) albo z 10 s (ALERT_FAST_PULSES).

        Powrot do normy z 30 s. Po nim szybki alarm jest gotowy od razu, a alarm
        z 60 s dopiero wtedy, gdy jego okno nie obejmuje juz poprzedniego zdarzenia.
        """
        rodzaj = "promieniowanie"
        z_10s = impulsy_10s * 60 / OKNO_SZYBKIE / self.k.cpm_na_usvh
        z_30s = impulsy_30s * 60 / OKNO_POWROTU / self.k.cpm_na_usvh
        szybki = 0 < self.k.szybki_impulsy <= impulsy_10s and z_10s > self.k.prog_usvh
        wolny = usvh is not None and usvh > self.k.prog_usvh
        if rodzaj not in self.aktywne:
            if szybki:
                self.ostatni.pop(rodzaj, None)
            elif (teraz - self.powrot_dawki < OKNO_CPM
                  or teraz - self.ostatni.get(rodzaj, -math.inf) < self.k.przerwa_alertow):
                wolny = False
        poziom, okno = usvh, OKNO_CPM
        if szybki and (usvh is None or z_10s > usvh):
            poziom, okno = z_10s, OKNO_SZYBKIE
        srednia = "" if usvh_10m is None else f"Średnia 10 min: {usvh_10m:.4f} µSv/h\n"
        if rodzaj in self.aktywne and not szybki and z_30s < self.k.prog_usvh * 0.8:
            self.powrot_dawki = teraz
            self._powrot(rodzaj, "✅ Promieniowanie wróciło do normy\n"
                                 f"Poziom: {z_30s:.4f} µSv/h (z ostatnich {OKNO_POWROTU} s)")
        elif szybki or wolny:
            self._alarm(rodzaj, teraz, (
                f"⚠ ALARM PROMIENIOWANIA!\nPoziom: {poziom:.4f} µSv/h (z ostatnich {okno} s)\n{srednia}"
                f"Ocena: {ocena_dawki(poziom)}\n\n"
                "Progi bezpieczeństwa:\n"
                "  🟢 < 0.3 µSv/h  – norma\n"
                "  🟡 0.3–1.0       – podwyższony\n"
                "  🟠 1.0–10.0      – wysoki\n"
                "  🔴 > 10.0        – niebezpieczny"))

    def cisza(self, teraz, ostatni_impuls):
        bez = teraz - ostatni_impuls
        if bez >= self.k.cisza:
            if "cisza" not in self.aktywne:   # raz, bez powtarzania co 5 minut
                self._alarm("cisza", teraz, (
                    f"⚠ LICZNIK GEIGERA MILCZY\nBrak impulsów od {bez / 60:.0f} min. "
                    "Sprawdź zasilanie i przewód sygnałowy."))
        else:
            self._powrot("cisza", "✅ Licznik Geigera znów zlicza impulsy")

    def temperatura(self, teraz, temp):
        if temp >= self.k.prog_temp:
            self._alarm("temperatura", teraz, (
                f"🌡 ALARM TEMPERATURY RPi!\nTemperatura CPU: {temp:.1f}°C\n"
                f"Ocena: {ocena_temp(temp)}"))
        elif temp < self.k.prog_temp_powrot:
            self._powrot("temperatura", (
                f"✅ Temperatura RPi wróciła do normy\nTemperatura CPU: {temp:.1f}°C"))


# ----------------------------------------------------------------------- start

def powiadom_systemd(tekst):
    adres = os.environ.get("NOTIFY_SOCKET")
    if not adres:
        return
    if adres[0] == "@":
        adres = "\0" + adres[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(tekst.encode(), adres)
    except OSError:
        pass


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    k = Konfiguracja(wczytaj_env(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")))

    stop = threading.Event()
    for sygnal in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sygnal, lambda *_: stop.set())

    bazy = [ZapisInflux(cel, k.bufor_punktow) for cel in k.influx]
    for baza in bazy:
        baza.start()
    mqtt = WysylkaMqtt(k) if k.mqtt_host else None
    if k.tg_token and k.tg_chat:
        telegram = Telegram(k.tg_token, k.tg_chat)
        telegram.start()
        alerty = Alerty(k, telegram.wyslij)
    else:
        alerty = Alerty(k, lambda tekst: None)

    import RPi.GPIO as GPIO
    licznik = Licznik(time.monotonic())
    GPIO.setmode(GPIO.BOARD)
    GPIO.setup(k.gpio_pin, GPIO.IN)
    GPIO.add_event_detect(k.gpio_pin, GPIO.FALLING,
                          callback=lambda pin: licznik.impuls(time.monotonic()))

    log.info("Start: pin %d, %.1f CPM na uSv/h, szybki alarm: %d imp./%d s, InfluxDB: %s, MQTT: %s, Telegram: %s",
             k.gpio_pin, k.cpm_na_usvh, k.szybki_impulsy, OKNO_SZYBKIE,
             ", ".join(c["nazwa"] for c in k.influx) or "brak",
             "tak" if mqtt else "nie", "tak" if k.tg_token and k.tg_chat else "nie")
    powiadom_systemd("READY=1")

    nastepny = time.monotonic() + CO_ILE_ALARM
    nastepny_pomiar = licznik.start + OKNO_CPM
    ostatni_log = ostatnia_temp = -math.inf
    try:
        while not stop.wait(max(0, nastepny - time.monotonic())):
            teraz = time.monotonic()
            nastepny += CO_ILE_ALARM
            if nastepny <= teraz:
                nastepny = teraz + CO_ILE_ALARM
            powiadom_systemd("WATCHDOG=1")

            cpm, cpm_10m, impulsy_10s, impulsy_30s = licznik.pomiar(teraz)
            usvh = None if cpm is None else cpm / k.cpm_na_usvh
            usvh_10m = None if cpm_10m is None else cpm_10m / k.cpm_na_usvh
            alerty.cisza(teraz, licznik.ostatni)
            alerty.dawka(teraz, usvh, usvh_10m, impulsy_10s, impulsy_30s)

            if cpm is not None and teraz >= nastepny_pomiar:
                nastepny_pomiar += CO_ILE_POMIAR
                if nastepny_pomiar <= teraz:
                    nastepny_pomiar = teraz + CO_ILE_POMIAR
                pola = "cpm=%di,usvh=%r" % (cpm, usvh)
                dane = {"usvh": round(usvh, 4), "cpm": cpm}
                if cpm_10m is not None:
                    pola += ",cpm_10m=%r,usvh_10m=%r" % (cpm_10m, usvh_10m)
                    dane.update(usvh_10m=round(usvh_10m, 4), cpm_10m=round(cpm_10m, 1))
                for baza in bazy:
                    baza.dodaj(pola, teraz)
                if mqtt:
                    mqtt.wyslij(dane)
                if teraz - ostatni_log >= CO_ILE_LOG - 1:
                    ostatni_log = teraz
                    log.info("%d CPM, %.4f uSv/h%s", cpm, usvh,
                             "" if usvh_10m is None
                             else ", srednia 10 min %.4f uSv/h" % usvh_10m)

            if teraz - ostatnia_temp >= CO_ILE_TEMP - 1:
                ostatnia_temp = teraz
                temp = temperatura_cpu()
                if temp is not None:
                    alerty.temperatura(teraz, temp)
    finally:
        powiadom_systemd("STOPPING=1")
        log.info("Zatrzymywanie")
        GPIO.cleanup()
        for baza in bazy:
            baza.zakoncz(5)
        if mqtt:
            mqtt.zakoncz()


if __name__ == "__main__":
    main()
