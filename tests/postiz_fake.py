"""In-memory fake of the Postiz public API, with the v2.25.3 behaviours the factory depends on.

Modelled from postiz-cf source, not from guesses:
- POST /posts type=draft creates a DRAFT and starts no workflow; type=update changes fields and never the state;
  type=now overwrites the date with the current time; schedule/now start a workflow (posts.service.ts:1148-1215,
  posts.repository.ts:606-700). Only non-draft types are validated strictly (public.integrations.controller.ts:209-220).
- Postiz sanitizes content into HTML and sets settings.__type from the integration, so what GET /posts returns
  differs from what was sent.
- PUT /posts/:id/status leaves publishDate and content alone (posts.service.ts:1384-1406).
- GET /posts selects no media and projects recurring posts across the requested calendar range.
The Temporal worker is simulated by run_workflow(): guard first, then the chosen provider outcome.
"""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from math import ceil
import re
from typing import Any

import httpx

BASE = "https://postiz.test/api/public/v1"


@dataclass
class Call:
    method: str
    path: str
    body: Any
    params: dict[str, str]
    request: httpx.Request


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakePostiz:
    def __init__(self, respx_mock, integrations: dict[str, str], now: datetime) -> None:
        self.integrations = integrations
        self.now = now
        self.posts: dict[str, dict[str, Any]] = {}
        self.calls: list[Call] = []
        self.workflows: list[str] = []
        self.guard_denials: list[str] = []
        self.max_length = 1500
        self.faults: list[dict[str, Any]] = []
        # Called synchronously the instant a workflow would start (PUT status / now / schedule).
        self.on_workflow_start: Callable[[dict[str, Any]], None] = lambda post: None
        # The Postiz guard (patch P1): returns True to allow the send.
        self.guard: Callable[[dict[str, Any]], bool] = lambda post: True
        self._n = 0
        respx_mock.route(host="postiz.test").mock(side_effect=self.handle)

    # -- test controls -----------------------------------------------------------------------------------

    def fail(self, method: str, suffix: str, *, response: httpx.Response | None = None,
             exc: Exception | None = None, after_effect: bool = False, times: int | None = 1) -> None:
        """Fault on the next `times` matching requests (None = every one). after_effect=True applies the effect,
        then loses the reply."""
        self.faults.append({"method": method, "suffix": suffix, "response": response, "exc": exc,
                            "after": after_effect, "times": times})

    def edit(self, post_id: str, **fields: Any) -> None:
        """A human editing the post in the Postiz UI."""
        self.posts[post_id].update(fields)

    def add_recurring_post(self, post_id: str, *, at: datetime, integration_id: str, interval_in_days: int) -> None:
        self.posts[post_id] = {"id": post_id, "publishDate": _iso(at), "state": "QUEUE",
                               "content": "<p>Recurring post</p>", "intervalInDays": interval_in_days,
                               "integration": {"id": integration_id,
                                               "providerIdentifier": self.integrations[integration_id]}}

    def run_workflow(self, post_id: str, outcome: str = "published") -> None:
        post = self.posts[post_id]
        assert post_id in self.workflows, "no workflow was started for this post"
        if not self.guard(post):
            post["state"] = "ERROR"
            self.guard_denials.append(post_id)
        elif outcome == "published":
            post.update(state="PUBLISHED", releaseId=f"rel-{post_id}", releaseURL=f"https://social.test/{post_id}")
        elif outcome == "error":  # markUnconfirmed(): sent but not confirmed
            post["state"] = "ERROR"
        elif outcome == "error_live":  # PublishedWithError: live, then a later step failed
            post.update(state="ERROR", releaseId=f"rel-{post_id}", releaseURL=f"https://social.test/{post_id}")
        else:
            raise ValueError(outcome)

    def requests(self, method: str, path_re: str) -> list[Call]:
        return [c for c in self.calls if c.method == method and re.fullmatch(path_re, c.path)]

    def post_types(self) -> list[str]:
        return [c.body["type"] for c in self.requests("POST", "/posts")]

    # -- API ---------------------------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/public/v1")
        body = None
        if request.content and request.headers.get("content-type", "").startswith("application/json"):
            body = json.loads(request.content)
        self.calls.append(Call(request.method, path, body, dict(request.url.params), request))
        fault = next((f for f in self.faults if f["method"] == request.method and path.endswith(f["suffix"])), None)
        if fault:
            if fault["times"] is not None:
                fault["times"] -= 1
                if fault["times"] <= 0:
                    self.faults.remove(fault)
            if fault["exc"] and not fault["after"]:
                raise fault["exc"]
            if fault["response"] is not None and not fault["after"]:
                return fault["response"]
        response = self._route(request.method, path, body)
        if fault and fault["after"]:
            if fault["exc"]:
                raise fault["exc"]
            return fault["response"]
        return response

    def _route(self, method: str, path: str, body: Any) -> httpx.Response:
        if method == "POST" and path in ("/upload", "/upload-from-url"):
            self._n += 1
            return httpx.Response(200, json={"id": f"m{self._n}", "path": f"https://postiz.test/uploads/m{self._n}.jpg"})
        if method == "POST" and path == "/posts":
            return self._create(body)
        if method == "GET" and path == "/posts":
            return self._list()
        post = re.fullmatch(r"/posts/([^/]+)", path)
        if method == "DELETE" and post and post.group(1) in self.posts:
            post_id = post.group(1)
            del self.posts[post_id]
            return httpx.Response(200, json={"id": post_id})
        status = re.fullmatch(r"/posts/([^/]+)/status", path)
        if method == "PUT" and status:
            return self._status(status.group(1), body)
        return httpx.Response(404, json={"msg": f"unmodelled {method} {path}"})

    def _create(self, body: dict[str, Any]) -> httpx.Response:
        kind = body["type"]
        entry = body["posts"][0]
        integration_id = entry["integration"]["id"]
        if integration_id not in self.integrations:
            return httpx.Response(400, json={"msg": f"Integration with id {integration_id} not found"})
        value = entry["value"][0]
        content = f"<p>{value['content']}</p>"
        images = value["image"]
        if kind != "draft":
            if len(content) > self.max_length:
                return httpx.Response(400, json={"msg": "post is too long, please fix it"})
            if self.integrations[integration_id] == "gmb" and len(images) > 1:
                return httpx.Response(400, json={"msg": "Google My Business posts can only have one image"})
        existing = self.posts.get(value.get("id") or "")
        if kind in ("now", "schedule") and existing and existing["state"] == "PUBLISHED":
            return httpx.Response(400, json={"msg": "already published"})
        date = _iso(self.now) if kind == "now" else body["date"]
        fields = {"content": content, "image": images, "publishDate": date,
                  "settings": json.dumps({**entry["settings"], "__type": self.integrations[integration_id]}),
                  "integration": {"id": integration_id, "providerIdentifier": self.integrations[integration_id],
                                  "name": integration_id}}
        if existing:
            existing.update(fields)
            post = existing
            if kind == "draft":
                post["state"] = "DRAFT"
            elif kind != "update":
                post["state"] = "QUEUE"
        else:
            self._n += 1
            post = {"id": value.get("id") or f"post{self._n}", "releaseId": None, "releaseURL": None, "error": None,
                    # An update of an unknown id creates a QUEUE post (the schema default), never a DRAFT.
                    "state": "DRAFT" if kind == "draft" else "QUEUE", **fields}
            self.posts[post["id"]] = post
        if kind in ("now", "schedule"):
            self._start(post)
        return httpx.Response(200, json=[{"postId": post["id"], "integration": integration_id}])

    def _status(self, post_id: str, body: dict[str, Any]) -> httpx.Response:
        post = self.posts.get(post_id)
        if post is None:
            return httpx.Response(400, json={"msg": "Post not found"})
        post["state"] = "DRAFT" if body["status"] == "draft" else "QUEUE"
        if body["status"] == "schedule":
            self._start(post)
        return httpx.Response(200, json={"id": post_id, "state": post["state"]})

    def _start(self, post: dict[str, Any]) -> None:
        self.workflows.append(post["id"])
        self.on_workflow_start(post)

    def _list(self) -> httpx.Response:
        params = self.calls[-1].params
        start = datetime.fromisoformat(params["startDate"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(params["endDate"].replace("Z", "+00:00"))
        listed = []
        for post in self.posts.values():
            date = datetime.fromisoformat(post["publishDate"].replace("Z", "+00:00"))
            interval = post.get("intervalInDays")
            wire = {key: value for key, value in post.items() if key != "image"}
            if interval is None or interval < 1:
                if interval is not None or start <= date <= end:
                    listed.append(wire)
                continue
            step = timedelta(days=interval)
            occurrence = date + max(0, ceil((start - date) / step)) * step
            while occurrence <= end:
                listed.append({**wire, "publishDate": _iso(occurrence), "actualDate": wire["publishDate"]})
                if end - occurrence < step:
                    break
                occurrence += step
        return httpx.Response(200, json={"posts": listed})
