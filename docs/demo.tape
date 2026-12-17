# code-factory demo on the public factory-demo repo.  Record:  FACTORY_DEMO=~/path/to/factory-demo vhs docs/demo.tape
# Needs: `cfl up`, factory-demo onboarded as project `demo` with its plan gate off
# ([projects.demo.gates] plan_approval = false, so nothing waits during the cut), and its main back at the bug.
# Creates two real tasks (a few $ of model use). The waits are hidden from the GIF.

Output demo.gif
Require cfl
Set Shell zsh
Set FontSize 16
Set Width 1800
Set Height 340
Set Theme "Catppuccin Mocha"
Set TypingSpeed 30ms
Set Padding 24

Hide
Type "setopt interactivecomments && cd ${FACTORY_DEMO:-$HOME/code/factory-demo} && git pull -q && clear" Enter
Sleep 3s
Show

Type "# 100.00 between 3 people: the shares lose a cent" Enter
Type "uv run splitbill 100 3" Enter
Sleep 2500ms

Type "# hand the factory a bug fix and a feature at once" Enter
Type `cfl add --project demo "fix: splitbill's shares don't add up to the total (100.00 between 3 loses a cent)"` Enter
Sleep 1500ms
Type `cfl add --project demo "add a --json flag to the splitbill CLI that prints the shares as a JSON list"` Enter
Sleep 1500ms
Type "cfl status -s open" Enter
Sleep 4s

# plan, develop, review and checks: a few minutes, not recorded
Hide
Sleep 420s
Type "clear" Enter
Show

Type "# each task: planned, coded, reviewed and tested in its own worktree" Enter
Type "cfl status -s open" Enter
Sleep 5s
Type "# and a PR for each, waiting for a person to merge" Enter
Type "GH_PAGER=cat gh pr list" Enter
Sleep 7s
