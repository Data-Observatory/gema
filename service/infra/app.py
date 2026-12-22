"""CDK entry point. Context: ``stage`` (default ``Dev``), ``reserved_concurrency`` (off)."""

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
        reserved_concurrency=None if reserved is None else int(reserved),
        tags={"project": "gema", "env": stage.lower()},
    )
    app.synth()


if __name__ == "__main__":
    main()
