# PROMPT 1: Set up the project (paste into a normal Claude Code session in your home folder)

````text
You are setting up my project `xau-exec` from an agent kit. You only do SETUP here; you do not build the trading system. Work step by step, verify each step, and finish with a checklist.

=== FILES ===
- `xau-exec-agent-kit.zip` and `README_SETUP.md`, most likely in ~/Downloads. If you can't find them, search ~ (max depth 3) and ask me if there's more than one match or none.
Read README_SETUP.md fully before doing anything. Then unzip the kit to a temporary folder and read CLAUDE.md, KICKOFF_PROMPT.md, .claude/settings.json and .claude/agents/*.md so you understand what you're installing.

=== SAFETY RULES FOR THIS SETUP ===
- Never open, print or copy any `.env*` file or secret. You may only create an EMPTY template.
- Don't modify any kit file's content. You only copy, chmod, git init and commit.
- Ask me before: installing anything, overwriting a non-empty folder, or editing anything in ~/.claude/ other than adding the single key below.
- Don't run `claude` itself or spawn agents; that happens in Prompt 2 after a restart.

=== STEP 1: PREFLIGHT ===
Check and report the version, or MISSING, for each: macOS, git, Homebrew, uv, Node (need ≥20), npm, Claude Code (`claude --version`), iTerm2 (/Applications/iTerm.app), tmux (optional).
If any required tool is missing (git, uv, Node ≥20, Claude Code), list the exact brew install commands, ask me once for approval, then install and re-check.

=== STEP 2: CREATE THE REPO ===
1. Target: ~/Projects/xau-exec. If it exists and isn't empty, stop and ask me.
2. Copy the kit's CONTENTS (including the dotfiles `.claude/` and `.gitignore`) to the repo ROOT, without the top-level `xau-exec-agent-kit/` folder.
3. `chmod +x .claude/hooks/verify_gate.sh`
4. `git init -b main`, `git add -A`, `git commit -m "chore: add agent kit"`.

=== STEP 3: VALIDATE THE KIT ===
Report PASS or FAIL for each:
- .claude/settings.json parses as JSON and contains CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1.
- `bash -n .claude/hooks/verify_gate.sh` passes. Piping `{}` into it from the repo root exits 0 with the "scaffold pending" message.
- config/risk.yaml and config/news_calendar.yaml parse as YAML.
- Each .claude/agents/*.md has frontmatter with `name` matching its filename and a `model`.
- Makefile recipe lines start with TAB characters.
- `.gitignore` covers .env*, and `git check-ignore -v .env.demo` confirms it.

=== STEP 4: SPLIT-PANE MONITORING (one live pane per agent) ===
1. Back up ~/.claude/settings.json (if it exists) to ~/.claude/settings.json.bak-<timestamp>.
2. Merge the key `"teammateMode": "auto"` into it, keeping every existing key. Create the file if it doesn't exist. Validate the JSON afterwards.
3. Tell me to do this by hand in iTerm2: Settings → General → Magic → Enable Python API. When the team first starts, choose "Install it2 now" if asked.
4. If iTerm2 is missing, offer tmux instead (`brew install tmux`, then run claude inside `tmux`).

=== STEP 5: CREDENTIALS TEMPLATE ===
Create `.env.demo` in the repo root containing ONLY these keys with empty values, then run `chmod 600 .env.demo`. Never write real values:
CTRADER_ENV=demo
CTRADER_CLIENT_ID=
CTRADER_CLIENT_SECRET=
CTRADER_ACCESS_TOKEN=
CTRADER_REFRESH_TOKEN=
CTRADER_ACCOUNT_ID=
Confirm it's git-ignored. Then tell me in plain steps what I must do myself:
1. Register an Open API application in Spotware's cTrader Open API portal → client ID and secret.
2. Complete the OAuth consent for my IC Markets DEMO account → access token, refresh token, account ID.
3. Paste them into .env.demo myself.
Link me to help.ctrader.com/open-api for the official steps.

=== STEP 6: FINAL REPORT ===
Give me:
(a) a checklist table of all the steps above with PASS / FAIL / NEEDS-YOU;
(b) the exact commands to launch the team:
    open iTerm2 →  cd ~/Projects/xau-exec  →  caffeinate -dimsu &  →  claude
    → trust the folder when asked → press Shift+Tab until the mode is "auto" → paste PROMPT 2 from KICKOFF_PROMPT.md.
Remind me that PROMPT 2 should only be pasted AFTER .env.demo is filled in.
````
