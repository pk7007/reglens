# Retrieval comparison (dev split)

| Mode | hit@5 | MRR | P@5 | R@5 | nDCG@5 | n |
|---|---|---|---|---|---|---|
| vector | 1 | 0.98 | 0.256 | 1 | 0.9852 | 30 |
| bm25 | 0.88 | 0.7867 | 0.2 | 0.88 | 0.8105 | 30 |
| rrf | 1 | 0.878 | 0.248 | 1 | 0.9084 | 30 |
| ensemble | 1 | 0.918 | 0.256 | 1 | 0.9379 | 30 |

## Top 5 for three demo queries

**How often must high-risk customers' KYC be updated?**

| Mode | Top 5 (doc §para) | best relevance |
|---|---|---|
| vector | KYC §42(1), KYC §41(1), KYC §42(5)(v), KYC §42(2), KYC §42(6) | 0.828 |
| bm25 | KYC §20(1), KYC §42(1), KYC §44(6), KYC §20(2), KYC §22(4) | 0.828 |
| rrf | KYC §42(1), KYC §20(1), KYC §42(2), KYC §44(6), KYC §65(8) | 0.828 |
| ensemble | KYC §42(1), KYC §20(1), KYC §42(2), KYC §44(6), KYC §65(8) | 0.828 |

**Into which account must a digital loan be disbursed?**

| Mode | Top 5 (doc §para) | best relevance |
|---|---|---|
| vector | CB_CREDIT §10(1), CB_CREDIT §10(2), CB_CREDIT §10(3), CB_CREDIT §9(3), CB_CREDIT §10 | 0.812 |
| bm25 | CB_CREDIT §10(1), CB_CREDIT §24(1), CB_CREDIT §10(2), CB_CREDIT §24(3), CB_CREDIT §6(2) | 0.812 |
| rrf | CB_CREDIT §10(1), CB_CREDIT §10(2), CB_CREDIT §10, CB_CREDIT §10(5), CB_CREDIT §7(3) | 0.812 |
| ensemble | CB_CREDIT §10(1), CB_CREDIT §10(2), CB_CREDIT §10, CB_CREDIT §10(5), CB_CREDIT §7(3) | 0.812 |

**What compensation is paid if a credit information complaint is not resolved in 30 days?**

| Mode | Top 5 (doc §para) | best relevance |
|---|---|---|
| vector | CIC §41(1), CIC §41(2), CIC §41(4), CIC §41(1)(iii), CIC §41(1)(i) | 0.841 |
| bm25 | CIC §41(1), CIC §41(3)#2, CIC §41(2), CIC §41(4), CIC §41(4)(e)(iv) | 0.841 |
| rrf | CIC §41(1), CIC §41(2), CIC §41(4), CIC §41(1)(iii), CIC §41(4)(c)(iv) | 0.841 |
| ensemble | CIC §41(1), CIC §41(2), CIC §41(4), CIC §41(1)(iii), CIC §41(4)(c)(iv) | 0.841 |

## Decision

- Default retrieval mode (config): rrf.
- Parity: our deterministic RRF hit@5=1 MRR=0.878 vs LangChain EnsembleRetriever hit@5=1 MRR=0.918 (ensemble higher).
- Best on dev by (hit@5, MRR): vector. Changing the default needs a decision: the refusal threshold was calibrated with the current mode and must be re-calibrated on dev after any switch.
- Dev split only; held-out numbers wait for the held-out run.
