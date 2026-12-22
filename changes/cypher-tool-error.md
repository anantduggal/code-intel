Fixed

- The `cypher` tool answered "No active transaction for ROLLBACK" to some failed queries, such as one with a misspelled
  property. It now shows what the database says about the query.
