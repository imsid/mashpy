"""Any-word text search in Postgres, for the queries agents write.

Agents search the way people write ("coffee order preference"), so a row
matches when it has any word of the query. Rows with more of the query's
distinct words come first: ``ts_rank`` alone can put a row that repeats one
word above a row that has two. Words are compared by their ``english`` stem,
and stop words are dropped, so a query of only stop words matches nothing.

``MATCH_CTE`` parses the query once, as ``q``: ``q.words`` are its stems and
``q.query`` matches any of them. The query goes through ``to_tsvector``, so
punctuation and operators such as ``&`` and ``!`` are never syntax.
"""

from __future__ import annotations

# One parameter: the query's text. ``q.query`` is NULL when no word is left.
MATCH_CTE = r"""
    q AS (
        SELECT words,
               (
                   SELECT string_agg(
                       '''' || replace(replace(word, '\', '\\'), '''', '''''') || '''',
                       ' | '
                   )
                   FROM unnest(words) AS word
               )::tsquery AS query
        FROM (SELECT tsvector_to_array(to_tsvector('english', %s::text)) AS words) AS parsed
    )
"""


def tsv(expression: str) -> str:
    """The searchable words of a SQL text expression, as the indexes hold them."""
    return f"to_tsvector('english', {expression})"


def match_join(vector: str) -> str:
    """Joins ``q`` and the row's words, ``found.words``, to rank it by.

    ``OFFSET 0`` has Postgres parse the row's text once, not once per use.
    The WHERE clause still names the indexed expression, not ``found.words``.
    """
    return f"CROSS JOIN q CROSS JOIN LATERAL (SELECT {vector} AS words OFFSET 0) AS found"


# Rows with more of the query's distinct words first, then the better rank.
MATCH_ORDER = """
    (
        SELECT COUNT(*) FROM unnest(q.words) AS word
        WHERE word = ANY(tsvector_to_array(found.words))
    ) DESC,
    ts_rank(found.words, q.query) DESC
"""


__all__ = ["MATCH_CTE", "MATCH_ORDER", "match_join", "tsv"]
