Fixed

- **Python: `import shop` and then `shop.auth.Token` finds the class, also where the package never names `auth`.** Python puts a module there
  when a file loads it, as `requests.auth` after `import requests`. Calls, base classes and types written so have links now, where a file of the
  repository loads the module.
