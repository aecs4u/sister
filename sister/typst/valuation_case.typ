// All case content is JSON data; no user-supplied value is pasted into this source file.
#let d = json("data.json")
#let accent = rgb("#0e7490")
#let ink = luma(25)
#let muted = luma(100)
#let rule = luma(215)
#let wash = luma(247)

#set document(title: d.title, author: "SISTER · AECS4U")
#set page(
  paper: "a4",
  margin: (x: 17mm, top: 16mm, bottom: 18mm),
  footer: context [
    #set text(7pt, fill: muted)
    SISTER · Fascicolo di valutazione #h(1fr) #counter(page).display("1 / 1", both: true)
  ],
)
#set text(font: ("Inter", "Liberation Sans", "Noto Sans", "DejaVu Sans"), size: 9pt, lang: "it", fill: ink)
#set par(leading: 0.55em, spacing: 0.7em)

#align(center)[
  #text(18pt, weight: "bold", fill: accent)[#d.title]
  #linebreak()
  #text(10pt, fill: muted)[Fascicolo privato · Finalità: #d.purpose]
]

#v(8pt)
#block(width: 100%, inset: 8pt, radius: 3pt, fill: wash, stroke: 0.5pt + rule)[
  #text(weight: "semibold")[#d.scenario_title]
  #linebreak()
  Data di riferimento: #d.reference_date · Dati catastali acquisiti: #d.captured_at
  #linebreak()
  Visura sorgente SISTER: #d.source_document
]

#v(5pt)
#text(12pt, weight: "bold", fill: accent)[Beni e dati catastali]
#v(3pt)
#if d.assets.len() == 0 [
  #text(fill: muted)[Nessun bene è presente nello snapshot.]
]
#for asset in d.assets [
  #block(width: 100%, breakable: false, below: 6pt, inset: 7pt, radius: 2pt, stroke: 0.5pt + rule)[
    #text(weight: "bold")[#asset.label]
    #linebreak()
    Categoria: #asset.category
    #linebreak()
    Superficie: #asset.area
    #linebreak()
    Valore catastale (base imponibile fiscale): #asset.cadastral_value
    #linebreak()
    Diritti acquisiti dalla visura:
    #for right in asset.rights [
      #linebreak()
      #text(fill: muted)[• #right]
    ]
  ]
]

#v(4pt)
#text(12pt, weight: "bold", fill: accent)[Scenario e ipotesi]
#block(width: 100%, inset: 7pt, radius: 2pt, fill: wash, stroke: 0.5pt + rule)[
  #text(weight: "semibold")[Intervallo conclusivo]
  #linebreak()
  #d.conclusion
  #linebreak()
  #text(weight: "semibold")[Assunzioni e note]
  #linebreak()
  #d.assumptions
]

#v(4pt)
#text(12pt, weight: "bold", fill: accent)[Evidenze di mercato]
#text(fill: muted)[#d.market_note]

#v(7pt)
#block(width: 100%, inset: 8pt, radius: 2pt, fill: rgb("#fff7ed"), stroke: 0.7pt + rgb("#fdba74"))[
  #text(weight: "bold")[Limiti del documento]
  #linebreak()
  #d.disclaimer
]
