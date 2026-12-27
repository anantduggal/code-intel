Fixed

- **A large Python project gets its first graph in less time, where one package gives many names or one file has many functions.** The folder of a package
  was listed again for each name that is imported from it, a file was hashed again for each function in it, and a long table was copied again for each
  text in it. Each is done once now.
