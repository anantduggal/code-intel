Fixed

- **Python: a call on what a task or `asyncio.gather` gives is linked.** After `user, page = await asyncio.gather(get_user(), get_page())`, calls on `user`
  and `page` had no link, nor had those on the result of `asyncio.create_task`, `ensure_future`, `shield` and `wait_for`, awaited or by `.result()`.
