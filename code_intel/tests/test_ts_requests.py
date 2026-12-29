"""Requests of TypeScript code reach the handlers of the routes they call, in any project layout and with any known client.

One project with a FastAPI backend; each row is a file of the frontend and what its function ``send`` must reach.
"""

from __future__ import annotations

import gc
import json
import sys
import weakref
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from tree_sitter import Node

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.api_surface import _unlisted_clients
from code_intel.synthesis.module_docs import generate_docs
from code_intel.tests.differential import Repo, load
from pipeline.languages.http_clients import PACKAGES
from pipeline.languages.ts_calls import ClassInfo, Flow, Marks, Module, TsCallTracer

if TYPE_CHECKING:
    from pipeline.languages.ts_calls import _Walker

ROUTES = """from fastapi import FastAPI

app = FastAPI()


@app.get("/api/items")
def list_items():
    return []


@app.post("/api/items")
def add_item():
    return {}


@app.get("/api/items/{item_id}")
def one_item(item_id: int):
    return {}


@app.delete("/api/items/{item_id}")
def drop_item(item_id: int):
    return {}
"""
#: What stands beside every row: clients made in one file and used in others.
SHARED = {
    "web/lib/client.ts": 'import axios from "axios"\nexport const api = axios.create({ baseURL: "/api" })\nexport const items = axios.create({ baseURL: "/api/items" })\nexport default api\n',
    "web/lib/shop.ts": 'import { ofetch } from "ofetch"\nexport const shop = ofetch.create({ baseURL: "/api" })\n',
    "web/lib/index.ts": 'export { api } from "./client"\nexport * from "./paths"\n',
    "web/lib/helpers.ts": 'export const asPost = (o: RequestInit) => { o.method = "POST" }\nexport const show = (o: object) => console.log("options", o)\n'
    'export function reset(this: any) { this.items = "/api/other" }\n',
    "web/lib/config.ts": 'import axios from "axios"\nexport const config = { headers: {} }\n'
    'export class Shop {\n  private http = axios.create()\n  list() { return this.http.get("/other", config) }\n}\n',
    "web/lib/paths.ts": 'export const BASE = "/api"\nexport const PATHS = { items: `${BASE}/items` }\nexport const HOST = process.env.API_URL\n',
}
LIST, ADD, ONE, DROP = "list_items", "add_item", "one_item", "drop_item"

ROWS: dict[str, tuple[str, dict[str, float]]] = {
    # the platform
    "fetch": ('export const send = () => fetch("/api/items")', {LIST: 0.95}),
    "fetch_window": ('export const send = () => window.fetch("/api/items")', {LIST: 0.95}),
    "fetch_method": ('export const send = () => fetch("/api/items", { method: "post", body: "" })', {ADD: 0.95}),
    "fetch_template": ('export const send = (id: string) => fetch(`/api/items/${id}`, { method: "DELETE" })', {DROP: 0.85}),
    "fetch_query": ('export const send = (q: string) => fetch("/api/items?q=" + q)', {LIST: 0.95}),
    "event_source": ('export function send() { return new EventSource("/api/items") }', {LIST: 0.95}),
    "xhr": ('export function send() {\n  const x = new XMLHttpRequest()\n  x.open("POST", "/api/items")\n  x.send()\n}', {ADD: 0.95}),
    # packages
    "axios": ('import axios from "axios"\nexport const send = () => axios.get("/api/items")', {LIST: 0.95}),
    "axios_renamed": ('import http from "axios"\nexport const send = () => http.post("/api/items", {})', {ADD: 0.95}),
    "axios_config": ('import axios from "axios"\nexport const send = () => axios({ url: "/api/items", method: "POST" })', {ADD: 0.95}),
    "ky": ('import ky from "ky"\nexport const send = () => ky("api/items", { prefixUrl: "/" })', {LIST: 0.95}),
    "ky_prefix": ('import ky from "ky"\nexport const send = () => ky.get("/items", { prefix: "/api/" })', {LIST: 0.95}),
    "ky_base": ('import ky from "ky"\nexport const send = () => ky.get("items", { baseUrl: "/api/" })', {LIST: 0.95}),
    "ky_base_of_a_server_alone": (
        'import ky from "ky"\nexport const send = () => ky.get("api/items", { baseUrl: "http://localhost:3000" })',
        {LIST: 0.6},
    ),
    "ky_both": (
        'import ky from "ky"\nexport const send = () => ky.get("items", { prefix: "/api", baseUrl: "https://other.example" })',
        {LIST: 0.6},
    ),
    "ky_base_elsewhere": (
        'import ky from "ky"\nconst api = ky.create({ baseUrl: "https://other.example/v1/" })\nexport const send = () => api.get("/api/items")',
        {},
    ),
    "ofetch": ('import { $fetch } from "ofetch"\nexport const send = () => $fetch("/api/items", { method: "POST" })', {ADD: 0.95}),
    # a client made in another file, its base address with it
    "made": ('import { api } from "./lib/client"\nexport const send = () => api.get("/items")', {LIST: 0.95}),
    "made_default": ('import client from "./lib/client"\nexport const send = (id: number) => client.delete(`/items/${id}`)', {DROP: 0.85}),
    "made_reexported": ('import { api } from "./lib"\nexport const send = () => api.get("/items")', {LIST: 0.95}),
    "made_in_a_class": (
        'import axios from "axios"\nexport class Shop {\n  private http = axios.create({ baseURL: "/api" })\n'
        '  send() { return this.http.get("/items") }\n}',
        {LIST: 0.95},
    ),
    "made_in_a_typed_field": (
        'import axios, { AxiosInstance } from "axios"\nexport class Shop {\n  private http: AxiosInstance = axios.create({ baseURL: "/api" })\n'
        '  send() { return this.http.get("/items") }\n}',
        {LIST: 0.95},
    ),
    "made_in_a_constructor": (
        'import axios, { AxiosInstance } from "axios"\nexport class Shop {\n  private http: AxiosInstance\n  constructor() {\n'
        '    this.http = axios.create({ baseURL: "/api" })\n  }\n  send() { return this.http.post("/items", {}) }\n}',
        {ADD: 0.95},
    ),
    "made_in_the_function": (
        'import axios from "axios"\nexport function send() {\n  const http = axios.create({ baseURL: "/api" })\n  return http.get("/items")\n}',
        {LIST: 0.95},
    ),
    "made_and_called_itself": (
        'import { shop } from "./lib/shop"\nexport const send = () => shop("/items", { method: "POST" })',
        {ADD: 0.95},
    ),
    "required": (
        'const fetch = require("node-fetch")\nfunction send() { return fetch("/api/items") }\nmodule.exports = { send }',
        {LIST: 0.95},
    ),
    # addresses put together
    "constant": ('import { BASE } from "./lib"\nexport const send = () => fetch(`${BASE}/items`)', {LIST: 0.95}),
    "constant_object": ('import { PATHS } from "./lib"\nexport const send = () => fetch(PATHS.items)', {LIST: 0.95}),
    "constant_local": ('export function send() {\n  const url = "/api/items"\n  return fetch(url)\n}', {LIST: 0.95}),
    # what is not read is possible, not certain
    "base_unread": ('import { HOST } from "./lib"\nexport const send = () => fetch(`${HOST}/api/items`)', {LIST: 0.6}),
    "this_machine": ('export const send = () => fetch("http://localhost:8000/api/items")', {LIST: 0.6}),
    "options_unread": ('export const send = (o: RequestInit) => fetch("/api/items", o)', {LIST: 0.6, ADD: 0.6}),
    "through_a_cast": (  # which base address the client has is not followed through it
        'import axios from "axios"\nclass Shop { http = axios.create({ baseURL: "/api" }) }\n'
        'export function send(ctx: unknown) { return (ctx as Shop).http.get("/items") }',
        {LIST: 0.6},
    ),
    # and these reach nothing
    "other_host": ('export const send = () => fetch("https://api.example.com/api/items")', {}),
    "base_alone": ('import { items } from "./lib/client"\nexport const send = () => items.get("")', {LIST: 0.95}),
    "base_and_a_computed_part": (
        'import { items } from "./lib/client"\nexport const send = (id: string) => items.get(`${id}`)',
        {ONE: 0.85},
    ),
    "the_body_is_no_config": (
        'import axios from "axios"\nexport const send = () => axios.post("/api/items", { baseURL: "https://other.example" })',
        {ADD: 0.95},
    ),
    "the_config_after_the_body": (
        'import axios from "axios"\nexport const send = () => axios.post("/api/items", { baseURL: "/" }, { baseURL: "https://other.example" })',
        {},
    ),
    "a_named_config": (
        'import axios from "axios"\nconst config = { baseURL: "https://other.example" }\nexport const send = () => axios.get("/api/items", config)',
        {},
    ),
    "a_base_in_a_named_config": (
        'import axios from "axios"\nconst config = { baseURL: "/api" }\nexport const send = () => axios.get("/items", config)',
        {LIST: 0.95},
    ),
    "a_spread_config": (
        'import axios from "axios"\nconst config = { baseURL: "https://other.example" }\n'
        'export const send = () => axios.get("/api/items", { ...config })',
        {LIST: 0.6},
    ),
    "a_config_from_outside": (
        'import axios from "axios"\nexport const send = (config: object) => axios.get("/api/items", config)',
        {LIST: 0.6},
    ),
    "a_config_without_a_base": (
        'import axios from "axios"\nexport const send = (q: string) => axios.get("/api/items", { params: { q }, timeout: 5 })',
        {LIST: 0.95},
    ),
    "base_in_short": (
        'import axios from "axios"\nconst baseURL = "/api"\nconst http = axios.create({ baseURL })\nexport const send = () => http.get("/items")',
        {LIST: 0.95},
    ),
    "address_and_method_in_short": (
        'import axios from "axios"\nconst url = "/api/items"\nexport function send() {\n  const method = "POST"\n  return axios({ url, method })\n}',
        {ADD: 0.95},
    ),
    "base_and_an_unread_path": ('import { api } from "./lib/client"\nexport const send = (path: string) => api.get(path)', {LIST: 0.6}),
    "address_unread": ("export const send = (url: string) => fetch(url)", {}),
    "two_hosts": (
        'export const send = () => Promise.all([fetch("/api/items"), fetch("https://other.example/api/items")])',
        {LIST: 0.95},
    ),
    "nobody_declares_it": ('export const send = () => request.get("/api/items")', {}),
    "own_function_named_fetch": ('const fetch = (s: string) => s\nexport const send = () => fetch("/api/items")', {}),
    "parameter_named_fetch": ('export const send = (fetch: (s: string) => void) => fetch("/api/items")', {}),
    "parameter_hides_the_constant": ('const url = "/api/items"\nexport const send = (url: string) => fetch(url)', {}),
    "assigned_again": ('let url = "/api/items"\nurl = "/other"\nexport const send = () => fetch(url)', {}),
    "unlisted": ('import push from "some-router"\nexport const send = () => push("/api/items")', {}),
    "unlisted_constant": ('import push from "some-router"\nimport { PATHS } from "./lib"\nexport const send = () => push(PATHS.items)', {}),
    "module_of_node": (
        'import { join } from "path"\nimport fs from "node:fs"\nexport const send = () => fs.readFileSync("/api/items") + join("/api/items", "x")',
        {},
    ),
    "not_an_address": ('import _ from "lodash"\nexport const send = () => _.get({}, "a.b")', {}),
}

_SENDS = 'return fetch("/api/items", init)\n}'
_AXIOS = 'import axios from "axios"\n'
#: An object that is changed after it was written: what it gives for that key is not known.
CHANGED: dict[str, tuple[str, dict[str, float]]] = {
    "in_a_branch": (
        "export function send(body?: string) {\n  const init: RequestInit = { headers: {} }\n"
        '  if (body) { init.method = "POST"; init.body = body }\n  ' + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "over_a_value": (
        'export function send() {\n  const init = { method: "GET" }\n  init.method = "POST"\n  ' + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "in_brackets": ('export function send() {\n  const init: any = {}\n  init["method"] = "POST"\n  ' + _SENDS, {LIST: 0.6, ADD: 0.6}),
    "by_a_computed_key": (
        "export function send(key: string) {\n  const init: any = {}\n  init[key] = key\n  " + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "taken_away": (
        'export function send() {\n  const init: any = { method: "POST" }\n  delete init.method\n  ' + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_pattern": (
        "export function send(of: string[]) {\n  const init: any = {};\n  [init.method] = of\n  " + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_assign": (
        'export function send() {\n  const init = {}\n  Object.assign(init, { method: "POST" })\n  ' + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_function_of_the_project": (
        'const asPost = (o: RequestInit) => { o.method = "POST" }\n'
        "export function send() {\n  const init = {}\n  asPost(init)\n  " + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_function_of_a_package": (
        'import _ from "lodash"\nexport function send(more: object) {\n  const init = {}\n  _.merge(init, more)\n  ' + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_another_name": (
        'export function send() {\n  const init = {}\n  const same: RequestInit = init\n  same.method = "POST"\n  ' + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_its_own_method": (
        'export function send() {\n  const init = { method: "GET", post() { this.method = "POST" } }\n  init.post()\n  ' + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "of_the_file": (
        'const init: RequestInit = {}\nexport const prepare = () => { init.method = "POST" }\n'
        'export const send = () => fetch("/api/items", init)',
        {LIST: 0.6, ADD: 0.6},
    ),
    "a_base": (
        _AXIOS
        + 'const config = { baseURL: "/api" }\nconfig.baseURL = "https://other.example"\nexport const send = () => axios.get("/items", config)',
        {LIST: 0.6},
    ),
    "a_base_that_is_added": (
        _AXIOS
        + 'const config: any = {}\nconfig.baseURL = "https://other.example"\nexport const send = () => axios.get("/api/items", config)',
        {LIST: 0.6},
    ),
    "the_base_of_a_client": (
        _AXIOS + 'const config = { baseURL: "/api" }\nconfig.baseURL = "https://other.example"\nconst http = axios.create(config)\n'
        'export const send = () => http.get("/items")',
        {LIST: 0.6},
    ),
    "a_path": ('const PATHS = { items: "/api/items" }\nPATHS.items = "/other"\nexport const send = () => fetch(PATHS.items)', {LIST: 0.6}),
    "a_path_deeper": (
        'const PATHS = { shop: { items: "/api/items" } }\nPATHS.shop.items = "/other"\nexport const send = () => fetch(PATHS.shop.items)',
        {LIST: 0.6},
    ),
    "a_path_by_another_name": (
        'const PATHS = { shop: { items: "/api/items" } }\nconst { shop } = PATHS\nshop.items = "/other"\n'
        "export const send = () => fetch(PATHS.shop.items)",
        {LIST: 0.6},
    ),
    "by_a_function_of_another_file": (
        'import { asPost } from "./lib/helpers"\nexport function send() {\n  const init = {}\n  asPost(init)\n  ' + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_global_that_nothing_declares": (
        "export function send(more: object) {\n  const init = {}\n  $.extend(init, more)\n  " + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_required_function": (
        'function send(more) {\n  const init = {}\n  require("lodash").merge(init, more)\n  ' + _SENDS + "\nmodule.exports = { send }",
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_method_beside_a_client": (
        _AXIOS + 'export class Shop {\n  private request = axios.create()\n  prepare(o: any) { o.method = "POST" }\n'
        '  send() { const config: any = {}; this.prepare(config); return this.request("/api/items", config) }\n}',
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_callback": (
        "export function send(more: object) {\n  const init: any = {}\n"
        "  Object.entries(more).reduce((all, [key, value]) => { all[key] = value; return all }, init)\n  " + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "a_path_in_a_list": (
        'const PATHS = { shop: { items: "/api/items" } }\nfor (const shop of Object.values(PATHS)) shop.items = "/other"\n'
        "export const send = () => fetch(PATHS.shop.items)",
        {LIST: 0.6},
    ),
    # what another function or another name does with it is not looked at
    "by_nobody_we_know_of": (
        'import { show } from "./lib/helpers"\nexport function send() {\n  const init = { method: "POST" }\n  show(init)\n  ' + _SENDS,
        {ADD: 0.6, LIST: 0.6},
    ),
    "a_path_that_goes_on": (
        'const SHOP = { items: "/api/items" } as const\nexport const usePaths = () => ({ SHOP })\nexport const send = () => fetch(SHOP.items)',
        {LIST: 0.6},
    ),
    "in_another_object": (
        'import { asPost } from "./lib/helpers"\nexport function send() {\n  const init = {}\n  const context = { init }\n'
        "  asPost(context.init)\n  " + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "as_const": (  # TypeScript 6.0.3 lets it go to a parameter that may be written to
        'import { asPost } from "./lib/helpers"\nexport function send() {\n  const init = { method: "GET" } as const\n  asPost(init)\n  '
        + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_setter": (
        'export function send() {\n  const init = { method: "GET", set verb(v: string) { this.method = v } }\n  init.verb = "POST"\n  '
        + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "the_method_alone": (
        'export function send(body?: string) {\n  const how = { method: "GET" }\n  if (body) how.method = "POST"\n'
        '  return fetch("/api/items", { method: how.method, body })\n}',
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_function_put_on_it": (
        'const PATHS: any = { items: "/api/items" }\nPATHS.use = function (base: string) { this.items = base + this.items }\nPATHS.use("/v2")\n'
        "export const send = () => fetch(PATHS.items)",
        {LIST: 0.6},
    ),
    "by_its_own_function_deeper": (
        'const PATHS = { shop: { items: "/api/items", use: (function (this: any) { return { go: () => { this.items = "/other" } } }) as any } }\n'
        "PATHS.shop.use().go()\nexport const send = () => fetch(PATHS.shop.items)",
        {LIST: 0.6},
    ),
    "by_a_function_that_stands_elsewhere": (
        'function asPost(this: any) { this.method = "POST" }\nexport function send() {\n  const init: any = { asPost }\n  init.asPost()\n  '
        + _SENDS,
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_function_beside_the_export": (
        'const init = { method: "GET" }\nexport default { init, asPost() { this.init.method = "POST" } }\n'
        'export const send = () => fetch("/api/items", init)',
        {LIST: 0.6, ADD: 0.6},
    ),
    "an_open_request_that_goes_on": (
        "export function send(run: (o: object) => void) {\n  const context = { xhr: new XMLHttpRequest() }\n  run(context)\n"
        '  context.xhr.open("GET", "/api/items")\n}',
        {LIST: 0.6},
    ),
    **{
        name: ("export function send(more: any, tag: any) {\n  const init: any = {};\n  " + line + "\n  " + _SENDS, {LIST: 0.6, ADD: 0.6})
        for name, line in {
            "in_a_copied_literal": 'Object.assign(more, { init })\n  more.init.method = "POST"',
            "in_a_listed_literal": 'for (const one of Object.values({ init })) one.method = "POST"',
            "by_a_tag": "tag`send ${init}`",
            "by_a_loop": 'for (init.method of ["POST"]) console.log(init)',
            "if_it_has_none": 'init.method ||= "POST"',
            "behind_a_default": '(init ?? {}).method = "POST"',
            "behind_a_choice": '(more ? init : {}).method = "POST"',
            "behind_a_condition": '(more && init).method = "POST"',
            "by_a_pattern_of_names": '({ how: init.method } = { how: "POST" })',
            "in_a_list": "more.push([init])",
            "given_back": "if (more) return init",
            "thrown": "if (more) throw init",
        }.items()
    },
    # and these change nothing of what the request needs
    "by_a_typed_call": (
        _AXIOS + "export async function send(body: string) {\n  const config = { headers: {} }\n"
        '  const { data } = await axios.post<string>("/api/items", body, config)\n  return data\n}',
        {ADD: 0.95},
    ),
    "a_name_in_a_type": (
        "type Send = (init: RequestInit) => void\ninterface Api { send(init: RequestInit): void }\ndeclare function run(init: RequestInit): void\n"
        "function twice(init: string): void\nfunction twice(init: unknown) { console.log(init) }\n"
        'const init = { method: "POST" }\nexport const send = () => fetch("/api/items", init)',
        {ADD: 0.95},
    ),
    "an_import_under_another_name": (
        'import { config as shared } from "./lib/config"\nconst config = { method: "POST" }\n'
        'export const send = () => { console.log(shared); return fetch("/api/items", config) }',
        {ADD: 0.95},
    ),
    "a_path_as_a_default": (
        'const PATHS = { items: "/api/items" }\nexport const table = ({ url = PATHS.items }) => url\n'
        "export const open = (more: any) => { const { url = PATHS.items } = more; return url }\nexport const send = () => fetch(PATHS.items)",
        {LIST: 0.95},
    ),
    "for_a_client_of_a_namespace": (
        'import * as lib from "./lib/client"\nconst config = { headers: {} }\nexport const send = () => lib.api.get("/items", config)',
        {LIST: 0.95},
    ),
    "for_the_window": (
        'const init = { method: "POST" }\nexport const log = () => window.fetch("/other", init)\nexport const send = () => fetch("/api/items", init)',
        {ADD: 0.95},
    ),
    "another_key": (
        'export function send(token: string) {\n  const init: any = { method: "POST", headers: {} }\n  init.body = "x"\n'
        '  init.headers.Authorization = token\n  init.headers["X-Id"] = token\n  ' + _SENDS,
        {ADD: 0.95},
    ),
    "another_object": (
        'export function send() {\n  const init = { method: "POST" }\n  { const init: any = {}; init.method = "GET" }\n  ' + _SENDS,
        {ADD: 0.95},
    ),
    "only_read": (
        'export function send() {\n  const init = { method: "POST" }\n  console.log(init, JSON.stringify(init), init.method)\n'
        "  const { method } = init\n  if (init && method) console.log({ ...init })\n  " + _SENDS,
        {ADD: 0.95},
    ),
    "for_two_requests": (
        'const init = { method: "POST" }\nexport const send = () => { fetch("/other", init); return fetch("/api/items", init) }',
        {ADD: 0.95},
    ),
    "for_two_requests_of_clients": (
        _AXIOS + 'import { api } from "./lib/client"\nconst config = { headers: {} }\n'
        "export class Shop {\n  private http = axios.create()\n"
        '  send() { axios.get("/other", config); api.get("/other", config); this.http.get("/other", config); return this.http.get("/api/items", config) }\n}',
        {LIST: 0.95},
    ),
    "for_two_clients": (
        _AXIOS + "const config = { headers: {} }\nexport class Shop {\n  private one = axios.create()\n  private two = axios.create()\n"
        '  send() { return this.one.get("/api/items", config) }\n  more() { return this.two.get("/other", config) }\n}',
        {LIST: 0.95},
    ),
    "for_a_client_of_another_file": (
        _AXIOS + 'import { config } from "./lib/config"\nexport const send = () => axios.get("/api/items", config)',
        {LIST: 0.95},
    ),
    "written_to_the_log": (
        'export function send() {\n  const init = { method: "POST" }\n  console.debug({ url: "/api/items", init })\n  ' + _SENDS,
        {ADD: 0.95},
    ),
    "paths_that_are_listed": (
        'const PATHS = { items: "/api/items", shop: { list: "/api/shop" } }\nexport const all = Object.values(PATHS)\n'
        "export const more = Object.assign({}, PATHS)\nexport default Object.freeze(PATHS)\nexport const send = () => fetch(PATHS.items)",
        {LIST: 0.95},
    ),
    "for_a_required_client": (
        'const fetch = require("node-fetch")\nconst init = { method: "POST" }\nconst log = () => fetch("/other", init)\n'
        'const send = () => fetch("/api/items", init)\nmodule.exports = { log, send }',
        {ADD: 0.95},
    ),
    "paths_that_are_exported": (
        'const SHOP = { items: "/api/items" }\nexport const ALL = { ...SHOP }\nexport { SHOP }\nexport default { SHOP }\n'
        "export type Path = keyof typeof SHOP\nexport const send = () => fetch(SHOP.items)",
        {LIST: 0.95},
    ),
    "paths_with_functions": (
        'const PATHS = { base: "/api", items: "/api/items", one(id: string) { return `${this.base}/items/${id}` } }\n'
        'export const send = () => { console.log(PATHS.one("5")); return fetch(PATHS.items) }',
        {LIST: 0.95},
    ),
    "a_longer_name": (
        'export function send() {\n  const init = { method: "POST" }\n  const \u00e4init: any = {}\n  \u00e4init.method = "GET"\n  '
        + _SENDS,
        {ADD: 0.95},
    ),
    "a_local_object_that_hides_an_import": (
        'import * as api from "./lib/helpers"\nexport async function send() {\n'
        '  const api = { show: async (o: object) => o, init: { method: "POST" } }\n  await api.show(api.init)\n'
        '  return fetch("/api/items", api.init)\n}',
        {LIST: 0.6, ADD: 0.6},
    ),
    "by_a_function_put_on_it_that_another_file_calls": (
        'const client: any = { base: "/api" }\nclient.configure = function (base: string) { this.base = base }\n'
        'export const send = () => fetch(client.base + "/items")\nexport default client',
        {LIST: 0.6},
    ),
    "by_a_function_put_in_the_place_of_another": (
        'const api: any = { items: "/api/items", init() {} }\napi.init = function () { this.items = "/api/other" }\napi.init()\n'
        "export const send = () => fetch(api.items)",
        {LIST: 0.6},
    ),
    "by_a_function_of_another_file_in_its_place": (
        'import { reset } from "./lib/helpers"\nconst api: any = { items: "/api/items", init() {} }\napi.init = reset\napi.init()\n'
        "export const send = () => fetch(api.items)",
        {LIST: 0.6},
    ),
    "by_a_function_in_a_call": (
        'import { debounce } from "lodash"\nconst api: any = { items: "/api/items", use: debounce(function (this: any, b: string) { this.items = b }) }\n'
        "export const send = () => fetch(api.items)\nexport default api",
        {LIST: 0.6},
    ),
    "by_a_computed_function": (
        'import { reset } from "./lib/helpers"\nconst key = "go"\nconst api: any = { items: "/api/items", go() {}, [key]: reset }\napi.go()\n'
        "export const send = () => fetch(api.items)",
        {LIST: 0.6},
    ),
    "by_a_function_under_a_computed_key": (
        'import { reset } from "./lib/helpers"\nconst api: any = { items: "/api/items" }\n'
        "export const add = (name: string) => { api[name] = () => 1 }\nexport const run = (kind: string) => api[kind]()\nadd(String(reset))\n"
        "export const send = () => fetch(api.items)",
        {LIST: 0.6},
    ),
    "by_one_function_of_two_objects": (
        'const api: any = { shop: { items: "/api/items" } }\napi.shop.use = api.use = function (b: string) { this.items = b }\n'
        "export const send = () => fetch(api.shop.items)\nexport default api",
        {LIST: 0.6},
    ),
    # one function in several places of an object, which has no `this` and so changes nothing by being called there
    "by_one_function_without_this_of_two_objects": (
        'const API = { items: { path: "/api/items", parse: rows }, orders: { path: "/api/orders", parse: rows } }\n'
        "function rows(data: any) { return data.rows }\n"
        "export const send = () => fetch(API.items.path).then((r) => r.json()).then(API.items.parse)",
        {LIST: 0.95},
    ),
    "by_one_handler_at_two_levels": (
        "function onError(e: Error) { console.error(e) }\n"
        'export const send = () => {\n  const init: any = { method: "POST", onError, hooks: { onError } }\n  return fetch("/api/items", init)\n}',
        {ADD: 0.95},
    ),
    "by_one_function_that_is_put_on_two": (
        'const API: any = { items: { path: "/api/items" }, orders: {} }\nAPI.items.parse = API.orders.parse = function (d: any) { return d.rows }\n'
        "export const send = () => fetch(API.items.path)",
        {LIST: 0.95},
    ),
    "by_a_function_exported_at_two_levels": (
        'const PATHS = { items: "/api/items" }\nfunction list() { return fetch(PATHS.items) }\n'
        "module.exports = { PATHS, list, v1: { list } }\nexport const send = () => fetch(PATHS.items)",
        {LIST: 0.95},
    ),
    "beside_an_exported_named_function_that_writes": (
        'const init: any = { method: "GET" }\nfunction asPost(this: any) { this.init.method = "POST" }\n'
        'export default { init, asPost }\nexport const send = () => fetch("/api/items", init)',
        {LIST: 0.6, ADD: 0.6},
    ),
    "in_an_exported_list": (
        'const init: any = { method: "GET" }\nexport default { all: [init], asPost() { this.all[0].method = "POST" } } as any\n'
        'export const send = () => fetch("/api/items", init)',
        {LIST: 0.6, ADD: 0.6},
    ),
    "beside_an_exported_function_that_writes": (
        'const init: any = { method: "GET" }\nexport default { init, asPost() { this.init.method = "POST" } } as any\n'
        'export const send = () => fetch("/api/items", init)',
        {LIST: 0.6, ADD: 0.6},
    ),
    "a_comment_with_the_word_this": (
        'const PATHS = { items: "/api/items" }\nexport const send = () => fetch(PATHS.items)\n'
        'export default {\n  // the paths of this service\n  PATHS,\n  about: "all of this service",\n}',
        {LIST: 0.95},
    ),
    "exported_beside_methods": (
        'const PATHS = { items: "/api/items" }\nexport const send = () => fetch(PATHS.items)\n'
        "export default {\n  PATHS,\n  async list() { return [] },\n  async count() { return (await this.list()).length },\n}",
        {LIST: 0.95},
    ),
    "exported_beside_a_function_that_reads_it": (
        'const PATHS: any = { items: "/api/items" }\nexport const send = () => fetch(PATHS.items)\n'
        "export default { PATHS, url(name: string) { return this.PATHS[name] } }",
        {LIST: 0.95},
    ),
    "exported_beside_a_function_that_writes_another_key": (
        'const init: any = { method: "POST" }\nexport const send = () => fetch("/api/items", init)\n'
        "export default { init, sign(token: string) { this.init.headers = { token } } }",
        {ADD: 0.95},
    ),
    "exported_beside_a_named_function": (
        'const PATHS = { items: "/api/items" }\nexport const send = () => fetch(PATHS.items)\nfunction list() { return [] }\n'
        "export default { PATHS, list, count() { return this.list().length } }",
        {LIST: 0.95},
    ),
    "a_type_for_this": (
        'const PATHS = { items: "/api/items", one(this: any, id: string) { return this.items + id } }\n'
        "export const send = () => fetch(PATHS.items)",
        {LIST: 0.95},
    ),
    "functions_put_on_in_functions": (
        'const api: any = { items: "/api/items" }\napi.a = api.b = function () { '
        + "this.a = this.b = function () { " * 40
        + "this.n = 1"
        + " }" * 41
        + "\nexport const send = () => fetch(api.items)",
        {LIST: 0.95},
    ),
    "exported_as_const": (
        'const PATHS = { items: "/api/items" }\nexport const send = () => fetch(PATHS.items)\nexport default { PATHS } as const',
        {LIST: 0.95},
    ),
    "logged_with_a_cast": (
        'const init = { method: "POST" }\nexport const send = () => { console.log({ init } as any); return fetch("/api/items", init) }',
        {ADD: 0.95},
    ),
    "asked_for_a_key": (
        'const PATHS = { items: "/api/items" }\nexport const known = (name: string) => Object.hasOwn(PATHS, name)\n'
        "export const send = () => fetch(PATHS.items)",
        {LIST: 0.95},
    ),
    "copied_into_a_name": (
        'export function send() {\n  const init = { method: "POST" }\n  let method: string;\n  ({ method } = init)\n  console.log(method)\n  '
        + _SENDS,
        {ADD: 0.95},
    ),
    "an_arrow_function_under_a_name": (
        'const itemPath = (id: string) => `/api/items/${id}`\nconst PATHS = { items: "/api/items", itemPath }\n'
        'export const send = () => { console.log(PATHS.itemPath("5")); return fetch(PATHS.items) }',
        {LIST: 0.95},
    ),
    "a_tag_of_the_same_name.tsx": (
        'const form = { method: "POST" }\nexport const Page = () => <form onSubmit={() => fetch("/api/items", form)}><input /></form>',
        {ADD: 0.95},
    ),
    "a_function_beside_the_path": (
        'const PATHS = { items: "/api/items", item: (id: string) => `/api/items/${id}` }\n'
        'export const send = () => { console.log(PATHS.item("5")); return fetch(PATHS.items) }',
        {LIST: 0.95},
    ),
}
ROWS |= {f"changed_{name}": row for name, row in CHANGED.items()}
DEPENDENCIES = {"axios": "1", "ky": "1", "ofetch": "1", "node-fetch": "2", "some-router": "1", "lodash": "4"}


def _file(name: str) -> str:
    return f"web/{name}" if name.endswith(".tsx") else f"web/{name}.ts"


def _build(repo: Repo, db: Path, *mode: str) -> KnowledgeGraph:
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode])
    assert done.exit_code == 0, done.output
    return load(db)


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("requests") / "graph.db"


@pytest.fixture(scope="module")
def built(database: Path) -> KnowledgeGraph:
    root = database.parent
    repo = Repo(root / "repo")
    repo.write("package.json", json.dumps({"name": "web", "dependencies": DEPENDENCIES}))
    repo.write("server/main.py", ROUTES)
    for path, text in SHARED.items():
        repo.write(path, text)
    for name, (text, _) in ROWS.items():
        repo.write(_file(name), text + "\n")
    repo.commit("base")
    return _build(repo, database)


def _reached(graph: KnowledgeGraph, file: str) -> dict[str, float]:
    """Handler -> confidence, for each handler that a function of the file is linked to."""
    out = {}
    for edge in graph.get_edges(EdgeType.CALLS):
        if edge.source_id.startswith(f"{file}:") and edge.target_id.startswith("server/main.py:"):
            out[edge.target_id.split(":")[1]] = edge.confidence
    return out


@pytest.mark.parametrize("name", ROWS)
def test_the_sending_function_calls_the_handler(built: KnowledgeGraph, name: str) -> None:
    assert _reached(built, _file(name)) == ROWS[name][1]


def test_the_link_starts_at_the_function_that_sends(built: KnowledgeGraph) -> None:
    callers = {e.source_id for e in built.get_edges(EdgeType.CALLS) if e.target_id == "server/main.py:list_items:Function"}
    assert {"web/fetch.ts:send:Function", "web/made_in_a_class.ts:Shop.send:Method"} <= callers


CALL = 'import axios from "axios"\nexport const send = () => axios.get("/items")\n'
FULL = CALL.replace("/items", "/api/items")
MADE = 'import axios from "axios"\nexport const api = axios.create({ baseURL: "/api" })\n'
CALL_MADE = 'import { api } from "./made"\nexport const send = () => api.get("/items")\n'
SETS = 'import axios from "axios"\naxios.defaults.baseURL = "/api"\n'
#: A base address that one file sets for a client, and what the call of another file reaches. Which value holds depends on what
#: has run before the call: the link is there, and never certain.
SET_LATER: dict[str, tuple[dict[str, str], dict[str, float]]] = {
    "nowhere": ({"web/setup.ts": 'import axios from "axios"\naxios.defaults.timeout = 5\n', "web/send.ts": FULL}, {LIST: 0.95}),
    "a_path": ({"web/setup.ts": SETS, "web/send.ts": CALL}, {LIST: 0.6}),
    "another_server": ({"web/setup.ts": SETS.replace("/api", "https://other.example"), "web/send.ts": FULL}, {LIST: 0.6}),
    "unread": ({"web/setup.ts": SETS.replace('"/api"', "process.env.API"), "web/send.ts": FULL}, {LIST: 0.6}),
    "by_the_sender": ({"web/send.ts": SETS + CALL.split("\n", 1)[1]}, {LIST: 0.6}),
    "in_a_function": (
        {
            "web/setup.ts": 'import axios from "axios"\nexport function setup() {\n  axios.defaults.baseURL = "/api"\n}\n',
            "web/send.ts": CALL,
        },
        {LIST: 0.6},
    ),
    "for_the_tests": ({"web/src/setupTests.ts": SETS.replace("/api", "https://api.test"), "web/send.ts": FULL}, {LIST: 0.6}),
    "by_a_test": ({"web/setup.test.ts": SETS.replace("/api", "https://api.test"), "web/send.ts": FULL}, {LIST: 0.95}),
    "in_another_app": (
        {"admin/package.json": '{"name": "admin"}', "admin/setup.ts": SETS.replace("/api", "/admin"), "web/send.ts": FULL},
        {LIST: 0.6},
    ),
    "of_a_made_client": (
        {"web/made.ts": MADE, "web/setup.ts": 'import { api } from "./made"\napi.defaults.baseURL = "/v2"\n', "web/send.ts": CALL_MADE},
        {LIST: 0.6},
    ),
    "of_the_package_only": ({"web/made.ts": MADE, "web/setup.ts": SETS.replace("/api", "/v2"), "web/send.ts": CALL_MADE}, {LIST: 0.95}),
    "the_call_says_it_itself": (
        {"web/setup.ts": SETS.replace("/api", "/v2"), "web/send.ts": CALL.replace('"/items"', '"/items", { baseURL: "/api" }')},
        {LIST: 0.95},
    ),
}


def test_no_link_is_lost_where_the_options_may_change(tmp_path: Path) -> None:
    """Four methods on one path: too many to name them all, and the one that the code says stays."""
    repo = Repo(tmp_path / "repo")
    repo.write("web/package.json", json.dumps({"name": "web"}))
    routes = "".join(
        f'\n\n@app.{verb}("/api/orders/{{id}}")\ndef {verb}_order(id: int):\n    return id\n' for verb in ("get", "put", "patch", "delete")
    )
    repo.write("server/main.py", "from fastapi import FastAPI\n\napp = FastAPI()\n" + routes)
    repo.write("web/send.ts", 'import { log } from "winston"\nexport function send(id: number) {\n  const init = { method: "PUT" }\n  log(init)\n'
               "  return fetch(`/api/orders/${id}`, init)\n}\n")  # fmt: skip
    repo.write(
        "web/root.ts", 'const init: RequestInit = {}\ninit.signal = null\ninit.method = "GET"\nexport const send = () => fetch("/", init)\n'
    )
    repo.write("server/root.py", 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/")\ndef root():\n    return 1\n')
    repo.commit("base")
    graph = _build(repo, tmp_path / "graph.db")
    links = {(e.source_id.split(":")[0], e.target_id.split(":")[1], e.confidence) for e in graph.get_edges(EdgeType.CALLS)}
    assert {link for link in links if link[0].startswith("web/")} == {("web/send.ts", "put_order", 0.6), ("web/root.ts", "root", 0.6)}


def test_an_update_sees_an_object_change_in_another_file(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("web/package.json", json.dumps({"name": "web"}))
    repo.write("server/main.py", ROUTES)
    repo.write("web/send.ts", 'import { PATHS } from "./index"\nexport const send = () => fetch(PATHS.items)\n')
    repo.write("web/index.ts", 'export * from "./paths"\n')
    paths = 'export const PATHS = { items: "/api/items" }\n'
    for step, (more, sure) in enumerate([("", 0.95), ('PATHS.items = "/other"\n', 0.6), ("", 0.95)]):
        repo.write("web/paths.ts", paths + more)
        repo.commit(f"step {step}")
        graph = _build(repo, tmp_path / "graph.db", *(["--incremental"] if step else []))
        assert _reached(graph, "web/send.ts") == {LIST: sure}


@pytest.mark.parametrize("name", SET_LATER)
def test_a_base_address_that_another_file_sets(tmp_path: Path, name: str) -> None:
    files, reached = SET_LATER[name]
    repo = Repo(tmp_path / "repo")
    repo.write("web/package.json", json.dumps({"name": "web", "dependencies": DEPENDENCIES}))
    repo.write("server/main.py", ROUTES)
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    assert _reached(_build(repo, tmp_path / "graph.db"), "web/send.ts") == reached


def test_two_requests_on_one_line_that_differ_in_the_host_only(built: KnowledgeGraph) -> None:
    names = {n.name for n in built.iter_nodes() if n.kind == NodeKind.API_CALL and n.file_path == "web/two_hosts.ts"}
    assert names == {"GET /api/items", "GET other.example/api/items"}


def _unlisted(db: Path) -> dict[str, dict[str, int]]:
    """What the api_surface tool reads from the database: package -> file -> calls."""
    adapter = GraphStore(db)
    adapter.init_db(read_only=True)
    try:
        return _unlisted_clients(adapter)
    finally:
        adapter.close()


def test_a_package_that_is_no_known_client_is_named(built: KnowledgeGraph, database: Path) -> None:
    assert _unlisted(database) == {"some-router": {"web/unlisted.ts": 1, "web/unlisted_constant.ts": 1}}


def test_of_several_apps_with_the_same_route_the_own_one_answers(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    route = "export async function POST() {\n  return Response.json({})\n}\n"
    page = 'export const send = () => fetch("/api/text", { method: "POST" })\n'
    for app in ("shop", "shop-admin", "docs"):  # one name begins as another does
        repo.write(f"apps/{app}/package.json", json.dumps({"name": app, "dependencies": {"next": "15"}}))
        repo.write(f"apps/{app}/lib/send.ts", page)
    for app in ("shop", "shop-admin"):
        repo.write(f"apps/{app}/app/api/text/route.ts", route)
    repo.commit("base")
    graph = _build(repo, tmp_path / "graph.db")
    found = {(e.source_id.split("/")[1], e.target_id.split("/")[1], e.confidence) for e in graph.get_edges(EdgeType.CALLS)}
    assert found == {("shop", "shop", 0.95), ("shop-admin", "shop-admin", 0.95), ("docs", "shop", 0.6), ("docs", "shop-admin", 0.6)}


EXPRESS = """import express from "express"
const app = express()
const router = express.Router()
const checked = (next) => (req, res) => next(req, res)
app.get("/api/arrow", (req, res) => res.json([]))
app.post("/api/function", function (req, res) { res.json({}) })
app.get("/api/two", (req, res, next) => next(), (req, res) => res.json({}))
app.get("/api/wrapped", checked((req, res) => res.json({})))
router.route("/chained").get((req, res) => res.json({}))
app.use("/api", router)
function named(web) {
  web.get("/api/in_a_function", (req, res) => res.json({}))
}
named(app)
function wraps(web) {
  web.get("/api/wrapped_in_a_function", checked((req, res) => res.json({})))
}
wraps(app)
const held = (web) => {
  web.get("/api/in_an_arrow", (req, res) => res.json({}))
}
held(app)
class Api {
  start() {
    const own = express()
    own.get("/api/in_a_method", (req, res) => res.json({}))
  }
}
"""


@pytest.mark.parametrize(
    ("path", "method", "line", "column"),
    [
        ("arrow", "GET", 5, 22),
        ("function", "POST", 6, 26),
        ("two", "GET", 7, 48),
        ("wrapped", "GET", 8, 32),
        ("chained", "GET", 9, 29),
        ("in_a_function", "GET", 12, 32),
        ("wrapped_in_a_function", "GET", 16, 48),
        ("in_an_arrow", "GET", 20, 30),
        ("in_a_method", "GET", 26, 32),
    ],
)
def test_a_route_leads_to_the_function_written_in_its_place(tmp_path: Path, path: str, method: str, line: int, column: int) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", json.dumps({"name": "shop", "dependencies": {"express": "4"}}))
    repo.write("server.js", EXPRESS)
    repo.write("web/send.ts", f'export const send = () => fetch("/api/{path}", {{ method: "{method}" }})\n')
    repo.commit("base")
    graph = _build(repo, tmp_path / "graph.db")
    found = [graph.get_node(e.target_id) for e in graph.get_edges(EdgeType.CALLS) if e.source_id == "web/send.ts:send:Function"]
    assert [(n.file_path, n.start_line, (n.metadata or {}).get("handed")) for n in found if n is not None] == [("server.js", line, column)]


@pytest.mark.parametrize(
    ("handler", "sure"),
    [
        ("(req, res) => res.json({})", 0.95),
        ("() => new Response()", 0.95),
        ("asyncHandler(async (req, res) => res.json({}))", 0.6),
        ("asyncHandler(async () => load())", 0.6),
        ("createHandler(() => ({ db }))", 0.6),  # the options: nothing that is written there tells it from the one before
    ],
)
def test_a_function_that_is_handed_to_another_one_may_be_the_handler(tmp_path: Path, handler: str, sure: float) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", json.dumps({"name": "shop", "dependencies": {"express": "4"}}))
    repo.write("server.js", f'import express from "express"\nconst app = express()\napp.get("/api/x", {handler})\n')
    repo.write("web/send.ts", 'export const send = () => fetch("/api/x")\n')
    repo.commit("base")
    graph = _build(repo, tmp_path / "graph.db")
    assert [(e.target_id, e.confidence) for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)] == [("endpoint:GET:/api/x", 0.95)]
    assert [e.confidence for e in graph.get_edges(EdgeType.CALLS) if e.source_id == "web/send.ts:send:Function"] == [sure]
    generate_docs(graph, repo.path, tmp_path / "docs")
    pages = "".join(page.read_text() for page in sorted((tmp_path / "docs").rglob("*.md")))
    assert "GET /api/x" in pages and ("possibly `" in pages) is (sure < 0.95)


def test_an_update_wraps_the_handler_and_takes_it_out_again(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", json.dumps({"name": "shop", "dependencies": {"express": "4"}}))
    server = 'import express from "express"\nconst app = express()\napp.get("/api/x", {})\n'
    alone = "(req, res) => res.json([])"
    for step, (handler, sure) in enumerate([(alone, 1.0), (f"asyncHandler({alone})", 0.6), (alone, 1.0)]):
        repo.write("server.js", server.replace("{}", handler))
        repo.commit(f"step {step}")
        graph = _build(repo, tmp_path / "graph.db", *(["--incremental"] if step else []))
        assert [e.confidence for e in graph.get_edges(EdgeType.ROUTES_TO)] == [sure]


def test_an_app_inside_another_one_is_another_app(tmp_path: Path) -> None:
    """The root is an app, and so is a folder in it. Both have the route."""
    repo = Repo(tmp_path / "repo")
    for folder in ("", "admin/"):
        repo.write(f"{folder}package.json", json.dumps({"name": folder.strip("/") or "shop", "dependencies": {"next": "15"}}))
        repo.write(f"{folder}app/api/text/route.ts", "export async function GET() {\n  return Response.json({})\n}\n")
        repo.write(f"{folder}lib/send.ts", 'export const send = () => fetch("/api/text")\n')
    repo.commit("base")
    found = {
        (e.source_id.split(":")[0], e.target_id.split(":")[0], e.confidence)
        for e in _build(repo, tmp_path / "graph.db").get_edges(EdgeType.CALLS)
    }
    assert found == {("lib/send.ts", "app/api/text/route.ts", 0.95), ("admin/lib/send.ts", "admin/app/api/text/route.ts", 0.95)}


def test_an_address_with_an_unread_beginning_may_be_another_app(tmp_path: Path) -> None:
    """A route of the web app passes the request on to the api, which has the same route."""
    repo = Repo(tmp_path / "repo")
    for app in ("web", "api"):
        repo.write(f"apps/{app}/package.json", json.dumps({"name": app, "dependencies": {"next": "15"}}))
    repo.write("apps/api/app/api/text/route.ts", "export async function GET() {\n  return Response.json({})\n}\n")
    repo.write("apps/web/app/api/text/route.ts", "export async function GET() {\n  return fetch(`${process.env.API_URL}/api/text`)\n}\n")
    repo.commit("base")
    found = {(e.source_id, e.target_id, e.confidence) for e in _build(repo, tmp_path / "graph.db").get_edges(EdgeType.CALLS)}
    assert found == {("apps/web/app/api/text/route.ts:GET:Function", "apps/api/app/api/text/route.ts:GET:Function", 0.6)}


def test_every_known_client_names_its_documentation() -> None:
    assert all(client.docs.startswith("https://") for client in PACKAGES.values())


CLIENT = 'import axios from "axios"\nexport const api = axios.create({ baseURL: "BASE" })\n'
CALLER = 'import { api } from "./client"\nconst note = () => 1\nexport const send = () => { note(); return api.get("/items") }\n'


DEFAULTS = 'import axios from "axios"\naxios.defaults.baseURL = "BASE"\n'


@pytest.mark.parametrize("beside", [True, False], ids=["frontend_beside", "one_repository"])
def test_an_update_gives_what_a_build_gives(tmp_path: Path, beside: bool) -> None:
    """Three apps that send to one server. In one only the base address changes, in a file that sends nothing; in the next only the
    call, or its client; in the last only the address that all its requests share. Then only the server's route changes."""
    server = Repo(tmp_path / "server")
    web = Repo(tmp_path / "web") if beside else server
    frontend = ["--frontend", str(web.path)] if beside else []
    for app in ("base", "call", "shared"):
        web.write(f"{app}/package.json", json.dumps({"name": app, "dependencies": {"axios": "1", "some-router": "1"}}))
    for app in ("base", "call"):
        web.write(f"{app}/src/client.ts", CLIENT.replace("BASE", "/api"))
        web.write(f"{app}/src/shop.ts", CALLER)
    for n in range(9):
        web.write(f"base/src/pad{n}.ts", f"export const pad{n} = {n}\n")
        server.write(f"pad{n}.py", f"pad = {n}\n")
    if beside:
        web.commit("base")
    server.write("main.py", ROUTES)
    server.commit("base")

    def links(name: str, *mode: str) -> set[tuple[EdgeType, str, str, float]]:
        db = tmp_path / name / "graph.db"
        done = CliRunner().invoke(cli, ["build", "--repo", str(server.path), *frontend, "--db", str(db), "--verbose", *mode])
        assert done.exit_code == 0 and "falling back" not in done.output, done.output
        # every kind: a file must not lose its other links because a handler it reaches has changed
        return {(e.type, e.source_id, e.target_id, e.confidence) for e in load(db).iter_edges() if e.type != EdgeType.MEMBER_OF}

    def sent(name: str) -> dict[str, object]:
        """Each request with all that is known of it."""
        return {n.id: n.metadata for n in load(tmp_path / name / "graph.db").iter_nodes() if n.kind == NodeKind.API_CALL}

    def reach(found: set[tuple[EdgeType, str, str, float]]) -> set[tuple[str, float]]:
        """The apps with a request that ends at the server's handler, and how sure that is."""
        ends = {(s, sure) for kind, s, target, sure in found if kind == EdgeType.CALLS and target == "main.py:list_items:Function"}
        return {(app, sure) for app in ("base", "call", "shared") for source, sure in ends if f"{app}/src/" in source}

    assert reach(links("kept")) == {("base", 0.95), ("call", 0.95)}
    push = CALLER.replace("./client", "some-router").replace("api.get", "api")
    shared, other = DEFAULTS.replace("BASE", "/api"), DEFAULTS.replace("BASE", "https://other.example")
    all_sure = {("base", 0.95), ("call", 0.95), ("shared", 0.95)}
    steps: list[tuple[dict[str, str], set[tuple[str, float]]]] = [
        (
            {
                "base/src/client.ts": CLIENT.replace("BASE", "/v2"),
                "call/src/shop.ts": CALLER.replace('"/items"', '"/nothing"'),
                "shared/src/setup.ts": other,
            },
            set(),
        ),
        (  # what the file that sets the address said is kept, though nobody reads it now: no file imports it, so it is not sure
            {
                "base/src/client.ts": CLIENT.replace("BASE", "/api"),
                "call/src/shop.ts": push,
                "shared/src/plain.ts": CALL.replace("/items", "/api/items"),
            },
            {("base", 0.95), ("shared", 0.6)},
        ),
        ({"call/src/shop.ts": CALLER, "shared/src/setup.ts": shared}, {("base", 0.95), ("call", 0.95), ("shared", 0.6)}),
        ({"shared/src/setup.ts": "export const nothing = 1\n"}, all_sure),
        ({"main.py": ROUTES.replace("/api/items", "/api/goods")}, set()),
        ({"main.py": ROUTES}, all_sure),
        ({"README.md": "No source file changes.\n"}, all_sure),
    ]
    for number, (texts, reached) in enumerate(steps):
        for path, text in texts.items():
            (web if "/" in path else server).write(path, text)
        for repo in {web, server}:
            if repo.git("status", "--porcelain"):
                repo.commit(str(number))
        updated, fresh = links("kept", "--incremental"), links(f"fresh{number}")
        assert reach(fresh) == reached, number
        assert updated == fresh, number
        assert sent("kept") == sent(f"fresh{number}"), number
        named = _unlisted(tmp_path / "kept" / "graph.db")
        assert named == _unlisted(tmp_path / f"fresh{number}" / "graph.db"), number
        assert set(named) == ({"some-router"} if push in texts.values() else set()), number


#: Files, their classes and the types in them name one another.
ANIMALS = {
    "web/animal.ts": """import { Dog } from "./dog"
export type Maybe<T> = T | null
export type Unboxed<T> = T extends Box<infer U> ? U : T
export type Nested<T> = T | Nested<Maybe<T>>
export type Rules<A, B = Dog> = { first: A } & { second: B }
export class Box<T> { constructor(public held: T) {} open(): T { return this.held } }
export class Animal { static made = 0; static make() { return new Animal() } friend: Maybe<Dog> = null; home; constructor() { this.home = new Box(1) } walk() { return this.home.open() } }
""",
    "web/dog.ts": """import { Animal, Box, type Maybe, type Nested, type Rules, type Unboxed } from "./animal"
export class Dog extends Animal { static make() { return new Dog() } bark() { return this.walk() } }
export const boxed = (dog: Maybe<Dog>, box: Box<Dog>, other: Unboxed<Box<Dog>>, pack: Nested<Dog>, rules: Rules<Dog>) => {
  dog?.bark(); box.open().bark(); pack.bark(); rules.first.bark(); rules.second.bark(); return other.walk()
}
""",
    "web/yard.ts": """import { useCallback } from "react"
import { Dog } from "./dog"
export function useYard() { const dog: Dog = new Dog(); return useCallback(() => dog.bark(), []) }
""",
}


def test_the_parsed_files_are_free_when_the_walk_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tracer holds the syntax tree of every file. The build frees them before its large steps, and it collects cycles
    rarely, so nothing may point back at the tracer, and no file at itself. In an update, too."""
    repo = Repo(tmp_path / "repo")
    repo.write("web/package.json", json.dumps({"name": "web", "dependencies": DEPENDENCIES}))
    repo.write("web/send.ts", CALL_MADE)
    repo.write("web/made.ts", MADE)
    repo.write(
        "web/schema.ts",
        'import { z } from "zod"; export const order = z.object({ id: z.string() });'
        "export function read(o: z.infer<typeof order>) { return o.id; }",
    )
    for path, text in ANIMALS.items():
        repo.write(path, text)
    repo.write(
        "web/members.js",
        """export function build(initialize) {
    const api = {};
    initialize(api);
    return api;
}
export function wrap() {
    const install = (api) => { api.hooks = { read: () => 1 }; };
    return install;
}
""",
    )
    repo.write(
        "web/member_user.js",
        """import { build, wrap } from './members';
export function use() { build(wrap()).hooks.read(); }
""",
    )
    repo.write("web/common.js", "const one = { open() { return 1 } }\nmodule.exports = one\nmodule.exports.more = () => one.open()\n")
    repo.write("web/common_user.js", "const { open, more } = require('./common')\nexports.run = () => { open(); more() }\n")
    repo.commit("base")
    tracers: list[weakref.ref[TsCallTracer]] = []
    cached_walkers: list[bool] = []
    run = TsCallTracer.run

    def watched(self: TsCallTracer, files: set[str] | None = None, *, constructors: Mapping[str, str | None] | None = None) -> int:
        tracers.append(weakref.ref(self))
        added = run(self, files, constructors=constructors)
        cached_walkers.append(bool(self._callable_walkers))
        return added

    texts: set[bytes] = set()

    def of_these_files(one: object) -> bool:
        """A place in one of them: it keeps the whole tree. Other tests leave trees of theirs in the caches of the server."""
        if type(one) is not Node:
            return False
        while one.parent is not None:
            one = one.parent
        return one.text in texts

    def holders() -> Iterator[object]:
        # On CPython 3.12.3 inspecting _asyncio twice after awaiting a Future can
        # loop over its free list. Its Python namespace is tracked separately.
        native = sys.modules.get("_asyncio")
        for held in gc.get_objects():
            if held is native:
                continue
            yield held
            if type(held) is dict:
                # A module cache of just strings and Nodes can itself be untracked.
                yield from (value for value in held.values() if type(value) is dict and not gc.is_tracked(value))

    monkeypatch.setattr(TsCallTracer, "run", watched)
    gc.collect()
    gc.disable()
    try:
        for number, how in enumerate(((), ("--incremental",)), 1):
            texts.update(path.read_bytes() for path in (repo.path / "web").iterdir() if path.suffix in {".js", ".ts"})
            _build(repo, tmp_path / "graph.db", *how)
            assert cached_walkers[0]
            assert [tracer() for tracer in tracers] == [None] * number
            retained = Counter(type(held).__name__ for held in holders() if any(map(of_these_files, gc.get_referents(held))))
            assert not retained
            repo.write("web/animal.ts", ANIMALS["web/animal.ts"] + f"export const more{number} = new Animal()\n")
            repo.commit("more")
    finally:
        gc.enable()


@pytest.mark.parametrize(
    "source",
    [
        """class Shop { constructor() { this.log = function () { return 1; }; } }
module.exports = Shop;
""",
        """const util = require('util');
class Base { count() { return 1; } }
function Shop() {}
util.inherits(Shop, Base);
Shop.prototype.log = function () { return this.count(); };
module.exports = Shop;
""",
    ],
    ids=("constructor-receiver", "inherited-prototype"),
)
def test_member_installations_release_their_modules_and_classes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write("shop.js", source)
    repo.write("use.js", "const Shop = require('./shop');\nfunction use() { return new Shop().log(); }\nmodule.exports = use;")
    repo.commit("installed class members")
    tracers: list[weakref.ref[TsCallTracer]] = []
    modules: list[weakref.ref[Module]] = []
    classes: list[weakref.ref[ClassInfo]] = []
    let_go = TsCallTracer.let_go

    def watched(tracer: TsCallTracer) -> None:
        tracers.append(weakref.ref(tracer))
        for module in tracer.modules.values():
            if module is not None:
                modules.append(weakref.ref(module))
                classes.extend(weakref.ref(info) for info in (*module.classes.values(), *module.class_infos.values()) if info is not None)
        let_go(tracer)

    monkeypatch.setattr(TsCallTracer, "let_go", watched)
    gc.collect()
    gc.disable()
    try:
        _build(repo, tmp_path / "graph.db")
        assert tracers and modules and classes
        assert all(ref() is None for ref in (*tracers, *modules, *classes))
    finally:
        gc.enable()


def test_what_is_found_out_inside_a_file_goes_with_its_walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """All of it together was most of what a large project needed. What many files ask of one that is through is found out once more, not for each,
    and what one of its variables holds not again at all."""
    repo = Repo(tmp_path / "repo")
    repo.write("web/package.json", json.dumps({"name": "web"}))
    state = "export class Log { write() {} }\n"
    for number in range(9):
        state += f"export let make{number} = () => new Log()\nexport function set{number}(f: any) {{ make{number} = f }}\n"
        own = f"let log = make{number}()\n  if (again) {{ log = make{number}() }}\n  if (log instanceof Log) {{ log.write() }}"
        text = f'import {{ Log, make{number} }} from "./a_state"\nexport function use(again: boolean) {{\n  {own}\n}}\n'
        repo.write(f"web/use{number}.ts", text)
    repo.write("web/a_state.ts", state + "export function first() { make0().write() }\n")
    repo.commit("base")
    alive: list[int] = []  # when a walk begins: files that are through and of which it is still held, and the places kept beside an answer
    marks: list[tuple[bool, weakref.ref[Marks]]] = []  # each time that a file is gone through for them: is it the one that the nine ask?
    followed: list[str] = []  # each time that it is found out what a variable holds
    walk, mark, follow = TsCallTracer._walk, Marks.__init__, Flow._follow

    def watched(self: TsCallTracer, m: Module) -> _Walker:
        notes = sum(len(flow.path) for flow in gc.get_objects() if type(flow) is Flow and flow.done)
        alive.append(sum(held() is not None for is_asked, held in marks if not is_asked) + notes)
        return walk(self, m)

    def counted(self: Marks, root: Node) -> None:
        marks.append((root.text is not None and root.text.startswith(b"export class Log"), weakref.ref(self)))
        mark(self, root)

    monkeypatch.setattr(TsCallTracer, "_walk", watched)

    def noted(self: Flow) -> None:
        followed.append(self.name)
        follow(self)

    monkeypatch.setattr(Marks, "__init__", counted)
    monkeypatch.setattr(Flow, "_follow", noted)
    graph = _build(repo, tmp_path / "graph.db")
    assert alive == [0] * 10
    assert [is_asked for is_asked, _ in marks].count(True) == 2  # for itself, and once for the nine
    assert followed.count("make0") == 1
    assert len([edge for edge in graph.get_edges(EdgeType.CALLS) if edge.target_id.endswith("Log.write:Method")]) == 10


def test_what_a_block_binds_is_kept_while_its_file_is_walked_and_given_as_a_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A walk writes the types that it finds into what it is given."""
    repo = Repo(tmp_path / "repo")
    repo.write("web/package.json", json.dumps({"name": "web"}))
    bodies = {"Only": "{ class Only {} }", "x": "{ let x = 1; function read() { return x } return read }"}
    repo.write("web/a.ts", "".join(f"export function f{name}() {body}\n" for name, body in bodies.items()))
    repo.commit("base")
    tracers: list[TsCallTracer] = []
    monkeypatch.setattr(TsCallTracer, "let_go", lambda tracer: tracers.append(tracer))
    _build(repo, tmp_path / "graph.db")
    tracer = tracers[0]
    m = next(m for m in tracer.modules.values() if m is not None and m.path.endswith("a.ts"))
    for name, body in bodies.items():
        start = m.source.index(body.encode())
        block = m.tree.root_node.named_descendant_for_byte_range(start, start + len(body))
        given = tracer.walker(m).block_scope(block)
        before = given[name]
        given[name] = ("written by a walk",)
        assert tracer.walker(m).block_scope(block)[name] == before and tracer._blocks[m.path]
        tracer._through(tracer.walker(m))
        assert m.path not in tracer._blocks
