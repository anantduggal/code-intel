Fixed

- **Pull request and prepush JSON distinguish failed checks from an empty result.** When the checks fail, `checks.error`
  explains why and `findings` is absent. A script that indexes `report["findings"]` directly gets a `KeyError` in this case.
