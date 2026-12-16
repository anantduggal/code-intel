; code-intel's own Java captures (MIT, part of code-intel). Used with java-tags.scm, which covers classes,
; interfaces and methods; these add the declarations it leaves out.

(package_declaration (_) @package.name)

(import_declaration) @import

(enum_declaration name: (identifier) @name) @definition.enum

(record_declaration name: (identifier) @name) @definition.record

(annotation_type_declaration name: (identifier) @name) @definition.annotation

(constructor_declaration name: (identifier) @name) @definition.constructor

(compact_constructor_declaration name: (identifier) @name) @definition.constructor

(annotation_type_element_declaration name: (identifier) @name) @definition.element

(enum_constant name: (identifier) @name) @definition.enum_constant

(field_declaration) @definition.field

(constant_declaration) @definition.field
