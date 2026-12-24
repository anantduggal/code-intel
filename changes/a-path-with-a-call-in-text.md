Fixed

- **`code-intel dead` no longer names an app factory that a Python string starts.** `wsgi_app = "shop.web:create_app()"` in `gunicorn.conf.py`
  gives the server the function `create_app`. With the `()` behind it the path was not read, and the function was listed as confirmed dead.
