# Museum Guide Prompt API

Prompts for museum hand-held guide devices, with per-firmware variable
capabilities. Firmware rolls out in batches, so old and new devices may send
different variables for the same prompt; this service stores the catalogue in
SQLite and only ever hands a device a sentence it can fully fill.

## Run

```bash
docker compose up --build      # http://localhost:8000/docs
```

The SQLite database lives in the `prompt-data` volume at `/data/prompts.db`.
Locally without Docker:

```bash
pip install -r requirements.txt
DATABASE_PATH=./data/prompts.db uvicorn app.main:app --port 8000
python -m pytest -q
BASE=http://127.0.0.1:8000 bash scripts/demo.sh   # against a fresh DB
```

## Model

- **Template** — a sentence for a `prompt_no` in `zh` or `en`, written with
  `{变量名}` placeholders. `{{` and `}}` are literal braces. Lifecycle:
  `draft → published → withdrawn`, and `withdrawn → published` again.
- **Firmware** — a batch of devices. Enabling it records, for each prompt
  number it will play, the **language** and the **variable names** its build
  sends. Firmware starts disabled.
- **Playback** — `POST /api/firmwares/{firmware_id}/prompts/{prompt_no}/play`
  with `{"variables": {...}}` returns the filled sentence.

## Selection rules

Only **published** templates are considered, and only those whose variables are
all declared by the firmware. Then:

1. Use the requested language.
2. For English, fall back to Chinese if no English template qualifies.
   (Chinese never falls back to English.)
3. Among the chosen language, prefer the template using the **most distinct
   variables**.
4. Break ties with the **most recently published** template.

## Supply invariant

> Every prompt configured on an **enabled** firmware always has a playable
> template.

- **Enable** replaces the firmware's configuration and enables it in one
  transaction. If any listed prompt is unplayable, the whole request is refused
  with `409 prompt_missing`, listing `{firmware_id, prompt_no, lang}` for every
  lost prompt. Nothing is written: a disabled firmware stays disabled, and an
  already-enabled firmware keeps its old configuration.
- **Withdraw** first applies the status change in the same transaction, then
  re-checks only the enabled firmwares configured with the **same prompt
  number**. If any would lose its last playable template, the transaction rolls
  back and the response lists the affected firmware/prompt pairs.
- **Edit** (`PATCH`) of a published template is checked the same way; editing a
  draft or withdrawn template is always allowed. Publishing only adds supply.
- **Playback** uses a read snapshot, so it never sees a half-applied change, and
  an enable/withdraw that is refused leaves the old supply serving new
  requests. Writers serialise on `BEGIN IMMEDIATE`; readers run in WAL mode
  without blocking.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/templates` | Create a draft template |
| `GET` | `/api/templates?prompt_no=&lang=&status=` | List templates |
| `GET` | `/api/templates/{id}` | Get one |
| `PATCH` | `/api/templates/{id}` | Edit content |
| `POST` | `/api/templates/{id}/publish` | Publish |
| `POST` | `/api/templates/{id}/withdraw` | Withdraw (guarded) |
| `POST` | `/api/firmwares` | Register firmware |
| `GET` | `/api/firmwares?enabled=` | List firmwares and configs |
| `GET` | `/api/firmwares/{id}` | Get one |
| `PUT` | `/api/firmwares/{id}/enable` | Configure + enable (guarded) |
| `POST` | `/api/firmwares/{id}/disable` | Take out of service |
| `GET` | `/api/firmwares/{id}/missing` | Audit unplayable prompts |
| `POST` | `/api/firmwares/{id}/prompts/{prompt_no}/play` | Render a sentence |
| `POST` | `/api/packs` | Build an offline pack from one snapshot |
| `POST` | `/api/packs/play` | Render from a submitted pack alone |
| `GET` | `/api/health` | Liveness |

Errors are `{"code", "message", ...}`; supply conflicts carry a `missing`
array. Playback responses include `used_lang`, `fallback`, `template_id`, and
the rendered `text`; a fallback also sets `X-Prompt-Fallback: en->zh`.

## Offline packs

An offline pack is a self-contained JSON document for devices with no network.

`POST /api/packs` takes a `byte_limit` and **1–8 must-play items**. Each item
names one **in-use (enabled)** firmware, a prompt number, and **1–4 approved
template ids**; the same firmware + prompt number appears at most once. The
whole pack is resolved in a single read snapshot of the committed catalogue.

Selection, per item, from its approved ids only:

1. The template must be **published**, belong to that prompt number, and need
   only variables the firmware declares.
2. An English-preferred item (the language configured on its firmware) may
   use an English or Chinese template. A Chinese-preferred item uses only
   Chinese.
3. Among the combinations that fit `byte_limit`, keep the **most items on the
   firmware's preferred language**; break a tie with the **fewest bytes**.

Bytes are counted over **distinct sentence bodies** in UTF-8: identical
`content` is stored and counted once, while each item keeps its own language
and variable declaration. The response carries `byte_size`, `item_count`,
`preferred_count`, the chosen `items`, deduplicated `contents`, and a
`warnings` block: `fallbacks` lists items served in Chinese where English was
preferred, and `skipped` lists approved ids that were rejected while another
approved id still filled the item.

Nothing is written to the catalogue. If an item has no usable template the
response is `409 pack_missing_sentences` listing each affected item with the
reason for every rejected id; if even the cheapest combination exceeds the
limit it is `409 pack_too_large` with `required_bytes`. Neither returns a pack.

`POST /api/packs/play` takes the pack JSON, a firmware id, a prompt number and
variable values, and renders **only from the pack document** — the catalogue is
never consulted. It reports the actual `used_lang` (and `fallback`). A later
edit, withdrawal or firmware reconfiguration therefore cannot change an
existing pack.


## Demo script

`scripts/demo.sh` walks through: `/docs`, English playback, English→Chinese
fallback when the English template needs a variable the firmware lacks, a
refused enable listing two missing prompts, a refused withdraw listing the
affected firmware, a replacement template making the withdraw possible, and a
refused withdrawal of the last template. It then builds a pack where two items
fit only because they share one sentence body, and replays it after the source
templates have been edited and withdrawn.
