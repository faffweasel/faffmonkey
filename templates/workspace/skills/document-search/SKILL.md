---
name: document-search
description: Keyword search and reading whole documents from documents/ or shared/, uploads in shared/inbox/ included (md, txt, csv, xlsx, pdf). Reads PDFs and spreadsheets a part at a time. Use when the user asks to find, read, summarise or go through a document or part of one.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: index, search, read
---

## When to use

- The user asks a question their documents might answer ("what did the Q3 report say about churn", "find the invoice amount in that spreadsheet")
- The user asks to read, summarise or go through a whole document, or part of one. Use `read` with the document's workspace path; do not use `file_read` for a PDF or xlsx.
- The user tells you they added or updated files in `documents/` or `shared/`, including uploads in `shared/inbox/`
- You need a source passage before summarising or quoting a document

Do not use for memory recall (memory-search) or for files outside `workspace/documents/` and `workspace/shared/`.

## Actions

**index**, scans `documents/` and `shared/`, subfolders included, indexes new and changed files, prunes deleted ones. Cheap when nothing changed; `search` updates the index itself, so `index` need not be run first. It lists files not read in full and PDFs with pages that gave no text, the first 50 of each by path, then `and N more` if any remain.

```
index
```

**search**, updates the index, then runs a keyword search, best matches first:

```
search churn rate Q3
search invoice --limit 5
```

`--limit` defaults to 8 and stops at 25.

Terms are matched as keywords (implicit AND), not as a natural-language question: search for "churn rate", not "what was our churn rate". Results show the source file's path from the workspace root, a location hint (page, sheet and rows, or part), and a snippet:

```
[documents/reports/q3-review.md (part 2)]
  Churn rate fell to 2.1% after the pricing change ...
```

**read**, updates the index, then prints whole passages from a document in order,
for every supported format. Start at the beginning or at a result's location:

```
read documents/report.pdf
read documents/report.pdf --from "page 4"
```

Follow the printed `Next: read ...` command to continue until `End of <path>.`.
Read also prints that file's incomplete-read and pages-with-no-text notices.

## Interpreting results

- Quote and cite the source file when answering from a result.
- If a snippet is cut off, use `read` with the result's path and `--from` its location for full context before answering in detail. Omit `--from` when no location is shown, and follow `Next:` commands as needed.
- When `search` prints `N file(s) could not be read in full; run index to list them.`, run `index` and tell the user which files and why.
- No matches: say so, and suggest the user check the document is in `documents/` or `shared/` and in a supported format. If a PDF returns nothing, run `index`; if it lists that PDF with pages that gave no text, tell the user those pages are likely scanned images whose text cannot be searched.
