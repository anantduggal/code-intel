; What the Go reader takes from the declarations of a file (part of code-intel). Calls are followed without a query.

(import_spec
  name: (_)? @import.alias
  path: (interpreted_string_literal) @import.path) @import

(function_declaration name: (identifier) @name) @definition.function

(type_spec name: (type_identifier) @name) @definition.type

(type_alias name: (type_identifier) @name) @definition.alias

(interface_type (method_elem name: (field_identifier) @name) @interface.method)
