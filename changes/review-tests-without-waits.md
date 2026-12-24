Changed

- The tests of a review's login, of its scratch folder and of its parallel calls wait for no clock any more: an event or a
  pipe tells them what they used to sleep for, and a fault shows as a failed test, not as a long run.
