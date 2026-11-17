---
name: document-search
description: Keyword search across the user's documents in documents/ and shared/, uploads in shared/inbox/ included (md, txt, csv, xlsx, pdf). Use when the user asks about the content of their documents, reports, spreadsheets, or notes.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: index, search
---

## When to use

- The user asks a question their documents might answer ("what did the Q3 report say about churn", "find the invoice amount in that spreadsheet")
- The user tells you they added or updated files in `documents/` or `shared/`, including uploads in `shared/inbox/`
- You need a source passage before summarising or quoting a document

Do not use for memory recall (memory-search) or for files outside `workspace/documents/` and `workspace/shared/`.

## Actions

**index**, scans `documents/` and `shared/`, subfolders included, indexes new and changed files, prunes deleted ones. Cheap when nothing changed; `search` updates the index itself, so `index` need not be run first.

```
index
```

**search**, updates the index, then runs a keyword search, best matches first:

```
search churn rate Q3
search invoice --limit 5
```

Terms are matched as keywords (implicit AND), not as a natural-language question: search for "churn rate", not "what was our churn rate". Results show the source file's path from the workspace root, a location hint (page, sheet and rows, or part), and a snippet:

```
[documents/reports/q3-review.md (part 2)]
  Churn rate fell to 2.1% after the pricing change ...
```

## Interpreting results

- Quote and cite the source file when answering from a result.
- If a snippet is cut off, read the file at the path shown for full context before answering in detail.
- When `search` prints `N file(s) could not be read in full; run index to list them.`, run `index` and tell the user which files and why.
- No matches: say so, and suggest the user check the document is in `documents/` or `shared/` and in a supported format. If a PDF returns nothing, run `index`; if it lists that PDF with pages that gave no text, tell the user those pages are likely scanned images whose text cannot be searched.
