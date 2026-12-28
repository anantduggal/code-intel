Changed

- **The graph of a large TypeScript project needs less memory.** While calls were linked, what had been found out inside each file stayed until the last file was through, and every parsed file stayed until long after that. Now a file lets go of it
  when it is through, and the files go when the calls are linked, in a build and in an update. The graph is the same.
