Fixed

- A FastAPI or Flask route on a router class of your own (`class AdminRouter(APIRouter)`) has its whole address now, with the prefix that the
  class hands on; so has one on an app that a function is given. Where the beginning cannot be known, the route says so. Before, such a route
  stood in the graph at an address that no client asks for, and the pages that call it had no link to it.
