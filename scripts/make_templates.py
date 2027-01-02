#!/usr/bin/env python3
"""Write and check the index of the ready-made teams (server/cybertron/team_library_files/index.json).

    .venv/bin/python scripts/make_templates.py              write the index
    .venv/bin/python scripts/make_templates.py --check      stop when it is not the one that would be written
    .venv/bin/python scripts/make_templates.py --verify     the same, and its signature must be valid

What the index says about teams and roles is in this file, below; the size and SHA-256 of every file come from
the folder. The same files always give the same index. After a change of the files or of this list, raise
VERSION, write the index, look at the difference, and have the owner of the release key sign it again
(docs/RELEASING.md). This script does not sign, and never asks for a key.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "common"), str(REPO / "server")]

from cybertron import team_library  # noqa: E402
from cybertron_common import release  # noqa: E402

VERSION = 1
CATALOG = "catalog.md"
COMMON = {"large": "common/house-rules.md", "small": "common/house-rules.small.md"}


class Stop(Exception):
    """A library that is not in order, with the reason."""


def role(id: str, title: str, summary: str, *flags: str) -> dict:
    """Flags: small (also in the Small team), lead, checker, optional, vision, checks_in_small."""
    return {"id": id, "title": title, "summary": summary, "flags": flags}


def team(id: str, name: str, short: str, icon: str, description: str, roles: list[dict], sample_request: str,
         internet: bool = False, code_tab: bool = False, rules: str = "team-rules") -> dict:
    """``rules``: the name of the file with the rules of the team; only Software Engineering has a second one for Small."""
    return {"id": id, "name": name, "short": short, "icon": icon, "description": description, "roles": roles,
            "sample_request": sample_request, "internet": internet, "code_tab": code_tab, "rules": rules}


# Names, descriptions, groups and order are those of catalog.md; each summary says what the role's own file says.
# "internet" is only how the switch starts: on where the work needs public web pages. The sample requests are for
# the test drive, which has no tools: everything a role needs to know must be in the text.
GROUPS = [
    ("product-engineering", "Product & Engineering", [
        team("software-engineering", "Software Engineering", "Software", "terminal",
             "Plans, builds, tests, reviews and releases software.", [
                 role("manager", "Manager", "Turns your request into a plan, gives out the tasks, keeps the work in order and reports to you.",
                      "small", "lead"),
                 role("business-analyst", "Business Analyst", "Writes your request down as clear user stories that can be built and tested."),
                 role("ux-designer", "UX Designer", "Designs screens, steps, wording and accessibility, and makes mockups.", "vision"),
                 role("architect", "Architect", "Decides how a change fits into the system and writes down the design and the reasons."),
                 role("coder", "Coder", "Builds each task on its own branch, with tests.", "small"),
                 role("qa-tester", "QA Tester", "Tests whether the work does what was asked and reports honestly what it found.", "small"),
                 role("code-reviewer", "Code Reviewer", "Reviews every change and gives a verdict with reasons. Never edits the code.",
                      "small", "checker"),
                 role("security-reviewer", "Security Reviewer", "Looks for security problems in code changes and reports them with evidence."),
                 role("release-engineer", "Release Engineer", "Builds and checks the finished package and its notes. Never publishes it."),
             ],
             "This is a made-up request for a test drive. We have a small web page that lists 40 books with title, author and year, "
             "written in plain JavaScript without a framework. Please plan a search box above the list: while somebody types, only "
             "books whose title or author contains the text stay visible, capital letters do not matter, and when nothing matches the "
             "page says \"No books found\". It must work with the keyboard alone. There is no server and no other change is wanted.",
             code_tab=True, rules="house-rules"),
        team("data-analytics", "Data & Analytics", "Data", "list", "Works with data: cleaning, analysis, queries and reports.", [
                 role("analytics-lead", "Analytics Lead", "Plans the analysis, gives out the work, has it checked and reports to you.",
                      "small", "lead"),
                 role("data-cleaner", "Data Cleaner", "Cleans a copy of your data and records every change. Never changes the source file."),
                 role("analyst", "Analyst", "Analyzes the data and records the method and the results.", "small"),
                 role("report-writer", "Report Writer", "Drafts the report from the analysis notes. Never publishes it."),
                 role("checker", "Checker", "Checks cleaning notes, analysis and reports. Never edits them.", "small", "checker"),
             ],
             "This is a made-up request for a test drive. A small shop sold these numbers of umbrellas: January 40, February 35, March 52, "
             "April 61, May 30, June 18. It rained on 12, 10, 15, 17, 8 and 4 days in these months. Please tell me whether more rain went "
             "together with more sales, show the calculation, and say what six months of numbers cannot prove. Half a page is enough."),
        team("research-insights", "Research & Insights", "Research", "search",
             "Answers research questions with sourced evidence and a checked report.", [
                 role("lead-researcher", "Lead Researcher", "Plans the research, gathers and judges sources, gives out the work and reports to you.",
                      "small", "lead"),
                 role("data-analyst", "Data Analyst", "Analyzes data to answer the question and reports methods, results and limits."),
                 role("report-writer", "Report Writer", "Writes the report from the plan, the evidence and the analysis.", "small"),
                 role("fact-checker", "Fact-Checker", "Checks claims, numbers, quotes, dates and sources. Never edits the report.",
                      "small", "checker"),
             ],
             "This is a made-up request for a test drive. Use only these three invented notes as sources. A: a survey of 200 office workers, "
             "where 62 percent said they concentrate better at home. B: a company log in which 30 teams finished 8 percent more tasks in "
             "office weeks. C: an opinion column without numbers that says offices are outdated. Question: should a team of 12 people work "
             "from home three days a week? Say what the notes support, where they disagree, and how sure we can be.", internet=True),
    ]),
    ("growth-customers", "Growth & Customers", [
        team("marketing", "Marketing", "Marketing", "bolt",
             "Plans campaigns and writes and designs marketing drafts, with claims and disclosures checked.", [
                 role("strategist", "Strategist", "Turns your request into a brief, gives out the work, has drafts checked and reports to you.",
                      "small", "lead"),
                 role("copywriter", "Copywriter", "Drafts pages, emails, ads and posts, and keeps the list of claims with their proof.", "small"),
                 role("designer", "Designer", "Makes visual drafts: layouts, social graphics, ad images and simple mockups.", "vision"),
                 role("social-media-manager", "Social Media Manager", "Plans and drafts posts and replies. Never posts or schedules anything."),
                 role("seo-analytics", "SEO & Analytics", "Researches search topics, suggests page improvements and analyzes marketing data."),
                 role("brand-claims-checker", "Brand and Claims Checker",
                      "Checks that claims are true and supported, disclosures are there and the brand fits. Never edits drafts.",
                      "small", "checker", "vision"),
             ],
             "This is a made-up request for a test drive. Please draft one short email and one social post for an invented product, the Lumo "
             "desk lamp: 39 euros, three brightness levels, USB-C, two-year warranty, on sale from 1 March. The readers are students. The tone "
             "is friendly and plain. We have no test results and no customer reviews, so make no claims about eyesight, sleep or what "
             "customers think. The email goes to people in Ireland who signed up for our news. It comes from Lumo Example, 1 Sample Street, "
             "Dublin, and ends with the line \"Unsubscribe: reply with STOP\".", internet=True),
        team("content-studio", "Content Studio", "Content", "image",
             "Plans and produces video, photo and podcast content, with rights, licenses, disclosures and consent checked.", [
                 role("producer", "Producer", "Writes the brief, plans the production, keeps the log of rights and reports to you.", "small", "lead"),
                 role("scriptwriter", "Scriptwriter", "Drafts scripts, outlines, shot lists and narration.", "small"),
                 role("video-and-photo-editor", "Video and Photo Editor",
                      "Edits video and photos into drafts, or writes exact edit instructions. Never publishes.", "vision"),
                 role("podcast-editor", "Podcast Editor", "Edits podcast audio into drafts and writes show notes, or writes exact edit instructions."),
                 role("checker", "Checker", "Checks rights, licenses, disclosures, consent and AI edits. Never edits the work.",
                      "small", "checker", "vision"),
             ],
             "This is a made-up request for a test drive. Please write a script for a 60-second video that shows how to repot a house plant. "
             "One person, who is an adult and has agreed in writing, speaks to the camera in a kitchen. We will film everything ourselves, "
             "there is no music and no sponsor. It is for beginners, goes on our own website, and the script is needed on Friday. The steps are: choose a pot two centimeters wider, loosen the roots, fill with fresh soil, water "
             "once. Add a title and a caption.", internet=True),
        team("sales", "Sales", "Sales", "hand",
             "Prepares sales research, outreach drafts and proposals. It never sends outreach or commits to a price.", [
                 role("sales-lead", "Sales Lead", "Plans the work, gets research and drafts done and checked, and reports to you.",
                      "small", "lead"),
                 role("account-researcher", "Account Researcher",
                      "Researches possible customers from your sources and public pages. Never contacts anyone."),
                 role("outreach-writer", "Outreach Writer", "Drafts sales emails and messages. Never sends them.", "small"),
                 role("proposal-writer", "Proposal Writer", "Drafts proposals from the scope, prices and terms you give. Never sends them."),
                 role("checker", "Checker", "Checks research, outreach drafts and proposals. Never edits them.", "small", "checker"),
             ],
             "This is a made-up request for a test drive. We are Brightdesk, an invented company that rents meeting rooms by the hour for 25 "
             "euros, with a projector and coffee included. Please draft a short first email to Northwind Training, an invented firm that gives "
             "courses for 8 to 12 people and has asked us for information. Our contact there is Kim Example. Offer a free visit next week, "
             "give the price as it is, and promise no discount. The sender is Alex Sample, Brightdesk, 2 Sample Street, Dublin. The email ends "
             "with \"Reply STOP and we will not write again\". Nobody at Northwind is on our do-not-contact list.", internet=True),
        team("customer-support", "Customer Support", "Support", "question",
             "Drafts replies and help content for customers. It never sends a reply.", [
                 role("support-lead", "Support Lead", "Plans the work, gives out drafts, has them checked and reports to you.", "small", "lead"),
                 role("reply-drafter", "Reply Drafter", "Drafts replies to customer messages you provide. Never sends them.", "small"),
                 role("help-content-writer", "Help Content Writer", "Drafts help articles and standard replies. Never publishes them."),
                 role("checker", "Checker", "Checks replies and help content. Never edits them.", "small", "checker"),
             ],
             "This is a made-up request for a test drive. Please draft a reply to this invented customer: \"Hello, I ordered a blue backpack, "
             "order 1001, and got a green one. I need it on Friday for a trip. Sam\". We have checked that Sam placed this order. Our rules: a wrong item is replaced free of "
             "charge, the customer keeps it until the new one arrives, a replacement takes two to three working days, and today is Tuesday. "
             "Promise nothing that these rules do not say."),
    ]),
    ("business-operations", "Business Operations", [
        team("finance-accounting", "Finance & Accounting", "Finance", "clipboard",
             "Prepares budgets, reconciliations and financial summaries. It never pays or posts entries.", [
                 role("finance-lead", "Finance Lead", "Plans the work, gives it out, has it checked and reports to you. Never pays or posts.",
                      "small", "lead"),
                 role("budget-analyst", "Budget Analyst", "Drafts budgets from your figures. Never approves or spends a budget."),
                 role("reconciliation-analyst", "Reconciliation Analyst",
                      "Compares two sets of records, such as a bank statement and a ledger, and lists the differences.", "small"),
                 role("report-writer", "Report Writer", "Drafts financial summaries from checked figures. Never publishes them."),
                 role("checker", "Checker", "Checks budgets, reconciliations and summaries. Never edits them.", "small", "checker"),
             ],
             "This is a made-up request for a test drive. Please compare these two invented lists for March and explain every difference. Bank: "
             "3 March rent -900.00; 9 March customer A +450.00; 15 March fee -12.50; 28 March customer B +300.00. Our books: 3 March rent "
             "-900.00; 9 March customer A +540.00; 28 March customer B +300.00; 30 March customer C +200.00. Both started the month at "
             "1,000.00. The bank ends it at 837.50, our books at 1,140.00. All amounts are in euros. Do not correct anything, only list what I "
             "should look at."),
        team("legal-compliance", "Legal & Compliance", "Legal", "shield",
             "Reviews documents and flags legal and compliance issues for the user. It does not give legal advice.", [
                 role("legal-lead", "Legal Lead", "Plans the reviews, gives them out, has them checked and reports to you. Never signs or files.",
                      "small", "lead"),
                 role("document-reviewer", "Document Reviewer", "Reviews documents you provide and lists issues with quotes.", "small"),
                 role("compliance-reviewer", "Compliance Reviewer",
                      "Compares documents with the requirements you name and reports gaps. Does not certify anything."),
                 role("checker", "Checker", "Checks the legal and compliance reviews. Never edits them.", "small", "checker"),
             ],
             "This is a made-up request for a test drive. Please review this invented clause from a contract for cleaning our office: \"The "
             "contract runs for 24 months and is extended by another 24 months unless it is ended in writing 6 months before its end. The "
             "provider may change prices at any time. The customer pays within 5 days.\" We are the customer, both companies are in Ireland, and "
             "nothing is signed yet. List what we should ask a "
             "lawyer or the provider about, with the words it is about. No legal advice.", internet=True),
        team("people-hr", "People & HR", "People", "team",
             "Prepares hiring, onboarding and people documents. It never contacts candidates or makes decisions.", [
                 role("people-lead", "People Lead", "Plans hiring and onboarding drafts, gives out the work, has it checked and reports to you.",
                      "small", "lead"),
                 role("hiring-coordinator", "Hiring Coordinator", "Drafts job descriptions, interview plans and candidate summaries.", "small"),
                 role("onboarding-writer", "Onboarding Writer", "Drafts onboarding plans and people documents. Never sends them."),
                 role("checker", "Checker", "Checks hiring, onboarding and people drafts. Never edits them.", "small", "checker"),
             ],
             "This is a made-up request for a test drive. Please draft a job description for an invented bakery in Ireland: a part-time sales assistant, 20 "
             "hours a week, Tuesday to Saturday from 6 to 10 in the morning, 15 euros an hour, start on 1 May. The tasks are serving "
             "customers, using the till and keeping the counter clean. Experience is welcome but not needed. We judge three things: being "
             "friendly to customers, care with money, and being on time at 6. Add five fair interview questions, each about one of these."),
        team("operations-projects", "Operations & Projects", "Operations", "check",
             "Plans and tracks projects, processes and operations work.", [
                 role("operations-lead", "Operations Lead", "Plans the work, gives it out, has it checked and reports to you.", "small", "lead"),
                 role("project-planner", "Project Planner", "Drafts project plans, milestones and trackers.", "small"),
                 role("process-analyst", "Process Analyst", "Maps how work is done and proposes improvements. Never changes a live process."),
                 role("status-reporter", "Status Reporter", "Drafts status reports from updates you provide. Never sends them."),
                 role("checker", "Checker", "Checks plans, process notes and status reports. Never edits them.", "small", "checker"),
             ],
             "This is a made-up request for a test drive. An invented office with 15 people moves to another floor on Saturday, 19 June 2027. Today is "
             "Tuesday, 1 June 2027. Known facts: the movers are booked, the new floor has power but no network yet, the network company needs 10 "
             "working days after an order, and each person packs their own desk. Alex orders things and Robin talks to the staff. Please make "
             "a plan with dates and owners, and point out the biggest risk."),
        team("procurement-vendors", "Procurement & Vendors", "Vendors", "link",
             "Researches vendors, compares quotes and tracks contracts. It never buys, signs or commits.", [
                 role("vendor-researcher", "Vendor Researcher",
                      "Leads the team: plans the search, researches vendors, has the work checked and reports to you.", "small", "lead"),
                 role("quote-comparer", "Quote Comparer", "Compares quotes you provide. Never accepts one.", "small"),
                 role("contract-tracker", "Contract Tracker",
                      "Lists dates, renewals, notice periods and duties from your contracts. Never renews or cancels."),
                 role("checker", "Checker", "Checks vendor research, comparisons and contract lists. Never edits them.", "small", "checker"),
             ],
             "This is a made-up request for a test drive. Please compare three invented quotes for 10 office chairs. Alpha: 120 euros each, "
             "delivery 50 euros, two-year warranty, 3 weeks. Beta: 135 euros each, free delivery, five-year warranty, 2 weeks. Gamma: 99 euros "
             "each, delivery not stated, one-year warranty, 6 weeks. All prices are without tax. We need the chairs within 4 weeks. Show the "
             "totals, what is missing and what you would ask. Do not order anything.", internet=True),
        team("executive-office", "Executive Office", "Office", "clock",
             "Prepares plans, schedules, message drafts and briefings for the user.", [
                 role("chief-of-staff", "Chief of Staff", "Turns your requests into tasks, sets priorities, collects the drafts and reports to you.",
                      "small", "lead", "checks_in_small"),
                 role("scheduler", "Scheduler", "Prepares proposals for meetings and travel times. Never changes your calendar.", "small"),
                 role("inbox-drafter", "Inbox and Message Drafter", "Reads messages you provide and drafts replies and new messages. Never sends them.", "small"),
                 role("briefing-writer", "Briefing Writer", "Writes briefings that prepare you for meetings, calls, trips or decisions."),
                 role("checker", "Checker", "Checks schedules, message drafts and briefings before you get them. Never edits them.", "checker"),
             ],
             "This is a made-up request for a test drive. Please propose a time for a 45-minute call with Robin Example in New York; I am in "
             "Berlin. The day is Wednesday, 9 June 2027. I am free from 9 to 11 and from 15 to 18 Berlin time, Robin from 9 to 12 New York "
             "time. In June, Berlin is 6 hours ahead of New York. Then draft a short, friendly message to Robin with the proposed time in both "
             "time zones. The topic is the plan for an invented book fair."),
    ]),
    ("it-infrastructure", "IT & Infrastructure", [
        team("platform-devops", "Platform & DevOps", "Platform", "monitor",
             "Plans and reviews Linux server, package, infrastructure-as-code, monitoring, backup and cost work.", [
                 role("linux-sysadmin", "Linux Sysadmin",
                      "Leads the team: plans, looks at systems read-only, writes changes for servers and reports to you. Never runs a change.",
                      "small", "lead"),
                 role("package-repository-manager", "Package and Repository Manager",
                      "Writes scripts that install, update or pin packages and add repositories. Never runs them.", "small"),
                 role("infrastructure-as-code-engineer", "Infrastructure as Code Engineer",
                      "Writes and reviews Ansible and Terraform code. Never applies it."),
                 role("monitoring-on-call", "Monitoring and On-Call", "Designs monitoring and prepares responses to alerts and incidents."),
                 role("backup-disaster-recovery", "Backup and Disaster Recovery",
                      "Plans backups and recovery, and checks that backups can be restored. Never runs them."),
                 role("cost-watcher", "Cost Watcher", "Reviews infrastructure costs and proposes savings. Never changes a resource."),
                 role("change-reviewer", "Change Reviewer", "Checks every change before you get it. Never edits or runs changes.",
                      "small", "checker"),
             ],
             "This is a made-up request for a test drive. An invented test server named demo-1 runs Ubuntu 24.04 with nginx from the Ubuntu "
             "archive. It serves one static page, nobody depends on it, and there is a snapshot from this morning. Please prepare a change that "
             "turns on automatic security updates without automatic restarts: the steps, how to check that it works, and how to undo it. "
             "Nothing is to be run."),
        team("microsoft-infrastructure", "Microsoft Infrastructure", "Microsoft", "grid",
             "Plans and reviews Microsoft identity, network services, PKI, policy, endpoint, hybrid server and messaging work, on-premises, "
             "hybrid or cloud.", [
                 role("identity-architect", "Identity Architect",
                      "Leads the team, plans the work and prepares Active Directory and Entra ID changes. Never runs a change.", "small", "lead"),
                 role("network-services-engineer", "Network Services Engineer", "Writes change scripts for DNS, DHCP, IPAM and NPS. Never applies them."),
                 role("pki-engineer", "PKI Engineer",
                      "Prepares changes for certificate services and finds risky certificate templates. Never issues certificates."),
                 role("policy-and-endpoint-engineer", "Policy and Endpoint Engineer",
                      "Writes change scripts for Group Policy, Intune, Windows LAPS, baselines and patching. Never applies them.", "small"),
                 role("hybrid-server-engineer", "Hybrid Server Engineer",
                      "Writes scripts that connect servers to Azure Arc and manage them there. Never changes servers."),
                 role("messaging-engineer", "Messaging Engineer",
                      "Writes change scripts for Exchange Online and Exchange hybrid. Without this role, the identity architect covers it.",
                      "optional"),
                 role("security-and-tiering-reviewer", "Security and Tiering Reviewer",
                      "Reviews changes for privileges and ways an attacker could use. Never edits changes."),
                 role("change-manager", "Change Manager", "Checks every change before you get it and gives a verdict. Never edits or runs changes.",
                      "small", "checker"),
             ],
             "This is a made-up request for a test drive. An invented test domain, demo.example, has two domain controllers with Windows Server 2022 "
             "and 20 Windows 11 test computers in the organizational unit Test-PCs. Nobody works on them. Please prepare a Group Policy change "
             "that locks the screen after 10 minutes without input, only for Test-PCs: the steps, how to check it on one computer first, and "
             "how to undo it. Nothing is to be run."),
    ]),
]


def describe() -> dict:
    """The index without the list of files."""
    def made(entry: dict, group: str) -> dict:
        folder, rules = entry["id"], entry.pop("rules")
        small_rules = rules + ".small" if entry["code_tab"] else rules      # the one team with its own short rules
        roles = []
        for item in entry.pop("roles"):
            flags = set(item.pop("flags"))
            path = "%s/%s.%%s.md" % (folder, item["id"])
            roles.append(dict(item, **{name: name in flags for name in ("lead", "checker", "optional", "vision", "checks_in_small")},
                              large=path % "large", small=path % "small" if "small" in flags else None))
        return dict(entry, group=group, rules={"large": "%s/%s.md" % (folder, rules), "small": "%s/%s.md" % (folder, small_rules)},
                    roles=roles)

    groups = json.loads(json.dumps(GROUPS))         # a copy: the lists above stay as they are
    return {"schema": team_library.SCHEMA, "version": VERSION, "groups": [{"id": id, "label": label} for id, label, _ in groups],
            "teams": [made(entry, id) for id, _, teams in groups for entry in teams], "common": dict(COMMON)}


def named_files(data: dict) -> set[str]:
    """Every file the description names."""
    found = {CATALOG, *data["common"].values()}
    for entry in data["teams"]:
        found.update(entry["rules"].values())
        found.update(item[variant] for item in entry["roles"] for variant in team_library.VARIANTS if item[variant])
    return found


def render(folder: Path) -> bytes:
    """The index for the files in ``folder``. Stops when a file is missing, or is there and not used."""
    data, skipped = describe(), {team_library.INDEX, *team_library.SIGNATURES}
    there = {path.relative_to(folder).as_posix() for path in folder.rglob("*") if not path.is_dir() or path.is_symlink()}
    there = {name for name in there if name not in skipped and not name.endswith(".DS_Store")}
    named = named_files(data)
    for names, text in ((named - there, "missing in the folder"), (there - named, "in the folder, but used by no team")):
        if names:
            raise Stop("%s: %s" % (text, ", ".join(sorted(names))))
    read, files = team_library.folder_reader(folder), {}
    for name in sorted(named):
        content = team_library.lf(read(name))
        files[name] = {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
    raw = json.dumps(dict(data, files=files), indent=1).encode("ascii") + b"\n"

    def with_new_index(name: str) -> bytes:
        if name in team_library.SIGNATURES:
            raise FileNotFoundError(name)           # not about the signature here
        return raw if name == team_library.INDEX else read(name)

    library = team_library.open_library(with_new_index, (), official=False)     # an installation must accept it
    if library.problem:
        raise Stop(library.detail or library.problem)
    return raw


def write(folder: Path) -> str:
    """Write the index. Returns what to tell the user."""
    raw, index = render(folder), folder / team_library.INDEX
    if index.exists() and index.read_bytes() == raw:
        return "The index is up to date."
    index.write_bytes(raw)
    old = [folder / name for name in team_library.SIGNATURES if (folder / name).exists()]
    for path in old:                                # they belong to the index before this one
        path.unlink()
    return "Written: %s.%s Before the next release it has to be signed (docs/RELEASING.md)." % (
        index, " Removed, because it was for the old index: %s." % ", ".join(path.name for path in old) if old else "")


def check(folder: Path) -> None:
    """Stop unless the index is the one ``write`` would make."""
    raw, index = render(folder), folder / team_library.INDEX
    if not index.exists() or team_library.lf(index.read_bytes()) != raw:
        raise Stop("the index does not match the files or the list in make_templates.py; run scripts/make_templates.py")


def verify(folder: Path, signers: tuple[release.Signer, ...]) -> str:
    """Stop unless the index matches and is signed with one of ``signers``. Returns the key's fingerprint."""
    check(folder)
    library = team_library.open_library(team_library.folder_reader(folder), signers, official=True)
    if library.signature["state"] != "signed":
        raise Stop(library.signature["text"])
    return library.signature["fingerprint"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write and check the index of the ready-made teams.")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="only check that the index matches the files")
    action.add_argument("--verify", action="store_true", help="also check its signature")
    args = parser.parse_args(argv)
    try:
        if args.verify:
            print("The index matches the files and is signed with %s." % verify(team_library.FOLDER, team_library.installed_signers()))
        elif args.check:
            check(team_library.FOLDER)
            print("The index matches the files.")
        else:
            print(write(team_library.FOLDER))
    except (Stop, OSError) as exc:
        print("Stopped: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
