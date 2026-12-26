[Polski](README.md) | **English**

# ☢️ Raspberry Pi Radiation Monitor (µSv/h & CPM)

A real-time background radiation monitor located in Warsaw, Poland (Kabaty). A Raspberry Pi counts pulses from a Geiger counter and sends the readings to InfluxDB Cloud, where they are displayed on a Grafana dashboard.

![Chart](images/Chart.png)

## ⚙️ System Architecture
* **Hardware:** Raspberry Pi + Gravity: Geiger Counter Module (SEN0463).
* **Database:** InfluxDB 2.x (local) + InfluxDB Cloud (Serverless).
* **MQTT:** readings in JSON, e.g. for Node-RED (optional).
* **Alerts:** Telegram (optional).
* **Visualization:** Grafana Cloud (Public Dashboard).
* **Language:** Python 3.9+.

Telegram messages, logs and code comments are in Polish.

## 🛠️ Installation

### 1. Preparing the Raspberry Pi
1.  Install **Raspberry Pi OS (64-bit)** using [Raspberry Pi Imager](https://www.raspberrypi.com/software/).
2.  Set up SSH access and connect to your network.
3.  Update the system, install the libraries and download the project:
    ```bash
    sudo apt update && sudo apt upgrade -y
    sudo apt install -y git python3-rpi-lgpio python3-requests python3-paho-mqtt
    git clone https://github.com/Soszkin/Raspberry-Pi-Radiation-Monitor.git ~/geiger
    ```
    The `python3-rpi-lgpio` package replaces `python3-rpi.gpio`, whose edge detection does not work on recent kernels. `paho-mqtt` 2.x is required (Debian 13 or later).

### 2. Local InfluxDB Database (optional)
The local archive can run directly on the Raspberry Pi or in a container, e.g. on a QNAP server. The steps below use Container Station.

1. **Install the container.** Open Container Station on your QNAP, click Explore and search for the `influxdb` image. Choose the official image (preferably version 2.x), click Install and select Bridge or Host mode (Bridge with port mapping 8086:8086 is recommended).

2. **Configure the volumes (important!).** To keep your data when the container is restarted, map these folders under Advanced Settings > Storage:
    * `/var/lib/influxdb2` -> a folder on your QNAP (e.g. `/share/Docker/influxdb/data`)
    * `/etc/influxdb2` -> a folder on your QNAP (e.g. `/share/Docker/influxdb/config`)

The program writes every reading to both databases itself, so do not enable InfluxDB replication for this bucket as well.

### 3. Setting Up InfluxDB Cloud
1.  Create a free [InfluxDB Cloud](https://www.influxdata.com/products/influxdb-cloud/) account.
2.  Create a **Bucket** named `radiation`.
3.  Generate an **API Token** (All Access or Read/Write) and copy it along with the **Organization ID** and the **instance URL**.

### 4. Project Configuration (Security)
Credentials are kept in a `.env` file so that they are not published in the source code.
1.  Create the file from the template and restrict access to it:
    ```bash
    cd ~/geiger
    cp .env.example .env
    chmod 600 .env
    nano .env
    ```
2.  Fill in the addresses and tokens. Leaving `INFLUX_LOCAL_URL`, `INFLUX_CLOUD_URL`, `MQTT_HOST` or `TELEGRAM_BOT_TOKEN` empty disables that feature.
3.  The `.env` file is listed in `.gitignore`, so it will not be uploaded to GitHub.

![InfluxDB chart](images/InfluxDB.png)

## 🔄 Automatic Start (systemd)
To start the script automatically whenever the Raspberry Pi boots:

1.  If your user or folder is different from `pi` and `/home/pi/geiger`, edit `geiger.service`.
2.  Install and start the service:
    ```bash
    sudo cp geiger.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now geiger.service
    journalctl -u geiger -f
    ```

## 📡 What the Program Measures and Sends
Every 10 s it reports `cpm` and `usvh` from the last 60 s, plus `cpm_10m` and `usvh_10m`, the 10-minute average. The first reading appears one full minute after start, and the average after 10 minutes.

* **InfluxDB:** measurement `radiation`. If a database does not respond, readings are held in memory (up to 24 h by default) and sent later with their original timestamps. Restarting the program clears this buffer.
* **MQTT:** topic `sensors/radiation`, e.g. `{"usvh": 0.1325, "cpm": 20, "usvh_10m": 0.1361, "cpm_10m": 20.9}`. The `sensors/radiation/status` topic reports `online` or `offline`.
* **Telegram:** radiation above the threshold (checked every 1 s: `ALERT_USVH` over the last 60 s, or at least `ALERT_FAST_PULSES` pulses in 10 s), no pulses for 5 minutes, high CPU temperature, and the return to normal.

Pulses are timed with a monotonic clock, so daylight saving time changes do not affect the readings.

## 📊 Grafana Visualization
Set up an InfluxDB data source (SQL/Flight) and create the panels:
* **Stat Panel (current dose rate):**
    * Query: `SELECT time, usvh FROM "radiation" ORDER BY time DESC LIMIT 1`
    * Unit: `suffix:µSv/h`, Decimals: `4`.
* **Time Series (24 h chart):**
    * Set the range to 24 h in "Query Options" (`Relative time: 24h`).
    * Enable "Time range picker" in the Public Dashboard settings to let viewers change the time range.

![Building the Grafana chart](images/Grafana.png)

## 🔌 Hardware & Credits
This project is based on:
* **DFRobot Gravity: Geiger Counter Module** – [Technical documentation (Wiki)](https://wiki.dfrobot.com/sen0463/#tech_specs).
    * Conversion factor: $1\ \mu\text{Sv/h} \approx 153.8 \text{ CPM}$ (M4011 tube), set in `.env` as `CPM_PER_USVH`.
* **Inspiration:** [Build your own Geiger Counter with Raspberry Pi](https://billroth.net/2023/01/24/build-your-own-geiger-counter-with-raspberry-pi/) by Bill Roth.

## 📈 Demo
My current live reading (Kabaty): https://radiationkabaty.grafana.net/public-dashboards/44a4e6f2495d4533bd06e54599e5985e?from=now-24h&to=now&timezone=Europe%2FWarsaw
