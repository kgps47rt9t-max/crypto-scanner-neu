# Crypto Scanner v0.1 — Solana + Ethereum

Ein read-only Scanner für öffentliche DEX-Pool-Daten. Er kann neue Pools und ausgewählte etabliertere Token-Pools beobachten, Risikohinweise im Terminal anzeigen und alle Scans in CSV protokollieren.

**Kein Trading:** Dieses Projekt erstellt keine Wallet, speichert keine privaten Schlüssel und signiert oder sendet keine Transaktionen. Risikohinweise sind Heuristiken, keine Betrugsgarantie und keine Anlageberatung.

## 1. Voraussetzungen

- Python 3.10 oder neuer
- Internetverbindung
- Keine Wallet und kein API-Schlüssel erforderlich

## 2. Installation

Entpacke den ZIP-Ordner und öffne ein Terminal im Projektordner.

### Windows

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
```

Falls PowerShell die Aktivierung blockiert, kannst du stattdessen direkt verwenden:
```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### macOS / Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## 3. Erstes Ausführen

Ein einzelner Scan:

```bash
python scanner.py --once
```

Regelmäßig scannen (Standard: alle 5 Minuten):

```bash
python scanner.py
```

Mit eigenem Intervall, z. B. alle 10 Minuten:

```bash
python scanner.py --interval 600
```

Beenden mit `Ctrl+C`.

Der öffentliche GeckoTerminal-Endpunkt kann sich ändern, zeitweise ausfallen oder Anfragen begrenzen. Der Scanner wartet zwischen den API-Aufrufen, begrenzt die Anzahl der abgefragten Pools und schreibt Fehler ins Terminal, statt bei einem API-Fehler abzustürzen.

## 4. Konfiguration

Kopiere `config.example.json` nach `config.json`, wenn du Einstellungen ändern möchtest:

```bash
python scanner.py --config config.json --once
```

Wichtige Felder:

- `networks`: GeckoTerminal-Netzwerk-IDs. Standard: `solana` und `eth`.
- `new_pools_per_network`: maximale Anzahl neuer Pools pro Netzwerk und Scan.
- `established_pools_per_network`: Anzahl aktiver Pools, die zusätzlich über die Netzwerk-Poolliste abgefragt werden (Standard: 5). Diese Liste ist nach aktueller Aktivität/Liquidität sortiert und bedeutet nicht automatisch, dass jeder Pool etabliert oder sicher ist.
- `established_pool_addresses`: optionale zusätzliche Pool-Adressen, die du gezielt abfragen möchtest. Leere Listen sind erlaubt.
- `poll_interval_seconds`: Wartezeit zwischen Scans.
- `request_delay_seconds`: Pause zwischen API-Anfragen.
- `min_liquidity_usd`: Liquiditätsschwelle für einen Warnhinweis.
- `max_pool_age_hours`: Pools jünger als dieser Wert gelten als neu.
- `max_top_holder_concentration_pct`: reserviert für Datenquellen, die Holder-Konzentration liefern. GeckoTerminal-Pooldaten allein enthalten diese Kennzahl nicht; der Scanner markiert sie als nicht verfügbar und behauptet nicht, sie geprüft zu haben.
- `csv_path`: Pfad der Protokolldatei.

Der Scanner fragt pro Netzwerk neue Pools und zusätzlich einige aktuell aktive Pools ab. Er fragt keine Holder- oder Smart-Money-Listen ab. Diese Angaben sind aus den verwendeten Pooldaten nicht zuverlässig ableitbar.

## 5. Ausgabe verstehen

Die Risikostufe ist eine einfache, nachvollziehbare Regelbewertung:

- `HIGH`: Daten fehlen oder sind unplausibel, Liquidität liegt unter der konfigurierten Schwelle oder Preis-/Volumendaten sind nicht vorhanden.
- `MEDIUM`: Pool ist sehr jung oder Liquidität ist relativ gering.
- `LOWER_FLAGS`: Es wurden von den implementierten Prüfungen keine starken Warnsignale gefunden. Das bedeutet **nicht**, dass der Token sicher ist.
- `UNKNOWN`: API-Daten fehlen oder konnten nicht zuverlässig interpretiert werden.

Die Regeln können keine Honeypots, bösartige Vertragslogik, gefälschte Volumina, verbundene Wallets oder künftige Rug Pulls zuverlässig erkennen. Insbesondere bei Solana lassen sich Mint-/Freeze-Rechte nicht allein aus Pool-Kerndaten ablesen.

## 6. CSV-Protokoll

Die Datei `scanner_log.csv` wird automatisch angelegt. Jede beobachtete Pool-Zeile enthält unter anderem Zeitstempel, Netzwerk, Pool-Adresse, Token-Namen/Symbole, Preis, Liquidität, Volumen, Pool-Alter und Risikogründe.

Die CSV-Datei ist ein Beobachtungsprotokoll, kein Nachweis realisierbarer Gewinne. Preise und Liquidität können sich zwischen Abfrage und Ausführung ändern.

## 7. Tests

Tests laufen ohne Internetzugriff:

```bash
python -m unittest discover -s tests -v
```

## 8. Sicherheit & Datenschutz

- Keine privaten Schlüssel, Seed Phrases oder Wallet-Verbindungen.
- Keine Käufe, Verkäufe, Signaturen oder Transaktionen.
- Nur öffentliche Marktdaten werden abgerufen.
- API-Abfragen sind begrenzt; verwende keine extrem kurzen Intervalle.
- Keine Garantie für Genauigkeit, Verfügbarkeit oder Profitabilität.
