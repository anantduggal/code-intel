Fixed

- **The command that code-intel prints for an optional part works where code-intel is installed.** It said
  `pip install 'code-intel[intent]'` or `pip install 'fastembed...'`. code-intel is installed from its repository, not by its
  bare name, so that command did not install it. And after `uv tool install` your `pip` belongs to another environment. Now
  the command names the environment that runs and only the missing packages. For `uv tool` it repeats your installation, with
  its version and all you added to it, plus the missing package. Where that has an address that can hold a password, it asks
  you to repeat your own command and names no address. Local search also works on Python 3.13.
