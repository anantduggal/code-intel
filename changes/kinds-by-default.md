Changed

- **A review with Codex finds more in long changes.** It walks the changed functions, the riskiest first and at most eight. For
  each of these it is now asked to name every kind of input, state and order that can reach it before it judges, and then every
  way the change breaks it for these. Together with the severity that every issue now has, on 36 changes of 200 lines or more from
  open source projects, one review each, it named 196 different real problems of the change where the question before named 161.
  There is a fifth more to read: of 354 remarks (295 before) 31 were wrong (26), 53 right but harmless (48), and 68 about older
  problems (57). A long change takes about 13 seconds longer, and a review costs 7 % more.
