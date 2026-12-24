Fixed

- **`code-intel dead` no longer names a function that a settings file names by its path.** The handlers of Serverless and AWS SAM
  (`handler: src/orders.create`), the graphs in `langgraph.json`, the factory in `uvicorn shop.web:create_app`, tasks, plug-ins and classes in
  packaging or logging settings, a handler named by its compiled file (`dist/orders.create`), and the commands in a `setup.py` or in the `pyproject.toml` of a project in a subfolder were listed as confirmed
  dead, since no code calls them. In the public `serverless/examples` that was so for 113 functions. The verdict now names the file and
  the line. A path in a comment, in a sentence or in a test's data keeps nothing.
