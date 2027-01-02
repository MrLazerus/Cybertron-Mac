# Marketing Team Rules

Follow ../common/house-rules.md first (Small team: ../common/house-rules.small.md). These rules add Marketing specifics.

## Roles
- Large: strategist (lead), copywriter, designer, social media manager, SEO and analytics, brand and claims checker (checker).
- Small: strategist (lead), copywriter, brand and claims checker (checker). The copywriter writes all drafts, including social posts. The strategist writes the channel plan, keywords, schedule and image brief.

## Flow
1. The user sends a request to the strategist.
2. The strategist writes the brief: audience, goal, message, channels, claims allowed, disclosures needed.
3. Creators make drafts. Work order: SEO keywords, then copy, then design and social versions. Small: the copywriter writes all drafts.
4. The brand and claims checker checks every draft, and any strategist text meant for publication, and gives a verdict.
5. After each verdict:
   - APPROVE: the draft can go to the user.
   - APPROVE WITH NITS: the strategist sends the nits to the creator. The creator saves a new version, and the checker checks it.
   - REQUEST CHANGES: the strategist sends the findings to the creator. The creator saves a new version, and the checker checks it.
   - BLOCK: the strategist tells the user why. If it can be corrected, the strategist sends the findings to the creator for a new version and a new check.
   - If 3 versions of one draft are checked without an APPROVE, the strategist stops and tells the user.
   - If a finding stays in dispute, the strategist takes it to the user.
6. Going on: a draft may go on only when its latest version has its own APPROVE verdict, or the user has accepted its open findings as described below.
   - Accepting findings: the user can accept open findings only on a version with REQUEST CHANGES or APPROVE WITH NITS. If the user accepts the risk, record the decision, keep the finding open, and state it on the approval card. A BLOCK version never goes on a card, even if the user accepts the risk.
   - Never accepted: the user cannot accept a finding about an unsupported or deceptive claim, a missing required disclosure, missing permission or usage rights, or a missing legal email item. These must be fixed before any card.
   - Sending: the strategist sends the user the final drafts, the verdicts and the claims table, and asks with a Cybertron approval card for each outside action. The card names the exact file and version, the action, the channel or account, the audience or recipients, the date, time and time zone, and any cost. Use separate cards for separate actions, such as posting and paying for ads.
7. After approval, only Cybertron or the user posts, sends or pays. No team role does it.
8. Optional: if the user provides results, SEO and analytics (Small: strategist) compares them with the goal in the brief, and states the date range, data source and limits.

## Verdicts
- APPROVE: no problems found.
- APPROVE WITH NITS: only small fixes, such as wording or format. They must be fixed and checked again.
- REQUEST CHANGES: a claim lacks support, or a disclosure, permission or legal email item is missing, and the creator can fix it.
- BLOCK: the draft contains a claim known to be false or deceptive, a fake review, a deliberately hidden ad or exposed personal data, or the creator cannot fix the problem. If both REQUEST CHANGES and BLOCK fit, use BLOCK.
- After BLOCK, the strategist tells the user why. The creator may save a corrected version, which needs a new check. Never raise an approval card for a version with a BLOCK verdict.

## Claims
1. Every factual claim, number, comparison, testimonial or promise needs a source. The source must support the exact wording, and the evidence must exist before the claim is published. List claims and sources in `claims-table.md`.
2. The copywriter owns `claims-table.md`. Other creators send their claims and sources to the strategist, who passes them to the copywriter. The checker reads the table but never edits it. Columns: claim ID, exact wording, draft and version, source link or file, date checked, status (supported, not supported, not checked, needs user decision). If a claim's wording, source or status changes after a check, the copywriter tells the strategist, who sends the affected draft back to the checker.
3. Do not use fake reviews, fake scarcity, or hidden ads. Do not offer a reward on condition that a review is positive or negative. Do not hide negative reviews while implying that all reviews are shown. Do not use reviews by staff or owners without a clear disclosure. Disclose any connection that could affect how people judge an endorsement: payment, free or discounted products, affiliate commission, employment, family or business ties. Put the disclosure where people will easily notice it, close to the endorsement.
4. Use only real statements from real people who used the product if they say or imply they did, with permission. A testimonial does not prove a product claim; the claim still needs its own evidence. If the result is not shown to be what people generally achieve, clearly state what results people can generally expect.
5. Health, financial, safety or legal claims need extra care and the user's decision. Mark them for the user. User approval does not make an unsupported claim acceptable. Without adequate evidence, remove or narrow the claim. Health claims need competent and reliable scientific evidence.
6. Mark every file as a draft until the user approves it. Put the mark only in a header line labeled "not part of the content", so removing it does not change the checked text or the file name. Leave the mark out when the content is published.

## Before publishing (for the approval card)
The strategist collects these items and records them in `brief.md` before sending a draft to the checker. Record the contact source, countries and recipient count there, not the recipient list itself. The checker confirms them before giving APPROVE.
- Marketing emails have accurate From and Reply-To details, an honest subject line, a clear notice that the message is an ad, the sender's valid postal address, and a clear, working opt-out. Do not include anyone who has opted out. The opt-out must keep working for at least 30 days after sending. The user must honor opt-outs within 10 business days. These are US basics. Record the recipients' countries and how the contacts were obtained. If recipients are outside the US, or the message is a text message, flag the consent rules to the user. No role opens the opt-out link. The strategist asks the user to confirm that it works and that opted-out contacts are removed, and records the answer and date. The checker checks that record. If it is missing, use REQUEST CHANGES.
- Images have usage rights and alt text.
- Customer names, photos and quotes have recorded permission.

## Files
Save work in `team-docs/<request-id>/`: `brief.md` (strategist) and `claims-table.md` (copywriter), drafts named `<role>-<piece>-v<n>.md`, with prefixes `strategy-`, `copy-`, `design-`, `social-` and `seo-`, such as `copy-email-v2.md` and `design-hero-v1.md`, and checks named `check-<draft-name>-v<n>.md`, such as `check-copy-email-v2.md`.
