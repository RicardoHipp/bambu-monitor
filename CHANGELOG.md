# Änderungen

Alle Änderungen an Bambu Monitor, die neueste Version zuerst. Unter „Noch nicht veröffentlicht“ steht, was im
Repository schon enthalten ist, aber noch in keiner Version zum Herunterladen.

## Noch nicht veröffentlicht

Nichts.

## v0.1.1 – 20.12.2026

### Behoben

- **3D-Ansicht:** Verschieben und Drehen folgen der Maus jetzt an jeder Stelle und bei jedem Zoom gleich. Vorher war
  es je nach Stelle viel zu träge oder zu schnell, am stärksten bei hohem Zoom an den Rändern des Betts, und man
  konnte durch das Bett hindurchzoomen.
- **Zeitraffer:** Die Vorschaubilder werden im Seitenverhältnis des Videos gezeigt. Der Drucker liefert sie quadratisch
  und seitlich gestaucht; so wurden sie bisher angezeigt.

### Neu

- **Zeitraffer:** Das Programm misst das Bildformat der Videos einmal je Drucker am kleinsten Video und merkt es sich.
- **Vorführmodus** für Bildschirmfotos und Videos: Mit `?vorfuehrung` in der Adresse steht statt des Druckernamens
  „Mein Drucker“ da. Der Name enthält oft die Seriennummer oder Teile davon.
- **README:** eigener Abschnitt zur Diagnosedatei und zum Melden von Fehlern.

## v0.1.0 – 19.12.2026

Erste veröffentlichte Version.

- **Übersicht:** Auftrag, Fortschritt, Schicht, Vorbereitungsschritte, Temperaturen, Lüfter, Tür, Licht
- **Filament:** Fächer mit Farbe, Sorte und Restmenge; bei Druckern mit Düsenwechsler Düse und Temperatur je Fach
- **3D-Ansicht** des laufenden Drucks als Linien, Körper, Körper mit Vorschau oder nach Linientyp
- **Kamerabild** direkt vom Drucker
- **Eigene Zeitrechnung** mit Restzeit und Uhrzeit des Druckendes, die aus jedem Druck dazulernt
- **Archiv** jedes Drucks mit Druckdatei und gemessenen Zeiten
- **Zeitraffer** ansehen und herunterladen
- **Diagnosedatei** ohne Seriennummern, Adressen und Zugangsdaten
- **Installationsskript** für Debian und Ubuntu, **Windows-App** als fertiger Download

Geprüft an einem Bambu Lab H3C. Die Anpassungen für andere Modelle sind ungetestet.
