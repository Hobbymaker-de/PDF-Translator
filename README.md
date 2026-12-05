# PDF-Übersetzer (nach Deutsch)

Ein Offline-Werkzeug, das Text aus PDF-Dateien extrahiert und ihn mit lokalen Übersetzungsmodellen nach Deutsch übersetzt. Es werden keine Daten ins Internet gesendet. Das Ergebnis wird als PDF im Layout des Originals, als Word-Dokument (`.docx`) und/oder als Textdatei (`.txt`) gespeichert.

## Funktionen

- Grafische Oberfläche (Tkinter) mit Dateiauswahl, Sprachauswahl und Fortschrittsanzeige
- Kommandozeilenmodus für Stapelverarbeitung oder Automatisierung
- Automatische Erkennung der Ausgangssprache (`langdetect`), oder manuelle Auswahl
- Übersetzung mit [Argos Translate](https://www.argosopentech.com/), vollständig offline
- Drei Ausgabeformate, auch mehrere in einem Durchgang (die Übersetzung läuft nur einmal):
  - **PDF (Layout wie Original):** Bilder, Tabellen, Linien und Farben bleiben erhalten. Der deutsche Text steht an der Stelle des Originaltexts, in Schriftgröße, Farbe, Fett- und Kursivdruck des Originals. Längerer deutscher Text darf bis zur nächsten Linie oder zum nächsten Text wachsen und wird nur wenn nötig verkleinert.
  - **Word:** ein Absatz je Textblock mit Größe, Fett- und Kursivdruck; jede PDF-Seite beginnt auf einer neuen Seite.
  - **Text:** mit Seitenmarkierungen (`--- Seite n ---`).
- Symbole (✓, ☐ …) und Lücken in Übungstexten (`_____`, `.....`) bleiben bei der Übersetzung erhalten
- Seiten ohne erkennbaren Text (Scans) werden gemeldet; in der PDF bleiben sie unverändert

## Voraussetzungen

- Windows (die fertige `.exe` wird für Windows gebaut)
- Python 3.13 (das Projekt wurde mit 3.13 getestet)
- Auf einem Intel-Mac: Python 3.12 (siehe [Entwicklung auf dem Mac](#entwicklung-auf-dem-mac))

## Installation

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## Übersetzungsmodelle laden

Die Übersetzungsmodelle werden nicht mit dem Repository mitgeliefert. Einmalig herunterladen:

```powershell
python download_models.py
```

Das Skript lädt alle verfügbaren Argos-Pakete in den Ordner `models/argos/`. Dafür ist eine Internetverbindung nötig. Danach arbeitet das Programm offline.

Die Modelle eines Sprachpaars müssen nach Deutsch vorhanden sein (z. B. `en_de`, `el_de`, `ru_de`). Nur installierte Sprachen erscheinen in der Auswahl.

## Verwendung

### Grafische Oberfläche

```powershell
python pdf_translator.py
```

1. PDF-Datei über „Durchsuchen …“ auswählen.
2. Ausgangssprache wählen (oder „Automatisch erkennen“).
3. Ausgabeformate ankreuzen (PDF, Word, Text; Standard: PDF).
4. „Übersetzen“ klicken und Speicherort wählen. Bei mehreren Formaten werden die weiteren Dateien mit gleichem Namen und passender Endung daneben gespeichert.

### Kommandozeile

```powershell
python pdf_translator.py --cli datei.pdf
python pdf_translator.py --cli datei.pdf --source en --out ergebnis.txt
python pdf_translator.py --cli datei.pdf --format pdf,docx
```

| Option | Beschreibung |
| --- | --- |
| `--cli` | ohne Oberfläche ausführen |
| `--source` | Ausgangssprache als Code (z. B. `en`, `el`, `ru`) oder `auto` (Standard) |
| `--format` | Ausgabeformate mit Komma getrennt: `pdf`, `docx`, `txt`. Ohne Angabe gilt die Endung von `--out`, sonst `txt` |
| `--out` | Ausgabedatei; die Endung wird je Format gesetzt. Standard ist `<PDF-Name>_de` neben der PDF |

## Eine .exe bauen

```powershell
pyinstaller PDF-Translator.spec
```

Das Ergebnis liegt in `dist\PDF-Translator\`. Der Ordner `models\argos` wird beim Bauen mit eingepackt, daher vorher `download_models.py` ausführen.

## Grenzen der Layout-PDF

- Gescannte Seiten ohne Textebene bleiben unverändert (keine Texterkennung).
- Gedrehter Text bleibt im Original.
- Innerhalb eines Absatzes gilt eine Formatierung: Ist nur ein Wort fett, wird der Absatz nach der überwiegenden Formatierung gesetzt.
- Die Schrift ist eine Standardschrift (mit oder ohne Serifen), nicht die Originalschrift.

## Entwicklung auf dem Mac

Auf Intel-Macs gibt es PyTorch (für Argos/Stanza) nur bis Version 2.2.2, das höchstens Python 3.12 unterstützt. PyMuPDF 2.1 und sentencepiece 0.2.3 gibt es dort nicht als fertige Pakete. Daher:

```bash
uv venv --python 3.12 ~/.venvs/pdf-translator
grep -v pymupdf requirements.txt > /tmp/req-mac.txt
uv pip install --python ~/.venvs/pdf-translator/bin/python \
    --only-binary sentencepiece,pymupdf,torch,ctranslate2,numpy \
    -r /tmp/req-mac.txt pymupdf "numpy<2"
~/.venvs/pdf-translator/bin/python pdf_translator.py
```

Das venv liegt bewusst außerhalb des SynologyDrive-Ordners (über 1 GB, und Mac-Dateien laufen nicht unter Windows).

Auf macOS setzt das Programm `OMP_NUM_THREADS=1`. Sonst stürzt die Satztrennung ab, weil PyTorch und CTranslate2 jeweils eine eigene OpenMP-Bibliothek mitbringen.

## Projektstruktur

| Datei / Ordner | Inhalt |
| --- | --- |
| `pdf_translator.py` | Hauptprogramm (GUI und CLI) |
| `download_models.py` | Lädt die Argos-Übersetzungsmodelle |
| `PDF-Translator.spec` | PyInstaller-Konfiguration für die `.exe` |
| `requirements.txt` | Python-Abhängigkeiten |
| `models/argos/` | Lokale Übersetzungsmodelle |
| `tests/` | Testskripte und Beispiel-PDFs (`tests/samples/`) |

## Einschränkungen

- **Gescannte PDFs** werden nicht per OCR gelesen. Enthält eine Seite nur ein Bild, bleibt sie leer und wird als „Seite ohne Text“ gemeldet. Die Testdateien mit `_scan` im Namen zeigen diesen Fall.
- Die Qualität hängt vom jeweiligen Argos-Modell ab.
- Die Spaltenstruktur des PDFs geht teilweise verloren, da Absätze aus dem reinen Textfluss gebildet werden.

## Abhängigkeiten

| Paket | Version | Zweck |
| --- | --- | --- |
| [PyMuPDF](https://pymupdf.readthedocs.io/) | 2.1 | Text aus PDFs lesen |
| [langdetect](https://github.com/Mimino666/langdetect) | 1.0.9 | Sprache erkennen |
| [Argos Translate](https://github.com/argosopentech/argos-translate) | 1.11.0 | Offline-Übersetzung |
| [PyInstaller](https://pyinstaller.org/) | 6.22.3 | `.exe` bauen (optional) |
