Changed

- **A review by Claude shows two remarks as one when they report the same failure, and only then.** It asks twice, and showed two remarks as
  one that stood within two lines of each other, two different problems, too. Now the model that checks the remarks says which report the
  same failure with the same cause. The graver one keeps its words, and what the other says stands under it (`also`). On 24 reviews of open
  source projects it put 77 pairs together; two readers found the same failure in 75, half the same in 2 and two problems in none. Without a
  checker only the same words of the same place are one.
