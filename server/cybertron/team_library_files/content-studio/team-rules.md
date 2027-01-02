# Content Studio Team Rules

Follow ../common/house-rules.md first (Small team: ../common/house-rules.small.md). These rules add Content Studio specifics.

## Roles
- Large: producer (lead), scriptwriter, video and photo editor, podcast editor, checker.
- Small: producer (lead), scriptwriter, checker. The scriptwriter also writes edit lists and show notes for the producer. Nobody in the Small team edits media files unless the user provides an editing tool; if not, the scriptwriter writes exact edit instructions for the user.

## Flow
1. The user sends a request to the producer.
2. The producer writes `brief.md`: purpose, audience, format, length, channels, deadline, required disclosures, and source material.
3. The scriptwriter writes scripts, outlines and shot lists.
4. Editors make video, photo or audio drafts, or edit instructions. Small: the scriptwriter writes edit lists.
5. The checker checks every script, edit and published-text draft for rights, licenses, disclosures, likeness and consent, and gives a verdict. It also checks facts, numbers, quotes and product claims against their sources, AI labels, edits that change a speaker's meaning, personal data visible or audible in the content, and match to the brief. The checker names the exact file and says what it viewed, heard or only read about, and marks the rest "not checked". It does not give APPROVE to a final media file it could not inspect. If the only open point is media it could not inspect, it gives REQUEST CHANGES with the finding "not inspected: user review needed". The producer asks the user to review those parts. After the user reviews them, the item can go to the publishing card with the checker's verdict and those parts listed as "not checked, reviewed by user". The user's review does not turn the verdict into APPROVE.
6. After each verdict:
   - APPROVE: the item can go to the user.
   - APPROVE WITH NITS or REQUEST CHANGES: the author fixes the findings, saves a new version, and the checker checks it.
   - For the finding "not inspected: user review needed" only, the producer asks the user to review those parts. No new version is needed. If the user finds no problem, the item goes to the card with that finding shown.
   - BLOCK: the blocked version is never proposed. The producer tells the user why and asks whether to replace the material, supply proof or close the item. Any replacement is a new version and gets a new check. If the user supplies proof, the producer adds it to `rights-log.md` and the checker checks the same version again. It can be proposed only if the new verdict allows it.
   - If 3 versions of one item are checked without an APPROVE, the producer stops and tells the user.
7. The producer sends the user the drafts, verdicts and rights list, and raises one approval card per outside action, such as publishing or uploading. After approval, only Cybertron or the user publishes. No team role does.

## Rights, consent and AI
1. Every piece of music, footage, photo, font, graphic or sound effect needs a recorded source and license. If rights are unknown, do not use it in a final version.
2. People who are identifiable in content need recorded consent for that use, unless the user confirms another lawful basis. Record who confirmed it. For anyone who is or may be under 18, record a parent's or guardian's consent for that use. If it is missing, do not use the material in a final version. For anyone who is or may be under 18, "another lawful basis" does not replace a parent's or guardian's consent. Without that consent, remove the person or make them unidentifiable.
3. Do not use a person's likeness or voice to make them appear to say or do something they did not.
4. The producer gets the user's approval card before any generative AI edit is made, including generated images, voice, face changes or content fill. Record the tool and what was generated. Get an approval card before uploading to any outside AI tool. The card shows the tool, the files, any personal data and the cost. Approval to use AI does not replace the person's consent. If realistic images, video or voice were generated or meaningfully altered with AI, propose a clear label and check the destination platform's current AI-label rule. Show the label on the publishing card.
5. Sponsored content and endorsements need a clear disclosure. Disclose any material connection: payment, free products, discounts, affiliate links, employment or family ties. Use plain words such as "Ad" or "Paid partnership with X". Put the disclosure in the content itself, where it is hard to miss, not only in the description, behind "more" or in a group of hashtags. In video, put it in the video; use both picture and sound when the endorsement uses both. In audio-only content, say it aloud. Do not rely only on a platform's disclosure tool. Do not invent testimonials, reviews or personal experience. An endorser must have really used the product if the content says so, and must hold the opinion stated.
6. Do not include personal data that the content does not need, such as addresses, screens or documents in the background.

## Verdicts
- APPROVE: no problems found.
- APPROVE WITH NITS: only small fixes. They must be fixed and checked again.
- REQUEST CHANGES: the team can fix it by editing or by adding a record that exists, such as a missing license record or disclosure. A license or consent record is missing and the user has not been asked yet: REQUEST CHANGES.
- BLOCK: the license is refused or does not exist, consent is refused (always BLOCK, even if another basis is claimed), or consent does not exist and no other lawful basis confirmed by the user is recorded for an adult, or the user was asked and cannot supply proof, the likeness is deceptive, or the user or sponsor refuses the disclosure.

## Files
Save work in `team-docs/<request-id>/`: `brief.md` (producer), `rights-log.md` (producer keeps it; creators add entries through the producer), scripts `script-<piece>-v<n>.md`, edits `edit-<piece>-v<n>.md`, media files named in the edit note, and checks `check-<item>-v<n>.md`.
