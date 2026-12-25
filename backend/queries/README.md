# Cypher queries

Every query the product depends on lives here, one file per query. [docs/queries.md](../../docs/queries.md) lists them all, generated from the header lines by `scripts/query_table.py`.

Rules (FalkorDB 6.0.1 dialect; checked by `backend/tests/test_query_lint.py`):
- First line: `// <file>.cypher — <one-line purpose>`.
- One statement per file, parameterized with `$params`. Never format values into Cypher strings. The exception is `00_schema.cypher`: DDL, one statement per line, run line by line.
- Read queries carry a `LIMIT` (`$k` or a constant). Writes use `UNWIND $rows AS r MERGE …` with a fixed label set per node type.
- No node equality, label alternation, `=~`, temporal arithmetic or unbounded var-length paths.
- Each query is run by at least one test (`test_every_query_ran_in_this_suite` fails otherwise), and `GRAPH.EXPLAIN` should show index use.

`backend/tests/test_query_lint.py` checks the mechanical rules on every file here.
