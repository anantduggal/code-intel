Fixed

- Rust builds could stall when several glob imports led to the same modules. Name lookup now visits each
  module once per question and respects private imports when following re-exports.
