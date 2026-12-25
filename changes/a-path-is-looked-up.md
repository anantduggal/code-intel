Fixed

- **The first answer after an edit can come sooner in a TypeScript project that hands paths to packages.** A package can load code by a path: a folder of
  migrations, the file of a job. To find such code, each text that a project hands to a package or writes in its settings was held against every source
  file, though most mean none. In ghostfolio, a service of 1,847 files, that took a sixth of the answer. Such a text is looked up in the ordered list of the
  files now.
