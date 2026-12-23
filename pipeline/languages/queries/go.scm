; code-intel's own Go captures (MIT, part of code-intel). Used with go-tags.scm.

(package_clause (package_identifier) @package.name)

(import_spec
  name: (_)? @import.alias
  path: (interpreted_string_literal) @import.path) @import

(method_declaration
  receiver: (parameter_list
    (parameter_declaration
      name: (identifier)? @receiver.name
      type: (_) @receiver.type))) @receiver.method

(type_alias name: (type_identifier) @name) @definition.alias

(interface_type (method_elem name: (field_identifier) @name) @interface.method)
