# The intent layer (optional)

The structural graph says **what** the code does. The intent layer records **why**: commits, pull requests, code
comments, issue-tracker tickets and design documents, linked to the symbols they changed. It needs the `intent`
extra and a Pinecone index; without them every structural feature still works.

With [uv](https://docs.astral.sh/uv/getting-started/installation/). `--force` replaces the installation, so name every optional part that you
want in one command. For another installation, use the command that code-intel prints when you ask for this.

```bash
uv tool install --force --python 3.13 "code-intel[intent] @ git+https://github.com/anantduggal/code-intel"
export PINECONE_API_KEY=...
export LINEAR_API_KEY=... NOTION_TOKEN=...
code-intel build --repo . --enrich
```

`PINECONE_API_KEY` is for the vector store. Linear and Notion are optional sources: name the ones you have, or leave the line out.

| Source | What is captured |
|---|---|
| git commits | messages, mapped to the symbols each commit changed |
| pull requests (via the `gh` CLI) | descriptions and substantive review comments |
| code comments | `TODO` / `FIXME` / `HACK` / `NOTE` |
| Linear issues | titles, descriptions, comments; linked from PR attachments, PR bodies or branch names, then by search |
| Notion pages | design documents found from the linked issues |

Enrichment is incremental (`.code-intel/.enrichment_state.json`); `--full-enrichment` redoes it. The
`query_intent` and `link_doc` tools search and extend it.

LLM-written feature documents (`code-intel synthesize`, `synthesis` extra) build on the same context. For
documentation without an LLM, see [Generated docs](generated-docs.md).
