# GEMA public service

A bring-your-own-key web page and streaming API over the GEMA pipeline, for one record per
request. AGPL-3.0-only.

The page opens on About (what GEMA is, privacy, batch use), then follows Visor's layout
(Settings, read-only Agents, Run). Its input fields, export
formats, pipeline flags and strings are the ones Visor uses (`metadata_enricher.ui_shared`
and `exporters/registry.py`), so what is added there appears in both.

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

Each request brings its own provider key; the server holds none. The page's request hashing
needs HTTPS or localhost.

## Providers and models

The page offers every preset of `config/providers.yaml` with a hosted HTTPS `base_url` (plus
`openai`), so a provider added there for Visor appears here too. Its `service:` block sets labels,
the `verified` mark (a real run has succeeded) and prefilled models. "Load models"
fetches the list from the provider with the caller's key; an id can also be typed. Per-model request settings are
in `metadata_enricher/llm/quirks.py`. Anthropic is left out: its OpenAI-compatible endpoint
refuses the temperature, and on some models the forced tool choice, that structured output sends.

## Without a key

`python -m service.tests.stub_llm 8099` answers like an OpenAI-compatible endpoint. Point the
`base_url` of the `opencode` provider in a copy of `config/providers.yaml` at
`http://127.0.0.1:8099/v1` and start the service with
`GEMA_SERVICE_PROVIDERS=/path/to/copy.yaml GEMA_SERVICE_ALLOW_LOOPBACK=1`.

## AWS dev deployment

`infra/` is a CDK app (stack `GemaPublicDev`, tagged `project=gema`, `env=dev`): CloudFront, then
one container Lambda behind a function URL with IAM auth, origin access control and response
streaming. There is no WAF or access logging; the only log group keeps one week.

Needs Node, Docker and a bootstrapped account. The library is newer than old CDK CLIs can read,
so run a current one through `npx`. From `service/infra`:

```bash
export AWS_PROFILE=<profile> AWS_REGION=us-west-2 BUILDX_NO_DEFAULT_ATTESTATIONS=1
alias cdk="npx --yes aws-cdk@2.1151.0"
cdk diff GemaPublicDev
cdk deploy GemaPublicDev      # prints Url, FunctionUrl, LogGroup
cdk destroy GemaPublicDev     # teardown
```

If jsii refuses its cache because `~/.cache/aws` is group-writable, also
`export JSII_RUNTIME_PACKAGE_CACHE=disabled`. `cdk destroy` leaves the pushed images in the CDK bootstrap ECR repository. Reserved
concurrency is 20 by default (`infra/cdk.json`), which needs an account quota of at least 120;
pass `-c reserved_concurrency=0` to turn it off. POST requests through CloudFront need an `x-amz-content-sha256` header
with the SHA-256 of the body (the page sends it).

### Custom domain

The public name is `gema.dataobservatory.net`. Like the other Data Observatory sites, the
`dataobservatory.net` zone is in a separate DNS account, so its records are made by hand there and
not by CDK. Placeholders: `<app-profile>` deploys this stack, `<dns-profile>` holds the zone.

1. Request the certificate once, in us-east-1 (CloudFront requires it there), and read its
   validation record:

   ```bash
   aws acm request-certificate --profile <app-profile> --region us-east-1 \
     --domain-name gema.dataobservatory.net --validation-method DNS --tags Key=project,Value=gema
   aws acm describe-certificate --profile <app-profile> --region us-east-1 \
     --certificate-arn <certificate-arn> \
     --query "Certificate.DomainValidationOptions[0].ResourceRecord"
   ```

2. In the DNS account, create that CNAME. It must stay, for renewals. ACM gives up on a request
   that is not validated within 72 hours; request again if so (the record stays the same).

3. When the certificate is `ISSUED`, deploy with both context values:

   ```bash
   cdk deploy GemaPublicDev -c domain_name=gema.dataobservatory.net \
     -c certificate_arn=<certificate-arn>   # prints SiteUrl, DistributionDomainName
   ```

   **Every later `diff` and `deploy` must pass both**, or the domain is removed from the
   distribution.

4. In the DNS account, create `A` and `AAAA` alias records for `gema.dataobservatory.net` that
   point at `<DistributionDomainName>`, alias hosted zone `Z2FDTNDATAQYW2` (CloudFront's fixed id):

   ```bash
   aws route53 change-resource-record-sets --profile <dns-profile> \
     --hosted-zone-id <zone-id> --change-batch '{"Changes":[
       {"Action":"CREATE","ResourceRecordSet":{"Name":"gema.dataobservatory.net","Type":"A",
        "AliasTarget":{"HostedZoneId":"Z2FDTNDATAQYW2","DNSName":"<DistributionDomainName>",
        "EvaluateTargetHealth":false}}},
       {"Action":"CREATE","ResourceRecordSet":{"Name":"gema.dataobservatory.net","Type":"AAAA",
        "AliasTarget":{"HostedZoneId":"Z2FDTNDATAQYW2","DNSName":"<DistributionDomainName>",
        "EvaluateTargetHealth":false}}}]}'
   ```

The `cloudfront.net` address keeps working. To remove the domain: delete the `A` and `AAAA`
records, deploy without the two context values, then delete the certificate and its CNAME.
`cdk destroy` does not delete the certificate or any DNS record.

## API

`POST /generate` takes JSON:

- `resource`: any of `url`, `title`, `description`, `doi`, `publisher`, `frequency`,
  `fetched_content`, `context_hints`, with at least one of `url`, `title`, `description`. The page
  is fetched only when there is a `url` and no `fetched_content`. `EXCLUDED_FIELDS` in
  `models.py` turns a field off.
- `provider` (see `GET /options`), `model` and `api_key`.
- Optional `exports` (`datacite`, `croissant`, `dataverse`). The Dataverse Subject is "Other"
  unless `classify_subject` is true, which makes one more LLM call on the caller's key.
- Optional `orcid_client_id` with `orcid_client_secret` (both or neither).

It returns server-sent events: `progress`, `heartbeat`, then `result` or `error`.

`GET /options` gives what the page builds itself from: providers, fields, formats and strings.
`POST /agents` with `provider` and `model` gives the agents and pipeline flags as they run with
them. `POST /models` with `provider` and `api_key` lists the provider's model ids.

## Settings

| Variable | Default | |
|---|---|---|
| `GEMA_SERVICE_HOST` / `GEMA_SERVICE_PORT` | `127.0.0.1` / `8080` | Listen address |
| `GEMA_SERVICE_CONFIG` | `config/agents.yaml` | Agents |
| `GEMA_SERVICE_PROVIDERS` | `config/providers.yaml` | Provider endpoints |
| `GEMA_SERVICE_ALLOW_LOOPBACK` | unset | `1` accepts `http://127.0.0.1` endpoints (stubs only) |
| `GEMA_SOURCE_URL` | the GitHub repository | The page's source-code link; set it to the deployed source |

A run has a 240 s deadline and the request a 270 s limit. If work outlives either, the process
exits (run it under something that restarts it) so it cannot continue into another request.
Locally that also drops any other request in flight.

## Tests

`make test-service` (stub endpoint, no key, no paid calls).
