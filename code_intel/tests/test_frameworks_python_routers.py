"""Routers of Python that no constructor of the framework makes: a class of the project under FastAPI's or Flask's, a function that gives one, a
parameter. A route on one has the address that a client asks for, or says that its beginning is not known; it is never certain at a wrong one."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import NodeKind
from code_intel.tests.test_frameworks_python import build_python_graph

MAIN = "from fastapi import FastAPI\nfrom shop import debug\n\napp = FastAPI()\napp.include_router(debug.router)\n"
LOG = "\n\n@router.get('/log')\ndef log():\n    return []\n"
CLASS = "from fastapi import APIRouter, Depends\nfrom shop.users import admin\n\n\nclass AdminRoutes(APIRouter):\n"
MADE = "from shop.routers import AdminRoutes\n\nrouter = AdminRoutes(prefix='/api/debug')\n" + LOG


def _own(init: str, made: str = MADE) -> dict[str, str]:
    """A class of the project under FastAPI's router, in a file of its own."""
    return {"shop/routers.py": CLASS + init, "shop/debug.py": made, "shop/main.py": MAIN}


def _api(main: str, more: dict[str, str] | None = None) -> dict[str, str]:
    return {
        "shop/debug.py": "from fastapi import APIRouter\n\nrouter = APIRouter(prefix='/debug')\n" + LOG,
        "shop/main.py": main,
        **(more or {}),
    }


def _flask(more: str, orders: str = "from flask import Blueprint\n\nbp = Blueprint('orders', __name__)\n") -> dict[str, str]:
    return {"shop/orders.py": orders + "\n\n@bp.get('/orders')\ndef orders():\n    return []\n", "shop/main.py": more}


#: The files, and the address of the one route: certain, or None where its beginning cannot be known
ROUTERS: dict[str, tuple[dict[str, str], str | None]] = {
    "a class without an __init__": (_own("    tag = 'admin'\n"), "/api/debug/log"),
    "a class that hands the prefix on": (
        _own(
            "    def __init__(self, tags=None, prefix: str = ''):\n        super().__init__(tags=tags, prefix=prefix, dependencies=[Depends(admin)])\n"
        ),
        "/api/debug/log",
    ),
    "a class that hands all on": (
        _own("    def __init__(self, **more):\n        super().__init__(tags=['admin'], **more)\n"),
        "/api/debug/log",
    ),
    "a class with a prefix of its own": (
        _own("    def __init__(self):\n        super().__init__(prefix='/admin')\n", MADE.replace("prefix='/api/debug'", "")),
        "/admin/log",
    ),
    "a class with a prefix by default": (
        _own(
            "    def __init__(self, prefix='/admin'):\n        super().__init__(prefix=prefix)\n", MADE.replace("prefix='/api/debug'", "")
        ),
        "/admin/log",
    ),
    "a class of a class": (
        _own(
            "    def __init__(self, **more):\n        super().__init__(**more)\n\n\nclass Inner(AdminRoutes):\n    pass\n",
            MADE.replace("AdminRoutes", "Inner"),
        ),
        "/api/debug/log",
    ),
    "a class that puts a prefix together": (
        _own("    def __init__(self, prefix=''):\n        super().__init__(prefix=f'/admin{prefix}')\n"),
        None,
    ),
    "a class that sets its prefix": (
        _own("    def __init__(self, prefix=''):\n        super().__init__()\n        self.prefix = '/x' + prefix\n"),
        None,
    ),
    "a class given its prefix by place": (
        _own("    def __init__(self, prefix=''):\n        super().__init__(prefix=prefix)\n", MADE.replace("prefix='/api", "'/api")),
        None,
    ),
    "a class of another package": (
        {
            "shop/debug.py": "from fastapi_utils.inferring_router import InferringRouter\n\nrouter = InferringRouter(prefix='/api/debug')\n"
            + LOG,
            "shop/main.py": MAIN,
        },
        None,
    ),
    "a function makes the router": (
        {
            "shop/make.py": "from fastapi import APIRouter\n\n\ndef make_router(name):\n    return APIRouter(prefix=f'/api/{name}')\n",
            "shop/debug.py": "from shop.make import make_router\n\nrouter = make_router('debug')\n" + LOG,
            "shop/main.py": MAIN,
        },
        None,
    ),
    "on an unknown parent": (
        {
            "shop/debug.py": "from fastapi import APIRouter\n\nrouter = APIRouter(prefix='/debug')\n" + LOG,
            "shop/main.py": "from shop import debug\nfrom shop.make import make_router\n\nparent = make_router('x')\nparent.include_router(debug.router)\n",
            "shop/make.py": "from fastapi import APIRouter\n\n\ndef make_router(name):\n    return APIRouter(prefix=f'/api/{name}')\n",
        },
        None,
    ),
    "on a router that nothing mounts": (
        {"shop/debug.py": "from fastapi import APIRouter\n\nrouter = APIRouter(prefix='/debug')\n" + LOG},
        None,
    ),
    "on an app that is a parameter, by its annotation": (
        {
            "shop/debug.py": "from fastapi import APIRouter\n\nrouter = APIRouter(prefix='/debug')\n" + LOG,
            "shop/main.py": "from fastapi import FastAPI\nfrom shop import debug\n\n\ndef add_routes(app: FastAPI) -> None:\n    app.include_router(debug.router, prefix='/api')\n",
        },
        "/api/debug/log",
    ),
    "on an app that an object holds": (
        {
            "shop/debug.py": "from fastapi import APIRouter\n\nrouter = APIRouter(prefix='/debug')\n" + LOG,
            "shop/main.py": "from fastapi import FastAPI\nfrom shop import debug\n\n\nclass Server:\n    def __init__(self):\n        self.app = FastAPI()\n        self.app.include_router(debug.router)\n",
        },
        "/debug/log",
    ),
    "flask: a route on an app that a function is given": (
        {
            "shop/views.py": "def init_app(app):\n    @app.route('/log')\n    def log():\n        return []\n",
            "shop/main.py": "from flask import Flask\nfrom shop.views import init_app\n\n\ndef create_app():\n    app = Flask(__name__)\n    init_app(app)\n    return app\n",
        },
        "/log",
    ),
    "flask: through two functions": (
        {
            "shop/views.py": "from flask import jsonify\n\n\ndef init_app(app):\n    @app.route('/log')\n    def log():\n        return jsonify([])\n",
            "shop/main.py": "from flask import Flask\nfrom shop.views import init_app\n\n\ndef add_all(app):\n    init_app(app=app)\n\n\napp = Flask(__name__)\nadd_all(app)\n",
        },
        "/log",
    ),
    "flask: what a function is given is a blueprint": (
        {
            "shop/views.py": "from flask import jsonify\n\n\ndef add(target):\n    @target.route('/log')\n    def log():\n        return jsonify([])\n",
            "shop/main.py": "from flask import Blueprint, Flask\nfrom shop.views import add\n\nbp = Blueprint('shop', __name__, url_prefix='/shop')\nadd(bp)\napp = Flask(__name__)\napp.register_blueprint(bp)\n",
        },
        "/shop/log",
    ),
    "an app that is made under an if": (
        {
            "shop/debug.py": "from fastapi import APIRouter\n\nrouter = APIRouter(prefix='/debug')\n" + LOG,
            "shop/main.py": "import os\n\nfrom fastapi import FastAPI\nfrom shop import debug\n\nif os.environ.get('DOCS'):\n    app = FastAPI()\nelse:\n    app = FastAPI(docs_url=None)\napp.include_router(debug.router)\n",
        },
        "/debug/log",
    ),
    "an app that a function gives back": (
        {
            "shop/debug.py": "from fastapi import APIRouter\n\nrouter = APIRouter(prefix='/debug')\n" + LOG,
            "shop/make.py": "from fastapi import FastAPI\n\n\ndef create_app(debug=False):\n    app = FastAPI(debug=debug)\n    return app\n",
            "shop/main.py": "from shop import debug\nfrom shop.make import create_app\n\n\ndef main():\n    app = create_app()\n    app.include_router(debug.router)\n",
        },
        "/debug/log",
    ),
    "flask: an app that a fixture gives": (
        {
            "tests/conftest.py": "import pytest\nfrom flask import Flask\n\n\n@pytest.fixture\ndef app():\n    app = Flask('shop')\n    yield app\n",
            "tests/test_log.py": "import flask\n\n\ndef opened(app):\n    return app\n\n\ndef test_own():\n    class Own(flask.Flask):\n        pass\n\n    app = Own('own')\n    assert app\n\n\ndef test_log(app):\n    @app.route('/log')\n    def log():\n        return flask.jsonify([])\n",
        },
        "/log",
    ),
    "flask: a rule on something unknown": (
        {
            "shop/views.py": "from flask import jsonify\n\n\ndef log():\n    return jsonify([])\n\n\ndef add(target):\n    target.add_url_rule('/log', view_func=log)\n"
        },
        None,
    ),
    "flask: a blueprint of a class of the project": (
        _flask(
            "from flask import Flask\nfrom shop.orders import bp\n\napp = Flask(__name__)\napp.register_blueprint(bp)\n",
            "from flask import Blueprint\n\n\nclass Shop(Blueprint):\n    def __init__(self, name, **more):\n        super().__init__(name, __name__, **more)\n\n\nbp = Shop('orders', url_prefix='/api')\n",
        ),
        "/api/orders",
    ),
    "a class that puts a prefix into the rest": (
        _own("    def __init__(self, **more):\n        more.setdefault('prefix', '/admin')\n        super().__init__(**more)\n"),
        None,
    ),
    "a class that sets the prefix of the rest": (
        _own("    def __init__(self, **more):\n        more['prefix'] = '/api' + more['prefix']\n        super().__init__(**more)\n"),
        None,
    ),
    "a class that hands other options on": (
        _own("    def __init__(self, **more):\n        super().__init__(**{**more, 'prefix': '/admin'})\n"),
        None,
    ),
    "a class that gives its parameter a new value": (
        _own("    def __init__(self, prefix=''):\n        prefix = '/admin' + prefix\n        super().__init__(prefix=prefix)\n"),
        None,
    ),
    "on an app that may be None": (
        _api(
            "from typing import Optional\n\nfrom fastapi import FastAPI\nfrom shop import debug\n\n\ndef setup(app: Optional[FastAPI] = None):\n    app = app or FastAPI()\n    app.include_router(debug.router)\n"
        ),
        "/debug/log",
    ),
    "an app, by the annotation of the function that gives it": (
        _api(
            "from shop import debug\nfrom shop.make import get_app\n\napp = get_app()\napp.include_router(debug.router)\n",
            {
                "shop/make.py": "from fastapi import FastAPI\n\n\ndef get_app() -> 'FastAPI | None':\n    return build(FastAPI())\n\n\ndef build(app):\n    return app\n"
            },
        ),
        "/debug/log",
    ),
    "a parameter that has the name of an app of the file": (
        _api(
            "from fastapi import APIRouter, FastAPI\nfrom shop import debug\n\n\ndef mount(app):\n    app.include_router(debug.router)\n\n\ndef main():\n    app = FastAPI()\n    v1 = APIRouter(prefix='/v1')\n    mount(v1)\n    app.include_router(v1)\n"
        ),
        "/v1/debug/log",
    ),
    "a loop over routers, each with its prefix": (
        _api(
            "from fastapi import FastAPI\nfrom shop import debug\n\nALL = [(debug, '/api')]\napp = FastAPI()\nfor part, at in ALL:\n    app.include_router(part.router, prefix=at)\n"
        ),
        "/api/debug/log",
    ),
    "flask: the app of the moment": (
        {
            "shop/views.py": "from flask import current_app as app\n\n\n@app.route('/log')\ndef log():\n    return []\n",
        },
        "/log",
    ),
    "flask: another init_app is given something else": (
        {
            "shop/views.py": "def init_app(app):\n    @app.route('/log')\n    def log():\n        return []\n",
            "shop/ext.py": "from flask_sqlalchemy import SQLAlchemy\n\ndb = SQLAlchemy()\nserver = object()\n",
            "shop/main.py": "from flask import Flask\nfrom shop import views\nfrom shop.ext import db, server\n\napp = Flask(__name__)\ndb.init_app(server)\nviews.init_app(app)\n",
        },
        "/log",
    ),
    "flask: a blueprint that a loop registers": (
        _flask(
            "from flask import Flask\nfrom shop import orders\n\napp = Flask(__name__)\nfor part in (orders,):\n    app.register_blueprint(part.bp, url_prefix='/api')\n"
        ),
        "/api/orders",
    ),
    "flask: a loop over what a function finds": (
        _flask(
            "from flask import Flask\nfrom shop.find import find_all\n\napp = Flask(__name__)\nfor part in find_all():\n    app.register_blueprint(part.bp, url_prefix='/api')\n"
        ),
        None,
    ),
}


@pytest.mark.parametrize("case", ROUTERS)
def test_a_route_has_the_address_of_its_router_or_is_open(tmp_path: Path, case: str) -> None:
    files, address = ROUTERS[case]
    graph = build_python_graph(tmp_path, {"shop/__init__.py": "", "shop/users.py": "def admin():\n    return True\n", **files})
    routes = [node.metadata or {} for node in graph.iter_nodes() if node.kind == NodeKind.ENDPOINT]
    assert [bool(one.get("prefix_dynamic")) for one in routes] == [address is None]
    assert address is None or [one["route_path"] for one in routes] == [address]
