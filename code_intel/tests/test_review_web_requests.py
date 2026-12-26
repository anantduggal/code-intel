"""A review points to the forms that still use a handler's former response."""

from __future__ import annotations

from code_intel.review import flows
from code_intel.review.start import front

_GO = """package site

import (
    "encoding/json"
    "net/http"
)

type Context struct{}
func (c Context) Redirect(where string) {}
func (c Context) JSONRedirect(where string) {}
func (c Context) HTML(name string) {}
func (c Context) JSON(value string) {}

type Router struct{}
func (r Router) Get(path string, handler func(Context)) {}
func (r Router) HandleFunc(path string, handler func(Context)) Router { return r }
func (r Router) Methods(method ...string) {}
func (r Router) Handle(path string, handler http.Handler) {}
func (r Router) Post(path string, handler func(Context)) {}
func (r Router) Group(path string, register func()) {}

type Page struct{}
func (p Page) Execute(w http.ResponseWriter, value string) {}
var view Page

func merge(c Context) { c.Redirect("/issue") }
func save(c Context) { c.Redirect("/saved") }
func own(c Context) { c.Redirect("/settings/own") }
func page(c Context) { c.HTML("empty") }
func other(c Context) { c.HTML("other") }
func change(w http.ResponseWriter, r *http.Request) {
    if r == nil { json.NewEncoder(w).Encode("ok"); return }
    if r.Method == "OPTIONS" { view.Execute(w, "options"); return }
    view.Execute(w, "ok")
}
func show(w http.ResponseWriter, value string) { view.Execute(w, value) }
func writeJSON(w http.ResponseWriter, value string) { json.NewEncoder(w).Encode(value) }
func twice(w http.ResponseWriter, r *http.Request) { show(w, "ok") }
func note(r *http.Request) {}
func allowed(r *http.Request) bool { return r != nil }
func logged(w http.ResponseWriter, r *http.Request) { show(w, "log") }
func guarded(w http.ResponseWriter, r *http.Request) { show(w, "guard") }
func ordinary(c Context) { c.JSON("old value") }
func grouped(c Context) { c.Redirect("/scope") }
func shared(c Context) { c.Redirect("/shared") }

func routes(m Router) {
    m.HandleFunc("POST /issues/{id}/merge", merge)
    m.HandleFunc("/settings/{thing}", save).Methods("POST")
    m.Handle("/wrapped", http.HandlerFunc(change))
    m.Get("/settings/recent", other)
    m.Post("/settings/recent", other)
    m.Get("/settings/own", page)
    m.Post("/settings/own", own)
    m.Post("/ordinary", ordinary)
    m.Group("/scope", func() { m.Post("/grouped", grouped) })
    m.Post("/shared/a", shared)
    m.Post("/shared/b", shared)
    m.Post("/shared/c", shared)
    m.Post("/shared/d", shared)
    m.Handle("/two", http.HandlerFunc(twice))
    m.Handle("/v2/two", http.HandlerFunc(twice))
    m.Handle("/log", http.HandlerFunc(logged))
    m.Handle("/guard", http.HandlerFunc(guarded))
}
"""
_PYTHON = """from flask import Flask, render_template, jsonify
from fastapi import Depends, FastAPI

app = Flask(__name__)
@app.post("/cart")
def add():
    return render_template("done.html")

api = FastAPI()
def auth():
    return "user"
@api.post("/dependency")
def dependency():
    return render_template("done.html")
"""
_RUST = """use axum::{Router, routing::post, response::{Html, IntoResponse}, Json};
async fn publish() -> impl IntoResponse { Html("posted") }
fn app() { Router::new().route("/posts/{id}", post(publish)); }
"""
_TYPESCRIPT = """import { Hono } from "hono";
import express from "express";
const app = new Hono();
const update = (c) => c.html("page");
app.post("/ts", update);
const expressApp = express();
function pay(req, res) { return res.render("pay", { total: 1 }); }
expressApp.post("/checkout", pay);
"""
_DJANGO = """from django.urls import path
from django.shortcuts import redirect, render

def cart(request):
    return render(request, "cart.html", {"total": 1})

def ordered(request):
    return redirect("/")

def receipt(request):
    return render(request, "receipt.html", {"total": 2, "tax": 1})

urlpatterns = [
    path("django-cart", cart, name="cart"),
    path("ordered", ordered, name="ordered"),
    path("receipt", receipt, name="receipt"),
]
"""
_TAGS = """<form method="post" action="{{.Link}}/merge"></form>
<form method="post" action="/settings/peg"></form>
<form method="post" action="/settings/recent"></form>
<form method="post" action="/wrapped"></form>
<form method="post" action="{{ url_for('cart.add') }}"></form>
<form method="post" action="/posts/5"></form>
<form method="post" action="/ts"></form>
<form method="post" action="/ordinary"></form>
<form method="post" action="https://example.com/issues/5/merge"></form>
<form method="post" action="/scope/grouped"></form>
<form method="post" action="/elsewhere/grouped"></form>
<form method="post" action="/shared/a"></form>
<form method="post" action="/two"></form>
<form method="post" action="/v2/two"></form>
<form method="post" action="/log"></form>
<form method="post" action="/guard"></form>
<form method="post" action="/checkout"></form>
<form method="post" action="/django-cart"></form>
<form method="post" action="/dependency"></form>
<form method="post" action="{% url 'ordered' %}"></form>
<form method="post" action="{% url 'receipt' %}"></form>
"""


def test_forms_still_post_to_the_handler_when_its_answer_changes(git_repo):
    repo = git_repo("site")
    for name, text in {
        "go.mod": "module example.com/site\n\ngo 1.22\n",
        "main.go": _GO,
        "app.py": _PYTHON,
        "routes.rs": _RUST,
        "app.ts": _TYPESCRIPT,
        "urls.py": _DJANGO,
        "settings.py": 'ROOT_URLCONF = "urls"\n',
        "package.json": '{"name":"site","dependencies":{"hono":"4.0.0","express":"5.1.0"}}',
        "templates/page.tmpl": _TAGS,
        "templates/empty.html": '<form method="post"></form>\n',
        "templates/pay.ejs": '<form method="post" action="/ts"></form>\n',
    }.items():
        repo.write(name, text)
    repo.commit("page responses")
    repo.write(
        "main.go",
        _GO.replace('c.Redirect("/issue")', 'c.JSONRedirect("/issue")')
        .replace('c.Redirect("/saved")', 'c.JSONRedirect("/saved")')
        .replace('c.Redirect("/settings/own")', 'c.JSONRedirect("/settings/own")')
        .replace('c.Redirect("/scope")', 'c.JSONRedirect("/scope")')
        .replace('c.Redirect("/shared")', 'c.JSONRedirect("/shared")')
        .replace('view.Execute(w, "ok")', 'json.NewEncoder(w).Encode("ok")')
        .replace('show(w, "ok")', 'writeJSON(w, "ok")')
        .replace('show(w, "log")', 'note(r); show(w, "log")')
        .replace('show(w, "guard")', 'if !allowed(r) { return }; show(w, "guard")')
        .replace('"old value"', '"new value"'),
    )
    repo.write(
        "app.py",
        _PYTHON.replace('render_template("done.html")', 'jsonify({"added": True})', 1).replace(
            "def dependency():", "def dependency(user: str = Depends(auth)):"
        ),
    )
    repo.write("routes.rs", _RUST.replace('Html("posted")', 'Json("posted")'))
    repo.write("app.ts", _TYPESCRIPT.replace('c.html("page")', "c.json({updated: true})").replace("{ total: 1 }", "{ total: 1, tax: 2 }"))
    repo.write(
        "urls.py",
        _DJANGO.replace('{"total": 1}', '{"total": 1, "tax": 2}')
        .replace('return redirect("/")', 'return render(request, "done.html", {})')
        .replace('{"total": 2, "tax": 1}', '{"total": 2}'),
    )
    repo.commit("JSON responses")

    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        assert report.context is not None
        endpoints = {node.name for routes in report.context.hix.routes.values() for node in routes}
        assert all(any(name.endswith(f"/{page}") for name in endpoints) for page in ("checkout", "django-cart", "dependency")), endpoints
        found = front(report.context)
        assert not found.failed, found.failed
    requests = {(p.path, p.lines[0]): p.claims for p in found.places if "handler whose HTTP contract changed" in p.claims}
    expected = {("templates/page.tmpl", n) for n in (1, 2, 4, 5, 6, 7, 10, 13, 14, 20, 21)}
    assert set(requests) == expected | {("templates/empty.html", 1), ("templates/pay.ejs", 1)}, requests
    assert "may reach" in requests["templates/page.tmpl", 1]
