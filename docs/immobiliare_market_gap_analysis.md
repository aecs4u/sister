# Analisi gap: SISTER, Comparabilitalia e Borsino Immobiliare

**Rilevazione:** 15 novembre 2026; verifica dell'applicazione Comparabilitalia e prima ricognizione del database opendata il 16 novembre 2026; pagina pubblica AgenziePro e disponibilità attuale delle tabelle opendata ricontrollate l'8 dicembre 2026

**Ambito:** funzioni di dati di mercato, stima e analisi immobiliare, confrontate con il codice e la documentazione SISTER disponibili in questo repository.

> Le funzioni di Borsino Immobiliare, BorsinoPro e AgenziePro sono ricavate dalle rispettive pagine pubbliche, che descrivono l'offerta e riportano dichiarazioni commerciali: non ho verificato le funzioni disponibili dopo l'accesso o con una prova del prodotto. La pagina AgenziePro riporta conteggi non uniformi dei comparabili (oltre 4 milioni in un modulo e oltre 5 milioni nella tabella di confronto); li tratto come dichiarazioni non verificate. Per Comparabilitalia ho invece provato l'applicazione con un account demo (sezione "Verifica diretta di Comparabilitalia"); i conteggi dichiarati restano non verificati. Per SISTER ho esaminato codice e documentazione, senza verifica browser; ho interrogato in sola lettura il database PostgreSQL locale di opendata e controllato la forma dei payload senza mostrarne i valori (sezione "Risposte immobiliari persistite e integrazione SISTER"). Non ho chiamato alcun endpoint a pagamento dei provider.
>
> Il checkout SISTER contiene modifiche preesistenti non committate. L'analisi considera il codice presente nel checkout; non implica che tali capacità siano già verificate nell'interfaccia o distribuite.

## Sintesi

SISTER ha una base utile e distintiva: collega il bene alla sua identità catastale, alla mappa, alla visura e ai diritti dichiarati, poi affianca valore catastale, quotazioni OMI e riferimenti da annunci. Le fonti e i limiti sono già separati in modo esplicito.

Il divario principale rispetto alle piattaforme considerate è il flusso estimativo professionale. SISTER non presenta un archivio interrogabile di compravendite comparabili, una selezione e correzione dei comparabili, un fascicolo di stima versionato o un rapporto dedicato che spieghi metodo, ipotesi e risultato. AgenziePro aggiunge al confronto un pacchetto rivolto alle agenzie, con report personalizzati e strumenti per acquisire contatti: questi elementi sono adiacenti al flusso di valutazione e non equivalgono a funzioni verificate in SISTER. Le quotazioni e le stime presenti sono riferimenti per il patrimonio catastale, non un Market Approach completo.

La priorità consigliata era costruire un fascicolo valutativo verificabile collegato ai beni catastali. Nel checkout corrente è stata implementata una prima versione del fascicolo privato con beni catastali, diritti, scenari append-only e rapporto PDF. Nel database locale `opendata` ora sono presenti quattro risposte riuscite di quotazione avanzata e una risposta RMV con dieci vendite. La verifica tecnica della persistenza è quindi superata per questo campione, ma SISTER non interroga ancora queste tabelle né include tali evidenze nei casi; dieci vendite e quattro quotazioni non misurano la copertura nazionale o per comune. I prossimi divari sono il lettore SISTER, la copertura e freschezza misurabili, la provenienza e la conferma dei diritti per conservazione, visualizzazione e report. Non è necessario replicare tutto il portale pubblico Borsino Immobiliare, il catalogo strumenti di Comparabilitalia o il funnel di acquisizione clienti di AgenziePro per colmare il gap principale.

## Aggiornamento implementazione nel checkout (8 dicembre 2026)

È stata aggiunta una prima implementazione del flusso fascicolo nella copia di lavoro. La modifica include una migrazione Alembic dedicata, tabelle normalizzate per fascicolo, beni, diritti e scenari, con il payload immutabile dello scenario in `sister_archive.valuation_case_scenario_payload`. La creazione parte dai beni selezionati nella visura per soggetto; l'endpoint ricontrolla utente, documento e accesso al soggetto e accetta solo identità presenti nella pagina autorizzata. Ogni scenario salva data di riferimento, assunzioni, eventuale intervallo conclusivo inserito dall'utente e una copia dei fatti catastali e dei diritti disponibili.

Le pagine `/valuation/cases` e `/valuation/cases/{id}` sono autenticate e mostrano l'elenco, gli scenari, lo stato modificabile e i rapporti PDF per scenario. Il PDF è composto dallo snapshot archiviato, dichiara che il valore catastale è una base fiscale e che l'intervallo conclusivo è dell'utente; non viene presentato come perizia.

La migrazione non è stata applicata a un database e la modifica non è stata verificata con browser o test in questa revisione. Questa implementazione **non** rende disponibili compravendite, comparabili singoli o rettifiche automatiche. OMI e stime da annunci continuano a essere visibili nella pagina della visura, ma non vengono copiate nel fascicolo né nel suo rapporto finché non è chiarito il diritto di conservarle ed esporle nei report. La disponibilità delle risposte Openapi nel database locale è ora confermata; restano aperti il lettore SISTER, i metadati di acquisizione, la copertura e i diritti d'uso. Ricerca e selezione dei comparabili e Market Approach riproducibile restano da realizzare.

## Aggiornamento OpenData nella scheda della visura (9 dicembre 2026)

Il checkout ora legge in sola lettura le tabelle normalizzate `opendata.realestate_transaction*` e, nelle visure dei fabbricati, presenta una stima indicativa basata sulle compravendite comparabili trovate nell'area. Per evitare di ripartire un prezzo d'atto non attribuibile, il calcolo usa solo atti con `total_properties = 1`, un solo dettaglio catastale, prezzo positivo, superficie commerciale positiva e categoria catastale uguale a quella del bene. Il perimetro è il comune e, se è disponibile un punto catastale/geocodificato, il raggio di 3 km; altrimenti serve la stessa zona OMI. Si cercano gli ultimi cinque anni e si mostrano fino a dieci atti, ordinati per zona e distanza.

La mediana dei prezzi per m² commerciale è moltiplicata per la superficie catastale effettiva presente nella visura. Con almeno tre atti è mostrato anche l'intervallo P25–P75; con meno atti il risultato è marcato come campione limitato. La superficie commerciale e quella catastale possono differire e non vengono applicate rettifiche per stato, piano o diritti. La ricerca non mostra indirizzi, non salva dati, non entra nei casi/snapshot o nei PDF e non costituisce un Market Approach professionale. La visualizzazione live nella scheda è stata richiesta esplicitamente; i diritti di esposizione/report, la copertura e la freschezza dei dati restano da verificare. Non è stato fatto uno smoke test runtime in questa revisione.

## Stato attuale di SISTER

| Area | Capacità trovata nel repository | Limite attuale |
|---|---|---|
| Valore catastale | Calcolo della base imponibile IMU per fabbricati e terreni a partire dalla visura. | È un valore fiscale, non un valore di mercato. |
| OMI | Fasce ufficiali per tipologie supportate e stima indicativa per fabbricato. `/omi/valuation` e il relativo codice elaborano serie semestrali di vendita/affitto, rendimenti lordi, confronti di zona e benchmark; il caricamento include anche serie NTN comunali e indicatori territoriali opzionali. | OMI e le statistiche aggregate non identificano transazioni comparabili al singolo bene. Copertura e tipologie dipendono dalle rispettive fonti. La verifica di rendering e disponibilità live è fuori dall'analisi. |
| Riferimenti da annunci | Per i fabbricati residenziali, SISTER legge estratti locali di Immobiliare.it e idealista, mostra €/m², ambito, data, copertura e valore indicativo aggregato. Immobiliare.it usa il dato più recente per comune; idealista usa i quartili dell'ultimo giorno di rilevazione, entro 1,5 km se sono presenti almeno 5 annunci, altrimenti sul comune. | Sono prezzi richiesti, non prezzi conclusi. Le fonti coprono solo i comuni presenti negli estratti; la funzione non restituisce una lista di annunci comparabili utilizzabili uno per uno. |
| Stime inserite dall'utente | Per bene catastale si possono registrare importi o fasce per provider, data, URL e note, scegliere una fonte preferita e applicare correzioni OMI personali. | Le informazioni sono trascritte dall'utente e non verificate da SISTER. Sono dati per bene, non un caso di stima con comparabili e calcoli versionati. |
| Visura e mappa | Identità catastale, visure, geometrie, zone OMI e stime per bene sono già vicine nello stesso flusso di analisi del soggetto. È possibile creare da una visura un fascicolo privato; la visura di un fabbricato mostra inoltre un indicatore OpenData transitorio basato su compravendite di area e categoria compatibile. | L'indicatore automatico usa una regola semplice, superfici diverse e dati non aggiustati; non offre ancora scelta motivata dei comparabili, rettifiche o convalida professionale e non è un Market Approach completo. |
| Persistenza dei calcoli | `calculation_snapshot` salva l'ultimo risultato deterministico per documento/richiesta, utente, impronta degli input e versione dell'algoritmo. Il nuovo `valuation_case` salva casi per utente; `valuation_case_scenario` e il payload in `sister_archive` conservano scenari aggiuntivi senza sovrascrivere gli snapshot precedenti. | Le versioni contengono fatti catastali e diritti della visura, assunzioni e un intervallo conclusivo facoltativo inserito dall'utente. Non contengono ancora comparabili, rettifiche di mercato o formule estimative. La migrazione va applicata e verificata nel runtime di destinazione. |
| Esportazione | Oltre al rapporto PDF del soggetto, è stato aggiunto `/valuation/cases/{id}/report.pdf`, costruito dal singolo snapshot archiviato. | Il nuovo PDF descrive i dati catastali, diritti, assunzioni e conclusione inserita dall'utente. Non documenta un metodo comparativo, comparabili, rettifiche o prove di mercato; non equivale ai report professionali pubblicizzati da AgenziePro o Comparabilitalia. |

Riferimenti interni: [documentazione sulla valutazione](valuation.md), [caricamento delle quotazioni di mercato](../sister/market_quotes.py), [calcolo dei KPI patrimoniali](../sister/land_registry_kpis.py), [pagina OMI](../sister/web.py) e [riferimento mercato nella scheda catastale](../sister/templates/catasto/entity.html).

## Confronto delle capacità

| Capacità | Comparabilitalia | Borsino Immobiliare / BorsinoPro / AgenziePro | Gap SISTER e priorità |
|---|---|---|---|
| Dati di mercato | La pagina funzionalità dichiara oltre 3,5 milioni di comparabili, ricerca delle compravendite e accesso a dati degli atti. Verificato nell'applicazione: ricerca di singole compravendite con prezzo, data, indirizzo, foglio e mappale; l'atto è a pagamento. | Il portale pubblica quotazioni e andamenti territoriali. AgenziePro dichiara oltre 4 milioni di compravendite in un modulo e oltre 5 milioni di comparabili venduti nella tabella di confronto; afferma di mostrare mappa, indirizzo e dati catastali, oltre ad annunci attuali e passati con storia dei prezzi e permanenza sul mercato. La stessa pagina dichiara aggiornamenti regolari, senza indicarne cadenza. | **P0 – diritti, copertura e provenienza.** SISTER legge ora le tabelle OpenData normalizzate in sola lettura e mostra un calcolo indicativo soltanto nella pagina delle visure dei fabbricati. Il database locale opendata ha un campione RMV e risposte di quotazione, ma questi conteggi non misurano la copertura, la freschezza o la continuità dell'aggiornamento. Restano da verificare i diritti di visualizzazione, conservazione ed esportazione/report, la copertura e il costo per area (vedi la sezione dedicata). I conteggi e le caratteristiche dichiarate dai concorrenti non sono verifiche indipendenti. |
| Ricerca per area e trend | Ricerca nazionale, archivio, mappa e analisi storiche dei prezzi per segmento. | AgenziePro descrive serie di prezzi e vendite per comune e microzona, analisi di immobili venduti/in vendita per area o raggio, tipologie e categorie catastali, fasce di prezzo e tempi medi di mercato; include dati socioeconomici e territoriali. | **P1.** SISTER già elabora serie OMI semestrali, confronti/benchmark di zona e contesto NTN/territoriale nel codice locale. Il gap è un workspace unico che esponga trend per segmento e distingua con chiarezza quotazioni, prezzi richiesti e transazioni. Copertura, granularità e definizioni delle metriche pubblicizzate da AgenziePro andrebbero verificate prima di un confronto funzionale puntuale. |
| Selezione dei comparabili | Ricerca, filtri, archivio personale, mappa, dati immobiliari personali e schede di comparabili. | AgenziePro dichiara analisi del venduto e degli annunci per microarea e confronto dei prezzi selezionati con un prezzo desiderato. La pagina non chiarisce se selezioni e criteri siano salvabili come archivio di lavoro. | **P1 – dopo la verifica dei diritti d'uso.** La visura mostra fino a dieci atti filtrati da categoria e area e calcola la mediana dei prezzi unitari; mancano ancora scelta manuale e motivata, esclusioni documentate, archivio di lavoro, confronto con caratteristiche omogenee e rettifiche. |
| Metodo di stima | eMCA/Comparator con caratteristiche, indici mercantili, prezzi marginali e prezzi corretti; anche stima del saggio di capitalizzazione ed eDCF. Comparator ed eDCF verificati con dati ipotetici; eMCA non eseguito. | AgenziePro pubblicizza 13 strumenti di valutazione per immobili residenziali, commerciali, produttivi e pertinenziali, algoritmi basati su IA e fino a 70 parametri per tipologia; metodo, validazione e accuratezza non sono verificati. | **P1.** Il fascicolo consente di registrare scenari e ipotesi e, facoltativamente, l'intervallo conclusivo deciso dall'utente. Non calcola ancora un valore comparativo con rettifiche dichiarate e risultati riproducibili. Non assumere che il numero di parametri o l'etichetta IA dimostrino accuratezza: servono metodo, campioni e misure d'errore verificabili. |
| Report professionale | Generazione di un rapporto di valutazione editabile, dichiarato coerente con CVI e IVS. Verificato: il Comparator scarica un rapporto `.rtf`; la conformità dichiarata non è stata valutata. | AgenziePro dichiara tre modelli preimpostati e report personalizzabili senza limite, con marchio dell'agenzia e confronti con annunci, compravendite, mercato e contesto territoriale. | **P2.** È disponibile nel checkout un PDF autonomo del fascicolo con data, beni catastali, diritti, ipotesi, limiti e conclusione inserita dall'utente. Mancano incarico strutturato, fonti di mercato autorizzate, metodo, comparabili e rettifiche; la personalizzazione grafica non sostituisce tracciabilità e motivazione estimativa. |
| Catasto, misure e contesto territoriale | Comparabilitalia offre Maps Explorer e AsSister; le prove e i limiti sono nella sezione di verifica diretta. | AgenziePro descrive mappe catastali, ricerca per indirizzo/dati catastali e intestatari, interrogazione su mappa, misurazione di planimetrie e aree satellitari, strumenti GeoRischi e GeoVincoli con rischi naturali e vincoli architettonici/paesaggistici. | **P3, previa verifica di fonti e perimetro.** SISTER integra già visure, dati catastali, geometrie e mappe; nell'inventario qui svolto non emerge un fascicolo equivalente per misure da planimetria/satellitari, rischi territoriali e vincoli. Verificare fonti ufficiali, aggiornamento, accuratezza e diritti prima di stimare il gap residuo o integrare dati. |
| Calcoli economici e fiscali | Saggio di capitalizzazione, eDCF, Property Value e monitoraggio di portafoglio sono descritti tra i prodotti. | Il portale offre calcolatori; AgenziePro descrive imposte e costi d'acquisto, valore catastale, plusvalenza, cedolare secca, capitalizzazione, redditività, nuda proprietà, trading immobiliare e quote ereditarie. | **P3.** Estendere i calcolatori solo quando c'è un caso d'uso prioritario e le assunzioni sono esplicite. L'analisi OMI di SISTER include già riferimenti vendita/affitto e rendimento lordo per zona. |
| Acquisizione clienti e distribuzione | Demo gratuita, corso e formazione sono descritti sul sito. | AgenziePro si presenta come piattaforma cloud personalizzata per singola agenzia; propone pagine per stima online, quotazioni locali, servizi di vendita/affitto e recruiting, brochure e moduli di acquisizione contatti collegabili al sito dell'agenzia. La pagina indica abbonamenti annuali e una prova guidata di 7 giorni. | **P4, fuori dal nucleo estimativo corrente.** Le pagine marketing e la raccolta lead servono un prodotto rivolto alle agenzie immobiliari; considerarle solo se SISTER definisce esplicitamente agenzie e acquisizione clienti tra gli utenti e i casi d'uso prioritari. |
| Monitoraggio | Comparabilitalia descrive un portafoglio immobiliare con aggiornamento dei valori e avvisi. | Borsino Immobiliare pubblica aggiornamenti e andamento territoriale; AgenziePro descrive dati aggiornati regolarmente, ma non specifica allarmi automatici o un monitoraggio periodico dei singoli beni. | **P3.** SISTER aggrega informazioni dei soggetti, ma non è stato trovato un monitoraggio periodico del valore di mercato con variazioni e notifiche. |
| Esposizione pubblica e formazione | Demo gratuita, corso e formazione sono descritti sul sito. | Portale pubblico con quotazioni, guide, calcolatori, API, prodotto professionale separato e servizio AgenziePro su abbonamento con prova guidata. | **P4.** Un esploratore pubblico delle quotazioni o API di stima è un prodotto distinto. Da considerare solo dopo il flusso interno e i diritti sui dati. |

## Verifica delle funzioni pubbliche di AgenziePro

**Data:** 8 dicembre 2026. **Accesso:** pagina pubblica [AgenziePro — software di valutazione e acquisizione immobili](https://borsinoimmobiliare.it/software/agenzie-pro/#ancor-call). Non ho aperto un account, richiesto la prova o verificato strumenti e dati dopo l'accesso.

La pagina presenta una piattaforma cloud personalizzata per agenzia e articola l'offerta in nove moduli:

1. **Database immobiliare:** quotazioni per tipologia, comparabili di vendita, annunci attuali e passati con storia dei prezzi e permanenza, andamenti per comune e zona, dati socioeconomici e territoriali. Il dato dichiarato sui comparabili varia nella stessa pagina: oltre 4 milioni nel modulo database e oltre 5 milioni nella tabella di confronto.
2. **Valutometri e report:** 13 strumenti per tipologie residenziali, commerciali, produttive e pertinenziali; tre report preimpostati e report personalizzati con marchio dell'agenzia. La tabella di confronto menziona algoritmi con IA e fino a 70 parametri per tipologia.
3. **Analisi di mercato:** analisi del comune, zone e microaree; confronti di venduto e annunci in un'area o raggio, con tipologie, categorie catastali, fasce e medie di prezzo; confronto con un prezzo desiderato.
4. **Misuratori immobiliari:** misurazione di superfici su planimetria caricata e su mappa satellitare, con riepiloghi e inserimento dei risultati nel rapporto di stima.
5. **GeoRischi:** pericolosità sismica e idraulica, frane, eventi franosi, litologia e pendenza, raccolti in un fascicolo.
6. **GeoVincoli:** ricerca cartografica di vincoli architettonici e paesaggistici e della relativa documentazione.
7. **Ricerche catastali:** mappe di fogli e particelle, ricerca per indirizzo o dati catastali, unità e intestatari, interrogazione catastale da mappa.
8. **Calcolatori:** imposte e costi d'acquisto, valore catastale, plusvalenza, cedolare secca, capitalizzazione, redditività, nuda proprietà, trading immobiliare ed eredità.
9. **Acquisizione contatti:** pagine personalizzabili per stima online, quotazioni locali, vendita/affitto e recruiting, oltre a brochure e moduli per raccogliere lead; le pagine possono collegarsi al sito dell'agenzia.

La pagina dichiara personalizzazione grafica per ciascuna agenzia, attivazione senza programmazione, abbonamento annuale e una prova di 7 giorni con presentazione guidata. Le descrizioni di precisione, aggiornamento, fonti, numero di dati e prestazioni restano dichiarazioni del fornitore; questa rilevazione non ne verifica accuratezza, copertura, licenze o risultati.

## Verifica diretta di Comparabilitalia

**Data:** 16 novembre 2026. **Accesso:** `app.comparabilitalia.it`, account con pacchetto di prova "Business Demo" (valido 15/11–05/12/2026). I servizi che restituiscono dati sono stati eseguiti due volte con input diversi (Roma e Milano), tranne Maps Explorer e il calcolatore dei prezzi medi, eseguiti una volta. Non ho acquistato nulla, non ho inviato richieste a terzi e non ho caricato dati reali.

### Servizi che restituiscono dati

| Servizio | Input | Cosa restituisce | Esempio rilevato |
|---|---|---|---|
| Analisi di Mercato eTrend | Provincia, comune, categoria catastale, anno, periodo (annuale o semestre); zona OMI facoltativa | Numero di compravendite, prezzo medio unitario con scarto, superficie media, prezzo medio, istogramma per fascia di €/m², mappa, confronto con il periodo precedente ed elenco delle singole compravendite | Roma, A/2, 2025: 14.354 compravendite (su 14.425), 3.124,54 €/m², 100,11 m², 321.046 €. Milano, A/3, 2024: 10.475 (su 10.759), 4.065,43 €/m², 77,24 m², 343.255 € |
| Trova Prezzi Immobiliari (BIP) | Indirizzo sulla mappa, categoria (obbligatoria), anno, fascia di prezzo | Compravendite nell'area visualizzata: coordinate, indirizzo, prezzo, anno e mese, consistenza, zona OMI, categoria, €/m², superficie commerciale | Roma, Via del Corso: A02 in Via del Gambero 7, 1.250.000 €, 70,30 m², 09/2025. Milano, Corso Buenos Aires: 18 compravendite nell'area |
| Scheda dati compravendita | Si apre da eTrend, BIP o eVIA | Indirizzo, coordinate, anno e mese, comune, foglio, mappale, numero di registro particolare, unità nell'atto, categoria, consistenza, zona OMI, quota, superficie stimata e commerciale, prezzo, €/m² | Reg. part. 039739/2021: Via Etruria 37, Roma, foglio 893, mappale 203, A04, 56 m², 63.678 €, 1.137,11 €/m² |
| eVIA | Provincia, comune, settore; periodo e prezzo facoltativi | Elenco di compravendite di categorie speciali, 10 per pagina, con categoria, indirizzo (spesso assente), prezzo, unità, superfici e data | Roma e Milano, settore Industriale: 3 pagine ciascuno, soprattutto D01 |
| Property Value | Indirizzo, categoria, superficie, data, valore di mercato, durata del mutuo | Valore "sostenibile" a 10, 20 e 30 anni, media dei prezzi del periodo, numero di dati usati e raggio, grafici | Roma, Via del Corso: 89 dati entro 250 m. Milano, Corso Buenos Aires: 143 dati entro 250 m; 400.000 € → 375.616 € a 20 anni |
| Maps Explorer (FindIT) | Regione, provincia, comune, foglio, particella; CAPTCHA per attivare la ricerca | Posizione della particella sulla mappa con livello catastale e zone OMI, coordinate, nome della zona OMI | Bologna, foglio 100, particella 1: 44,5117 N 11,2897 E, zona OMI "Bologna – E5"; tabella delle quotazioni OMI vuota |
| Market Place | Indirizzo, comune, anno, categoria, tipologia edilizia, diritto, tipologia e fascia di prezzo | Comparabili in vendita sulla mappa: categoria, anno, tipologia, tipo di prezzo, diritto, presenza dell'atto; il prezzo non compare nella scheda prima dell'acquisto | Roma, A/2: "Appartamento – 3 vani", preliminare registrato, proprietà, 2021 |
| Comparator | Subject e fino a 10 comparabili inseriti a mano | Prezzi marginali, tabella di valutazione, prezzi corretti, divergenza, valore di stima, rapporto `.rtf` editabile | Tre comparabili da 365.000 a 455.000 €: valore di stima 396.365,72 €, divergenza 3,01% |
| eDCF | Redditi, costi, saggio di capitalizzazione, saggio di variazione dei prezzi, durata | TIR, saggio netto, valore iniziale e finale, esito di sostenibilità, grafico e tabella annuale | 36.000 € di redditi, 7.000 € di costi, 6%, 1,5%, 15 anni: TIR 5,84%, valore da 600.000 a 762.820 € |
| Calcolatore prezzi medi | Compravendite selezionate; la superficie catastale va inserita a mano | Prezzo unitario medio ed "Estratto campione del mercato immobiliare" in `.rtf` | 509.034 € su 1.200 m² ipotetici: 424,20 €/m² |

### Limiti rilevati

- **eVIA** restituisce risultati solo per le categorie speciali: la guida indica che al momento si cerca solo nel settore industriale (D1). Le categorie D07, D08 ed E01 risultano bloccate; una ricerca residenziale non trova nulla.
- **Superficie:** le compravendite non riportano la superficie catastale. La guida chiede di ricavarla da una visura dell'immobile prima di calcolare il prezzo medio.
- **Parti delle compravendite:** la scheda non riporta acquirente né venditore.
- **Comparator:** nelle due prove ha calcolato rettifiche solo per data e superficie, anche con piano e servizi diversi tra subject e comparabili.
- **Maps Explorer:** richiede un CAPTCHA risolto a mano; la tabella delle quotazioni OMI della particella è rimasta vuota.
- **Archivio personale:** l'archivio dei comparabili e quello degli atti sono vuoti per l'account demo; l'inserimento di comparabili richiede un account verificato, quindi eMCA non è stato eseguito.

### Servizi non eseguiti

- **Estrazione dati atti pubblici** (acquisto dell'atto dalla scheda) e **completamento del comparabile con IA**: a pagamento in tutti i piani. La conferma richiede di dichiarare un uso professionale e non mostra il prezzo.
- **AsSister:** incrocia due file salvati dall'utente dal portale SISTER dell'Agenzia delle Entrate (elenco immobili del catasto e ispezioni ipotecarie), oppure due CSV con provincia e comune. Due file HTML di prova con dati fittizi sono stati rifiutati ("Errore nell'apertura dei file HTML"). La guida è indicata come in aggiornamento.
- **Due Diligence AS:** modulo di richiesta di preventivo verso una società esterna.

### Piani e costi dichiarati nell'applicazione

| Piano | Prezzo | Ricerche BIP | Note |
|---|---|---|---|
| Professional | 35 €/mese (20 €/mese con pagamento annuale) | 200 al mese | eMCA, AsSister, archivio e rapporto di valutazione inclusi |
| Business | 50 €/mese (30 €/mese con pagamento annuale) | 400 al mese | Aggiunge eVIA, eTrend, Comparator, eDCF e completamento con IA; Property Value a pagamento |
| Corporate | Su richiesta | Illimitate | Property Value incluso, area manager con 10 accessi, monitoraggio condiviso |

L'estrazione dei dati dagli atti è a pagamento in tutti i piani. La guida di eTrend dichiara oltre 2 milioni di transazioni dal 2019; la pagina pubblica delle funzionalità dichiara oltre 3,5 milioni di comparabili.

### Cosa cambia per SISTER

- La banca dati di compravendite di Comparabilitalia è reale e interrogabile per comune, categoria, periodo e area, con riferimenti catastali (foglio, mappale) e numero di registro particolare. Il gap P0 sui dati di mercato è confermato.
- Le compravendite sono già collegate all'identità catastale del bene. È lo stesso collegamento su cui si basa SISTER, quindi una fonte di transazioni con foglio e mappale si aggancerebbe ai beni già presenti in visura.
- Comparabilitalia non automatizza il portale SISTER: AsSister e il calcolo del prezzo medio partono da visure ed elenchi che l'utente scarica a mano. L'acquisizione automatica di visure, superfici e intestatari resta l'elemento distintivo di SISTER.
- Il calcolo comparativo e l'eDCF sono moduli a inserimento manuale con rapporto `.rtf`. Le Fasi 3 e 4 del piano restano valide; il riferimento da superare è un rapporto editabile generato in pochi secondi.
- AgenziePro combina analisi e valutazione con un'offerta di acquisizione clienti per agenzie. È un riferimento per report, dati e ricerche, ma le landing page, il brand dell'agenzia e la raccolta lead rispondono a un obiettivo commerciale distinto dal fascicolo valutativo di SISTER.
- La pagina AgenziePro elenca catasto, misurazioni, rischi e vincoli; SISTER ha già visure e cartografia catastale, quindi il residuo va valutato funzione per funzione e sulla base delle fonti. Le nuove capacità non si deducono dai nomi dei moduli: vanno verificati dati, provenienza, aggiornamento, accuratezza e diritti d'uso.
- Le dichiarazioni numeriche della pagina AgenziePro non sono una base per stimare la copertura necessaria a SISTER. Il P0 è ora misurare copertura e freschezza e definire diritti e provenienza delle risposte già persistite; il P1 resta integrazione, selezione e confronto tracciabile; il funnel marketing resta P4 e dipende dalla definizione degli utenti prioritari.

## Risposte immobiliari persistite e integrazione SISTER

**Data:** 8 dicembre 2026. **Verifica:** catalogo e conteggi in transazione PostgreSQL read-only sul database locale `opendata`; controllo dei soli nomi dei campi JSON; nessun valore di vendita o indirizzo esposto e nessuna chiamata ai provider.

### Cosa SISTER legge già e cosa c'è nel database

SISTER legge già alcuni dati dal server OpenData, in sola lettura e con degrado silenzioso se la fonte manca: nomi di soggetti ([`subject_names.py`](../sister/subject_names.py)) e prezzi richiesti dai database `immobiliare` e `idealista` ([`market_quotes.py`](../sister/market_quotes.py)). Le quotazioni OMI provengono dai relativi dati territoriali. L'8 dicembre è stato aggiunto un lettore live, solo lettura, nelle pagine private dei fascicoli e delle visure catastali ([`realestate_market_data.py`](../sister/realestate_market_data.py)); consulta le tabelle normalizzate elencate sotto, non il payload JSON né il provider.

| Tabella verificata nello schema `opendata` | Struttura e contenuto osservati | Uso possibile e limite attuale |
|---|---|---|
| `realestate_sqm_value_advanced` → `realestate_sqm_value` | 4 risposte landing, tutte `success=true`, e 4 righe normalizzate. La landing ha `id`, `data` JSON, `success`, `message`, `error`; la tabella normalizzata collega l'ID a tipologia, zona OMI, fascia `min/med/max` in €/m² e semestre quando presente. Tabelle figlie: 12 mix annunci, 10 fasce dimensionali e 6 righe annuali del capoluogo. | Indicatore statistico di quotazione, distinto da annunci e transazioni. Le pagine visura/fascicolo mostrano le 10 risposte di vendita più recenti per comune; ogni riga conserva zona OMI e tipologia, senza mostrare l'indirizzo della richiesta. |
| `realestate_rmv` → `realestate_rmv_result`, `realestate_transaction`, `realestate_transaction_property` | 1 risposta landing, con 10 risultati normalizzati, 10 atti e 26 unità descritte. I dati tipizzati riportano data e importo dell'atto, zona OMI, categoria e superfici delle unità restituite. | Le pagine visura/fascicolo mostrano fino a 10 atti per comune con ID transazione e unità/superfici restituite. Il prezzo rimane quello dell'atto: SISTER non lo divide tra le unità e non calcola €/m². |
| Tabelle omonime nello schema `empty` | Presenti ma vuote; non sono le tabelle popolate da questa verifica. | Le query SISTER devono puntare esplicitamente allo schema `opendata`. |

Il repository opendata contiene un importatore insert-only di risposte salvate (`scripts/import_realestate_responses.py`) e uno script di normalizzazione che riconcilia i campi tipizzati con il payload. La struttura non conserva in colonne dedicate la data d'importazione né tutti i parametri della richiesta; i parametri della richiesta RMV non sono salvati nella tabella. I conteggi fotografano il database locale all'8 dicembre 2026: non dimostrano un aggiornamento periodico, copertura geografica o completezza.

**Conclusione:** la persistenza e una prima consultazione tecnica non sono più il blocco: SISTER legge le tabelle tipizzate in sola lettura dopo aver verificato l'accesso dell'utente al fascicolo o alla visura. La sezione generale resta contesto per comune/zona; la nuova sezione delle visure fabbricati cerca anche per categoria e raggio/zona, ma non dispone ancora di selezione manuale o rettifiche. Restano da verificare provenienza/freschezza d'importazione, copertura e regole per visualizzazione, conservazione ed esportazione. Quattro quotazioni e un batch di dieci vendite restano un campione iniziale, non una base nazionale dimostrata.

### Architettura e prove da conservare

OpenData resta il confine per acquisizione, crediti e importazione delle risposte; SISTER interroga i dati normalizzati con transazione PostgreSQL read-only e non invoca provider né consuma crediti durante la consultazione di fascicoli e visure.

- **Quotazioni:** la pagina privata mostra le 10 risposte di vendita più recenti disponibili per comune, con ID, zona OMI, tipologia e periodo quando presente; resta distinta da prezzi richiesti e vendite concluse.
- **Vendite generali:** la pagina espone fino a 10 atti RMV per comune e le unità restituite, mantenendo il keycode. Non mostra indirizzi, coordinate o `distance_km`: la distanza è quella dalla ricerca RMV originaria, non dal bene del fascicolo. Questa lista non calcola €/m² dall'importo dell'atto.
- **Comparabili nella visura fabbricati:** un riquadro separato calcola la mediana €/m² per gli atti univoci ammissibili e mostra fino a 10 righe compatibili per categoria e area. Non deduce quote prezzo per unità nei rogiti plurimi.
- **Confine della vista:** dati transitori, non salvati nel fascicolo o nella visura e non inclusi nei PDF; la query è limitata a 50 comuni per consultazione, con un messaggio se il limite si applica. La lettura fallita non blocca la pagina.
- **Riproducibilità:** quando i termini consentono archiviazione e report, il caso dovrebbe conservare l'id della risposta e gli identificativi delle vendite selezionate, i criteri di inclusione/esclusione e uno snapshot minimo autorizzato.
- **Metadati:** aggiungere o ricavare in modo verificabile endpoint, parametri della richiesta, data di acquisizione/importazione e policy d'uso. Le colonne correnti non bastano a ricostruire da sole tutti questi elementi.
- **Diritti:** la disponibilità indicata per realizzare nuove funzioni non sostituisce la registrazione delle condizioni che governano visualizzazione, conservazione, esportazione e uso nei rapporti professionali.

### Effetto sul piano

- **Fase 0:** verificare termini di riuso, copertura effettiva per comune/tipologia/periodo, freschezza, frequenza di importazione e costo per area. Il campione attuale non misura la copertura.
- **Fase 1:** vista live nelle pagine private del fascicolo e della visura catastale; non è uno snapshot e non viene esportata. Restano da definire, dopo la verifica dei diritti, eventuale conservazione, selezione/esclusione e tracciabilità completa di importazione.
- **Fase 2:** la pagina già legge i read model normalizzati derivati da `realestate_rmv` e `realestate_sqm_value_advanced`, senza interrogare il provider. La visura fabbricati ha un filtro automatico iniziale per categoria e raggio/zona; restano criteri regolabili dall'utente, motivazioni di inclusione/esclusione e confronto per caratteristiche ulteriori.
- **Fasi 3 e 4:** calcoli e report citano id sorgente, acquisizione, data del dato e righe incluse/escluse; applicare prima le regole di conservazione e report-use.
- **Pagina zona OMI:** usare le vendite solo per aggregazioni nei limiti dei campi e delle coperture effettive; tenere separati valori OMI, quotazioni OpenData, prezzi degli annunci e prezzi di vendita.
- **Fase 5:** valutare trend e serie storiche solo dopo avere un flusso di aggiornamento e timestamp affidabili; il campione presente non dimostra uno storico.

### Stato storico delle query in opendata (verifica del 16 novembre)

Le note seguenti descrivono il codice e i test esaminati il 16 novembre 2026; non sono una nuova verifica delle rotte. La ricognizione del database dell'8 dicembre è riportata sopra.

- **Richieste valide:** costruttori che validano come il provider (tipo numerico per le quotazioni; mesi `"01"`–`"12"`, raggio 50–20.000 m, codici `cc` e periodo dal 2019 per le compravendite). Una richiesta non valida non consuma né chiamate né crediti.
- **Quotazioni "avanzate":** il form e la rotta non inviano più condizione, piano e ascensore, che il provider non legge (la richiesta richiede solo indirizzo, tipo e contratto).
- **Risposte in attesa:** una risposta `in_erogazione` non viene più salvata in cache (prima restava in cache per sempre). Si attende per un tempo limitato leggendo `GET …/{id}`; oltre i 50 secondi la rotta risponde 202 con un token firmato, utilizzabile solo da chi ha pagato, per `GET /realestate/api/request_status`.
- **Crediti:** le due rotte delle quotazioni ora richiedono l'accesso e scalano i crediti già previsti (3 e 5), come le compravendite.
- **Test:** 50 nuovi test sul codice reale; i 115 esistenti restano verdi.

Non verificato in quella ricognizione, da decidere:

- l'aggiornamento ricorrente dei dati e la copertura;
- l'incapsulamento di `IT-comparable`, `IT-omi` e `IT-avg_sqm_value_history`, presenti nella specifica ma non nel codice;
- la differenza di nome `IT-rmv` / `IT-rm_value`: il percorso attivo non è verificato in produzione;
- i listini interni (0,04 / 0,05 / 0,10 € per chiamata) rispetto ai prezzi attuali dei provider (da 0,35 €);
- i due gestori `submit_rmv` e `submit_sqm_value`, che non fanno nulla;
- i test che avviano l'intera applicazione, che non partono per un conflitto di versione tra logfire e SQLAlchemy (precedente a queste modifiche).

## Piano di sviluppo proposto

Le fasi sono ordinate per dipendenze, non per una stima temporale. La disponibilità e i diritti sulla fonte delle compravendite sono il principale elemento che può modificare l'ordine e l'ampiezza del lavoro.

### Fase 0 — Perimetro, fonti e qualità dati (**P0**)

- Definire gli utenti e gli usi prioritari: supporto a due diligence e patrimonio, valutazione di mercato per compravendita, credito o investimento. Non trattarli come lo stesso valore.
- Inventariare le coperture correnti di OMI, Immobiliare.it e idealista: comuni, periodi, tipologie, superfici, data di estrazione, numerosità e frequenza di aggiornamento.
- Verificare diritti e condizioni d'uso delle fonti già collegate (OMI, Immobiliare.it e idealista) e dei servizi Openapi incapsulati da opendata (compravendite, annunci, quotazioni), oltre a una base legale documentata per **conservare** le loro risposte nel database condiviso. Verificare ricerca, visualizzazione, esportazione, conservazione, condivisione, uso nei report e riutilizzo dei documenti.
- Definire unità di confronto e regole per deduplica, superfici, coordinate, data della transazione e identificativi catastali incompleti.
- Produrre una matrice di copertura per aree pilota e un dizionario delle fonti con significato, data, metodo, unità e limiti.

**Uscita:** perimetro approvato, copertura misurata e fonte dati utilizzabile identificata. Se non è disponibile una fonte legittima di transazioni, procedere solo con un fascicolo di evidenze OMI/annunci chiaramente etichettato come indicativo.

### Fase 1 — Fascicolo di valutazione collegato al bene (**P1**)

- Creare un caso di valutazione distinto dal record catastale: scopo, utente, data di riferimento, bene o beni, tipo di diritto, quota, assunzioni e stato del caso.
- Partire da un bene in visura e acquisire una fotografia immutabile degli input utilizzati: identità catastale completa, superfici e fonte, caratteristiche note, posizione e diritti.
- Aggregare nel fascicolo le evidenze disponibili senza confonderle: valore catastale, OMI, riferimento da annunci, quotazioni avanzate OpenData, vendite RMV selezionate e valutazioni inserite dall'utente.
- Salvare per ogni evidenza fonte, ambito geografico, data, periodo di riferimento, unità di misura, numerosità quando disponibile, modalità di acquisizione e note sui limiti.
- Riutilizzare `calculation_snapshot` per i calcoli ripetibili quando opportuno, ma mantenere i casi valutativi e i loro scenari come record di lavoro autonomi e storicizzati.
- Permettere di duplicare il caso e confrontare scenari senza sovrascrivere il precedente.

**Criterio di accettazione:** riaprendo un caso archiviato si ricostruiscono gli stessi input e risultati, anche se la fonte live è cambiata o non è disponibile.

### Fase 2 — Ricerca e selezione delle compravendite (**P1, subordinata alla Fase 0**)

- Ricercare per comune, zona, raggio o microarea, tipologia, periodo, superficie, prezzo e prezzo unitario, con filtri compatibili con i campi presenti nei payload. La ricerca interroga `opendata.realestate_rmv` tramite il read model SISTER (vedi "Risposte immobiliari persistite e integrazione SISTER"), non il provider.
- Offrire vista elenco e mappa, mostrando per ogni risultato i metadati disponibili e la provenienza, senza esporre dati personali non autorizzati.
- Consentire di includere/escludere un comparabile con motivazione; segnalare record incompleti, duplicati, troppo distanti o non confrontabili.
- Conservare nel caso una copia o un riferimento stabile dell'evidenza secondo il contratto dati; non affidare la riproducibilità a una ricerca live.
- Distinguere in interfaccia transazioni concluse, prezzi richiesti e quotazioni statistiche.

**Criterio di accettazione:** ogni comparabile usato nel calcolo è rintracciabile, ha una fonte e un periodo dichiarati, e l'utente può spiegare perché è stato incluso.

### Fase 3 — Confronto e calcolo trasparente (**P1**)

- Presentare il subject e i comparabili affiancati con caratteristiche, superficie, prezzo e €/m², evidenziando i campi mancanti.
- Consentire rettifiche manuali motivabili sulle caratteristiche rilevanti; mostrare valore prima e dopo ogni rettifica e l'effetto sul risultato.
- Separare statistiche descrittive non corrette (mediana, intervallo, dispersione e numerosità) dal valore stimato tramite metodo comparativo.
- Aggiungere analisi di sensibilità: effetto della selezione dei comparabili e delle assunzioni principali sul risultato.
- Non introdurre coefficienti automatici o modelli predittivi senza dati sufficienti, validazione su aree diverse e misure di errore documentate.

**Criterio di accettazione:** il risultato è ricalcolabile dal caso; ogni rettifica, esclusione e assunzione ha autore, data e motivazione.

### Fase 4 — Rapporto dedicato (**P2**)

- Generare un rapporto distinto dal PDF generale del soggetto catastale.
- Includere: scopo e data di valutazione, identificazione del bene e del diritto, superfici e fonti, mercato e copertura, fonti e comparabili selezionati, metodo, rettifiche, risultato/intervallo, assunzioni, incertezze e limiti.
- Mostrare separatamente i riferimenti OMI, gli annunci e le transazioni concluse; spiegare quando una sezione manca per indisponibilità dati.
- Esportare inizialmente un PDF tracciabile; valutare un formato editabile solo quando siano definite gestione delle modifiche, provenienza e responsabilità del professionista.
- Sottoporre la struttura del rapporto a valutatori qualificati prima di dichiarare conformità a standard o idoneità per finalità specifiche.

**Criterio di accettazione:** il PDF consente a un revisore di risalire dal risultato a fonti, comparabili, input, formule e versioni del caso.

### Fase 5 — Trend, portafoglio e strumenti economici (**P3/P4**)

- Aggiungere analisi di mercato per comune/zona con prezzo richiesto e transazioni su serie separate, numerosità e intervalli temporali espliciti.
- Consentire il monitoraggio periodico di un portafoglio con differenza rispetto allo snapshot precedente, soglie configurabili e notifiche; evitare di presentare una variazione di quotazione come rivalutazione certa del singolo bene.
- Valutare calcolo di redditività, capitalizzazione e DCF dopo aver definito input su canoni, costi, vacancy, durata, tassi e valore terminale, con scenari e sensitivity analysis.
- Considerare API o widget pubblici come linea di prodotto separata, con controllo di licenze, quote e isolamento dei dati.

## Requisiti trasversali

- **Semantica:** non sommare né fondere valore catastale, OMI, prezzo richiesto, prezzo di compravendita e stima professionale.
- **Provenienza:** ogni valore deve portare fonte, data/periodo, ambito, copertura, unità e versione dell'algoritmo.
- **Identità:** mantenere il collegamento esatto a comune, sezione, foglio, particella e subalterno, distinguendo bene, diritto e quota.
- **Incertezza:** rendere espliciti dato mancante, copertura insufficiente e qualità debole; assenza di quotazione non equivale a valore zero.
- **Isolamento:** casi, comparabili privati, note e preferenze devono rispettare l'identità e i permessi dell'utente.
- **Resilienza:** una fonte opzionale indisponibile non deve interrompere la visura; mostrare ultimo aggiornamento ed eventuale dato non aggiornato.
- **Audit:** mantenere modifiche, inclusioni/esclusioni, ricalcoli ed esportazioni con autore e timestamp.

## Metriche di rilascio

- Copertura: percentuale di beni e comuni con ciascuna fonte, sempre per fonte e tipologia.
- Completezza: quota di comparabili con data, prezzo, superficie, localizzazione e fonte disponibili.
- Riproducibilità: percentuale di casi archiviati che si ricalcolano sugli stessi snapshot e versioni.
- Utilizzo: casi creati, completati, duplicati e rapporti esportati; misurare separatamente i passaggi in cui l'utente corregge o rifiuta dati.
- Qualità: distribuzione degli scarti tra stime e risultati osservabili su un campione autorizzato, con metodologia e periodo dichiarati.

## Rischi e decisioni da prendere

1. **Diritti dei dati di compravendita:** la presenza delle risposte nel database non definisce da sola i diritti di visualizzazione, conservazione, esportazione o uso nei report. Registrare le condizioni prima di esporre o archiviare evidenze nei casi.
2. **Integrazione e aggiornamento:** le tabelle nello schema `opendata` sono presenti e contengono un campione; SISTER non ha ancora un lettore. Verificare ruolo read-only, query/read model, importazione ricorrente, timestamp e copertura prima di usare i dati per analisi estese.
3. **Scopo della stima:** scegliere il primo caso d'uso e la popolazione utente. Il supporto patrimoniale derivato da visura ha requisiti diversi da una valutazione per credito o da una perizia.
4. **Copertura e freschezza:** fissare soglie minime e modalità di visualizzazione per aree con pochi dati; dichiarare l'ultimo aggiornamento.
5. **Diritti reali e superfici:** non applicare automaticamente una rettifica di mercato alla quota catastale o a diritti diversi dalla piena proprietà senza input e metodo convalidati.
6. **Standard professionali:** ogni dichiarazione di conformità o certificazione richiede revisione da parte di esperti e non deve derivare dal solo formato del rapporto.

## Fonti consultate

### Concorrenti

- [Comparabilitalia — pagina iniziale](https://comparabilitalia.it/) — posizionamento e panoramica dell'applicazione.
- [Comparabilitalia — funzionalità](https://comparabilitalia.it/funzionalita/) — comparabili, ricerca, eMCA, rapporti, trend, eDCF, portafoglio e IA come descritti pubblicamente.
- [Comparabilitalia — applicazione](https://app.comparabilitalia.it/new/) — servizi provati con account demo il 16 novembre 2026 (richiede l'accesso).
- [Comparabilitalia — guide](https://app.comparabilitalia.it/new/guide) — guide dei servizi, lette integralmente (richiede l'accesso).
- [Borsino Immobiliare — pagina iniziale](https://borsinoimmobiliare.it/) — quotazioni, andamenti, guide, calcolatori e API.
- [BorsinoPro — piattaforma professionale](https://borsinoimmobiliare.it/software/borsino-pro/) — moduli e capacità descritti per il prodotto professionale.
- [AgenziePro — software di valutazione e acquisizione immobili](https://borsinoimmobiliare.it/software/agenzie-pro/#ancor-call) — moduli, funzioni e prova guidata come descritti pubblicamente; pagina consultata l'8 dicembre 2026.
- [Borsino Immobiliare — quotazioni di Roma](https://borsinoimmobiliare.it/quotazioni-immobiliari/lazio/roma-provincia/roma/) — esempio pubblico di indicatori comunali e quotazioni per zona.
- [Borsino Immobiliare — capitalizzazione dei redditi](https://borsinoimmobiliare.it/calcolatori/calcola-capitalizzazione-redditi/) — esempio pubblico di calcolatore.
- [Borsino Immobiliare — API dati immobiliari](https://borsinoimmobiliare.it/software/api-mercato-immobiliare/) — offerta API come presentata pubblicamente.

### SISTER

- [Valutazione catastale e OMI](valuation.md)
- [Quotazioni da annunci](../sister/market_quotes.py)
- [KPI e valori del patrimonio](../sister/land_registry_kpis.py)
- [Panoramica OMI per zona](../sister/omi_zone_overview.py)
- [Pagina di approfondimento OMI](../sister/templates/catasto/omi_valuation.html)
- [Riferimento mercato nella scheda catastale](../sister/templates/catasto/entity.html)
- [Salvataggio delle valutazioni per bene](../sister/db_models.py)
- [Lettura dei nomi dal database opendata](../sister/subject_names.py)
- [Client dei servizi immobiliari in opendata](../../opendata/opendata/openapi/realestate.py) — costruttori di richiesta, risposte in attesa, quotazioni e compravendite.
- [Rotte immobiliari di opendata](../../opendata/opendata/routers/realestate.py) — crediti, validazione e `request_status`.
- [Importatore delle risposte immobiliari](../../opendata/scripts/import_realestate_responses.py) — inserimento insert-only delle risposte nei modelli OpenData.
- [Migrazione delle tabelle immobiliari](../../opendata/alembic/versions/20261208_realestate_market_data.py) — `realestate_sqm_value_advanced` e `realestate_rmv` nello schema `opendata`.
- [Specifica Openapi immobiliare](../../opendata/configuration/realestate.openapi.json) — `IT-rm_value`, `IT-comparable`, `IT-sqm_value_*`, `IT-omi`, `IT-avg_sqm_value_history`.
- [Test delle query immobiliari](../../opendata/tests/test_realestate_payloads.py)
