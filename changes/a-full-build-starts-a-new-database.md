Fixed

- **Every build and every update writes a new database file.** An update changed rows in a copy of the last `graph.db`, and a
  full build could empty such a copy and fill it again. What was deleted stayed in the file, so it grew: ours had 2.2 GB
  where a new one has 66 MB. In some of these files an update could end with a segmentation fault. There is nothing to do:
  your next build is a full one, also with `--incremental`, and replaces the old file. A small update takes a little longer.
