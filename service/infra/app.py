"""CDK entry point.

Context: ``stage`` (default ``Dev``), ``reserved_concurrency`` (0 is off), and for a custom
domain ``domain_name`` with ``certificate_arn`` (an issued ACM certificate in us-east-1).
"""

from __future__ import annotations

import aws_cdk as cdk

from service.infra.stack import GemaPublicStack


def main() -> None:
    app = cdk.App()
    stage = str(app.node.try_get_context("stage") or "Dev")
    reserved = app.node.try_get_context("reserved_concurrency")
    GemaPublicStack(
        app,
        f"GemaPublic{stage}",
        reserved_concurrency=int(reserved or 0) or None,
        domain_name=app.node.try_get_context("domain_name") or None,
        certificate_arn=app.node.try_get_context("certificate_arn") or None,
        tags={"project": "gema", "env": stage.lower()},
    )
    app.synth()


if __name__ == "__main__":
    main()
