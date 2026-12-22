# GEMA public service

A bring-your-own-key web page and streaming API over the GEMA pipeline, for one record per
request. AGPL-3.0-only.

## Run locally

```bash
make install-service
make service                      # http://127.0.0.1:8080
```

or in a container, from the repository root:

```bash
docker build -f service/Dockerfile -t gema-service .
docker run --rm -p 127.0.0.1:8080:8080 gema-service
```

Each request brings its own OpenCode or OpenRouter key; the server holds none. The page's
request hashing needs HTTPS or localhost.

## Without a key

`python -m service.tests.stub_llm 8099` answers like an OpenAI-compatible endpoint. Point the
`base_url` of the `opencode` provider in a copy of `config/agents.yaml` at it and start the
service with `GEMA_SERVICE_CONFIG=/path/to/copy.yaml`.

## API

`POST /generate` takes JSON: `resource` (`url`, optional `title`, `description`, `doi`,
`context_hints`), `provider`, `model` (see `GET /options`), `api_key`, optional `exports`
(`datacite`, `croissant`) and `orcid_client_id` with `orcid_client_secret` (both or neither).
It returns server-sent events: `progress`, `heartbeat`, then `result` or `error`.

## Settings

| Variable | Default | |
|---|---|---|
| `GEMA_SERVICE_HOST` / `GEMA_SERVICE_PORT` | `127.0.0.1` / `8080` | Listen address |
| `GEMA_SERVICE_CONFIG` | `config/agents.yaml` | Agents and provider endpoints |
| `GEMA_SOURCE_URL` | the GitHub repository | The page's source-code link; set it to the deployed source |

A run has a 240 s deadline and the request a 270 s limit. If work outlives either, the process
exits (run it under something that restarts it) so it cannot continue into another request.
Locally that also drops any other request in flight.

## Tests

`make test-service` (stub endpoint, no key, no paid calls).
