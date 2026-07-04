# BASTION dashboard demo — VHS tape (https://github.com/charmbracelet/vhs)
#
# Renders a deterministic terminal recording of the TUI dashboard against a
# LIVE broker. VHS is the right tool here because the dashboard shows system
# state (GPU/VRAM/queue), not a non-deterministic AI generation — so a scripted
# tape is honest, not faked. (For a genuinely non-deterministic flow, use
# asciinema + agg instead.)
#
# PREREQUISITES (see scripts/demo/README.md):
#   * vhs installed            (go install github.com/charmbracelet/vhs@latest)
#   * a live broker running    (bastion, with Ollama on :11435)
#   * at least two models pulled so a preload/swap is visible
#
# RENDER:  vhs scripts/demo/dashboard.tape   ->   docs/demo/dashboard.gif
# Then embed docs/demo/dashboard.gif in the README Demo section, keep < 10 MB.

Output docs/demo/dashboard.gif

Set Shell "bash"
Set FontSize 20
Set Width 1400
Set Height 900
Set Padding 24
Set Theme "Dracula"
Set PlaybackSpeed 1.0

# --- launch the dashboard against the live broker -------------------------
Type "bastion-dashboard --url http://localhost:11434 --interval 2.0"
Enter
Sleep 5s          # let panels populate with real GPU/VRAM/queue state

# --- help overlay: show the keyboard surface ------------------------------
Type "h"
Sleep 3s
Type "h"          # close help
Sleep 1s

# --- preload a model: watch VRAM ledger + queue react ---------------------
Type "p"
Sleep 4s          # model load; VRAM budget + scheduler panels update

# --- manual refresh, then let it run a couple of live intervals -----------
Type "r"
Sleep 4s

# --- unload to show the ledger returning VRAM -----------------------------
Type "u"
Sleep 4s

# --- quit cleanly ---------------------------------------------------------
Type "q"
Sleep 1s
