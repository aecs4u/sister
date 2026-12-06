# Guida utente al server MCP di SISTER

Il server MCP permette a un client LLM compatibile di aiutarti a scegliere una ricerca SISTER, controllare i dati richiesti, inviare una richiesta dopo la tua conferma e leggere il risultato. Puoi usare il linguaggio naturale con l'assistente; sarà l'assistente a chiamare gli strumenti MCP appropriati.

Questa guida spiega come collegare il server e come usarlo. Per configurazione e dettagli tecnici, vedi [MCP locale per SISTER](mcp_server.md).

## Prima di iniziare

Il server MCP comunica con il servizio SISTER già avviato. Non apre il browser, non effettua l'accesso al portale e non risolve CAPTCHA. Prima dell'uso:

1. Avvia il servizio SISTER.
2. Accedi al portale SISTER nella sessione browser configurata per il servizio.
3. Assicurati che il client LLM sia autorizzato a ricevere dati catastali, personali e patrimoniali.

Installa l'extra MCP e avvia il server:

```bash
uv sync --extra mcp
uv run sister-mcp
```

Il server inizia in modalità di sola lettura. Per autorizzare il client locale a inviare richieste, configura nel
processo MCP gli scope `SISTER_MCP_SCOPES=sister:read,sister:write` e `SISTER_MCP_ALLOW_WRITES=true`. Ogni invio
richiede comunque la tua conferma per quella specifica anteprima. Senza queste impostazioni l'assistente può consultare
il catalogo e i risultati, ma il servizio rifiuta le scritture.

Il server usa il trasporto locale `stdio`: in genere è il client LLM a lanciarlo. La configurazione varia da client a client. Un esempio TOML è:

```toml
[mcp_servers.sister]
command = "uv"
args = ["run", "--extra", "mcp", "sister-mcp"]
cwd = "/percorso/assoluto/del/clone/sister"
```

Per collegare un assistente ospitato sul web serve un trasporto MCP remoto HTTPS o un tunnel MCP supportato dal prodotto; il server locale `stdio` non è raggiungibile direttamente da ChatGPT web. I dettagli sono nella [guida tecnica](mcp_server.md#dati-e-compatibilita).

## Cosa può fare l'assistente

| Strumento | Quando usarlo |
|---|---|
| `list_queries` | Scoprire le ricerche disponibili e i parametri richiesti. |
| `preview_query` | Controllare i parametri e preparare una richiesta senza contattare il portale. |
| `submit_query` | Inviare una query preparata dopo la tua conferma esplicita. |
| `get_request` | Controllare lo stato o leggere il risultato usando l'ID della richiesta. |
| `search_history` | Cercare risposte SISTER già conservate usando filtri catastali. |
| `sister_health` | Verificare che l'API SISTER sia raggiungibile e controllarne lo stato. |
| `start_mortgage_search` | Avviare, con conferma, l'anteprima gratuita di una ricerca ipotecaria per persona fisica. |
| `mortgage_search_status` | Leggere lo stato e i dati disponibili di un flusso ipotecario. |
| `mortgage_search_quote` | Preparare il preventivo di un passaggio ipotecario; non conferma né esegue il passaggio a pagamento. |

## Come chiedere una ricerca

Puoi descrivere il risultato che cerchi, per esempio:

- «Cerca i fabbricati nel Comune di Trieste, foglio 9, particella 166.»
- «Ho il codice fiscale e la data di nascita: quali dati servono per cercare un soggetto?»
- «Controlla lo stato della richiesta `req_...`.»
- «Cerca nello storico la particella 166, foglio 9, nel Comune di Trieste.»

Se mancano informazioni necessarie, l'assistente dovrebbe chiederti i dati mancanti o spiegare quali alternative accetta la ricerca. Puoi anche chiedergli di mostrarti il tipo di query e i parametri prima di procedere.

Per esempio, una ricerca per immobile può essere preparata così; l'assistente deve prima verificare i nomi e i requisiti aggiornati con `list_queries`:

```json
{
  "command": "search",
  "params": {
    "provincia": "Trieste",
    "comune": "TRIESTE",
    "foglio": "9",
    "particella": "166",
    "tipo_catasto": "F"
  }
}
```

`preview_query` valida i campi localmente e restituisce un `preview_id` temporaneo, valido 15 minuti. L'anteprima indica i parametri che verranno usati e se il tipo di query è classificato come a pagamento.

## Confermare e seguire una richiesta

L'invio contatta il portale SISTER e, a seconda dell'operazione, può comportare costi. Prima di inviare, controlla il tipo di ricerca, tutti i parametri e le eventuali indicazioni sui costi. L'assistente deve chiamare `submit_query` solo dopo che hai confermato quella richiesta specifica, passando il `preview_id` e `confirm_submission=true`.

L'anteprima è monouso. Se scade o viene rifiutata, prepara una nuova anteprima. Dopo l'invio, usa l'ID restituito con `get_request` per leggere lo stato e, quando disponibile, il risultato. Se il portale richiede un CAPTCHA o un intervento sulla sessione, completalo tu nel browser SISTER.

Per impostazione normale il servizio può riutilizzare una risposta precedente. Se il risultato è indicato come `stale`, controlla la data e valuta se ti basta. `force=true` ignora il riuso e può inviare di nuovo una richiesta: chiedi all'assistente di usarlo solo quando vuoi espressamente una nuova consultazione.

## Ricerche ipotecarie per persona fisica

`start_mortgage_search` avvia soltanto un'anteprima e richiede provincia, codice fiscale valido e conferma esplicita. Il risultato include un ID di flusso. Poi puoi chiedere all'assistente di controllare il flusso con `mortgage_search_status` o di preparare un preventivo con `mortgage_search_quote`.

Il preventivo non è un ordine e non autorizza alcun addebito. L'accettazione dell'ispezione, delle note o dei titoli, e il salvataggio delle richieste, si confermano nella sessione SISTER autenticata come amministratore. Il server MCP non può dare quel consenso al posto tuo.

## Se qualcosa non funziona

- **Il server non risponde:** chiedi all'assistente di usare `sister_health`; verifica che l'API SISTER sia avviata e che l'URL configurato sia corretto.
- **Sessione SISTER non attiva:** accedi al portale nella sessione browser usata dal servizio, poi riprova.
- **Parametri mancanti o non validi:** chiedi di consultare `list_queries` e correggere l'anteprima.
- **CAPTCHA o richiesta di intervento umano:** completa l'azione nel browser; il server MCP non la automatizza.
- **Anteprima scaduta:** ripeti `preview_query` e conferma la nuova anteprima.
- **Query classificata come a pagamento:** `submit_query` non la invia; usa il flusso di revisione previsto nell'app.

## Dati e riservatezza

Risultati e storico possono contenere dati personali e patrimoniali. Usa un client e un modello autorizzati a trattarli e condividi con l'assistente solo le informazioni necessarie. Conserva `VISURA_API_KEY` e gli altri segreti in variabili d'ambiente o in un archivio sicuro: non inserirli nel repository, nei prompt o in una configurazione condivisa.

Per la configurazione delle variabili e i dettagli di accesso, consulta [MCP locale per SISTER](mcp_server.md).

## Integrare SISTER in un proprio agente

Un'applicazione che usa PydanticAI può installare `uv sync --extra agent` e creare l'agente SISTER passando il proprio
modello e il contesto dell'utente autenticato a `sister.assistant.create_agent`. Per abilitare scritture nel proprio
host, il contesto deve includere lo scope `sister:write` e `attributes={"allow_sister_writes": True}`. L'host deve
gestire le richieste di approvazione dell'agente; `submit_query` e `start_mortgage_search` richiedono anche la conferma
esplicita della singola azione.
