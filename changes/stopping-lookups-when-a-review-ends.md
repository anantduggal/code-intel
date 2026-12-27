Fixed

- **A review can end while a graph lookup is still computing.** It keeps the model's
  findings and says which lookups were unfinished. Git processes and scratch folders
  from the lookup are cleaned up before exit.
