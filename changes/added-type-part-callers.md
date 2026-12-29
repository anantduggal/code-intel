Fixed
- Impact and pull-request reports name the exact unchanged lines that a new part of a type breaks: a Rust struct literal without the new field, a Rust `match` on the enum without the new variant, and a Go literal that gives its values by position. This release builds each stored graph whole once more to record those places.
