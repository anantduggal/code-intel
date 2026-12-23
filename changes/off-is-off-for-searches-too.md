Fixed

- **`CODE_INTEL_EMBED_MODEL=off` turns the local model off for searches, too.** It kept a build from embedding, but a graph
  that had been built with the model was still searched with it: the server took the model's name from the graph and never
  asked the setting. Without `off` the same graph is searched by meaning again. With `off`, a graph that also holds a Gemini
  index is searched with Gemini, where the `embeddings` extra is installed and its credentials are set.
