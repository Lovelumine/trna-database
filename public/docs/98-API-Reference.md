### ENSURE API Reference (Quick)

Base URL: same origin as the web app. Unless noted, all endpoints are JSON.

#### Health
- `GET /health` → `OK`

#### Chat (AI Yingying)
- `GET /chat/api/application/profile` → `{ data: { id: "ensure-chat", active_provider: "<provider>", active_model: "<model>" } }`
- `GET /chat/api/models` → current provider, active model, and available model options
- `GET /chat/api/open?application_id=...` → `{ data: "<chat_id>" }`
- `POST /chat/api/title` → `{ title: "..." }`
- `POST /chat/api/chat_message/<chat_id>` → SSE stream

Example:
```json
{
  "message": "What is a natural sup-tRNA?",
  "model": "<an available model from /chat/api/models>",
  "stream": true,
  "deep_review": true,
  "thinking_enabled": true
}
```

`deep_review=false` is the **Fast answer** path: one retrieval pass, no
retrieval judge, and no final critic. `deep_review=true` is **Deep research**:
multi-round retrieval plus evidence and final-answer review. MiMo receives only
its official `thinking.type` switch; the UI does not send `high`/`max` effort
levels.

The final SSE `evidence` event keeps the human-readable `content` field and
adds a structured `sources` array. Each source has a stable `source_id` (`S1`,
`S2`, ...), source type, table/record identifiers where available, ENSURE ID,
PMID, DOI, URL, and excerpt. Assistant answers cite those records inline as
`[S1]`; clients can use the matching source URL for exact table, ENSURE,
PubMed, or DOI navigation.

#### AI Retrieval Architecture

The ENSURE AI backend uses a retrieval-augmented answer workflow rather than a
single free-form model prompt:

1. The question router classifies the request as clarification, conversation
   history transformation, direct answer, or knowledge retrieval.
2. The retrieval stage runs deterministic tools and evidence channels for
   exact counts, stable ENSURE IDs, structured SQL table filters, MySQL
   full-text search, paper metadata, public documentation, and species data.
3. Hybrid semantic retrieval supplements those channels. Public docs and
   curated table rows are embedded with a 768-dimensional Chinese-English
   model, then combined with lexical overlap and reciprocal-rank fusion.
4. A tool planner emits only allowlisted tool parameters. Server-side
   contracts validate every call before execution, and a tool budget prevents
   loops or arbitrary SQL.
5. An evidence gate and retrieval judge decide whether the accumulated
   evidence is sufficient. At most one safe follow-up retrieval plan is
   allowed; deep research mode can additionally run a final-answer critic.
6. The final synthesis must use the retrieved evidence, preserve valid
   `[S#]` citations, pass identifier and internal-markup checks, and stream the
   answer plus structured evidence to the browser.

When semantic retrieval is unavailable, the API returns an explicit
`retrieval_status` and continues with the deterministic SQL, full-text,
document, and metadata channels instead of pretending that no evidence exists.

#### Tables & Data
- `GET /table_info?table=Engineered_sup_tRNA`
- `POST /table_rows`
- `POST /table_stats`

`POST /table_rows` example:
```json
{
  "table": "coding_variation_cancer",
  "page": 1,
  "page_size": 10,
  "search_text": "TP53",
  "search_column": "GENE_NAME",
  "sort_by": "GENE_NAME",
  "sort_order": "asc",
  "case_insensitive": true
}
```

`POST /table_stats` example:
```json
{
  "table": "coding_variation_cancer",
  "stats": ["allele_heatmap", "disease_wordcloud"],
  "search_text": "TP53"
}
```

#### Sequence Alignment Search
- `POST /search`

Example (MySQL tables):
```json
{
  "query_seq": "ACGU...",
  "tables": ["Engineered_sup_tRNA"],
  "number": 5,
  "match": 2.0,
  "mismatch": -0.5,
  "gap_open": -2.0,
  "gap_extend": -1.0
}
```

Example (CSV URLs / local files):
```json
{
  "query_seq": "ACGU...",
  "csv_paths": ["https://.../file.csv"],
  "number": 5,
  "match": 2.0,
  "mismatch": -0.5,
  "gap_open": -2.0,
  "gap_extend": -1.0,
  "pmids": ["12345678"],
  "ensure_ids": ["ENSURE_0001"]
}
```

#### Download & Export
- `GET /download_table?table=...&format=csv|tsv&force=0&direct=0&async=0`
- `GET /download_table_status?table=...&format=csv|tsv`
- `GET /download_bundle_status?format=csv|tsv`
- `POST /export_warm` → `{ tables, formats }`

#### Fulltext Index
- `POST /table_fulltext_rebuild`

Example:
```json
{ "table": "coding_variation_cancer", "index_name": "ft_all", "columns": ["GENE_NAME", "ENSEMBL_ID"] }
```

#### External Literature (PubMed)
The AI assistant can call PubMed E-utilities when enabled (server-side tool, not a public HTTP endpoint).
Key parameters: `query`, `retmax`, `sort`, `mindate`, `maxdate`, or `pmids`.
When needed, it can also fetch abstracts via PubMed EFetch for specific PMIDs.
