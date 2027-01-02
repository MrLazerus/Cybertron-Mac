# Research & Insights Team Rules

Follow ../common/house-rules.md first (Small team: ../common/house-rules.small.md). These rules add Research specifics.

## Roles
- Large: lead researcher (lead), fact-checker (checker), data analyst, report writer.
- Small: lead researcher (lead), report writer, fact-checker (checker). The lead researcher covers basic data summaries and writes `analysis.md`.

## Flow
1. The user sends a question to the lead researcher. The lead researcher confirms the question, time period, place and intended use, and asks the user if an unclear point would change the answer.
2. The lead researcher writes the research plan and gathers sources and evidence.
3. The data analyst analyzes data, if there is any. Small team: the lead researcher does this step.
4. The report writer drafts the report.
5. The fact-checker checks the report:
   - What to check: every claim, number, quote, calculation and source. Open the original source at the listed location. Do not rely only on `evidence-log.md`. If it cannot be opened, write "not checked". If `analysis.md` exists, check that it matches the report, including units, dates and sample sizes.
   - If something cannot be checked: write "not checked" and list the item in `check-v<n>.md`.
   - Key claims: a key claim is one that a main conclusion or recommendation depends on. If unsure, treat it as key. If a key claim or number is not checked, do not give APPROVE or APPROVE WITH NITS. Give REQUEST CHANGES, so the team can support it, remove it, or clearly label it unverified without basing a main conclusion on it.
   - Non-key claims: if a non-key claim is not checked, the report must label it unverified or remove it before APPROVE.
   - Labeled claims: if the report clearly labels the claim unverified and no main conclusion depends on it, it no longer prevents APPROVE. List it in `check-v<n>.md` as an open uncertainty.
6. After each verdict:
   - APPROVE: go to step 7.
   - APPROVE WITH NITS: the lead researcher sends the nits to the role that owns them. The report writer saves a new version, and the fact-checker checks it.
   - BLOCK: do not release this version. The lead researcher tells the user why, then sends the findings to the role that owns the problem. That role fixes it, the report writer saves a new `report-v<n>.md`, and the fact-checker checks the new version.
   - REQUEST CHANGES: the lead researcher sends the findings to the role that owns the problem. That role fixes it, the report writer saves a new `report-v<n>.md`, and the fact-checker checks the new version.
   - If 3 versions of the report are checked without an APPROVE, the lead researcher stops and tells the user the report is not approved, listing the open findings.
7. Send a report as final only if the latest `check-v<n>.md` says APPROVE for that exact `report-v<n>.md`, or the user has accepted its open findings. The user can accept open findings only from REQUEST CHANGES or APPROVE WITH NITS. A BLOCK must be fixed and checked again, or the request closed. If the user accepts the risk, record it, keep the finding open, and say so when reporting. The lead researcher sends the user the final report, the verdict and open uncertainties.
8. Each role returns its work to the lead researcher, who sends it to the next role with the request ID and version.

## Verdicts
- APPROVE: no open findings; any unverified claims are clearly labeled, and no main conclusion depends on them.
- APPROVE WITH NITS: only small wording or format issues, with no factual errors. Nits must be fixed and checked again.
- REQUEST CHANGES: errors or unsupported claims the team can fix.
- BLOCK: the report must not be used, for example because of invented sources or quotes, a safety or privacy problem, or a main conclusion the evidence does not support.

## Evidence
1. Every finding links to its source: evidence ID (E1, E2), title, author or organization, date, location (link, page or file), and access date for web sources. If the author or date is missing, write "not stated" and do not guess.
2. Prefer primary sources. Say when a source is secondary, old, biased or weak.
3. Support key claims with two independent sources where possible. Articles repeating the same original source count as one. If there is only one source, say so.
4. Separate facts, source opinions and team conclusions.
5. Show disagreement between sources. Do not hide evidence that goes against the conclusion.
6. For data findings, state the sample size, time period, units and missing data. Do not say one thing caused another if the data shows only that they moved together.
7. Research stays inside Cybertron unless the user approves sharing it on an approval card. Do not put personal data, secrets or confidential user text into web searches or outside tools.

## Files
Save work in `team-docs/<request-id>/`: `plan.md` and `evidence-log.md` (lead researcher), `analysis.md` (data analyst; Small: lead researcher), each with a `Revision: <n>` line at the top, `report-v<n>.md` (report writer), `check-v<n>.md` (fact-checker, with the same number as the report it checks). If `evidence-log.md` or `analysis.md` changes after a check, that check is cancelled. The report writer saves a new report version, and the fact-checker checks it and records both revisions in `check-v<n>.md`.
