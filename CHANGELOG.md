# Änderungen

Alle Änderungen an Bambu Monitor, die neueste Version zuerst. Unter „Noch nicht veröffentlicht“ steht, was im
Repository schon enthalten ist, aber noch in keiner Version zum Herunterladen.

## Noch nicht veröffentlicht

### Neu

- **Glut in der Ansicht „Realistisch“:** Frisch Gedrucktes glüht wie flüssiges Eisen, beginnend kräftig rot, über
  tiefrot zu dunkelrot, dann die Filamentfarbe; mit einem Lichthof um das Glühende und einem warmen Licht an der Düse.
  Die Glut hält dort 12 statt 6 Sekunden. Vorher kam das Glühen in dieser Ansicht nur als blasses Lachsrosa an, weil die
  Helligkeitsanpassung von three.js sehr helle Farben zu Weiß hin mischt.
- **Vorschau in jeder Darstellung:** Das Menü unten rechts in der 3D-Ansicht hat jetzt die Arten Linien, Körper,
  Linientyp und Realistisch und darunter einen Haken „Vorschau“. Mit ihm zeigt jede Art auch den Teil, der noch nicht
  gedruckt ist: „durchsichtig“ blass und durchscheinend, „voll“ genau so, wie er gedruckt aussehen wird, also das
  fertige Teil, ohne Düse. Die eigene Art „Körper + Vorschau“ entfällt; wer sie gewählt hatte, bekommt Körper mit durchsichtiger
  Vorschau. Die Linien zeigten den Rest bisher immer blass, jetzt nur mit dem Haken (bisherige Wahl bleibt erhalten).
- **Druckplatte in der Ansicht „Realistisch“:** Die Platte sieht so aus wie die im Slicer gewählte (aus der
  Druckdatei, „curr_bed_type“): strukturierte PEI-Platte warmgrau mit hellen Sprenkeln (Körnung aus einer Nahaufnahme einer echten Platte), glatte PEI-Platte golden und glänzend,
  Engineering-, Cool- und SuperTack-Platte dunkel. Dazu abgerundete Ecken und darunter das Heizbett. Am Drucker
  verglichen ist bisher nur die strukturierte PEI-Platte; die übrigen sind nach Produktbildern eingestellt.
- **3D-Ansicht ohne USB-Stick:** Die Druckdatei kommt jetzt aus dem internen Speicher des Druckers, über denselben
  Dateidienst wie die Zeitraffer. Ein Speichermedium und die Einstellung „Gesendete Dateien auf externem Speicher“
  sind dafür nicht mehr nötig. Geht der Dateidienst nicht (ältere Modelle), holt das Programm die Datei wie bisher
  per FTP vom Stick. Geprüft am H3C ohne Stick: Die Datei liegt 22 s nach Auftragsbeginn im internen Speicher.
- **Ansicht „Realistisch“:** fünfte Darstellung der 3D-Ansicht, neben Linien, Körper, Körper + Vorschau und
  Linientyp. Dieselben Bahnen wie im Körper, aber mit Material (Glanz und Rauheit), Licht aus der Umgebung, weichem
  Schatten, sichtbaren Rillen zwischen den Schichten, einer Druckplatte mit Oberfläche und einer Düse aus Metall.
  Gezeichnet wird mit three.js (MIT-Lizenz, liegt bei, es wird nichts aus dem Netz geladen); die Bibliothek wird erst
  geholt, wenn jemand die Ansicht wählt. Die bisherigen Ansichten sind unverändert. Braucht mehr Rechenleistung.
- **Dauer der Vorbereitung wird je Drucker gelernt:** Bisher kam „Vorbereitung noch …“ allein aus der Angabe des
  Slicers, immer etwa 6 bis 7 Minuten, egal was der Drucker vorhatte. Jetzt merkt sich der Server je Drucker, wie
  lange jeder Schritt der Vorbereitung dauert (Bett vorheizen, Düse reinigen, Bett-Nivellierung, Düsenversatz
  kalibrieren …), und zählt die Schritte zusammen, die der Drucker zu Beginn ankündigt. Fest eingetragen ist nichts:
  Ein Drucker ohne Düsenmagazin kündigt den Düsenversatz nie an, also kommt er nicht vor. Hängt ein Schritt von der
  Zahl der Düsen ab, die der Druck benutzt, wird er je Düse gerechnet; die Zahl steht in der Druckdatei. Gemessen:
  Düsenversatz mit einer Düse 10 s, mit fünf Düsen 9 min. Solange für einen angekündigten Schritt noch keine Messung
  vorliegt, bleibt die Angabe des Slicers, und die Anzeige sagt das dazu. Beim ersten Start liest der Server die
  Vorbereitungen der schon aufgezeichneten Drucke nach.
- **Bewegungsrechnung mit einer Regel für Ecken und Kurven:** Tempo und Beschleunigung jeder Bewegung stehen in der
  Druckdatei; neu ist, wie die Rechnung von einer Bewegung in die nächste fährt. Bisher zählte nur der Knick
  zwischen zwei Stücken. Jetzt gilt zusätzlich: In einer Kurve ist das Tempo durch Radius und Beschleunigung der
  Linie begrenzt. Enge Kurven wurden vorher zu schnell gerechnet (Radius 2 mm: 140 statt gemessener 110 mm/s), weite
  zu langsam. Der Drucker fährt die Beschleunigung aus der Druckdatei dabei fast genau; die bisher angenommenen 70 %
  und der Sonderfall für Ecken der ersten Schicht entfallen. An 22 aufgezeichneten Drucken, getestet an fremden
  Teilen: Abschnitte, die mehr als 3 Sekunden danebenliegen, 69 → 17, in der ersten Schicht 13 → 1. Die Druckdatei
  wird außerdem deutlich schneller eingelesen. **Das Lerngedächtnis beginnt damit neu**; die alte Datei wird
  beiseitegelegt, nicht gelöscht.
- **Tempostufen werden gerechnet statt pauschal umgerechnet:** Läuft der Drucker auf Leise, Sport oder Ludicrous,
  rechnet die Bewegungsrechnung mit dem Vorschub und der Beschleunigung dieser Stufe. Vorher wurden alle Zeiten durch
  die angezeigte Prozentzahl geteilt; das stimmt auf kurzen Bahnen und in Kurven nicht, weil dort die Beschleunigung
  zählt (ein Testteil mit vielen kurzen Bahnen: auf Sport 21,2 statt 19,2 Minuten). Die Faktoren je Stufe stammen
  aus dem X1Plus-Wiki und sind für H2/H3 nicht bestätigt; sie sind der Startwert, jede Stufe lernt von dort weiter.
- **Die Uhr der Animation läuft auf dem Server:** Wo der Druck gerade steht und wie schnell nachgeregelt wird,
  entscheidet jetzt der Server; die Seite zählt nur noch von Bild zu Bild weiter. Vorher hatte jedes offene Fenster
  seine eigene Uhr, sie begann bei jedem Neuladen von vorn und schoss um mehrere Sekunden über, wenn der Browser die
  Seite im Hintergrund gedrosselt hatte. Jetzt zeigen alle Fenster dasselbe, die Anzeige der Uhr samt Verlauf ist nach
  dem Neuladen sofort wieder da, und jeder Messpunkt wird im Archiv des Drucks mitgeschrieben (`uhr.jsonl`).
- **Eckentempo und Beschleunigung kommen aus der Druckdatei und werden gekoppelt gelernt:** Beide beginnen mit den
  Werten, die der Slicer in die Datei schreibt (Beschleunigung 100 %, Eckentempo gleich dem Ruck). Beim Lernen
  entfernen sie sich nur dann voneinander, wenn viele Messungen dafür sprechen. Vorher konnten sie gegeneinander
  laufen: Nach zwei Drucken desselben Teils stand das Eckentempo am unteren Anschlag und die Beschleunigung bei 130 %.
  An 24 aufgezeichneten Drucken nachgespielt: gleich genau, aber beide Werte bleiben zwischen 90 und 110 %.
  **Das Lerngedächtnis beginnt damit neu**; die alte Datei wird beiseitegelegt, nicht gelöscht.
- **Vasenmodus wird als Spirale gezeichnet:** Im Vasenmodus steigt die Düse auf jeder Runde stetig um eine
  Schichthöhe. Die Ansicht zeichnete jede Runde flach und sprang beim Schichtwechsel. Jetzt hat jeder Bahnpunkt seine
  Höhe aus der Druckdatei: Die Bahn steigt durchgehend, und Düse und Bett bewegen sich gleichmäßig statt in Stufen.
- **Ladeanzeige in der 3D-Fläche:** Während die Druckdatei geholt und eingelesen wird, ist die 3D-Fläche schon da und
  zeigt, was gerade geschieht: die fünf Schritte, Prozent, „21 von 33 MB“ beim Holen, „Schicht 57 von 136“ und die Zahl
  der Bewegungen beim Einlesen, dazu die Sekunden seit Beginn. Vorher stand dort nur ein Hinweis mit laufendem Balken.
- **Druckdatei lädt schneller:** Eine schon einmal eingelesene Datei wird zwischengespeichert. Nach einem Neustart des
  Servers mitten im Druck oder beim nächsten Druck desselben Teils muss sie nicht neu gerechnet werden (auf dem
  Testserver bei einer Datei mit 33 MB G-Code: 6 statt 20 Sekunden nach dem Start). Beim ersten Einlesen läuft das
  Ausdünnen der Punkte für die 3D-Ansicht dreimal so schnell, der Aufbau der Bahnen rechnet spaltenweise statt Bewegung
  für Bewegung, und das Lesen der Zeilen ist knapper geworden; zusammen dauert es etwa halb so lang, bei großen
  Dateien noch etwas weniger.
- **Messen, Lernen und Nachregeln in Abschnitten statt in Schichten:** Ein Messpunkt ist jede Meldung, mit der der
  Drucker sagt, wo er ist – eine Fortschrittsmarke oder ein Schichtwechsel. Gelernt und nachgeregelt wird nur noch aus
  den Abschnitten dazwischen (etwa alle 20 Sekunden statt einmal je Schicht), und die Prüfansicht zeigt dieselben
  Abschnitte. Bei langen Schichten lief die Animation bisher minutenlang mit einem veralteten Tempo. An 15
  aufgezeichneten Drucken nachgerechnet: Abweichungen über 3 Sekunden an den Marken 62 → 35.
  **Das Lerngedächtnis beginnt damit neu**; die alte Datei wird beiseitegelegt, nicht gelöscht.
- **Prüfansicht zeigt die Abweichung je Abschnitt in Sekunden** (Mittel, größte, Verlauf, Tabelle) statt der Summe über
  ein Zeitfenster von drei Minuten in Prozent.
- **Die Seite lädt sich nach einem Update selbst neu.** Ein lange offenes Browserfenster zeigte sonst weiter die alte
  Fassung der Seite mit den Daten der neuen.
- **Eigener Faktor je Linienart und Tempo:** Jede Linienart wird nach dem Tempo aus der Druckdatei in drei Klassen
  geteilt (langsam bis 30 mm/s, mittel bis 120 mm/s, schnell darüber), und jede lernt ihren eigenen Faktor. Vorher gab es
  einen Faktor je Linienart; langsam und schnell gefahrene Bahnen derselben Art passten damit nie beide. An 17
  aufgezeichneten Drucken, getestet an fremden Teilen: Abweichungen über 2 Sekunden an den Marken 160 → 107.
- **Ruhigere Animation:** Der Zeitpunkt einer Meldung des Druckers streut um etwa eine halbe Sekunde. Die Animation
  gleicht eine Abweichung deshalb nicht mehr auf einen Schlag aus: Die Hälfte bleibt bis zur nächsten Meldung stehen,
  höchstens 1 Sekunde. Kleine Abweichungen, meist Messrauschen, werden so nur halb ausgeglichen, große fast ganz. An 22
  aufgezeichneten Drucken nachgerechnet: gleich genau wie zuvor, aber nur noch ein Drittel so viele Korrekturen von mehr
  als 1 Sekunde (58 statt 179 bei 4722 Meldungen). Zeigt die Abweichung zweimal hintereinander deutlich in dieselbe
  Richtung, bleibt nichts stehen: Dann liegt die Rechnung daneben, nicht die Meldung. Was auszugleichen ist, verteilt sie außerdem auf drei Viertel des
  üblichen Abstands zwischen zwei Meldungen (4 bis 20 Sekunden) statt es in wenigen Sekunden aufzuholen: 0,5 Sekunden
  Rückstand hießen bisher anfangs 12 % mehr Tempo, jetzt etwa 3 %. Und sie ändert ihr Tempo nicht mehr schlagartig: Sie fährt mit
  höchstens 5 Prozentpunkten je Sekunde ins Aufholen hinein und wieder heraus.
- **Animation folgt den Fortschrittsmarken:** Der Slicer schreibt etwa alle 20 bis 60 Sekunden eine Marke in die
  Druckdatei, und der Drucker meldet sie. Die Animation richtet sich jetzt daran aus, statt eine ganze Schicht lang nur
  zu rechnen.
- **Vorlauf der Meldungen, je Drucker gelernt:** Der Drucker meldet Marken und Schichtwechsel schon, wenn er die Zeile
  einliest; die Düse ist dann noch ein Stück Weg davor (am H3C rund 35 bis 50 mm). In langsamen Brücken waren das
  mehrere Sekunden, und die Animation sprang. Das Programm rechnet diesen Vorlauf jetzt heraus und lernt die Strecke
  je Drucker aus den Marken. Unter „Schätzung prüfen“ steht der aktuelle Wert.
- **Zeitraffer aus dem internen Speicher:** Die Zeitraffer-Seite hat zwei Reiter, „Intern“ und „Extern“, wie Bambu
  Studio. Bisher waren nur die Videos auf dem USB-Stick erreichbar; man musste den Drucker eigens umstellen. Dafür
  spricht das Programm jetzt den Dateidienst des Druckers an (Port 6000, nur lesend). Geprüft am H3C.
- **Kurze Deckflächen-Bahnen** als eigener Lernwert der Zeitrechnung: Bei sehr kurzen Bahnen verliert der Drucker je
  Bahn eine feste Zeit. Kleinteilige Schichten werden damit genauer geschätzt.
- **Z-Hub in der Animation:** Hebt der Drucker vor einer Leerfahrt die Düse an, zeigt die 3D-Ansicht das.
- **Anzeige zur Uhr der Animation** (einschaltbar in der 3D-Ansicht): zeigt, wann eine Marke kommt, wie weit die
  Animation daneben lag und wie sie aufholt. Dazu ein Regler für einen festen Versatz.

### Behoben

- **Animation pendelte bei jedem Schichtwechsel:** Der Drucker meldet den Schichtwechsel, bevor die Düse dort
  ankommt. Die Uhr bekam trotzdem den Schichtbeginn als Sollwert, hielt sich für zurück, holte auf und ließ sich
  wieder fallen. Bei kurzen Schichten war das als ständiges Auf und Ab zu sehen. Am Schichtwechsel lag die Uhr im
  Mittel 0,3 bis 0,7 s daneben, jetzt 0,0 s; Züge über 1 s in vier nachgespielten Drucken 39 statt vorher 92.
- **Tempoklassen an der Grenze:** Bahnen mit genau 30 oder 120 mm/s fielen je nach Rundung zufällig in die langsamere
  oder die schnellere Klasse. Sie gehören jetzt immer zur langsameren.
- **Druckdateien mit ständig wechselndem Tempo:** Zeilen, die nur das Tempo setzen, zählten als Leerfahrt und
  beendeten die Bahn. Solche Dateien hatten dadurch hunderttausende Bahnanfänge zu viel, und die eigene Restzeit lag
  entsprechend zu hoch.
- **Erste Schicht:** Die Animation lief der Düse bis zu 24 Sekunden voraus und blieb am Ende der Schicht stehen.
- **Einstieg mitten in einer Schicht** (z. B. nach einem Neustart des Servers): Die Animation läuft ab der nächsten
  Marke wieder mit, nicht erst ab der nächsten Schicht.
- Ein Fehler in der Beschreibung der Lernschritte konnte die Auswertung einzelner Schichten abbrechen.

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
