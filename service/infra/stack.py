"""Dev deployment: CloudFront in front of one Lambda function URL (IAM auth, streaming).

The function serves both the page and the API. Nothing records request bodies: there are no
access logs, and the only log group holds the service's own redacted messages.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aws_cdk import CfnOutput, Duration, IgnoreMode, RemovalPolicy, Stack
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

_REPO = Path(__file__).resolve().parents[2]


def _ignore_patterns() -> list[str]:
    """The Dockerfile's allowlist, applied to CDK's copy of the build context too."""
    lines = (_REPO / "service" / "Dockerfile.dockerignore").read_text().splitlines()
    return [line for line in lines if line and not line.startswith("#")]


class GemaPublicStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        reserved_concurrency: int | None = None,
        domain_name: str | None = None,
        certificate_arn: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if bool(domain_name) != bool(certificate_arn):
            raise ValueError("set both domain_name and certificate_arn, or neither")

        log_group = logs.LogGroup(
            self,
            "Logs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        function = lambda_.DockerImageFunction(
            self,
            "Service",
            code=lambda_.DockerImageCode.from_image_asset(
                str(_REPO),
                file="service/Dockerfile",
                exclude=_ignore_patterns(),
                ignore_mode=IgnoreMode.DOCKER,
                platform=ecr_assets.Platform.LINUX_AMD64,
            ),
            architecture=lambda_.Architecture.X86_64,
            memory_size=1024,
            # Above the service's own 270 s request limit.
            timeout=Duration.seconds(300),
            log_group=log_group,
            reserved_concurrent_executions=reserved_concurrency,
        )
        url = function.add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.AWS_IAM,
            invoke_mode=lambda_.InvokeMode.RESPONSE_STREAM,
        )
        # The origin access control grants CloudFront both lambda:InvokeFunctionUrl and
        # lambda:InvokeFunction, scoped to this distribution.
        distribution = cloudfront.Distribution(
            self,
            "Distribution",
            comment=f"GEMA public service ({construct_id})",
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
            # The certificate is requested outside this stack: CloudFront needs it in
            # us-east-1, and the DNS zone that validates it is in another account.
            domain_names=[domain_name] if domain_name else None,
            certificate=(
                acm.Certificate.from_certificate_arn(self, "Certificate", certificate_arn)
                if certificate_arn
                else None
            ),
            minimum_protocol_version=(
                cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021 if domain_name else None
            ),
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.FunctionUrlOrigin.with_origin_access_control(
                    url,
                    # Heartbeats arrive every 10 s, well inside this.
                    read_timeout=Duration.seconds(60),
                ),
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                # Compression would buffer the event stream.
                compress=False,
            ),
        )
        CfnOutput(self, "Url", value=f"https://{distribution.distribution_domain_name}")
        if domain_name:
            CfnOutput(self, "SiteUrl", value=f"https://{domain_name}")
            CfnOutput(
                self, "DistributionDomainName", value=distribution.distribution_domain_name
            )
        CfnOutput(self, "FunctionUrl", value=url.url)
        CfnOutput(self, "LogGroup", value=log_group.log_group_name)
