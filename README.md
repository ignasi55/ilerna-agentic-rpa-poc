# Agentic RPA PoC — Facturas de Google Ads → Centros de Coste

Agente de automatización que vigila una carpeta de Google Drive, extrae las facturas de
Google Ads (PDF), asigna cada línea a su **Centro de Coste** razonando sobre una Knowledge
Base (RAG), calcula un **score de calidad** con semáforo y revisión humana, registra todo en
**Coda** (Invoice, Invoice Detail, Job Log), genera un **informe PDF** que guarda en
`Reports` y envía por correo, y mueve las facturas a `Processed` con la marca del batch.

```
Drive /Inbox ──► 1. Recepción ──► 2. Extracción ──► 3. RAG (reglas + Claude) ──► 4. Score
                  (polling)       (parser PDF;       (manual + equivalencias      (semáforo
                                   Claude si falla)   + maestro, en vivo)          + HITL)
                                                                                     │
   Drive /Processed ◄── 8. Mover y renombrar ◄── 7. Correo ◄── 6. Informe PDF ◄── 5. Coda
   (JOB-…-factura.pdf)                          (PDF adjunto   (Drive /Reports)   (upserts +
                                                 + enlace Coda)                    Job Log)
```

## Demo web: **https://ilerna-agentic-rpa.igna5bcn.workers.dev**

Para probarlo sin instalar nada: arrastra una o varias facturas en PDF, o pulsa
*«Analizar las 5 del piloto»*. Se ven en directo los pasos de cada factura (extraer, reglas,
Claude, score) y el resultado: las comprobaciones de la factura, el Centro de Coste de cada
línea con su semáforo y el motivo para Finanzas, los controles entre facturas y un informe
descargable.

La web es un Cloudflare Worker (`web/`) con la **misma lógica** que el agente en TypeScript:
el mismo parser, las mismas reglas, el mismo prompt y esquema para Claude, el mismo score y los
mismos controles. **Solo analiza**: no escribe en Coda ni toca Drive, para que nadie pueda
ensuciar las tablas desde una página pública. Registrar, mover y notificar es trabajo del
agente principal (`run_agent.py`).

```bash
cd web && npm install
echo "ANTHROPIC_API_KEY=..." > .dev.vars    # local
npm run dev                                 # http://localhost:8787
npx wrangler secret put ANTHROPIC_API_KEY   # producción
npm run deploy
```

## Resultado de la ejecución de demostración

`JOB-20261204-215503` · 5 facturas · 55 líneas · **16 verdes · 39 amarillas · 0 rojas** ·
estado del Job Log `Revision Needed`.

- Las 5 facturas cuadran al céntimo: suma de líneas = neto, neto + tasa (3 %) = total,
  emisor Google Ireland Limited.
- Las líneas amarillas no son un fallo del agente: el lote está diseñado con trampas que el
  manual manda a supervisión, y el agente las detecta y explica una a una:
  - códigos que **no están en el repositorio de equivalencias** aunque coincidan con un
    CC_CODE oficial (`EMERGENCIAS` frente al alias `EMS`, `FARMA` frente a `FAR/FARM`,
    `Ciberseguridad` frente a `CIB`…). Se propone el CC como sugerencia, no se impone;
  - campañas **contradictorias** (`Display_Awareness_Generica` con un código de ciclo
    concreto, `Ciclo` con código `Marca`);
  - **conceptos que no son campaña** (ajustes, abonos, consultoría, soporte): se propone
    CC Genérico, siempre con revisión.
- **Abono duplicado:** el *«Abono por servicios publicitarios externos - Periodo Abril»* de
  −450 € aparece en la 5510649503 y en la 5510649504; el agente lo marca en las dos y lo deja
  en el Job Log.
- Ninguna línea roja: todas tienen un Centro de Coste propuesto. La nota exacta varía un poco
  entre ejecuciones (es la confianza de un modelo), y una línea dudosa puede caer en rojo en
  otra pasada.

## Estructura

| Archivo | Qué hace |
|---|---|
| `run_agent.py` | Punto de entrada: una pasada, `--watch N` (vigila Inbox), `--dry-run`, `--local-inbox` |
| `setup_drive.py` | Crea `Agentic RPA PoC/{Inbox,Processed,Reports}` y sube las facturas dummy; `--reset` devuelve lo procesado a Inbox para otra demo |
| `agent/extractor.py` | Parser determinista del PDF (pdfplumber) + comprobaciones de coherencia |
| `agent/knowledge.py` | Knowledge Base: manual, repositorio de equivalencias y maestro; reglas deterministas |
| `agent/classifier.py` | Claude: clasificación por factura con salida JSON forzada; extracción de respaldo |
| `agent/scoring.py` | Score de calidad, semáforo y human-in-the-loop |
| `agent/coda.py` | Upserts en Coda por ID de columna |
| `agent/report.py` | Informe PDF (reportlab) |
| `agent/google_services.py` | Drive y Gmail con OAuth de mínimo privilegio |
| `agent/pipeline.py` | Orquestación de un batch y rastro de auditoría (`out/JOB-…-auditoria.json`) |

## Cómo ejecutarlo

Requisitos: Python 3.11+ y una cuenta de Google.

```bash
python -m venv .venv
.venv/Scripts/activate            # Windows  (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt
cp .env.example .env              # y rellenar ANTHROPIC_API_KEY, CODA_API_TOKEN, NOTIFY_TO
```

**Preparar Google Cloud (una vez):**
1. Crear un proyecto y habilitar **Google Drive API** y **Gmail API**.
2. Google Auth Platform → configurar la pantalla de consentimiento (usuarios externos, modo
   prueba) y añadir la cuenta propia como usuario de prueba.
3. Crear un **ID de cliente OAuth de tipo «App de escritorio»**, descargar el JSON y
   guardarlo como `_privado/oauth-client.json`.

```bash
python setup_drive.py             # 1.ª vez abre el navegador para autorizar; crea carpetas y sube facturas
python run_agent.py --dry-run     # todo menos escribir: útil para revisar antes
python run_agent.py               # ejecución real
python run_agent.py --watch 60    # modo vigilante: revisa Inbox cada 60 s (ver "Suposiciones y limitaciones")
python setup_drive.py --reset     # devolver las facturas a Inbox para repetir la demo
```

En Windows también se puede hacer con doble clic: `1-preparar-demo.bat` devuelve las facturas
a Inbox y `2-ejecutar-agente.bat` lanza el agente.

Cada ejecución deja el informe y el JSON de auditoría en `out/` y el log en `logs/agent.log`.

## Decisiones de diseño

**Híbrido determinista + LLM, no "todo al LLM".** Las facturas de Google Ads tienen un
formato estable, así que la extracción es un parser con expresiones regulares: exacto,
gratis y reproducible. Claude se usa donde aporta: el razonamiento contextual sobre el
manual (casos ambiguos, contradicciones, excepciones). Si el parser no reconoce un PDF,
Claude lo lee directamente como respaldo, con confianza máxima limitada a 80.

**Las reglas también votan.** Antes de llamar a Claude, `knowledge.py` descompone cada
campaña según el *Campaign Framework* (`ID_PAÍS_MODALIDAD_CANAL_OBJETIVO_TIPO_CIUDAD_REF`) y
busca el `CÓDIGO_REFERENCIA` en REF_CODE1/REF_CODE2. El resultado viaja a Claude como pista y
después se contrasta con su respuesta: si discrepan, la línea va a revisión.

**El modelo no puede inventar un centro de coste.** La salida de Claude está forzada a un
esquema JSON (`output_config.format`) donde `cc_code` es un `enum` con los 42 códigos del
maestro (o `NONE`).

**Knowledge Base en vivo.** El manual (Google Doc), las equivalencias y el maestro
(Google Sheet) se leen en cada ejecución, y el maestro se contrasta con la tabla
*Cost Centers* de Coda, que es la que usa el lookup. Si Finanzas añade un alias, la
siguiente ejecución ya lo aplica sin tocar código. Es un RAG "de contexto completo": la KB
cabe holgada en el contexto, así que se pasa entera en vez de trocearla en embeddings, lo
que evita fallos de recuperación. Para que no salga caro, va en el *system prompt* con
**prompt caching**: desde la 2.ª factura se lee de caché (~9.800 tokens por factura).

**Modelo:** `claude-opus-5-5` con esfuerzo `high`, una llamada por factura, y *fallbacks*
del lado del servidor por si el modelo principal declina una petición.

**Idempotencia.** Coda se escribe con *upserts* (Invoice por `Invoice ID`; Invoice Detail por
`Invoice ID + Campaign Name + Cost`, porque una factura puede repetir campaña). Reprocesar
una factura actualiza sus filas en vez de duplicarlas. Las columnas se escriben por ID, así
que renombrarlas en Coda no rompe el agente.

**Orden seguro.** Primero se escribe en Coda y solo después se mueve la factura; si algo falla
a mitad, la factura sigue en Inbox y se reprocesa en la siguiente vuelta. Las facturas con
estado `Error` no se mueven.

**Seguridad (mínimo privilegio).** OAuth de usuario con solo dos permisos:
`drive.file` (la app solo ve lo que ella misma ha creado: la carpeta del piloto) y
`gmail.send` (enviar, no leer). Los secretos viven en `.env` y `_privado/`, fuera de git.
Se descartó una cuenta de servicio porque no tiene cuota de almacenamiento en "Mi unidad" y
no podría subir el informe a `Reports`.

## Score de calidad y human-in-the-loop

**Por línea**

```
confianza_RAG = reglas y Claude coinciden → media de ambas (+5 si el alias está registrado)
                discrepan                 → la menor − 15, y revisión obligatoria
score_línea   = 0.3 × confianza_extracción + 0.7 × confianza_RAG
```

Confianza de las reglas según cómo se resolvió el código de referencia:

| Caso | Confianza |
|---|---|
| Alias registrado con un único CC (`alias_unique`) | 95 |
| Código coincide con un CC_CODE pero no es alias registrado (`cc_code_direct`) | 75 |
| Alias registrado que apunta a varios CC, como `GEN` (`alias_ambiguous`) | 65 |
| Concepto que no es campaña (ajuste, abono, servicio) | 55 |
| Código desconocido | 30 |
| Nomenclatura no estándar | 20 |

Cada segmento inválido (país, modalidad o canal) resta 10.

**Semáforo** (umbrales configurables en `.env`):

| Estado | Condición | En Coda |
|---|---|---|
| 🟢 green | score ≥ 85, alias registrado y nadie pide revisión | `Resolution = Processed`, `Review Required = false` |
| 🟡 yellow | el resto: propuesta que debe validar Finanzas | `Resolution = Warning`, `Review Required = true` |
| 🔴 red | score < 60 o sin CC asignable | `Resolution = Error`, `Review Required = true` |

Solo es verde lo que el manual permite imputar sin supervisión. Las excepciones del manual
(nomenclatura no estándar, conceptos que no son campaña, códigos no registrados) nunca son
verdes aunque Claude esté seguro: se proponen, no se imponen.

**Por factura**

```
score_factura = 0.4 × score_extracción + 0.6 × media de líneas ponderada por |coste|
```

`score_extracción` es la confianza media de los campos menos 15 por cada comprobación
fallida (emisor ≠ Google Ireland Limited, suma de líneas ≠ neto, neto + tasa ≠ total,
moneda incoherente).

Estado de la factura: `Processed` si todo es verde y todas las comprobaciones pasan;
`Warning` si hay líneas a revisar o falla una comprobación no crítica, como el emisor (el
manual manda a supervisión); `Error` si no cuadra la suma de líneas o no hay número de
factura. En ese caso la factura no se mueve y queda en Inbox.

**Controles de integridad (lo que no se ve mirando una línea sola)**

- La suma de las líneas es igual al neto, neto + tasa es igual al total, y la tasa es
  exactamente el porcentaje que declara la propia factura (el 3 %).
- El emisor es Google Ireland Limited; si no lo es, la factura pasa a supervisión, como dice
  el manual.
- **Duplicados entre facturas.** Un ajuste, abono o servicio con el mismo concepto e importe
  en otra factura, del mismo lote o ya registrada en Coda, va a revisión como posible
  duplicado. En el lote del piloto, el *«Abono por servicios publicitarios externos -
  Periodo Abril» de −450 €* aparece en la 5510649503 y en la 5510649504: se descontaría dos
  veces. Las campañas no se vigilan así, porque repetirse entre facturas es normal.
- **Líneas idénticas dentro de la misma factura** (mismo concepto e importe): se avisa.
- **Facturas ya procesadas en otro batch:** se reprocesan con upsert y queda el aviso en el
  Job Log.

**Cómo se hace la revisión humana.** En Coda, el revisor filtra *Invoice Detail* por
`Review Required`. Cada línea trae el CC propuesto y, en el informe PDF y el JSON de
auditoría, el motivo concreto en castellano. El revisor ajusta `Cost Center Code`, rellena
`Reviewed By` y cambia `Resolution`. Si la solución es añadir un alias al repositorio de
equivalencias, basta con añadirlo en la hoja: la siguiente ejecución lo aplicará sola.

**Job Log**: inicio y fin, facturas procesadas, líneas por color, estado (`Completed`,
`Revision Needed` o `Errored`), enlace al informe en Drive, y errores y advertencias.

## Suposiciones y limitaciones

- **Carpetas en un Drive propio.** Las carpetas del piloto son de solo lectura para el
  candidato, así que `setup_drive.py` replica la estructura (`Inbox`, `Processed`,
  `Reports`) en una unidad propia y sube las mismas facturas dummy desde su enlace público.
  El código es el mismo apuntando a cualquier carpeta: basta con cambiar los IDs en `.env`
  y conceder edición a la cuenta.
- **"Facturas nuevas"** = PDFs presentes en Inbox; como se mueven al procesarlas, Inbox
  actúa de cola. `--watch` usa sondeo (polling); en producción encajaría un *push
  notification* de Drive o un disparador programado (cron, n8n o Cloud Scheduler).
- **Permiso `drive.file` y facturas subidas a mano.** Con este permiso mínimo el agente solo
  ve los archivos que él mismo ha creado (las facturas que sube `setup_drive.py`). Un PDF que
  una persona arrastre a Inbox desde la web **no lo ve**. Para vigilar una bandeja real hace
  falta el permiso `drive` completo; lo recomendable entonces es una cuenta de Google
  dedicada al robot, que solo contenga sus carpetas, para que ese permiso amplio no alcance
  a nada más. Es un cambio de una línea (`SCOPES` en `agent/google_services.py`) y volver a
  autorizar.
- **Ejecución:** la PoC se lanza a mano o con `--watch` mientras el equipo está encendido. Para
  que corra sola bastaría un disparador programado (por ejemplo, un *workflow* de GitHub
  Actions cada 15 minutos con los secretos en GitHub). En ese caso la app OAuth debe pasar de
  "Prueba" a "Producción", porque en modo prueba Google caduca el acceso cada 7 días.
- **Solo Google Ads.** Un PDF que no es de Google Ads se deja en Inbox con una advertencia en
  el Job Log. Si el emisor no es Google Ireland Limited, la factura se procesa pero pasa a
  supervisión, como pide el manual.
- **País de las líneas que no son campaña**: se infiere de la sociedad facturada (ES) y se
  marca para validar.
- **Destinatario del correo**: una dirección "ficticia" configurable (`NOTIFY_TO`); en la
  demo es un alias `+finanzas` del propio buzón para poder enseñarlo.
- Los umbrales 85/60 y los pesos del score son una propuesta razonada para la PoC; con
  histórico de revisiones se calibrarían midiendo cuántas líneas verdes corrige Finanzas.
