Changed

- **A Go project with its `vendor` folder in git is reviewed and updated without building everything again.** Every review of one built all its Go anew, half a minute
  for a project of 1,600 Go files, since the folder was noted by the place where that one review had unpacked it. And a dependency that you upgrade now makes only
  those files be followed again that can reach the packages which changed; the other languages of the project are left alone.
