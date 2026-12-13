"""
Prompt caching with Amazon Bedrock cross-Region inference (CRIS): what happens
to cache writes and reads when the same prompt goes through different
geographic profiles.

It answers:
  Q1. Is a prompt cache entry reused when the same prompt goes through another
      geographic profile, or is the prefix written again?
  Q2. Within the TTL window, if traffic returns to the original profile, is the
      original entry still read?

METHOD
------
Each call sends an identical large prompt with an explicit cache checkpoint
(cache_control: ephemeral). We read two usage fields LiteLLM surfaces for
Bedrock:
    cache_creation_input_tokens  -> a cache WRITE happened (new entry)
    cache_read_input_tokens      -> a cache READ happened (entry reused)
We also read the Region that processed each call (inferenceRegion) from Bedrock
model invocation logs, matched by a unique requestMetadata trace tag.

Interpretation:
  WRITE  => no entry for this prefix was available where the request ran.
  READ   => the prefix was already cached there.
The Amazon Bedrock prompt caching documentation describes this behaviour: a
request processed in another Region writes a new entry instead of reading one.

PREREQS: model invocation logging enabled in the entry regions used below
(see enable_bedrock_invocation_logging.py) so inferenceRegion can be resolved.

Run:
    pip install -r ../requirements.txt
    python litellm-sdk-cris-prompt-cache-test.py
"""

import time
import json
import uuid

import boto3
from litellm import completion
from aws_bedrock_token_generator import provide_token

BASE = "anthropic.claude-opus-5-5"
LOG_GROUP = "/aws/bedrock/model-invocations"

# A large, STABLE prefix (identical every call) so the same cache checkpoint is
# reused. Opus cache minimum is ~1024 tokens; this is comfortably above it.
STABLE_PREFIX = (
    "You are a research assistant for an analytics team.\n"
    "Reference context (do not summarise, just hold in context):\n"
    + ("Historical note: markets fluctuate; past performance is not indicative "
       "of future results. " * 220)
)


def call(prefix_geo: str, entry_region: str):
    """One cached call. Returns (tag, usage_dict)."""
    tag = f"cache-{uuid.uuid4().hex[:12]}"
    token = provide_token(region=entry_region)
    messages = [
        {"role": "system", "content": [
            {"type": "text", "text": STABLE_PREFIX,
             "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "Reply with exactly one word: ok"},
    ]
    r = completion(
        model=f"bedrock/{prefix_geo}.{BASE}",
        messages=messages,
        aws_region_name=entry_region,
        api_key=token,
        requestMetadata={"trace_tag": tag, "test": "prompt-cache-cris",
                         "geo": prefix_geo, "entry": entry_region},
    )
    u = r.usage
    return tag, {
        "write": getattr(u, "cache_creation_input_tokens", 0) or 0,
        "read": getattr(u, "cache_read_input_tokens", 0) or 0,
        "prompt": u.prompt_tokens,
    }


def inference_region(tag: str, entry_region: str, *, attempts=10, delay=20):
    """Resolve inferenceRegion for a tag from invocation logs (entry region)."""
    logs = boto3.client("logs", region_name=entry_region)
    start = int((time.time() - 600) * 1000)
    for _ in range(attempts):
        try:
            evs = logs.filter_log_events(logGroupName=LOG_GROUP, startTime=start,
                                         filterPattern=f'"{tag}"', limit=10)["events"]
        except Exception:
            evs = []
        for e in evs:
            rec = json.loads(e["message"])
            if rec.get("requestMetadata", {}).get("trace_tag") == tag:
                return rec.get("inferenceRegion") or rec.get("region")
        time.sleep(delay)
    return "(unresolved)"


def show(label, tag, usage, entry, resolve=True):
    served = inference_region(tag, entry) if resolve else "(skipped)"
    kind = "WRITE" if usage["write"] else ("READ" if usage["read"] else "none")
    print(f"  {label:34} entry={entry:14} region={served:16} "
          f"{kind:5} write={usage['write']:5} read={usage['read']:5}")
    return served


def main():
    print("=" * 78)
    print("PROMPT CACHE UNDER CRIS -- empirical probe")
    print("=" * 78)

    # --- EXPERIMENT A: same profile, repeated calls ---------------------------
    # Fire several identical calls on the SAME profile. The first is a WRITE;
    # the rest are READs while the entry is reused. A WRITE reappearing
    # mid-sequence means a new entry was written.
    print("\n[A] Same profile (eu), repeated calls -- expect 1 write, then reads\n"
          "    within the TTL window:")
    first_tag, first_u = call("eu", "eu-west-1")
    a_regions = [show("A1 (cold build expected)", first_tag, first_u, "eu-west-1")]
    for i in range(2, 7):
        time.sleep(2)  # nosemgrep: arbitrary-sleep
        t, u = call("eu", "eu-west-1")
        a_regions.append(show(f"A{i}", t, u, "eu-west-1"))

    # --- EXPERIMENT B: other geographic profiles, same prompt (Q1) ------------
    # The eu entry exists (written in A). Send the same prompt through other
    # geographic profiles. A full WRITE there => the entry is not shared and
    # the call pays the write rate. A READ => the entry was reused.
    print("\n[B] Other geographic profiles, SAME prompt -- is the eu cache entry\n"
          "    reused (READ) or written again (WRITE)?")
    for geo, entry in [("us", "us-east-1"), ("jp", "ap-northeast-1"),
                       ("au", "ap-southeast-2")]:
        t, u = call(geo, entry)
        show(f"B {geo}", t, u, entry)

    # --- EXPERIMENT C: return to eu within TTL (Q2) ---------------------------
    print("\n[C] Return to eu within TTL -- is the original eu cache still warm?")
    t, u = call("eu", "eu-west-1")
    show("C eu (return)", t, u, "eu-west-1")

    print("\n" + "=" * 78)
    print("How to read the WRITE/READ column:")
    print("  * eu calls READ after the first => the entry is reused while")
    print("    requests stay on the same profile, within the TTL.")
    print("  * calls through other geographic profiles WRITE afresh => the entry")
    print("    is not shared; the first call there pays the cache-WRITE rate (Q1).")
    print("  * the return to eu READs => the original entry is still there (Q2).")
    print("    A WRITE instead means a new entry was written; compare the region")
    print("    column and the TTL.")
    print("=" * 78)


if __name__ == "__main__":
    main()
