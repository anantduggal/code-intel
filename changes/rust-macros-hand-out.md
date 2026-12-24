Fixed

- **`code-intel dead` no longer names the Rust functions that a macro hands out of the crate.** Tauri commands, what PyO3, napi-rs, wasm-bindgen
  and UniFFI export, the Rust side of a cxx bridge, Anchor instructions, and the resolvers and handlers of async-graphql, zbus and
  poem-openapi are called from JavaScript, Python, C++ or by a framework, so no Rust code calls them, and they were listed as confirmed
  dead: 102 of the 136 in Tauri's own plug-ins, 758 of the 850 in napi-rs. The macro is known by the crate that it comes from. A function with a macro
  that code-intel does not know is listed under "possibly dead", with the macro as the reason; `#[tracing::instrument]` and others that leave
  the function to the crate change nothing.
