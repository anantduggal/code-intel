Fixed
- Callers, impact and sites omit discard expressions from the uses of unnamed Go declarations and Rust constants.
  Go preserves the calls and constant reads inside blank declarations for dead-code analysis.
