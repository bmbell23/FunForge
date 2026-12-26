#!/usr/bin/env python3
"""Turn a Phase 10 game into a link that loads it into the score keeper.

    python3 scripts/phase10_link.py game.json [http://100.69.184.113:8006]

game.json: {"players": ["Ana", "Ben"], "hands": [[[35, false], [0, true]], ...]}
Each hand lists [points, finished phase] in player order; null means not scored.
"""

import base64
import json
import sys

BASE = sys.argv[2] if len(sys.argv) > 2 else "http://100.69.184.113:8006"
game = json.load(open(sys.argv[1]))
for n, hand in enumerate(game["hands"], 1):
    if len(hand) != len(game["players"]):
        sys.exit(f"hand {n} has {len(hand)} scores for {len(game['players'])} players")
for i, name in enumerate(game["players"]):
    scores = [h[i] for h in game["hands"] if h[i]]
    phase = min(10, 1 + sum(1 for s in scores if s[1]))
    print(f"{name}: {sum(s[0] for s in scores)} points, phase {phase}", file=sys.stderr)
code = base64.urlsafe_b64encode(json.dumps(game, separators=(",", ":")).encode()).decode().rstrip("=")
print(f"{BASE}/games/phase-10/#game={code}")
