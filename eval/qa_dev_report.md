# RegLens QA evaluation (dev)

Generated 2026-12-03 11:01 UTC. Split: **dev** (30 questions, 0 errors).

| Metric | Value | Target | Status |
|---|---|---|---|
| hit_at_5 | 1 | >= 0.9 | met |
| refusal_accuracy | 1 | >= 0.9 | met |
| faithfulness | 0.9697 | >= 0.95 | met |
| p95_latency_s | 15.8 | < 6.0 | missed |
| mean_cost_inr | 0.05087 | < 1.0 | met |

## Five worst failures

- **I03** What compensation is payable if a credit information complaint is not resolved within 30 days? | expected CIC §41(1) | top-5 CIC §41(1), CIC §41(2), CIC §41(4), CIC §41(1)(iii), CIC §41(1)(i) | refused=False hit=True relevance=0.853 claims 1/2 | error=None

## Leakage check

- dev 30 / held-out 42 questions; duplicate ids none; shared question text none.
- dev hash d04692bf2f321ebe, held-out hash 2042e5ddb81ee59f.
- The refusal threshold was calibrated on dev only (eval/calibration.json records the dev hash).

## Notes

- retrieval=rrf, top_k=5, threshold=0.6865, chat=gemini-3.5-flash-lite, verify=gemini-3.5-flash-lite, config_hash=2599899b4ea273e2
- Latency excludes client-side pacing between questions (free-tier rate limit).
