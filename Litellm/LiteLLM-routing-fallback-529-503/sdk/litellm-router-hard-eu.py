"""
Claude Opus 5.5 on Amazon Bedrock: HARD EU-FIRST routing (LiteLLM SDK Router).
"EU unless EU returns errors." Proxy equivalent: ../proxy/litellm-config-hard-eu.yaml

The primary alias pool (claude-opus-5-5) is EU only, so 100% of normal traffic
goes through the eu. profile, with one warm prompt cache. Each other geo is a
separate alias reached only through an ordered `fallbacks` chain:
EU -> US -> JP -> AU -> global. LiteLLM moves to the next alias only after the
current alias has used its retries and its deployments are in cooldown, so
cross-geo cache writes happen only after a move to another geo.

Amazon Bedrock selects the Region that processes each request, within the
profile's geography (worldwide for global.). To see where your requests were
processed, read `inferenceRegion` in the model invocation logs.

No data-residency constraint is assumed: failover sends requests outside the EU.

Credentials: set LITELLM_ROLE_ARN to a role to assume, or leave it unset to use
your calling credentials. Tested with the versions in ../requirements.txt.

Run:
    pip install -r ../requirements.txt
    python litellm-router-hard-eu.py
"""

import asyncio
import os

from litellm import Router
from litellm.router import RetryPolicy

ROLE_ARN = os.environ.get("LITELLM_ROLE_ARN")  # optional


def deployment(alias: str, profile: str, entry_region: str, geo: str, tier: str) -> dict:
    params = {
        "model": f"bedrock/{profile}",
        "aws_region_name": entry_region,
        "timeout": 300,  # above the p99 of your longest generations
        # requestMetadata appears in Bedrock invocation logs, next to inferenceRegion
        "requestMetadata": {
            "app": "litellm-sdk",
            "alias": alias,
            "geo": geo,
            "tier": tier,
            "entry_region": entry_region,
        },
    }
    if ROLE_ARN:
        params["aws_role_name"] = ROLE_ARN
    return {"model_name": alias, "litellm_params": params}


model_list = [
    # Primary: EU only, called from two entry Regions. The fallback chain covers
    # the case where both return errors.
    deployment("claude-opus-5-5", "eu.anthropic.claude-opus-5-5", "eu-central-1", "eu", "primary"),
    deployment("claude-opus-5-5", "eu.anthropic.claude-opus-5-5", "eu-west-1", "eu", "primary-entry2"),
    # Routing aliases: same model, one geo each, reached only via the fallbacks chain.
    deployment("claude-opus-5-5-us", "us.anthropic.claude-opus-5-5", "us-east-1", "us", "route-1"),
    deployment("claude-opus-5-5-jp", "jp.anthropic.claude-opus-5-5", "ap-northeast-1", "jp", "route-2"),
    # AU is the last geographic profile before global.
    deployment("claude-opus-5-5-au", "au.anthropic.claude-opus-5-5", "ap-southeast-2", "au", "route-3"),
    # Last resort: global profile, two entry Regions.
    deployment("claude-opus-5-5-global", "global.anthropic.claude-opus-5-5", "eu-central-1", "global", "last-resort"),
    deployment("claude-opus-5-5-global", "global.anthropic.claude-opus-5-5", "us-east-1", "global", "last-resort"),
]

retry_policy = RetryPolicy(
    RateLimitErrorRetries=3,           # 429
    ServiceUnavailableErrorRetries=5,  # 503
    InternalServerErrorRetries=3,      # 500
    TimeoutErrorRetries=2,
    # A 529 surfaces as APIError, which has no RetryPolicy field: it uses num_retries.
)

router = Router(
    model_list=model_list,
    routing_strategy="simple-shuffle",  # spreads load across the two EU entries
    num_retries=5,
    retry_after=1,
    allowed_fails=2,
    cooldown_time=30,
    retry_policy=retry_policy,
    enable_pre_call_checks=True,
    fallbacks=[
        {"claude-opus-5-5": [
            "claude-opus-5-5-us",
            "claude-opus-5-5-jp",
            "claude-opus-5-5-au",
            "claude-opus-5-5-global",
        ]}
    ],
    # With several gateway workers, share cooldown state through Redis:
    #   redis_host=..., redis_port=..., redis_password=...
)


async def main():
    resp = await router.acompletion(
        model="claude-opus-5-5",
        messages=[{"role": "user", "content": "Reply with one word: ok"}],
    )
    print("served by deployment:", resp._hidden_params.get("model_id"))
    print(resp.choices[0].message.content)
    # To see where the request was processed, read inferenceRegion from the
    # Bedrock invocation log in the entry Region, filtered by requestMetadata.


if __name__ == "__main__":
    asyncio.run(main())
