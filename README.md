# scanStudio

Schlanke Web-Oberfläche für den **Canon CanoScan LiDE 400** (über `sane-pixma` in Docker), optimiert für **Solarografie** (echte 48-Bit / 1200-DPI Roh-TIFFs ohne belichtenden Vorscan) und **normale Scans** mit Vorschau und interaktivem Ausschnitt-Rahmen.

## Funktionen

- **Solarografie-Direktscan (ohne Vorscan):**
  - Kein Vorscan, um lichtempfindliches Fotopapier nicht vorzubelichten.
  - Feste Format-Presets (`10×15 cm`, `13×18 cm`, `DIN A5`, `DIN A4 voll`) oder freie Millimeter-Eingabe ab der oberen linken Scanner-Ecke (`0, 0 mm`).
  - Unverändertes **48-Bit RGB (3 × 16 Bit)** oder **16-Bit Graustufen** Roh-TIFF direkt von `scanimage` (`--resolution 600|1200|2400`).
  - Automatische Verifikation über `tiffinfo` nach jedem TIFF-Scan.
  - Optionale separate 8-Bit-Vorschau (`_preview.jpg`) via `libvips`, ohne das 48-Bit-Original zu verändern.
- **Normaler Scan (mit Vorschau & Zuschnitt):**
  - Schneller 75-DPI-Vorschau-Scan der gesamten A4-Fläche.
  - Ausschnitt-Rahmen direkt per Maus oder Touch aufziehen, verschieben und an den Ecken anpassen.
  - Auflösung (`150`–`1200 DPI`), Farbmodus (`Color`, `48 bits color`, `Gray`, `16 bits gray`, `Lineart`) und Dateiformat (`TIFF`, `PNG`, `JPEG`) frei wählbar.
- **Drehen, Begradigen & Nach-Zuschneiden (volle Farbtiefe via `libvips`):**
  - Verlustfreies `90° / 180° / 270°`-Drehen direkt beim Scannen.
  - Interaktiver Browser-Editor nach dem Scan (`90°`-Drehung, Fein-Begradigen `±15°` mit Hilfsgitter und Zuschnitt-Rahmen), standardmäßig als neue `_edited`-Kopie (Original bleibt unberührt, 48-Bit-TIFF bleibt 16 Bit/Kanal).
- **Direkte Ablage:** Speichert direkt in auswählbare Zielordner unter `/srv/kunst` (z. B. `Scans_Eingang`, `Solargrafie/2026`) mit direktem Download und Link in FileBrowser.

## Host-Voraussetzungen (Ubuntu / Linux)

Damit `sane-pixma` echten **48-Bit-Zugriff** auf den Canon LiDE 400 erhält, darf `ipp-usb` das Gerät nicht belegen:

```bash
sudo systemctl mask --now ipp-usb
sudo usermod -aG scanner "$USER"
```

Die Gruppen-ID (`scanner`, standardmäßig `108`) ggf. in `compose.yaml` (`group_add`) anpassen (`getent group scanner`).

## Starten mit Docker Compose

```bash
mkdir -p data
docker compose up -d --build
```

Der Dienst lauscht lokal auf `127.0.0.1:8083` und wird über den Nginx-HTTPS-Proxy auf Port `8446` bereitgestellt.

## Projektstruktur

- `Dockerfile` – Ubuntu 26.04 mit `sane-utils`, `libsane1` (nur `pixma`-Backend aktiviert), `libtiff-tools`, `libvips-tools`, Python 3
- `compose.yaml` – nicht-privilegierter Container mit USB-Cgroup-Regel (`c 189:* rwm`)
- `app/server.py` – HTTP-API, asynchroner Scan-Worker, `tiffinfo`-Verifikation, `libvips`-Konvertierung
- `app/index.html` – Weboberfläche (Solarografie- & Normal-Scan-Modus, interaktiver Crop-Rahmen)
