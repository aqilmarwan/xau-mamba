# xau-exec agent kit: setup

This kit turns the single build brief into a **Claude Code agent team**: you talk to one **lead** session, and it coordinates 5 specialist teammates. They share context through files in the repo, plus a shared task list and messages between agents.

## What's in the kit

```
CLAUDE.md                     shared rules, file ownership, workflow, human gates (loaded by every agent)
SETUP_PROMPT.md               PROMPT 1: Claude Code sets up the repo for you
KICKOFF_PROMPT.md             PROMPT 2: paste into the lead session to launch the team
Makefile                      `make verify` = the quality gate
.claude/settings.json         enables agent teams, pre-approves safe commands, locks risk/brief/secrets, wires the hook
.claude/hooks/verify_gate.sh  TaskCompleted hook: a task can't be marked complete unless `make verify` passes
.claude/agents/*.md           the 5 teammate roles
docs/BRIEF.md                 your original brief (source of truth, human-only)
docs/CONTRACTS.md             shared interfaces (draft; the lead freezes it in Wave 0)
docs/STATUS.md                wave plan and per-agent status board
docs/DECISIONS.md             decision log
config/risk.yaml              your risk defaults (locked)
config/news_calendar.yaml     news blackout times you maintain
```

## Team

| Agent | Model | Owns |
|---|---|---|
| lead (your main session) | Opus | contracts, scaffold, integration, commits |
| broker-connectivity | Opus | Open API connection, auth, market data, orders, positions, kill switch |
| risk-engine | Opus | sizing, limits, margin guard, filters, Sharpe gate |
| quant-research | Opus | strategies, backtester, cost model, Monte Carlo |
| dashboard | Sonnet | storage, FastAPI, TypeScript dashboard |
| qa-verifier | Opus | fake broker, property and fault tests, independent reviews, go-live checklist |

## Fastest path: let Claude Code do the setup

1. Open Claude Code in your home folder and paste **PROMPT 1** from `SETUP_PROMPT.md`. It creates `~/Projects/xau-exec`, validates the kit, sets up split panes and makes an empty `.env.demo`.
2. Fill in `.env.demo` yourself (step 3 below).
3. In iTerm2: `cd ~/Projects/xau-exec && caffeinate -dimsu & claude`, trust the folder, switch to auto mode (Shift+Tab), then paste **PROMPT 2** from `KICKOFF_PROMPT.md`.

The manual steps below describe the same setup if you'd rather do it yourself.

## Watch every agent live (split panes)

- Add `"teammateMode": "auto"` to `~/.claude/settings.json` (your home folder, not the project).
- In iTerm2: **Settings → General → Magic → Enable Python API**. Start `claude` from iTerm2 and choose **Install it2 now** if asked.
- Or use tmux: `brew install tmux`, run `tmux`, then `claude` inside it.
- Each teammate gets its own live pane; click a pane to type to that agent. Use a full-screen window or an external monitor: six panes are cramped on a laptop screen.

## One-time setup (on your Mac)

1. **Install tools:** `uv`, Node 20+, git, Claude Code (recent version). Optional: tmux or iTerm2 for split panes.
2. **Create the repo:** `mkdir xau-exec && cd xau-exec && git init`, unzip this kit into it, `chmod +x .claude/hooks/verify_gate.sh`, then commit.
3. **cTrader Open API (you do this; agents can't):**
   - Register an application in the cTrader Open API portal to get a client ID and secret.
   - Run the OAuth consent for your IC Markets **demo** account to get access and refresh tokens.
   - Put them in `.env.demo` (git-ignored; agents are blocked from reading it):
     ```
     CTRADER_ENV=demo
     CTRADER_CLIENT_ID=...
     CTRADER_CLIENT_SECRET=...
     CTRADER_ACCESS_TOKEN=...
     CTRADER_REFRESH_TOKEN=...
     CTRADER_ACCOUNT_ID=...
     ```
4. **Trust the folder** when Claude Code first asks. Teammate roles from `.claude/agents/` only apply in a trusted folder.

## Run

```bash
cd xau-exec
caffeinate -dimsu &            # keep the Mac awake while the team works
claude                          # the lead session (Opus recommended)
```

Then paste the contents of `KICKOFF_PROMPT.md`.

- To approve permissions automatically, as you asked, switch the lead to **auto mode** with Shift+Tab. Teammates inherit the lead's mode. The deny rules in `settings.json` still protect your secrets, risk config and brief, and block `git push`.
- Watch the team: arrow keys and Enter in the agent panel open a teammate's session. Ctrl+T shows the shared task list.

## Gates

- **Automatic:** a task is done only when `make verify` passes (the hook blocks it otherwise) and the lead has reviewed the diff.
- **You decide:** going live, any change to `config/risk.yaml`, anything needing your accounts, and disputed breaking contract changes. The lead stops and asks you at these points.

## Notes

- Agent teams are an **experimental** Claude Code feature. Known rough edges: `/resume` doesn't bring back in-process teammates (ask the lead to respawn them), task status can lag (nudge the lead), and the lead sometimes starts doing teammates' work (tell it to wait).
- Teammates share **one working copy**, so the file-ownership table in `CLAUDE.md` is what prevents overwrites. Per-agent git worktrees don't apply to agent-team teammates.
- Cost: six Opus/Sonnet sessions running in parallel use a lot of tokens. If usage is a concern, run Waves 1–2 with fewer teammates active at once. The lead can keep a teammate idle until its dependencies are ready.
- The `permissions` and `hooks` syntax in `settings.json` follows the current Claude Code docs. If your version rejects something, run `/doctor` or check `/hooks` and `/permissions`.
