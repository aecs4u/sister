# MCP locale per SISTER

Per usare gli strumenti da un client LLM, consulta anche la [guida utente al server MCP](mcp_user_guide.md).

Il progetto include un server [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) locale. Un client LLM
compatibile può consultare i tipi di query e lo storico, controllare lo stato del servizio e preparare o inviare una
query usando la stessa definizione dei parametri della CLI.

## Prerequisiti e avvio

Il server MCP è un client dell'API SISTER: non avvia il browser e non esegue il login al portale. Avvia prima il servizio
SISTER e assicurati che la sessione del portale sia attiva. L'API predefinita è `http://localhost:8025`.

Installa l'extra MCP e avvia il server:

```bash
uv sync --extra mcp
uv run sister-mcp
```

Il trasporto è **stdio**: normalmente è il client LLM ad avviare e chiudere il processo. Configura il client con un
comando equivalente al seguente, sostituendo il percorso con quello assoluto del clone:

```toml
[mcp_servers.sister]
command = "uv"
args = ["run", "--extra", "mcp", "sister-mcp"]
cwd = "/percorso/assoluto/sister"
```

Il formato esatto dipende dal client; conserva comando, argomenti e directory di lavoro. L'URL si configura con
`VISURA_API_URL`; la chiave API con `VISURA_API_KEY` (oppure `API_KEY`, lo stesso nome usato dal servizio). Se non
imposti l'URL, viene usato `http://localhost:8025`. Il processo carica le variabili dal `.env` del progetto. Non inserire
chiavi API nella configurazione condivisa o nel repository.

L'identità MCP locale deriva dal processo che avvia il server: `SISTER_MCP_PRINCIPAL_ID` può sostituirla; se non è
impostata viene usato `local:<utente-sistema>`. Per impostazione iniziale sono disponibili solo strumenti con scope
`sister:read`. Puoi configurare gli scope separati da virgola con `SISTER_MCP_SCOPES`. Per abilitare strumenti di
scrittura, configura sia lo scope `sister:write` sia `SISTER_MCP_ALLOW_WRITES=true`. Gli invii richiedono comunque
`confirm_submission=true` o `confirm_start=true` per l'azione esatta; abilita inoltre l'approvazione delle chiamate
con effetti esterni nel client MCP.

## Strumenti disponibili

| Strumento | Funzione |
|---|---|
| `list_queries` | Elenca i comandi supportati, i parametri, le scelte, i requisiti e il campo `paid`. |
| `preview_query` | Valida i parametri senza contattare l'API e crea un'anteprima valida 15 minuti. |
| `submit_query` | Invia una query preparata dopo conferma esplicita; l'anteprima è monouso. |
| `get_request` | Legge stato e risultato di una richiesta tramite ID. |
| `search_history` | Cerca le risposte conservate applicando filtri catastali. |
| `sister_health` | Controlla la raggiungibilità e lo stato dell'API. |
| `start_mortgage_search` | Avvia, dopo conferma esplicita, solo l'anteprima gratuita di un'ispezione ipotecaria persona fisica. |
| `mortgage_search_status` | Legge anteprima, formalità tipizzate, richieste pendenti e azioni da riconciliare. |
| `mortgage_search_quote` | Prepara un preventivo e, se confermabile, un token breve; lo strumento non conferma mai un passaggio a pagamento. |

### Ispezione ipotecaria persona fisica

`start_mortgage_search` richiede `confirm_start=true` e restituisce l'ID del flusso. Avvia soltanto l'anteprima: non
conferma *Accetta*, note, titoli o *Salva* in Richieste. `mortgage_search_quote` prepara il preventivo *Accetta* dal costo
mostrato dal portale, stima note (`step="notes"`, `ordinals=[...]`) o un titolo (`step="title"`, `ordinal=...`) con la
tariffa misurata, e quota *Salva* per un preciso `idRichiesta` (`step="richieste_save"`, `portal_request_id=...`) dopo
aver letto la relativa riga. Quando confermabile, la risposta include un token breve legato al preventivo; il tool non
usa mai quel token per confermare l'azione. La conferma a pagamento e la riconciliazione di un esito incerto richiedono la
sessione web SISTER autenticata come admin.
Il token non può essere usato da CLI o MCP per esprimere il consenso dell'admin. Anche `preview_query` e `submit_query`
espongono l'alias CLI `ipotecaria-persona-fisica`; l'esito contiene `flow_id` e `admin_review`, così il flusso può essere
consultato con `mortgage_search_status`.

### Flusso di invio

1. Chiama `list_queries` per trovare il comando e i nomi esatti dei parametri.
2. Chiama `preview_query`. La validazione è locale e non invia richieste al portale.
3. Mostra all'utente comando e parametri dell'anteprima. Chiama `submit_query` con il relativo `preview_id` e
   `confirm_submission=true` solo dopo che l'utente ha chiesto esplicitamente di inviare quella query.
4. `submit_query` rifiuta le anteprime di ispezioni a pagamento: devono passare dal flusso di revisione admin
   autenticato. Per le altre query, una risposta identica precedente viene riusata se disponibile e può essere marcata
   `stale`. `force=true` ignora il riuso e può avviare una nuova operazione a pagamento: usalo solo su richiesta esplicita.
5. Se la risposta contiene ID di richiesta, usa `get_request` per consultarne stato e dati. Se il portale richiede un
   CAPTCHA, una persona deve completarlo nella sessione browser SISTER.

La conferma è un requisito del flusso dello strumento. Il server MCP non può sapere se il client ha mostrato una
richiesta all'utente: configura il client in modo che chieda conferma prima di inviare `confirm_submission=true` o
`confirm_start=true`.

## Creare un agente LLM in un host

SISTER espone `sister.assistant.create_agent` per costruire un agente PydanticAI usando gli strumenti registrati nel
servizio condiviso `aecs4u-assistant-tools`. L'host fornisce il modello e un `ToolContext` autenticato; SISTER non
sceglie provider, credenziali o cronologia. Installa `uv sync --extra agent` per aggiungere l'adattatore PydanticAI:

```python
from aecs4u_assistant_tools import ToolContext
from sister.assistant import create_agent

agent = create_agent(
    model=host_model,
    context=ToolContext(principal_id="user-123", scopes={"sister:read"}),
)
result = await agent.run("Elenca i tipi di query disponibili.")
```

Per rendere disponibili le scritture, l'host deve passare anche lo scope `sister:write` e
`attributes={"allow_sister_writes": True}`. L'adattatore PydanticAI contrassegna tali strumenti come soggetti ad
approvazione, e i parametri `confirm_submission` e `confirm_start` continuano a richiedere la conferma specifica
dell'utente.

## Dati e compatibilità

Risultati e storico possono contenere dati personali e patrimoniali. Collega questo server solo a client e modelli
autorizzati a riceverli. L'invio di query contatta il portale SISTER e può comportare costi.

Questo server è locale e usa stdio. **ChatGPT web non avvia direttamente server stdio locali**: per collegarlo a ChatGPT
serve un endpoint MCP remoto HTTPS oppure, nei prodotti supportati, un [Secure MCP Tunnel](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt).
Questa implementazione non espone un endpoint remoto.
