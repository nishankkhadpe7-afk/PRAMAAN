# PRAMAAN

**Revenue-audit workpapers with a traceable evidence trail.**

PRAMAAN compares a company's sales books with its register and supporting records. Each finding shows **How we know**, with the rule, calculation, and evidence still needed, and a **Proof chain** that traces it back to the original records. The audit engine runs on a frozen snapshot. AI can help investigate, and an authorized human records the decision before exporting the workpapers.

The current release scope is a **local, single-company pilot using fictional data**.

## Quick start

Install Python 3.11+, Node.js 20.19+ or 22.12+, and npm. From the repository folder, run the launcher for your operating system.

| Platform | Command |
| --- | --- |
| Windows | `.\START_PRAMAAN.bat` |
| macOS or Linux | `bash ./run-local.sh` |

On macOS or Linux, first run `python3 -m venv .venv` and `.venv/bin/python -m pip install -r backend/requirements.txt`.

Open the [local web app](http://127.0.0.1:5173). Follow the [sign-in and setup guide](docs/GETTING_STARTED.md) for demo roles and credentials.

## Demo

Open a finding, trace it to its source, request evidence, and export a reviewed workpaper. The illustrated demo uses fictional transactions.

![Auditor investigates a register difference and proposes an evidence request](docs/assets/agent-investigation.gif)

[Demo walkthrough](docs/DEMO.md) · [Technical reference](docs/TECHNICAL.md) · [Documentation index](docs/README.md) · [Security and deployment scope](SECURITY.md)

PRAMAAN is released under the [AGPL-3.0 license](LICENSE).
