Added

- **`code-intel review` ends with what its model calls cost at the maker's API price,** for example `Estimated API price: 0.43
  to 0.49 dollars (141,000 tokens in, 110,000 of them cached, 3,400 out)`. Every call is in it, a second answer, a retry and the
  check by another model too. It is there also when you use a login on a plan, where these calls have no bill of their own.
  It is worked out from the tokens that each call reports. Two numbers mean that codex did not say how much of the input went
  into a cache, which OpenAI bills higher. In the JSON: `stats.api_price` and, call by call, `stats.model_calls`.
