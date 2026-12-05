"""PDF-Übersetzer nach Deutsch.

Liest den Text aus PDF-Dateien und übersetzt ihn offline mit Argos Translate.
Das Programm hat zwei Betriebsarten:

- GUI (Tkinter), Standard: ``python pdf_translator.py``
- Kommandozeile: ``python pdf_translator.py --cli datei.pdf``
"""

import argparse
import os
import queue
import re
import sys
import threading
from pathlib import Path


def app_dir() -> Path:
    """Gibt den Ordner zurück, in dem das Programm liegt.

    Bei der fertigen .exe (PyInstaller, eingefroren) ist das der Ordner der EXE.
    Im normalen Python-Betrieb ist es der Ordner dieser Datei.
    Davon hängt ab, wo der Ordner ``models`` gesucht wird.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


MODELS = app_dir() / "models"
# Argos sucht seine Sprachpakete über diese Umgebungsvariable. Sie muss gesetzt
# sein, bevor argostranslate importiert wird.
os.environ["ARGOS_PACKAGES_DIR"] = str(MODELS / "argos")

# Die .exe wird ohne Konsole gebaut (console=False). Dann gibt es kein stdout
# und kein stderr (None). Ohne Ersatz würde jede Ausgabe (z. B. von Bibliotheken)
# mit einem Fehler abbrechen. Ersatz ist ein Null-Gerät, die Ausgabe wird verworfen.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# Auf macOS bringen PyTorch (für Stanza) und CTranslate2 (für Argos) jeweils
# eine eigene OpenMP-Bibliothek mit. Laufen beide mit mehreren Threads, stürzt
# das Programm bei der Satztrennung ab (Segmentation Fault). Mit einem
# OpenMP-Thread läuft es stabil. Muss vor dem Import von torch gesetzt sein.
# Windows ist nicht betroffen und bleibt unverändert.
if sys.platform == "darwin":
    os.environ.setdefault("OMP_NUM_THREADS", "1")

import html  # noqa: E402
import unicodedata  # noqa: E402
from dataclasses import dataclass  # noqa: E402

import pymupdf  # noqa: E402
from langdetect import DetectorFactory, detect  # noqa: E402
import argostranslate.translate as tr  # noqa: E402
import stanza  # noqa: E402

# Argos nutzt für die Satztrennung Stanza. Stanza lädt beim Erstellen einer
# Pipeline standardmäßig die aktuelle resources.json von GitHub, auch wenn alle
# Modelle lokal vorliegen. Ohne Netz bricht das ab. Der Patch unten setzt den
# Standard auf NONE, also keine Online-Abfrage. Ein beim Aufruf explizit
# übergebener Wert hat weiterhin Vorrang (setdefault).
_stanza_pipeline = stanza.Pipeline


def _offline_pipeline(*args, **kwargs):
    """Ersetzt ``stanza.Pipeline`` und setzt ``download_method=NONE``, falls nichts angegeben ist."""
    kwargs.setdefault("download_method", stanza.DownloadMethod.NONE)
    return _stanza_pipeline(*args, **kwargs)


stanza.Pipeline = _offline_pipeline

# Seed für langdetect. Ohne festen Seed kann die Spracherkennung bei gleichem
# Text leicht unterschiedliche Ergebnisse liefern.
DetectorFactory.seed = 0

AUTO = "auto"
AUTO_LABEL = "Automatisch erkennen"
# Zielsprache ist immer Deutsch (Argos-Code).
TARGET = "de"
# langdetect verwendet teils andere Codes als Argos. Diese Tabelle übersetzt
# die erkannten Codes in die Argos-Codes.
LANGDETECT_MAP = {"zh-cn": "zh", "zh-tw": "zt", "no": "nb"}

# Unterstützte Ausgabeformate: Kürzel -> (Anzeigename, Dateiendung).
# Die Reihenfolge bestimmt die Anzeige in der GUI.
FORMATS = {
    "pdf": ("PDF (Layout wie Original)", ".pdf"),
    "docx": ("Word-Dokument", ".docx"),
    "txt": ("Textdatei", ".txt"),
}
EXT_TO_FORMAT = {ext: fmt for fmt, (_, ext) in FORMATS.items()}

# Symbolschriften wie Wingdings legen ihre Zeichen in den privaten
# Unicode-Bereich (U+F0xx). Ein Haken ist dort z. B. U+F0FC statt ✓. Ohne
# Umwandlung erscheint er in der Ausgabe als leeres Kästchen. Die Tabelle
# enthält die in Formularen häufigsten Zeichen.
SYMBOL_FONT_CHARS = str.maketrans({
    "\uf0fc": "✓", "\uf0fb": "✗", "\uf0fd": "☒", "\uf0fe": "☑",
    "\uf0a8": "☐", "\uf06f": "☐", "\uf0b7": "•", "\uf0a7": "▪",
    "\uf0d8": "➢", "\uf0e0": "→", "\uf0e8": "➔",
})


@dataclass
class Block:
    """Ein Textblock einer PDF-Seite (meist ein Absatz, eine Überschrift oder eine Tabellenzelle).

    Felder:
        rect: Position auf der Seite (x0, y0, x1, y1) in Punkt.
        text: Originaltext, Zeilen zusammengefügt.
        size: Vorherrschende Schriftgröße in Punkt.
        color: Vorherrschende Textfarbe als Zahl 0xRRGGBB.
        bold: True, wenn der Block überwiegend fett gesetzt ist.
        italic: True, wenn der Block überwiegend kursiv gesetzt ist.
        serif: True bei Serifenschrift (z. B. Times), sonst serifenlos.
        horizontal: False bei gedrehtem Text. Solche Blöcke bleiben in der
            PDF-Ausgabe unverändert, weil sich ihre Box nicht einfach füllen lässt.
        lines: Anzahl der Zeilen im Original.
        line_height: Zeilenabstand im Original als Vielfaches der Schriftgröße.
        box: Größte Box (x0, y0, x1, y1), in die die Übersetzung in der
            PDF-Ausgabe gesetzt werden darf. Sie reicht nach rechts und unten
            bis zur nächsten Linie, zum nächsten Bild oder zum nächsten Text.
        translated: Deutsche Übersetzung, wird später gesetzt.
    """

    rect: tuple
    text: str
    size: float
    color: int
    bold: bool
    italic: bool
    serif: bool
    horizontal: bool
    lines: int = 1
    line_height: float = 1.15
    box: tuple = ()
    translated: str = ""


def output_path(base: Path, fmt: str) -> Path:
    """Bildet den Ausgabepfad für ein Format aus einem Basispfad.

    Hat ``base`` schon eine bekannte Endung (z. B. ``x.txt``), wird sie ersetzt.
    Sonst wird die Endung angehängt. Das ist wichtig bei Namen mit Punkt wie
    ``Bericht v1.2_de``: ``with_suffix`` würde dort ``.2_de`` abschneiden.
    """
    ext = FORMATS[fmt][1]
    if base.suffix.lower() in EXT_TO_FORMAT:
        return base.with_suffix(ext)
    return base.with_name(base.name + ext)


def installed_sources() -> dict[str, tr.Language]:
    """Ermittelt alle Ausgangssprachen, aus denen ins Deutsche übersetzt werden kann.

    Es werden nur Sprachen zurückgegeben, für die ein Übersetzungspaket
    nach Deutsch installiert ist. Deutsch selbst wird übersprungen.

    Rückgabe: Dictionary Sprachcode -> Argos-Language-Objekt.
    Ist Deutsch nicht installiert, ist das Dictionary leer.
    """
    langs = {lang.code: lang for lang in tr.get_installed_languages()}
    target = langs.get(TARGET)
    if target is None:
        return {}
    result = {}
    for code, lang in langs.items():
        if code == TARGET:
            continue
        # get_translation gibt nur dann ein Ergebnis, wenn lang -> de existiert.
        if lang.get_translation(target) is not None:
            result[code] = lang
    return result


def _page_edges(page) -> tuple[list[tuple], list[tuple]]:
    """Sammelt die Kanten von Linien, Rechtecken und Bildern einer Seite.

    Sie dienen als Grenzen: Tabellenzellen werden an senkrechten Linien
    getrennt, und eine übersetzte Box darf nicht über eine Linie oder ein
    Bild hinauswachsen. Dünne Rechtecke (unter 3 pt) zählen als Linie,
    größere Rechtecke und Bilder liefern ihre vier Ränder.

    Rückgabe: (senkrechte Kanten als (x, y0, y1), waagerechte Kanten als (y, x0, x1)).
    """
    vert: list[tuple] = []
    horiz: list[tuple] = []

    def add(r: pymupdf.Rect) -> None:
        if r.width < 3 <= r.height:
            vert.append(((r.x0 + r.x1) / 2, r.y0, r.y1))
        elif r.height < 3 <= r.width:
            horiz.append(((r.y0 + r.y1) / 2, r.x0, r.x1))
        elif r.width >= 3 and r.height >= 3:
            vert.extend([(r.x0, r.y0, r.y1), (r.x1, r.y0, r.y1)])
            horiz.extend([(r.y0, r.x0, r.x1), (r.y1, r.x0, r.x1)])

    for path in page.get_drawings():
        for item in path["items"]:
            if item[0] == "l":
                p1, p2 = item[1], item[2]
                add(pymupdf.Rect(min(p1.x, p2.x), min(p1.y, p2.y), max(p1.x, p2.x), max(p1.y, p2.y)))
            elif item[0] == "re":
                add(pymupdf.Rect(item[1]))
            elif item[0] == "qu":
                add(item[1].rect)
    for img in page.get_image_info():
        add(pymupdf.Rect(img["bbox"]))
    return vert, horiz


def _has_alnum(text: str) -> bool:
    """Prüft, ob ein Text mindestens einen Buchstaben oder eine Ziffer enthält."""
    return any(ch.isalnum() for ch in text)


def _is_bold(span: dict) -> bool:
    """Prüft, ob ein Span fett ist. Bit 16 der Flags oder ein Schriftname wie "Arial Black"."""
    font = span["font"].lower()
    return bool(span["flags"] & 16) or any(w in font for w in ("bold", "black", "heavy", "semibold"))


def _make_span(span: dict, chars: list[dict]) -> dict:
    """Erzeugt aus einem Teil der Zeichen eines Spans einen neuen Span mit Text und Box."""
    rect = pymupdf.Rect()
    for c in chars:
        if c["c"].strip():
            rect |= c["bbox"]
    if rect.is_empty:
        rect = pymupdf.Rect(chars[0]["bbox"]) | chars[-1]["bbox"]
    part = {k: v for k, v in span.items() if k != "chars"}
    part.update(chars=chars, bbox=tuple(rect), text=_spaced_text(chars, span["size"]))
    return part


def _spaced_text(chars: list[dict], size: float) -> str:
    """Setzt den Text aus Zeichen zusammen und korrigiert gesperrte Schrift.

    Bei gesperrter Schrift (``М и н и с т е р с т в о``) steht zwischen
    jedem Buchstaben ein Leerzeichen. Die Übersetzung versteht das nicht.
    Erkennung: mindestens vier Teile, davon mindestens 70 % einzelne
    Buchstaben. Dann werden die Wortgrenzen aus den Abständen der Zeichen
    bestimmt: Ein Abstand deutlich über dem üblichen (Median) ist eine
    Wortgrenze.
    """
    text = "".join(c["c"] for c in chars)
    tokens = text.split()
    if len(tokens) < 4 or sum(len(t) == 1 for t in tokens) < 0.7 * len(tokens):
        return text
    letters = [c for c in chars if c["c"].strip()]
    gaps = [b["bbox"][0] - a["bbox"][2] for a, b in zip(letters, letters[1:])]
    median = sorted(gaps)[len(gaps) // 2]
    out = letters[0]["c"]
    for gap, c in zip(gaps, letters[1:]):
        out += (" " if gap > median + size * 0.15 else "") + c["c"]
    return out


def _split_spans(line, vert: list[tuple]) -> list[dict]:
    """Bereitet die Spans einer Zeile vor (Grundlage: ``rawdict`` mit einzelnen Zeichen).

    Ein Span wird geteilt, wo eine senkrechte Linie (Zellrand) zwischen
    zwei Zeichen liegt oder wo zwischen zwei Zeichen eine Lücke größer als
    zwei Schriftgrößen ist. (Kleinere Lücken kommen im Blocksatz vor.) So landen z. B. zwei Tabellenköpfe, die im PDF ein
    einziges Textstück sind, in getrennten Zellen. Jeder Span erhält außerdem
    ein Feld ``text`` (siehe ``_spaced_text``).
    """
    result = []
    for span in line["spans"]:
        chars = span["chars"]
        if not chars:
            continue
        y0, y1 = span["bbox"][1], span["bbox"][3]
        edges = [x for x, ey0, ey1 in vert if ey0 < y1 and ey1 > y0]
        part: list[dict] = []
        last_x1 = None  # rechter Rand des letzten sichtbaren Zeichens
        for c in chars:
            visible = bool(c["c"].strip())
            if visible and part and last_x1 is not None:
                x0 = c["bbox"][0]
                cut = x0 - last_x1 > span["size"] * 2 or any(last_x1 - 1 <= x <= x0 + 1 for x in edges)
                if cut:
                    result.append(_make_span(span, part))
                    part = []
            part.append(c)
            if visible:
                last_x1 = c["bbox"][2]
        if part:
            result.append(_make_span(span, part))
    return result


def _line_segments(line, vert: list[tuple]) -> list[list[dict]]:
    """Teilt eine PDF-Zeile an großen Lücken und an senkrechten Linien in Stücke.

    In Tabellen und mehrspaltigen Layouts liegen Texte aus verschiedenen
    Zellen oft in derselben Zeile. Ist die Lücke zwischen zwei Spans größer
    als zwei Schriftgrößen oder liegt eine senkrechte Linie (Zellrand)
    dazwischen, gehören sie nicht zusammen. Spans nur aus
    Leerzeichen werden übersprungen: Ihre Position ist oft weit vom Text
    entfernt und würde die Box verfälschen.

    Rückgabe: Liste von Stücken, jedes Stück ist eine Liste von Spans.
    """
    segments: list[list[dict]] = []
    for s in _split_spans(line, vert):
        if not s["text"].strip():
            continue
        if segments:
            prev = segments[-1][-1]
            gap_x0, gap_x1 = prev["bbox"][2] - 1, s["bbox"][0] + 1
            y0, y1 = s["bbox"][1], s["bbox"][3]
            divided = any(gap_x0 <= x <= gap_x1 and ey0 < y1 and ey1 > y0 for x, ey0, ey1 in vert)
            if divided or s["bbox"][0] - prev["bbox"][2] > max(s["size"], prev["size"]) * 2:
                segments.append([s])
                continue
            segments[-1].append(s)
        else:
            segments.append([s])
    return segments


def pdf_blocks(page) -> list[Block]:
    """Liest die Absätze einer PDF-Seite mit Position und Schriftmerkmalen.

    Die Blöcke von PyMuPDF sind für die Layout-Ausgabe oft zu grob (Überschrift
    und Text, oder ganze Tabellenzeilen in einem Block). Deshalb werden die
    Absätze hier selbst gebildet:

    1. Jede Zeile wird an großen Lücken in Stücke geteilt (``_line_segments``).
    2. Ein Stück wird an einen Absatz angehängt, wenn es sich waagerecht mit
       dessen letzter Zeile überschneidet und

       - direkt darunter liegt (Abstand höchstens eine halbe Schriftgröße),
         ähnlich groß ist und die letzte Zeile nicht kurz ist, oder
       - mit größerem Zeilenabstand darunter liegt (bis zwei Schriftgrößen),
         der Satz aber offensichtlich weiterläuft: Die letzte Zeile endet
         nicht mit einem Satzzeichen, ist nicht kurz, hat dieselbe Größe und
         denselben Fettdruck, und keine Linie liegt dazwischen. So werden
         Briefe mit weitem Zeilenabstand als ganze Sätze übersetzt, Wortlisten
         und Tabellen aber nicht vermischt.

       „Kurz“ heißt: unter 60 % der verfügbaren Breite (bis zur nächsten
       Linie oder zum Rand). Eine kurze Zeile gilt als gewollter Umbruch,
       außer sie endet mit Trennstrich oder die nächste Zeile beginnt mit
       einem Kleinbuchstaben (dann reichen 40 %).

       Sonst beginnt es einen neuen Absatz.
    3. Zeilen zusammenfügen. Endet eine Zeile mit Bindestrich und beginnt die
       nächste mit einem Buchstaben, wird die Silbentrennung aufgehoben
       (``Über-`` + ``setzung`` = ``Übersetzung``).
    4. Schriftgröße, Farbe, Fett, Kursiv und Serifen nach dem überwiegenden
       Teil des Textes bestimmen (gewichtet nach Zeichenzahl).

    Rückgabe: Liste der Absätze in der Reihenfolge der PDF (kann leer sein, z. B. bei Scans).
    """
    # rawdict liefert jedes Zeichen mit Position. Das braucht _split_spans.
    data = page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_TEXT)
    vert, horiz = _page_edges(page)
    # Linker Rand der Seite = kleinste x-Position eines Textes. Der rechte
    # Rand wird gespiegelt angenommen.
    xs = [ln["bbox"][0] for b in data["blocks"] if b.get("type") == 0 for ln in b["lines"]]
    right_margin = page.rect.x1 - min(xs, default=0)

    def column_right(r: pymupdf.Rect) -> float:
        """Rechte Grenze der Spalte, in der ``r`` liegt: nächste Linie rechts oder der Seitenrand."""
        return min([right_margin] + [x for x, ey0, ey1 in vert
                                     if x >= r.x1 - 1 and ey0 < r.y1 - 1 and ey1 > r.y0 + 1])

    def line_between(upper: pymupdf.Rect, lower: pymupdf.Rect) -> bool:
        """Prüft, ob eine waagerechte Linie zwischen zwei Zeilen liegt."""
        return any(upper.y1 - 1 <= y <= lower.y0 + 1 and ex0 < upper.x1 and ex1 > upper.x0
                   for y, ex0, ex1 in horiz)

    # Jeder Absatz ist ein Dictionary mit "lines" (Liste von Stücken),
    # "rect" (gemeinsame Box) und "size" (Schriftgröße der ersten Zeile).
    paras: list[dict] = []
    for b in data["blocks"]:
        if b.get("type") != 0:  # 1 wären Bilder
            continue
        for line in b["lines"]:
            dx, dy = line["dir"]
            horizontal = abs(dy) < 0.01 and dx > 0
            for seg in _line_segments(line, vert):
                rect = pymupdf.Rect()
                for s in seg:
                    rect |= s["bbox"]
                size = max(s["size"] for s in seg)
                bold = _is_bold(seg[0])
                seg_text = " ".join("".join(s["text"] for s in seg).split())
                target = None
                if horizontal:
                    for p in reversed(paras):
                        last = p["lines"][-1]
                        lr = last["rect"]
                        if not p["horizontal"] or not (rect.x0 < lr.x1 and rect.x1 > lr.x0):
                            continue
                        # Zeilen ohne Buchstaben und Ziffern (z. B. eine Linie aus
                        # Unterstrichen) bleiben eigene Blöcke und damit unverändert.
                        if not _has_alnum(last["text"]) or not _has_alnum(seg_text):
                            continue
                        gap = rect.y0 - lr.y1
                        # Wie viel der verfügbaren Breite nutzt die letzte Zeile?
                        # Eine kurze Zeile ist ein gewollter Umbruch (Überschrift,
                        # Grußformel), außer der Satz läuft erkennbar weiter.
                        avail = column_right(lr) - lr.x0
                        fill = (lr.x1 - lr.x0) / avail if avail > 0 else 1.0
                        seg_start = seg[0]["text"].lstrip()[:1]
                        hyphen = last["text"].endswith("-")
                        lower = seg_start.islower()
                        continues = hyphen or fill >= 0.6 or (lower and fill >= 0.4)
                        tight = (0.6 < size / p["size"] < 1.4 and -size * 0.5 < gap < size * 0.5
                                 and (continues or lower))
                        loose = (
                            abs(size / last["size"] - 1) < 0.05
                            and 0 <= gap < size * 2
                            and bold == last["bold"]
                            and last["text"][-1:] not in ".!?:;"
                            and continues
                            and not line_between(lr, rect)
                        )
                        if tight or loose:
                            target = p
                            break
                if target is None:
                    target = {"lines": [], "rect": pymupdf.Rect(rect), "size": size,
                              "horizontal": horizontal}
                    paras.append(target)
                target["lines"].append({"spans": seg, "rect": rect, "size": size,
                                        "bold": bold, "text": seg_text})
                target["rect"] |= rect

    blocks = []
    for p in paras:
        text = ""
        # Zeichenzahl je Merkmal, um das vorherrschende Merkmal zu finden.
        sizes, colors = {}, {}
        bold_chars = italic_chars = serif_chars = chars = 0
        for line in p["lines"]:
            line_text = " ".join("".join(s["text"] for s in line["spans"]).split())
            if text.endswith("-") and line_text[:1].isalpha():
                text = text[:-1] + line_text
            else:
                text = f"{text} {line_text}" if text else line_text
            for s in line["spans"]:
                n = len(s["text"].strip())
                chars += n
                size = round(s["size"], 1)
                sizes[size] = sizes.get(size, 0) + n
                colors[s["color"]] = colors.get(s["color"], 0) + n
                font = s["font"].lower()
                # Bit 2 = kursiv, Bit 4 = Serifen (Fett siehe _is_bold).
                if _is_bold(s):
                    bold_chars += n
                if s["flags"] & 2 or "italic" in font or "oblique" in font:
                    italic_chars += n
                if s["flags"] & 4:
                    serif_chars += n
        text = " ".join(text.split()).translate(SYMBOL_FONT_CHARS)
        if not text:
            continue
        # Zeilenabstand: mittlerer Abstand der Grundlinien geteilt durch die
        # Schriftgröße. Begrenzt, damit Ausreißer das Layout nicht sprengen.
        main_size = max(sizes, key=sizes.get)
        tops = [ln["rect"].y1 for ln in p["lines"]]
        line_height = 1.15
        if len(tops) > 1:
            pitch = (tops[-1] - tops[0]) / (len(tops) - 1)
            line_height = min(max(pitch / main_size, 1.0), 3.0)
        blocks.append(Block(
            rect=tuple(p["rect"]),
            text=text,
            size=main_size,
            color=max(colors, key=colors.get),
            bold=bold_chars * 2 > chars,
            italic=italic_chars * 2 > chars,
            serif=serif_chars * 2 > chars,
            horizontal=p["horizontal"],
            lines=len(p["lines"]),
            line_height=line_height,
        ))
    _set_boxes(page, blocks, vert, horiz)
    # Lesereihenfolge: Die PDF speichert Kopf- und Fußzeilen oft an
    # beliebiger Stelle. Für Word und Text kommen Blöcke im oberen Zehntel
    # der Seite nach vorn und Blöcke im unteren Zehntel ans Ende. Sonst
    # bleibt die Reihenfolge der PDF erhalten (sorted ist stabil).
    height = page.rect.height

    def zone(b: Block) -> int:
        if b.rect[3] < height * 0.1:
            return 0
        if b.rect[1] > height * 0.9:
            return 2
        return 1

    return sorted(blocks, key=zone)


def _readable(b: Block) -> bool:
    """False für Blöcke, die nur aus Zeichen des privaten Unicode-Bereichs bestehen.

    Das sind Zierzeichen aus Symbolschriften ohne Unicode-Gegenstück. In der
    PDF bleiben sie unverändert, in Word und Text wären sie nur Kästchen.
    """
    return any(unicodedata.category(ch) != "Co" for ch in b.translated if not ch.isspace())


def _set_boxes(page, blocks: list[Block], vert: list[tuple], horiz: list[tuple]) -> None:
    """Bestimmt für jeden Block die größte Box für die Übersetzung (``Block.box``).

    Deutscher Text ist meist länger als das Original. Damit er nicht unnötig
    verkleinert wird, darf die Box wachsen:

    - nach rechts bis zur nächsten senkrechten Linie, zum nächsten Text
      daneben oder bis zum rechten Rand. Bei mehrzeiligen Absätzen ist das
      der gespiegelte linke Rand, damit die Spaltenbreite gleich bleibt.
      Einzeilige Texte (Überschriften, Kopfzeilen) dürfen bis 20 pt vor die
      Seitenkante wachsen, damit sie nicht umbrechen,
    - danach nach unten bis zur nächsten waagerechten Linie, zum nächsten
      Text darunter oder bis kurz vor das Seitenende.

    Die Box wird nie kleiner als das Original. Der Text beginnt weiterhin
    oben links an der Originalposition.
    """
    if not blocks:
        return
    page_rect = page.rect
    left_margin = min(b.rect[0] for b in blocks)
    for b in blocks:
        x0, y0, x1, y1 = b.rect
        pad = b.size * 0.3

        # Nach rechts: Alles, was rechts davon liegt und sich in der Höhe
        # überschneidet, begrenzt die Box.
        limits = [page_rect.x1 - (left_margin if b.lines > 1 else min(left_margin, 20))]
        limits += [x - 2 for x, ey0, ey1 in vert if x >= x1 - 1 and ey0 < y1 - 1 and ey1 > y0 + 1]
        limits += [o.rect[0] - pad for o in blocks
                   if o is not b and o.rect[0] >= x1 - 1 and o.rect[1] < y1 - 1 and o.rect[3] > y0 + 1]
        right = max(x1, min(limits))

        # Nach unten: Alles, was darunter liegt und sich in der Breite
        # (bereits nach rechts erweitert) überschneidet, begrenzt die Box.
        limits = [page_rect.y1 - 20]
        limits += [y - 1 for y, ex0, ex1 in horiz if y >= y1 - 1 and ex0 < right - 1 and ex1 > x0 + 1]
        limits += [o.rect[1] - 1 for o in blocks
                   if o is not b and o.rect[1] >= y1 - 1 and o.rect[0] < right - 1 and o.rect[2] > x0 + 1]
        bottom = max(y1 + pad, min(limits))

        b.box = (x0, y0, right, bottom)


def write_txt(pages: list[list[Block]], out: Path) -> None:
    """Schreibt die Übersetzung als Textdatei.

    Jede Seite beginnt mit ``--- Seite n ---``, nach jedem Block folgt eine Leerzeile.
    """
    lines = []
    for i, blocks in enumerate(pages, 1):
        lines.append(f"--- Seite {i} ---")
        lines.append("")
        for b in filter(_readable, blocks):
            lines.append(b.translated)
            lines.append("")
    out.write_text("\n".join(lines), encoding="utf-8")


def write_docx(pages: list[list[Block]], out: Path) -> None:
    """Schreibt die Übersetzung als Word-Dokument.

    Jede PDF-Seite beginnt auf einer neuen Word-Seite. Jeder Block wird ein
    Absatz mit der Schriftgröße, dem Fett- und dem Kursivdruck des Originals. Die Farbe wird
    nicht übernommen: Weißer Text auf farbigem Hintergrund wäre in Word unsichtbar.
    Seiten ohne Text erhalten einen grauen Hinweis, damit die Seitenzählung
    zum Original passt.
    """
    from docx import Document
    from docx.shared import Pt, RGBColor

    doc = Document()
    for i, blocks in enumerate(pages, 1):
        if i > 1:
            doc.add_page_break()
        blocks = list(filter(_readable, blocks))
        if not blocks:
            run = doc.add_paragraph().add_run(f"(Seite {i}: kein Text erkannt)")
            run.italic = True
            run.font.color.rgb = RGBColor(0x80, 0x80, 0x80)
            continue
        for b in blocks:
            run = doc.add_paragraph().add_run(b.translated)
            run.bold = b.bold
            run.italic = b.italic
            # Sehr kleine oder sehr große Schriften begrenzen, damit das
            # Dokument lesbar bleibt.
            run.font.size = Pt(min(max(round(b.size), 8), 28))
    doc.save(out)


def write_pdf(pdf: Path, pages: list[list[Block]], out: Path) -> None:
    """Schreibt eine PDF mit dem Layout des Originals.

    Ablauf je Seite:
    1. Den Originaltext aller übersetzten Blöcke entfernen (Schwärzung ohne
       Füllfarbe). Bilder, Linien und Hintergründe bleiben erhalten.
    2. Die Übersetzung in die Box des Originalblocks setzen, mit Schriftgröße,
       Farbe, Fett- und Kursivdruck und Schriftart (mit/ohne Serifen) des Originals.
       Deutscher Text ist oft länger. Die Box darf deshalb bis zur nächsten
       Linie oder zum nächsten Text wachsen (``_set_boxes``). Passt er auch
       dann nicht, wird er automatisch kleiner gesetzt.

    Unverändert bleiben: Blöcke ohne Buchstaben (z. B. Seitenzahlen), Blöcke,
    deren Übersetzung gleich dem Original ist, gedrehter Text und Seiten ohne
    Text (Scans).
    """
    doc = pymupdf.open(pdf)
    for page, blocks in zip(doc, pages):
        todo = [b for b in blocks if b.horizontal and b.translated != b.text]
        if not todo:
            continue
        for b in todo:
            page.add_redact_annot(b.rect, fill=False)
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_NONE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )
        for b in todo:
            css = (
                "* {"
                f"font-family: {'serif' if b.serif else 'sans-serif'};"
                f"font-size: {b.size:.1f}px;"
                f"color: #{b.color:06x};"
                f"font-weight: {'bold' if b.bold else 'normal'};"
                f"font-style: {'italic' if b.italic else 'normal'};"
                f"line-height: {b.line_height:.2f};"
                "}"
            )
            # b.box ist die erweiterte Box (siehe _set_boxes).
            # scale_low=0: beliebig verkleinern, damit der ganze Text in die Box passt.
            page.insert_htmlbox(pymupdf.Rect(b.box), html.escape(b.translated), css=css, scale_low=0)
    # garbage/deflate: entfernte Textreste aufräumen und komprimieren.
    doc.save(out, garbage=3, deflate=True)
    doc.close()


# Lücken in Übungstexten: Unterstriche (auch mit Beispiel-Lösung wie
# "_____0_____") und Punktreihen. Die Übersetzung würde sie weglassen.
BLANK_RE = re.compile(r"_{2,}(?:\w{1,3}_{2,})?|\.{4,}|…{2,}")


def translate_text(translation, text: str) -> str:
    """Übersetzt einen Text und schützt dabei Symbole und Lücken.

    Argos bricht bei Symbolen wie ✓ oder ☐ oft ab und lässt den Rest des
    Satzes weg. Lücken wie ``_____`` lässt es einfach aus. Deshalb wird jede
    Lücke (``BLANK_RE``) und jede Folge von Symbolen (Unicode-Kategorien "So"
    und "Co") vor der Übersetzung durch einen Platzhalter ``[n]`` ersetzt.
    Diese Form übersteht die Übersetzung erfahrungsgemäß unverändert. Danach
    werden die Originalzeichen wieder eingesetzt. Die Nummern beginnen
    oberhalb aller ``[n]``, die schon im Text stehen, damit nichts
    verwechselt wird. Geht ein Platzhalter bei der Übersetzung verloren,
    fehlt nur das Zeichen.
    """
    n = max((int(x) for x in re.findall(r"\[(\d+)\]", text)), default=0)
    parts: list[str] = []
    symbols: list[tuple[int, str]] = []
    prev_symbol = False
    i = 0
    while i < len(text):
        blank = BLANK_RE.match(text, i)
        if blank:
            n += 1
            symbols.append((n, blank.group()))
            parts.append(f"[{n}]")
            i = blank.end()
            prev_symbol = False
            continue
        ch = text[i]
        i += 1
        if unicodedata.category(ch) in ("So", "Co"):
            if prev_symbol:
                num, seq = symbols[-1]
                symbols[-1] = (num, seq + ch)
            else:
                n += 1
                symbols.append((n, ch))
                parts.append(f"[{n}]")
            prev_symbol = True
        else:
            parts.append(ch)
            prev_symbol = False
    result = translation.translate("".join(parts))
    for num, seq in symbols:
        result = re.sub(rf"\[\s*{num}\s*\]", lambda m: seq, result, count=1)
    return result


def translate_pdf(pdf: Path, source: str, outs: list[Path], report) -> tuple[list[Path], list[int]]:
    """Übersetzt eine komplette PDF und schreibt das Ergebnis in eine oder mehrere Dateien.

    Ablauf:
    1. Alle Seiten lesen und Textblöcke extrahieren. Seiten ohne Text werden gemerkt.
    2. Bei ``source == "auto"`` die Sprache des gesamten Textes erkennen
       (nur die ersten 3000 Zeichen, das reicht für die Erkennung).
    3. Prüfen, ob ein Übersetzungspaket ``Quelle -> Deutsch`` vorhanden ist.
       Sonst wird ein Fehler ausgelöst.
    4. Jeden Block übersetzen. Gleiche Texte (z. B. Kopfzeilen auf jeder Seite)
       werden nur einmal übersetzt. Blöcke ohne Buchstaben bleiben unverändert.
    5. Für jede Ausgabedatei das passende Format schreiben. Die Übersetzung
       läuft nur einmal, auch wenn mehrere Formate gewünscht sind.

    Parameter:
        pdf: Pfad zur PDF-Datei.
        source: Sprachcode der Ausgangssprache oder ``"auto"``.
        outs: Pfade der zu schreibenden Dateien. Das Format ergibt sich aus der
            Endung (``.txt``, ``.docx``, ``.pdf``).
        report: Callback ``report(erledigt, gesamt, nachricht)`` für den Fortschritt.
            Die GUI und die CLI geben ihn unterschiedlich aus.

    Rückgabe: Tupel aus der Liste der Ausgabepfade und der Liste der Seitennummern ohne Text.

    Fehler: ``ValueError``, wenn eine Endung unbekannt ist, eine Ausgabedatei die
    Original-PDF überschreiben würde, kein Text gefunden wurde oder kein passendes
    Übersetzungsmodell installiert ist.
    """
    for out in outs:
        if out.suffix.lower() not in EXT_TO_FORMAT:
            raise ValueError(f"Unbekanntes Ausgabeformat: {out.name}")
        if out.resolve() == pdf.resolve():
            raise ValueError("Die Ausgabe darf die Original-PDF nicht überschreiben.")

    sources = installed_sources()
    doc = pymupdf.open(pdf)
    total = len(doc)

    # Schritt 1: Text aller Seiten sammeln. Zwischenstand melden,
    # damit die Fortschrittsanzeige weiterläuft.
    pages: list[list[Block]] = []
    empty_pages = []
    for i, page in enumerate(doc):
        report(i, total, f"Text lesen: Seite {i + 1} von {total}")
        blocks = pdf_blocks(page)
        if not blocks:
            empty_pages.append(i + 1)
        pages.append(blocks)
    doc.close()

    # Ist das ganze Dokument leer (z. B. ein reiner Scan), gibt es nichts
    # zu übersetzen. Dann wird abgebrochen.
    all_text = " ".join(b.text for blocks in pages for b in blocks)
    if not all_text.strip():
        raise ValueError("Im PDF wurde kein Text gefunden.")

    # Schritt 2: Quellsprache bestimmen. Bei "auto" wird erkannt, sonst
    # wird der übergebene Code verwendet.
    if source == AUTO:
        code = detect(all_text[:3000])
        src_code = LANGDETECT_MAP.get(code, code)
        report(total, total, f"Erkannte Sprache: {src_code}")
    else:
        src_code = source

    # Schritt 3: Passendes Übersetzungspaket suchen. ``translation`` ist das
    # eigentliche Übersetzungsobjekt von der Quellsprache ins Deutsche.
    src = sources.get(src_code)
    if src is None:
        raise ValueError(
            f"Kein Übersetzungsmodell für Sprache '{src_code}' nach Deutsch vorhanden."
        )
    translation = src.get_translation(next(l for l in tr.get_installed_languages() if l.code == TARGET))

    # Schritt 4: Seite für Seite übersetzen. ``cache`` merkt sich bereits
    # übersetzte Texte.
    cache: dict[str, str] = {}
    for i, blocks in enumerate(pages, 1):
        report(i - 1, total, f"Übersetze Seite {i} von {total}")
        for b in blocks:
            if not any(ch.isalpha() for ch in b.text):
                b.translated = b.text
            else:
                if b.text not in cache:
                    cache[b.text] = translate_text(translation, b.text)
                b.translated = cache[b.text]

    # Schritt 5: Ausgabedateien schreiben.
    for out in outs:
        fmt = EXT_TO_FORMAT[out.suffix.lower()]
        report(total, total, f"Schreibe {out.name}")
        if fmt == "txt":
            write_txt(pages, out)
        elif fmt == "docx":
            write_docx(pages, out)
        else:
            write_pdf(pdf, pages, out)
    report(total, total, "Fertig")
    return outs, empty_pages


def cli(args) -> None:
    """Führt die Übersetzung im Kommandozeilenmodus aus.

    Formate: aus ``--format`` (z. B. ``pdf,docx``). Fehlt es, wird das Format
    aus der Endung von ``--out`` genommen, sonst ``txt``.
    Ausgabepfad: ``--out`` oder ``<PDF-Name>_de`` neben der PDF, die Endung
    wird je Format gesetzt. Gibt den Fortschritt als Textzeilen aus und meldet
    am Ende die Ausgabedateien sowie Seiten ohne Text.
    """
    pdf = Path(args.pdf)
    base = Path(args.out) if args.out else pdf.with_name(pdf.stem + "_de")
    if args.format:
        formats = [f.strip().lower() for f in args.format.split(",") if f.strip()]
    else:
        formats = [EXT_TO_FORMAT.get(base.suffix.lower(), "txt")]
    unknown = [f for f in formats if f not in FORMATS]
    if unknown:
        sys.exit(f"Unbekanntes Format: {', '.join(unknown)} (erlaubt: {', '.join(FORMATS)})")
    outs = [output_path(base, f) for f in dict.fromkeys(formats)]

    def report(done, total, msg):
        """Schreibt eine Fortschrittszeile auf die Konsole. ``flush`` sorgt für sofortige Ausgabe."""
        print(f"[{done}/{total}] {msg}", flush=True)

    try:
        outs, empty = translate_pdf(pdf, args.source, outs, report)
    except ValueError as exc:
        # Erwartete Fehler (kein Text, kein Modell …) ohne Traceback melden.
        sys.exit(f"Fehler: {exc}")
    for out in outs:
        print("Ausgabe:", out)
    if empty:
        print("Seiten ohne Text:", empty)


def gui() -> None:
    """Startet die grafische Oberfläche (Tkinter).

    Aufbau: Dateiauswahl, Sprachauswahl, Fortschrittsbalken, Statuszeile und
    Startknopf. Tkinter darf nur im Hauptthread laufen. Deshalb wird die
    Übersetzung in einem Hintergrundthread ausgeführt. Der Thread meldet sich
    über eine Warteschlange (``events``). Die Funktion ``poll`` liest diese
    Warteschlange regelmäßig aus und aktualisiert die Oberfläche.
    """
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    sources = installed_sources()
    # Auswahlliste: Erst "Automatisch erkennen", dann alle installierten
    # Sprachen alphabetisch nach Name. Jeder Eintrag ist (Anzeigename, Code).
    choices = [(AUTO_LABEL, AUTO)] + sorted(
        ((lang.name, code) for code, lang in sources.items()), key=lambda x: x[0].lower()
    )

    root = tk.Tk()
    root.title("PDF-Übersetzer (nach Deutsch)")
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=14)
    frame.grid()

    # Variablen, die an die Widgets gebunden sind. Ändert sich der Wert, passt
    # sich das Widget automatisch an.
    pdf_var = tk.StringVar()
    lang_var = tk.StringVar(value=choices[0][0])
    status_var = tk.StringVar(value="Bereit")
    # Warteschlange für Nachrichten vom Hintergrundthread an die Oberfläche.
    events: queue.Queue = queue.Queue()

    def pick_pdf():
        """Öffnet den Dateidialog für die PDF-Auswahl und speichert den Pfad."""
        path = filedialog.askopenfilename(
            title="PDF auswählen", filetypes=[("PDF-Dateien", "*.pdf")]
        )
        if path:
            pdf_var.set(path)

    ttk.Label(frame, text="PDF-Datei:").grid(row=0, column=0, sticky="w")
    ttk.Entry(frame, textvariable=pdf_var, width=60, state="readonly").grid(row=1, column=0, sticky="we", pady=(2, 6))
    ttk.Button(frame, text="Durchsuchen …", command=pick_pdf).grid(row=1, column=1, padx=(8, 0))

    ttk.Label(frame, text="Ausgangssprache:").grid(row=2, column=0, sticky="w", pady=(8, 0))
    combo = ttk.Combobox(frame, textvariable=lang_var, state="readonly", width=57,
                         values=[label for label, _ in choices])
    combo.grid(row=3, column=0, sticky="we", pady=(2, 6))

    # Ein Kästchen je Ausgabeformat. Mehrere Formate entstehen in einem
    # Durchgang, die Übersetzung läuft dabei nur einmal. Standard: PDF.
    ttk.Label(frame, text="Ausgabeformate:").grid(row=4, column=0, sticky="w", pady=(8, 0))
    fmt_frame = ttk.Frame(frame)
    fmt_frame.grid(row=5, column=0, columnspan=2, sticky="w", pady=(2, 6))
    fmt_vars = {fmt: tk.BooleanVar(value=(fmt == "pdf")) for fmt in FORMATS}
    for col, (fmt, (label, _)) in enumerate(FORMATS.items()):
        ttk.Checkbutton(fmt_frame, text=label, variable=fmt_vars[fmt]).grid(row=0, column=col, padx=(0, 14))

    progress = ttk.Progressbar(frame, mode="determinate", length=460)
    progress.grid(row=6, column=0, columnspan=2, sticky="we", pady=(6, 0))
    ttk.Label(frame, textvariable=status_var).grid(row=7, column=0, columnspan=2, sticky="w", pady=(4, 10))

    start_btn = ttk.Button(frame, text="Übersetzen")
    start_btn.grid(row=8, column=0, columnspan=2)

    def report(done, total, msg):
        """Fortschritts-Callback für ``translate_pdf``. Läuft im Hintergrundthread.

        Legt die Meldung nur in die Warteschlange. Die Oberfläche wird
        ausschließlich von ``poll`` im Hauptthread aktualisiert.
        """
        events.put(("progress", done, total, msg))

    def worker(pdf, code, outs):
        """Führt die Übersetzung im Hintergrundthread aus.

        Ergebnis oder Fehler werden als Ereignis in die Warteschlange gelegt.
        Ein Absturz im Thread würde sonst unbemerkt bleiben.
        """
        try:
            outs, empty = translate_pdf(pdf, code, outs, report)
            events.put(("done", outs, empty))
        except Exception as exc:
            events.put(("error", str(exc)))

    def start():
        """Wird beim Klick auf „Übersetzen“ ausgeführt.

        Prüft die Eingaben, fragt den Speicherort ab und startet den
        Hintergrundthread. Der Speicherdialog fragt nach der Datei des ersten
        gewählten Formats. Die übrigen Formate werden mit gleichem Namen und
        passender Endung daneben gespeichert. Der Startknopf wird währenddessen deaktiviert,
        damit nicht parallel zwei Übersetzungen laufen.
        """
        if not pdf_var.get():
            messagebox.showwarning("Hinweis", "Bitte zuerst eine PDF-Datei auswählen.")
            return
        # Anzeigename der Sprache in den Code umwandeln, z. B. "Griechisch" -> "el".
        code = dict(choices).get(lang_var.get(), AUTO)
        formats = [fmt for fmt, var in fmt_vars.items() if var.get()]
        if not formats:
            messagebox.showwarning("Hinweis", "Bitte mindestens ein Ausgabeformat wählen.")
            return
        pdf = Path(pdf_var.get())
        label, ext = FORMATS[formats[0]]
        out_path = filedialog.asksaveasfilename(
            title="Übersetzung speichern unter",
            initialdir=str(pdf.parent),
            initialfile=pdf.stem + "_de" + ext,
            defaultextension=ext,
            filetypes=[(label, "*" + ext)],
        )
        if not out_path:
            return
        outs = [output_path(Path(out_path), fmt) for fmt in formats]
        start_btn.state(["disabled"])
        progress.config(value=0, maximum=100)
        status_var.set("Starte …")
        threading.Thread(
            target=worker, args=(pdf, code, outs), daemon=True
        ).start()

    start_btn.config(command=start)

    def poll():
        """Verarbeitet alle wartenden Ereignisse aus der Warteschlange.

        Läuft im Hauptthread und ruft sich nach 100 ms selbst wieder auf
        (``root.after``). So reagiert die Oberfläche, ohne dass der Thread
        die Widgets direkt verändert.
        """
        try:
            while True:
                ev = events.get_nowait()
                if ev[0] == "progress":
                    _, done, total, msg = ev
                    progress.config(maximum=max(total, 1), value=done)
                    status_var.set(msg)
                elif ev[0] == "done":
                    _, outs, empty = ev
                    start_btn.state(["!disabled"])
                    status_var.set("Fertig: " + ", ".join(o.name for o in outs))
                    text = "Gespeichert unter:\n" + "\n".join(str(o) for o in outs)
                    if empty:
                        text += f"\n\nSeiten ohne erkannten Text: {empty}"
                    messagebox.showinfo("Fertig", text)
                elif ev[0] == "error":
                    start_btn.state(["!disabled"])
                    status_var.set("Fehler")
                    messagebox.showerror("Fehler", ev[1])
        except queue.Empty:
            # Warteschlange ist leer, also gibt es für diesen Durchlauf nichts zu tun.
            pass
        root.after(100, poll)

    root.after(100, poll)
    root.mainloop()


def main() -> None:
    """Einstiegspunkt. Liest die Kommandozeilenargumente und startet CLI oder GUI.

    Ohne ``--cli`` öffnet sich die Oberfläche. Mit ``--cli`` ist eine PDF-Datei
    Pflicht.
    """
    parser = argparse.ArgumentParser(description="PDF nach Deutsch übersetzen (offline).")
    parser.add_argument("--cli", action="store_true", help="ohne Oberfläche ausführen")
    parser.add_argument("pdf", nargs="?", help="PDF-Datei (mit --cli)")
    parser.add_argument("--source", default=AUTO, help="Ausgangssprache-Code oder 'auto'")
    parser.add_argument("--format", help="Ausgabeformate, mit Komma getrennt: pdf, docx, txt (Standard: txt)")
    parser.add_argument("--out", help="Ausgabedatei; die Endung wird je Format gesetzt")
    args = parser.parse_args()
    if args.cli:
        if not args.pdf:
            parser.error("PDF-Datei fehlt")
        cli(args)
    else:
        gui()


if __name__ == "__main__":
    main()
