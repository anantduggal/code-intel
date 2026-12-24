Fixed

- **`code-intel dead` no longer calls your migrations, entities and jobs confirmed dead:** what a package loads from a
  folder, a glob or a file that the project gives it is used, as `up` and `down` of a migration for Umzug, Kysely or
  Knex, the entities of TypeORM, the routes of `@fastify/autoload` or the file of a BullMQ worker. No package is known by
  its name: the project's own code says which files it gives away, and the reason names the place.
