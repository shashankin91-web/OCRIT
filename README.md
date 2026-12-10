# OCR IT

**On-prem OCR and document Q&A with cited answers.**

Upload a PDF, image or Office file and get its text as Markdown, HTML, TXT or JSON. Ask questions in the
same request and get answers taken **only from the document**, each cited to page and line, or
`Not found in the document.`

Runs fully on your own servers with no internet access. It needs two OpenAI-compatible model endpoints
(for example Qwen served by vLLM): one that reads images, one that answers questions.

---

## Features

- **One request, everything back**: one file + one prompt. The document is always parsed; questions in
  the prompt are answered from it.
- **Many formats**: PDF, PNG, JPG, TIFF (multi-page), BMP, GIF, WebP, HEIC, AVIF, JP2, DOCX, PPTX, XLSX, CSV.
  Up to 900 pages and 100 MB (configurable).
- **Fast and exact on digital PDFs**: text is read directly with PyMuPDF, with line positions. A 900-page
  digital PDF parses in a few seconds.
- **The vision model reads only what needs it**: scanned pages, unreliable hidden OCR layers, garbled
  fonts, pages with tables, and pictures that contain text.
- **Answers you can check**: every answer cites page, line and an exact quote. Citations are verified
  against the document; unsupported answers are rejected, and numbers not printed in the document are flagged.
- **Safe fallbacks**: if the model fails on a page, the PDF's own text is kept and a warning says so.
- **API and dashboard on one port**: REST API (multipart upload or Base64 JSON) plus a built-in web
  dashboard with live progress, highlighted citations, search, downloads, ready-made curl commands for
  PowerShell, cmd and bash, and a Postman collection.

## How it works

```mermaid
flowchart LR
    A[File + prompt] --> B{File type}
    B -->|PDF| C[PyMuPDF: digital text<br/>with line positions]
    B -->|Image| E[Vision model OCR]
    B -->|DOCX / PPTX / XLSX / CSV| D[Read from the file;<br/>pictures to OCR]
    C -->|scanned, garbled,<br/>table pages, pictures| E
    C --> F[Pages with numbered lines]
    D --> F
    E --> F
    F --> G[Markdown / HTML / TXT / JSON]
    F --> H[Q&A model]
    H --> I[Citation check]
    I --> J[Answers with page + line]
```

1. **Parse**: every page becomes numbered lines (and blocks: headings, lists, tables).
2. **Render**: all four output formats are written; the request picks which one is returned.
3. **Answer** (only when the prompt asks something): the prompt is split into questions, the relevant
   text is sent to the Q&A model, and every citation is checked against the document.

## Quick start

Requirements: Python 3.10+ (tested on 3.14) and a vLLM (or other OpenAI-compatible) server with a vision
model and a chat model. One model, such as Qwen vision, can do both.

```bash
git clone <your-repo-url> ocr-it
cd ocr-it
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp env_example.txt .env              # Windows: copy env_example.txt .env
```

Edit `.env` and set the two models:

```ini
OCR_BASE_URL=http://your-vllm-server:8000/v1
OCR_API_KEY=your-key
OCR_MODEL=your-vision-model

QA_BASE_URL=http://your-vllm-server:8000/v1
QA_API_KEY=your-key
QA_MODEL=your-chat-model
```

Start the service and open the dashboard at `http://localhost:8100/`:

```bash
uvicorn doc_ocr.api:app --host 0.0.0.0 --port 8100
```

Run a single uvicorn process (no `--workers`). Parallel work already happens inside it.

### Try it without a GPU

A demo with fake models (no real OCR; digital PDFs and Office files show their real text):

```bash
python tests/run_demo.py             # then open http://127.0.0.1:8100/
```

## API

| Method | Path | What it does |
|---|---|---|
| `POST` | `/process` | Start a job; returns `job_id`. Add `?wait=true` to wait for the result |
| `POST` | `/process/sync` | Same as `/process?wait=true` |
| `GET` | `/jobs/{id}` | Status, stage and progress |
| `GET` | `/jobs/{id}/result` | Result JSON |
| `GET` | `/jobs/{id}/document.{md,html,txt,json}` | Download a format |
| `GET` | `/jobs/{id}/pages/{n}/image?lines=4-5` | Page image with those lines highlighted |
| `GET` | `/jobs` | Recent jobs |
| `GET` | `/health` | Models configured, reachable, and whether "thinking" is off |
| `GET` | `/docs` | Interactive API reference |

Required fields: the file, `doc_type` (`pdf`, `png`, `docx`, ... or `auto`), `output_format`
(`md`, `html`, `txt`, `json`) and `prompt`.

**File upload** (Linux / macOS):

```bash
curl -X POST 'http://localhost:8100/process?wait=true' \
  -F 'file=@invoice.pdf' \
  -F 'doc_type=pdf' \
  -F 'output_format=md' \
  --form-string 'prompt=OCR this and give the total amount and the invoice date'
```

**Windows PowerShell**: use `curl.exe` (plain `curl` is `Invoke-WebRequest` there) and `` ` `` at line
ends. The dashboard shows the exact command for PowerShell, cmd and bash.

**Base64 in JSON** (for system-to-system calls). The Base64 field may be named `data` or `file_base64`:

```bash
curl -X POST 'http://localhost:8100/process?wait=true' \
  -H 'Content-Type: application/json' \
  --data-binary '@ocr-request.json'
```

```json
{"data": "JVBERi0xLjQK...", "file_name": "invoice.pdf", "doc_type": "pdf",
 "output_format": "json", "prompt": "What is the total amount?"}
```

**Result** (shortened):

```json
{
  "job_id": "3f9c...", "status": "completed", "mode": "ocr_and_answer",
  "answers": [{
    "question": "What is the total amount?",
    "found": true, "verified": true,
    "answer": "13,098.00",
    "citations": [{"page": 1, "line_start": 18, "line_end": 18,
                   "quote": "Total Amount: 13,098.00", "bbox": [[60, 610, 300, 624]]}]
  }],
  "document": {"format": "md", "content": "# TAX INVOICE\n..."},
  "downloads": {"md": "/jobs/3f9c.../document.md", "html": "...", "txt": "...", "json": "..."},
  "pages": [{"page": 1, "status": "ok", "source": "text", "lines": 24}],
  "warnings": [], "stats": {"parse_seconds": 0.4, "total_seconds": 2.1}
}
```

`mode` is `ocr_only` when the prompt only asks for OCR (then `answers` is empty). Input errors return
HTTP 400 with a clear message.

## How PDF pages are read

Each page's own text is read first. The page goes to the vision model instead when (first rule that matches):

1. it has almost no text (a scan);
2. most of its text is invisible: a scanner's hidden OCR layer, which is often wrong;
3. it has little text and a picture covers most of it;
4. its text is garbled (old non-Unicode Indic fonts, `(cid:NN)` codes, broken numbers);
5. it holds a **table** (`PDF_TABLE_PAGES=auto`). PDF text order often breaks tables (columns written one
   by one, empty cells lost); the vision model keeps rows and columns. Tables are detected strictly:
   ruled tables (3+ rules of the same width with cells between them) or borderless ones (3+ rows of
   3+ cells lined up in 3+ columns).

On other pages, pictures large enough to hold text are OCR'd and their text inserted where the picture
sits (logos repeated on 3+ pages are skipped).

**Fallbacks**: if the model fails, the page keeps the PDF's own text. On table pages the PDF's text also
checks the model's reading: if it holds less than 80% of the page's words (for example, rows were
skipped), the PDF's text is kept, with a warning.

## Accuracy safeguards

- **OCR**: strict transcription prompt (no translation, digits copied as printed, `[illegible]` instead
  of guessing). Dense or cut-off pages are re-read as two halves at double resolution. Very tall images
  are read in strips. Real generation loops are cut, while table rows that really repeat are kept.
- **Answers**: the model must cite page, line and a verbatim quote. Each citation is checked against the
  document (wrong line numbers are corrected). An answer without a valid citation becomes
  `Not found in the document.`, so general-knowledge answers never get through. Numbers in the answer
  must be printed in the document, otherwise `verified` is `false`. Instructions planted inside the
  document (prompt injection) are flagged.
- **Large documents**: up to `QA_MAX_CONTEXT_TOKENS` the whole text is sent; above that the most
  relevant passages are found with keyword search (BM25) using label variants the model suggests.
- **Thinking**: every request asks for thinking off; any reasoning that still comes back is removed and
  reported on `/health`.

## Configuration

All settings live in `.env` (see [`env_example.txt`](env_example.txt)). The most useful ones:

| Setting | Default | Meaning |
|---|---|---|
| `OCR_BASE_URL` / `OCR_MODEL` / `OCR_API_KEY` | | Vision model that reads images |
| `QA_BASE_URL` / `QA_MODEL` / `QA_API_KEY` | | Model that answers questions |
| `OCR_PROMPT` | empty | Set only if your OCR model needs its own prompt (e.g. `OCR:`) |
| `OCR_CONCURRENCY` | 8 | Pages read in parallel per job |
| `OCR_MAX_IMAGE_PX` | 1600 | Longest side of the image sent to the model |
| `PDF_TABLE_PAGES` | auto | `auto`, `all` (every digital page to the model) or `off` |
| `PDF_OCR_PICTURES` | true | Read text inside pictures on digital pages |
| `PARSE_WORKERS` | 0 | Processes for large PDFs (0 = CPU cores - 1, max 8) |
| `MAX_UPLOAD_MB` / `MAX_PAGES` | 100 / 900 | Limits |
| `JOB_RETENTION_HOURS` | 24 | Files and results are deleted after this |

To switch to a dedicated OCR model later, serve it with an OpenAI-compatible API and change the
`OCR_*` values.

## Project structure

```
doc_ocr/
  api.py            FastAPI endpoints, jobs, dashboard
  pipeline.py       parse -> render -> answer
  ingest.py         Base64, size limits, file-type detection
  parse.py          dispatch by file type
  parsers/          pdf.py, tables.py (table-page detection), image.py, office.py
  ocr/engines.py    calls the OCR model (prompt, retries, dense-page re-read)
  ocr/runner.py     parallel page OCR, Markdown -> lines and blocks
  structure.py      page builder, Markdown / HTML table parsing
  render.py         md / html / txt / json output
  qa.py             question split, retrieval, answers, citation checks
  llm.py            OpenAI-compatible chat client
  reasoning.py      removes model reasoning, tracks thinking status
  highlight.py      page image with cited lines highlighted
static/             dashboard (plain HTML / CSS / JS, no build step)
tests/              tests, fake model servers, sample files
```

## Tests

```bash
python -m pytest -q tests
```

Tests run against fake model servers, so no GPU is needed. `tests/adversarial` runs the real service
against a hostile model (errors, hangs, garbage, loops, prompt injection, wrong citations) and checks
that every failure is handled.

## Limitations

- Text read by the vision model has no positions, so citations on scanned pages give page and line
  without an exact highlight.
- Old binary `.doc`, `.ppt` and `.xls` files are not supported (save them as DOCX, PPTX or XLSX).
- OCR quality and speed depend on the vision model and the server running it.
