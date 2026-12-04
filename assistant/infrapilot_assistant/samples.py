"""The team's sample apps for container sandboxes (plan step 7.4, decision 006).

A container sandbox builds the plan's Dockerfile, but never the user's code: the build context is
one of these small apps instead. Each one answers HTTP on the port in `PORT` with a short page, so
the sandbox can show that the image built, the task started and the port is reachable.

The apps match what the generated Dockerfiles expect (`package*.json` and `npm ci` for Node,
`requirements.txt` for Python, a module at the repo root for Go). They have no dependencies, so a
build downloads nothing but the base images.
"""

from __future__ import annotations

import json

PAGE = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Deployed by InfraPilot</title>"
        "</head><body style=\"font-family: system-ui, sans-serif; max-width: 40rem; margin: 4rem auto\">"
        "<h1>Your container is running</h1><p>InfraPilot built this {language} sample app with your Dockerfile "
        "and runs it on ECS Fargate as a sandbox. It is deleted automatically after 4 hours.</p></body></html>")

APPS: dict[str, dict[str, str]] = {
    "node": {
        "package.json": """{
  "name": "infrapilot-sample",
  "version": "1.0.0",
  "private": true,
  "scripts": {"start": "node server.js"}
}
""",
        "package-lock.json": """{
  "name": "infrapilot-sample",
  "version": "1.0.0",
  "lockfileVersion": 3,
  "requires": true,
  "packages": {
    "": {"name": "infrapilot-sample", "version": "1.0.0"}
  }
}
""",
        "server.js": """const http = require("http");
const page = %s;
http.createServer((req, res) => {
  res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
  res.end(page);
}).listen(Number(process.env.PORT), "0.0.0.0");
""" % json.dumps(PAGE.format(language="Node.js")),
    },
    "python": {
        "requirements.txt": "# The sample app needs nothing beyond the standard library.\n",
        "main.py": """import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = %r.encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(PAGE)


ThreadingHTTPServer(("0.0.0.0", int(os.environ["PORT"])), Handler).serve_forever()
""" % PAGE.format(language="Python"),
    },
    "go": {
        "go.mod": "module infrapilot-sample\n\ngo 1.22\n",
        "main.go": """package main

import (
	"net/http"
	"os"
)

const page = %s

func main() {
	http.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Write([]byte(page))
	})
	http.ListenAndServe("0.0.0.0:"+os.Getenv("PORT"), nil)
}
""" % ("`" + PAGE.format(language="Go") + "`"),
    },
}

# What each sample is started with, replacing the plan's own start command (which runs the user's app).
START = {"node": '["node", "server.js"]', "python": '["python", "main.py"]'}
