# document-search: setup and notes

Keyword search over documents in `workspace/documents/` and `workspace/shared/`,
including uploads in `workspace/shared/inbox/`. FTS5 only,
no embeddings, no network, no dependencies.

## Use

1. Put files in `workspace/documents/` or `workspace/shared/` (subdirectories are fine).
2. Ask the agent about them, or tell it "index my documents".

Supported formats: `.md`, `.txt`, `.csv`, `.xlsx`, `.pdf`.

## How it works

- `index` walks `documents/` and `shared/`, extracts text, chunks it (~1500 chars), and
  stores it in SQLite FTS5 at `skills-data/document-search/index.sqlite`.
  Files are only re-read when their content changes; deleted files are pruned.
- `search` updates the index before running a keyword query (BM25 ranked);
  no `index` run is needed first. Results name files by their path from the
  workspace root, such as `documents/report.pdf` or `shared/inbox/report.pdf`.
  Query terms are quoted, so FTS5 syntax in queries has no effect.
- `read <path> [--from "<place>"]` updates the index, then reads stored text in
  document order for every supported format, including PDFs and spreadsheets.
  It prints whole passages, any notices for the file, and a `Next: read ...`
  command, `End of <path>.`, or for a file that gave no text
  `No text read from <path>.`. Use a search result's location with `--from`,
  such as `page 4` or `Budget rows 1-50`.

## Limits

- `max_file_mb` (default 20) and `max_text_mb` (default 2) in
  `workspace/skills-data/document-search/config.json` set the largest file read
  and the most text kept from one file. A PDF may unpack to at most 3.2 times
  `max_file_mb` (64 MB at the default). A raised text or unpacked limit applies
  to a file once it changes or the index is deleted.
- `read_chars` (default 20000) in the same config limits passage text per `read`
  call. At least one whole passage is returned, even when it exceeds that
  setting. Parts stop earlier to keep the complete output below 2,000 lines
  and 50 KB in UTF-8. Invalid limits fall back to their defaults.
- A file over `max_file_mb`, or one that could not be opened, is tried again
  each time the index updates. A file whose reading failed is not tried again
  until it changes or the index is deleted. `index` lists the first 50 files
  not read in full by path, with the reason, then `and N more` if any remain.
- PDFs are read page by page with a standard-library reader, and results name
  the page. An encrypted PDF, one whose page list cannot be found, and one
  over a reading limit (more than 100,000 objects, forms nested more than 16
  deep, more than 60 seconds) are listed by `index` as not read. `index` lists
  how many pages gave no text for the first 50 such PDFs by path, then
  `and N more` if any remain. Text in a font that carries no character
  map may come out garbled. If a PDF matters and doesn't index, convert it to text
  or markdown.
- XLSX cell values come from the shared-strings table and inline strings;
  formulas index as their last computed value.

## Maintenance

The index is disposable. Delete `skills-data/document-search/index.sqlite`
and re-run `index` to rebuild from scratch.
