Fixed

- In a partial clone, `why` and `changes SYMBOL` fetch missing versions of a file together using your Git connection settings.
  If the remote refuses the request or fails to reply, the answer explains what happened.
