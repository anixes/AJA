# aja-copilot

Standalone provider plugin for GitHub Copilot in the AJA Agentic AI engine.

## Installation

```bash
pip install aja-copilot
```

## Usage

When installed, AJA automatically discovers and registers the `copilot` provider via entry points:

```bash
aja run "Your objective" --model copilot:gpt-4.1
# or set the active model for interactive sessions:
AJA_ACTIVE_MODEL=copilot:gpt-4.1 aja
```
