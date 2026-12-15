# memory-search: setup and notes

Keyword and (optionally) semantic search over the agent's memory files.
Works out of the box with FTS5 keyword search; add an embedding provider
for semantic search.

## How it works

- `index` crawls the configured paths, splits markdown into chunks by
  heading structure (oversized chunks split at paragraph boundaries), and
  stores them in SQLite FTS5 at `skills-data/memory-search/index.sqlite`.
  Files are SHA-256 hashed and only re-indexed on content change; entries
  for deleted files are pruned.
- `search` runs one of three modes: FTS (BM25 keyword, always available),
  vector (cosine similarity over embeddings), or hybrid (both, merged via
  Reciprocal Rank Fusion). Hybrid is the default when embeddings exist.
- FTS combines whitespace-separated terms with OR and searches each cleaned
  term literally, including words such as `AND`, `OR` and `NOT`. A compound
  such as `alpha-beta` matches adjacent `alpha beta` words in that
  order, including the hyphenated form; neither word alone is sufficient.
  The tokenizer treats hyphens and underscores as word separators. Other
  query punctuation is stripped, so quotes and parentheses do not enable
  phrase or grouping syntax. Punctuation-only terms are ignored.
- Scores are recency-weighted: each chunk carries a date (a YYYY-MM-DD in
  the filename for daily logs, otherwise the file's mtime) and its score
  is halved for every `recency_half_life_days` of age. This keeps stale
  notes from outranking the current state of things. A chunk with no date
  is unweighted until re-indexed.

## Configuration

`skills-data/memory-search/config.json`, created automatically from the
template in the skill directory the first time the index is built (the
first search builds it):

```json
{
  "index_paths": ["memory/"],
  "max_chunk_chars": 1600,
  "recency_half_life_days": 270,
  "top_k": 10,
  "max_snippet_chars": 700
}
```

- `index_paths`: directories (crawled recursively for .md files) and
  individual files. The default includes `memory/issues.md`.
  `MEMORY.md` at workspace root is always included.
- `recency_half_life_days`: age in days at which a result's score is
  halved. 0 disables recency weighting entirely.
- `top_k`: number of results a search returns. `--top-k` overrides it
  for one search.
- `max_snippet_chars`: how many characters of each result are shown.
  Longer text is cut and ended with "...".

## Embedding setup

Set embeddings up by hand in `state/memory-search.json`, outside the
agent's file tools. Paths below are relative to your data root
(`$FAFF_HOME` on the host, default `~/.faffmonkey`). Run compose commands
from the checkout.

**Indexed memory and search queries are sent to the configured endpoint.**
Use a local endpoint unless you deliberately choose to send that memory
to a remote provider. Nothing refuses plain HTTP to a remote host.

1. For local Ollama, follow the host steps in
   [Local Ollama](../../../../docs/configuration.md#local-ollama), then
   pull an embedding model, using your Docker bridge address:

   ```bash
   OLLAMA_HOST=172.17.0.1:11434 ollama pull nomic-embed-text
   ```

2. If the server needs a key, add it to `state/.env`, for example
   `EMBEDDING_API_KEY=your-key`, then run `docker compose up -d`.
   The container reads `state/.env` only when created; `restart` does
   not reload it.

3. Write `state/memory-search.json` with top-level fields:

   | Field | Value |
   |---|---|
   | `endpoint` | Full embedding URL, including the API path |
   | `model` | Embedding model |
   | `format` | `ollama` or `openai` |
   | `api_key_env` | Environment variable holding a Bearer key; omit for a keyless server. Named but unset or empty, no embedding call is made |

   Local Ollama:

   ```json
   {
     "endpoint": "http://host.docker.internal:11434/api/embed",
     "model": "nomic-embed-text",
     "format": "ollama"
   }
   ```

   OpenAI-compatible server, replacing the endpoint and model with yours:

   ```json
   {
     "endpoint": "https://api.example.com/v1/embeddings",
     "model": "your-embedding-model",
     "format": "openai",
     "api_key_env": "EMBEDDING_API_KEY"
   }
   ```

4. Test the settings and connection:

   ```bash
   docker compose exec faffmonkey python3 /app/workspace/skills/memory-search/scripts/index.py --test-embedding
   ```

   Missing or invalid settings, or a failed call, print a reason and
   exit nonzero.

5. Optionally fill vectors for existing memory:

   ```bash
   docker compose exec -e WORKSPACE=/app/workspace -e SKILL_DATA=/app/workspace/skills-data/memory-search faffmonkey python3 /app/workspace/skills/memory-search/scripts/index.py --embed-all
   ```

   Searches also fill missing vectors over time.

To turn embeddings off, delete `state/memory-search.json`. Missing,
unreadable or non-object JSON settings disable embedding calls;
keyword search remains available.

## Maintenance

- The index is self-maintaining: every search refreshes it first.
  Refreshes are incremental and hash-based, so unchanged files
  cost one hash each. No cron job and no manual index step are needed.
- With embeddings configured in `state/memory-search.json`, each refresh also
  embeds every chunk without a vector, including chunks from unchanged
  files. It stops at the first failed embedding call or after 60 seconds
  of embedding; later refreshes continue with the remaining chunks.
  The time budget leaves time for the query within the skill's
  300-second limit.
- Every completed vector is committed before the next network call.
  Other index writers can run during embedding calls, and an interrupted
  fill keeps the vectors already made. `index --embed-all` fills missing
  vectors without the refresh's total time budget; a direct
  process is needed for fills longer than the skill's 300-second limit.
- The index records the embedding model. Changing `model` in `state/memory-search.json`
  deletes all vectors before re-embedding with the new model, within
  the same per-refresh budget. Changed and deleted files lose their vectors with their
  chunks; each refresh also removes any leftover vectors without chunks.
- A search whose refresh
  failed to embed reports that failure without calling the server again.
  If the refresh did not fail but left no vectors, search skips query
  embedding without an availability message. Otherwise, a failed query
  embedding reports its own reason. Failure messages say semantic search
  is unavailable and results are keyword results only. With `--json`,
  the message goes to stderr to preserve structured results. `--mode fts`
  uses keywords without attempting query embedding.
- The index is disposable: `index --clear` (or delete the sqlite file)
  and the next search rebuilds it.
