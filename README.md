# Xiaomi Mi Scooter (BLE) for Home Assistant

<img src="custom_components/xiaomi_scooter/brand/icon.png" align="right" width="128" alt="icon">

Custom integration that connects to a **Xiaomi Mi Electric Scooter** (M365, M365 Pro, Pro 2, 1S, Essential – they share the same protocol) over **Bluetooth LE** and reads everything the controller (ESC) and the battery management system (BMS) expose. Configured entirely from the UI – no YAML.

Works with the Home Assistant Bluetooth stack, so both the built-in adapter and **ESPHome Bluetooth proxies** (`bluetooth_proxy: active: true`) can be used.

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=martan223&repository=ha-xiaomi-scooter&category=integration)

*[Česky níže ↓](#česky)*

## Entities

**Riding:** speed, average speed, odometer, trip distance, estimated range, ride / power-on time (current and lifetime), controller temperature, *moving* binary sensor.

**Battery:** state of charge, voltage, current (+ discharging / − charging), power, **charging power**, discharge power, **energy charged / discharged** (Wh, `total_increasing`, usable in the Energy dashboard), estimated time to full, remaining capacity (mAh) and energy (Wh), full-charge vs. design capacity, BMS health, charge cycles and charge count, two pack temperatures, all 10 cell voltages, lowest / highest cell (value and cell number), cell spread, balancing, BMS over-voltage / over-heat, *charging* binary sensor.

**Ride analytics:** last ride distance, energy and **consumption (Wh/km)**, running average consumption and **range by your own consumption**. Computed from the odometer and the BMS remaining capacity between two observations, so a ride outside Bluetooth range is captured when the scooter comes back.

**Battery health analytics:** **internal resistance** of the pack and of every cell group (DC resistance estimated from the voltage drop when the current changes – e.g. when the charger is plugged in or while riding), highest cell resistance and which cell it is. Tells apart a cell group with lower capacity from one with higher resistance.

**Info / diagnostics:** error and warning codes (with description), ESC / BMS / BLE firmware, serial numbers, battery manufacture date, last connected, transport in use. Raw status registers are available as disabled-by-default entities.

**Controls:** lock (refused while moving), cruise control, tail light always on, KERS level, energy saving mode (ECO, experimental – register documented for the M365), power off (refused while moving), *HA connection* switch (temporarily release the scooter so the phone app can connect) and a reconnect button.

Lifetime-type values (odometer, battery %, cycles, firmware, energy counters…) keep their last known value while the scooter is off and survive restarts; live values (speed, current, power, temperatures…) become `unavailable`.

## Installation

### HACS (recommended)
1. HACS → ⋮ → *Custom repositories* → add `https://github.com/martan223/ha-xiaomi-scooter`, category **Integration** (or use the button above).
2. Install **Xiaomi Mi Scooter (BLE)** and restart Home Assistant.

### Manual
Copy `custom_components/xiaomi_scooter` into `/config/custom_components/` and restart Home Assistant.

Requires Home Assistant **2025.2** or newer (the integration icon is shown from 2026.3).

## Setup

Switch the scooter on and **close the Mi Home app** – the scooter accepts only one Bluetooth connection at a time. Home Assistant discovers it automatically (also when it was renamed); otherwise use *Settings → Devices & services → Add integration → Xiaomi Mi Scooter (BLE)*.

The integration detects the protocol by itself:

| Firmware | What happens |
|---|---|
| Older / unencrypted BLE firmware (e.g. BLE 0.9.0 on a Mi Scooter Pro) | Works immediately. **Tested on a real scooter.** |
| BLE 0.8.x with XOR obfuscation | Used only if plain frames get no answer. Ported from py9b, not tested on hardware. |
| Current encrypted firmware (MiAuth) | You choose: **pair Home Assistant** (the scooter beeps – press the power button briefly after each beep; this **unpairs Mi Home**) or **enter an existing token** (24 hex chars, e.g. from *Xiaomi Cloud Tokens Extractor*; experimental). Implemented and tested against an emulator and captured test vectors, not yet on a real scooter. |

If the firmware later changes or the token is rejected, a re-authentication flow is started automatically.

## Options

*Settings → Devices & services → Xiaomi Mi Scooter → Configure*

- **Poll interval** while connected (default 5 s).
- **Reset of energy charged / discharged:** every day at midnight (default), 24 h after the last increase, per charge / per ride (new session after a 30 min pause) or never (lifetime counter).

## Behaviour and limitations

- The scooter only advertises while it is switched on. Home Assistant connects within seconds after it appears and keeps the connection while it stays on.
- The phone app cannot connect while Home Assistant holds the connection – turn off the *HA connection* switch for that.
- The scooter may switch itself off during the last phase of charging; charging continues, only the data stops.
- Some register meanings (power-on / ride time, ESC-measured voltage, work mode, the *speed limited* status bit) come from community documentation and may not be exact.

## Exploring registers

- `xiaomi_scooter.read_registers` reads any ESC / BMS / BLE registers and returns hex, 16-bit words and ASCII.
- `xiaomi_scooter.dump_registers` reads **all** registers (ESC 0x00–0xFF, BMS and BLE 0x00–0x7F), saves them to `/config/xiaomi_scooter_dumps/` and returns them. Dumps taken in different states (standing, riding, charging, ECO on/off, other speed mode…) show where further values are hidden – contributions welcome.

## Troubleshooting

Integration page → ⋮ → *Enable debug logging*, reproduce the problem, then disable it again – the downloaded log contains every frame sent and received. Detection errors are also logged as warnings together with the scooter's GATT table.

## Development

```
pip install -r requirements_test.txt
pytest
```

The tests include a software scooter that implements the device side of the plain and MiAuth protocols.

## Credits

The protocol is known thanks to public reverse engineering work: [CamiAlfa/M365-BLE-PROTOCOL](https://github.com/CamiAlfa/M365-BLE-PROTOCOL), [Informatic/py9b](https://github.com/Informatic/py9b), [etransport/ninebot-docs](https://github.com/etransport/ninebot-docs/wiki), [dnandha/miauth](https://github.com/dnandha/miauth) (MiAuth handshake and test vectors), [BotoX/xiaomi-m365-compatible-bms](https://github.com/BotoX/xiaomi-m365-compatible-bms). The code of this integration is an independent implementation.

Not affiliated with Xiaomi or Segway-Ninebot. Use at your own risk – especially the controls.

---

## Česky

Integrace pro Home Assistant, která se přes Bluetooth LE připojí ke koloběžce Xiaomi Mi Electric Scooter (M365, Pro, Pro 2, 1S, Essential) a čte vše, co vydá řídicí jednotka a BMS baterie: nájezd, rychlost, napětí, proud a výkon baterie, nabíjecí výkon, nabitou a odebranou energii, napětí všech 10 článků, teploty, cykly, kapacitu, chybové kódy a další. Umí také zámek, tempomat, zadní světlo, rekuperaci a vypnutí.

**Instalace:** HACS → ⋮ → *Vlastní repozitáře* → `https://github.com/martan223/ha-xiaomi-scooter` (kategorie *Integrace*), nainstalovat a restartovat HA. Nebo ručně zkopírovat `custom_components/xiaomi_scooter` do `/config/custom_components/`.

**Nastavení:** zapni koloběžku, zavři Mi Home (koloběžka unese jen jedno připojení) a potvrď nalezené zařízení. Integrace sama pozná protokol. U šifrovaného firmwaru nabídne spárování (po pípnutí krátce stisknout tlačítko napájení; odpáruje Mi Home) nebo zadání tokenu.

**Analýzy:** spotřeba Wh/km za poslední jízdu i průměrná, dojezd podle vlastní spotřeby, vnitřní odpor baterie a jednotlivých článků.

**Výpis registrů:** akce `xiaomi_scooter.dump_registers` uloží všechny registry do `/config/xiaomi_scooter_dumps/` – pomáhá najít další hodnoty.

**Možnosti:** interval čtení a nulování nabité/odebrané energie (o půlnoci, 24 h po posledním přírůstku, pro každé nabíjení/jízdu, nebo nikdy).

Rozhraní integrace je česky i anglicky. Chyby a nápady prosím hlaste přes [Issues](https://github.com/martan223/ha-xiaomi-scooter/issues).
