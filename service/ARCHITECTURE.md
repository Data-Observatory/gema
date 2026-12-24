# Public service architecture

One Lambda function behind CloudFront. No database, queue or file storage.

```mermaid
flowchart LR
    user["Browser<br/>(API key kept in the tab)"]

    subgraph aws["AWS, us-west-2"]
        cf["CloudFront<br/>HTTPS entry point"]
        fn["Lambda (container)<br/>web page + API + GEMA<br/>max 20 at once"]
        logs["CloudWatch Logs<br/>7 days, secrets redacted"]
        ecr["ECR<br/>container image"]
    end

    llm["LLM provider<br/>chosen by the user"]
    web["Resource web page"]
    reg["ROR / ISNI / ORCID / DOI<br/>public registries"]

    user -->|request + key| cf
    cf -->|signed request| fn
    fn -.->|progress and result stream| user
    fn -->|user's key| llm
    fn --> web
    fn --> reg
    fn --> logs
    ecr -->|image| fn
```

## AWS services

| Service | What it does here |
|---|---|
| CloudFront | Public address and HTTPS. Forwards to Lambda and signs each request. Caches nothing. |
| ACM (us-east-1) | Certificate for `gema.dataobservatory.net`, requested outside the stack. |
| Route 53 (DNS account) | Validation CNAME and `A`/`AAAA` aliases, made by hand; not part of the stack. |
| Lambda | Runs the whole app. Scales to zero when idle. Capped at 20 concurrent runs. |
| Lambda function URL | How CloudFront reaches Lambda, streaming the response. Rejects unsigned requests. |
| IAM | A role for the function (logging only) and permission for this CloudFront distribution to call it. |
| ECR | Stores the container image (the CDK bootstrap repository). |
| CloudWatch Logs | The only logs. No request bodies and no CloudFront access logs. |
| CDK / CloudFormation | Creates and removes all of the above (`infra/stack.py`). |

## One request

1. The browser sends the resource, provider, model and API key to CloudFront.
2. Lambda fetches the resource page, then GEMA runs its agents against the chosen provider.
3. Progress events stream back while it runs, followed by the result.
4. The key is discarded. Nothing is stored on the server.

## Not there yet

WAF rate limiting and batch processing. WAF for CloudFront must be created in us-east-1.

Deploy and teardown commands are in [README.md](README.md).
