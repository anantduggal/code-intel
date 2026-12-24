Fixed

- **`diff-impact` and `code-intel review` take an import of a library for a use of your own file with the same name.** Your own `StrEnum` in `app/utils/enum.py`
  goes, and `from enum import StrEnum` elsewhere was called broken; so was `from redis import Redis` in `app/cache.py`, beside an `app/redis.py`. Both ask now
  where Python looks: its own library, the folders that the settings install, and the folder of the program that is started.
