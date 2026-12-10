## Knowledge transfer

> Developers pass knowledge to each other via the following **five** channels.

| Channel | Transfer happens when | Trace | Metrics built on it |
|---|---|---|---|
| Code | A developer edits lines last written by another developer | `git blame` | Interactive churn, ownership, bus factor |
| Review | A reviewer reads and questions a change | Review comments, approvals | Review coverage, reviewer recommendation |
| Discussion | Developers ask and answer each other | Mailing lists, issues, Q&A | Developer networks, socio-technical congruence |
| Documentation | Rationale is written down for others | Docs, commit messages, comments | Expertise/onboarding models |
| Onboarding | Newcomers learn from core developers | Contributor trajectories | Onion model, turnover/knowledge loss |

> AI can break a channel in **four** ways.

| Fracture | What breaks | Type |
|---|---|---|
| Attribution | The recorded author did not write the line | Measurement |
| Comprehension | The author wrote or merged the line without understanding it | Measurement |
| Transfer | Editing someone's code no longer requires learning from them | Result|
| Discovery | How vulnerabilities are found and labelled changes | Result |

## Exposure

> Exposure is assigned per project and time window.

| Tier | Definition | Evidence |
|---|---|---|
| None | The window ends before mid-2021 (Copilot technical preview) | Date |
| Low | The project bans AI contributions and has no AI-attributed commits | Policy text, `windows.csv` |
| Mid | AI is allowed or unaddressed, no agent config files, and AI-attributed commits are below 5% | Policy text, `windows.csv` |
| High | Agent config files are committed (e.g., `AGENTS.md`), or AI-attributed commits are at least 5% | Repo tree, `windows.csv` |

## Research questions

> Each question depends on those preceeding.

| Label |Question | Answered with |
|---|---|---|
| RQA1 | At exposure *none*, is interactive churn stably associated with vulnerabilities across projects and windows? | PIC-F and AvgNAA-F against v-files |
| RQA2 | Do PIC and NAA shift with exposure, beyond what turnover and code ageing predict? | Observed over expected PIC |
| RQA3 | Does an interactive edit still reflect human interaction? | Share of (editor, previous author) pairs with a review or discussion link |
| RQA4 | Does the association from RQ1 weaken as exposure rises? | `Metric x exposure` interaction with dose-response |
| RQA5 | Does separating human and AI provenance restore the association? | Human→Human, Human→AI, AI→Human, AI→AI |
| RQB1 | Do other authorship-based metrics drift and decay the same way? | Ownership, bus factor, developer networks |

## Usage

```sh
python -m src.churn ffmpeg --extensions .c .h                        # churn
python -m src.churn ffmpeg --extensions .c .h --ichurn               # interactive churn
python -m src.churn ffmpeg --extensions .c .h --ichurn --window year # per-year windows
```
