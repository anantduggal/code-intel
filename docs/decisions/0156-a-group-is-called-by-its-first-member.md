# 0156. A community's id comes from its first member, and no search text names it

**Status:** Accepted. Refines [0042](0042-content-addressed-community-ids.md): its ids moved with every member that came or went.

## Context

[0042](0042-content-addressed-community-ids.md) took a community's id from a hash of all its members, so that one new community no longer renumbered the
others. One function more in a community still gave this community another id: every `MEMBER_OF` link to it was written again. The text that search keeps
for each symbol named the community, so every member's text was made again, too. The name moves as easily: where two communities share a folder, it is
the longest name of a member. In 24 commits of rich, hono, cli/cli and tokio a community changed in 12, and these 12 updates made 45,229 texts again.

An update also made a text again when any link of its symbol had changed, a type that it uses or a process that it is a step of. Of the links, a text
reads only the calls.

## Decision

- `community_id(members)` is the hash of the first member, by id. A symbol is in one community, so no two communities have the same first member, and a
  full and an incremental build of one tree give the same ids.
- `detect_communities` makes all communities of a graph that has none. It matched them with stored ones before, by their members; an update takes the
  stored ones out first, so nothing was left to match.
- A symbol's search text does not name its community. The community has a text of its own, with its name, folders and top symbols.
- `stale_records` (`code_intel/freshness/delta.py`) follows what a text reads: the symbol, its file, for a class the lines of its methods, its calls with
  their confidence, and the names at their other ends.

## Alternatives

- **Match the new communities with the stored ones and keep their ids:** an id would depend on the history, and an update would no longer equal a full
  build ([0041](0041-incremental-equals-full-on-every-stored-column.md)).
- **An id that also stays when the first member goes:** no rule that reads only the members can do it. {a}, {a, b} and {b} would need one id, and so every
  community.
- **Keep the name in the texts:** it gave a search nothing that another name of the same kind would not give (below), and it changes when a member with a
  longer name comes.

## Evidence

- One update a commit, by `ee90a2c2` and by this change, each beside a full build of the commit:

  | real commits, one update each | commits where a community changed | links to communities written | texts made again | instructions, those commits (middle) |
  |---|---|---|---|---|
  | rich, 8 | 5 | 9,169 -> 4,756 | 9,934 -> 1,175 | -3.6 % |
  | hono, 6 | 3 | 3,018 -> 719 | 3,245 -> 243 | -0.9 % |
  | cli/cli, 4 | 1 | 7,058 -> 138 | 7,118 -> 53 | -5.2 % |
  | tokio, 6 | 3 | 25,110 -> 10,190 | 25,480 -> 499 | -3.5 % |

  Every symbol, every link and every text (by the fingerprint that the index keeps) is that of the full build. 190 of the texts made again were new
  or differed from the stored one, where it was 15,978. With local vectors each of these that is not of a test gets a new vector.
- No community here got another first member because that symbol came or went. 51 times it had another one because symbols had moved between communities.

- Search by words, 649 questions of `eval/retrieval` on rich v13.9.4, flask and code-intel: the places of the right answers add up to 425 -> 423,
  176 -> 176 and 834 -> 834, and none falls out of the first ten. Of the 53 questions that describe what they look for, 4 find it higher and 8 a place or
  two lower (mean of 1/place 0.580 -> 0.568 in rich, 0.300 -> 0.298 in code-intel). That is within what other names of the same kind give: 0.563 to 0.575
  with eight of them in rich, 0.278 to 0.300 with four in code-intel. Search by meaning was not measured.

## Consequences

- When the first member of a community comes, goes, is renamed or moves to another community, all links to the community are written again.
- A community's id no longer says that its members are the same. Its row does: it holds their number, top symbols and folders.
- The first update after this version is a full build, and local vectors are made once anew, for their texts have changed.
