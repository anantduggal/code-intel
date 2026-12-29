Fixed
- Impact and pull-request reports name the exact unchanged source lines where a new Rust struct field or enum variant, or a new Go struct field, breaks a caller. This release rebuilds each stored graph once to record those sites.
