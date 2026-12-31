#!/usr/bin/env python3
"""End-to-end smoke test for FunForge's player, parent lock and Android bridge.

Drives a real browser against the running container, so it covers the things
that only break in a browser: the global parent lock, the in-page album/show
sheets, and the JS bridge the Android shell uses to keep audio alive when the
screen locks.

    pip install playwright && playwright install chromium
    python3 scripts/smoke_test.py [http://localhost:8006]

Exits non-zero on the first failure.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8006"

# Stands in for the Android shell's window.FunForge, recording every call so we
# can assert the page actually drives the foreground media service.
FAKE_BRIDGE = """
window.__bridgeCalls = [];
window.FunForge = {
  isNativeApp: () => true,
  mediaStart: (t,a,c) => window.__bridgeCalls.push(['start',t,a,c]),
  mediaMeta:  (t,a,c) => window.__bridgeCalls.push(['meta',t,a,c]),
  mediaState: (p,pos,dur,r) => window.__bridgeCalls.push(['state',p,Math.round(pos)]),
  mediaStop:  () => window.__bridgeCalls.push(['stop']),
  keepScreenOn: (on) => window.__bridgeCalls.push(['screen', on]),
};
"""

passed = 0


def ok(msg):
    global passed
    passed += 1
    print(f"  ✓ {msg}")


def section(name):
    print(f"\n{name}")


def run(page, errors):
    def go(path, reload_after_storage=False):
        page.goto(BASE + path, wait_until="networkidle")
        page.wait_for_timeout(700)

    # ---- global parent lock -------------------------------------------------
    section("Parent lock (one unlock, everywhere, until you lock again)")
    go("/")
    page.evaluate("localStorage.clear()")
    go("/")
    assert page.locator("#kidLockBtn").count() == 1, "no lock button on the home page"
    assert page.locator("#kidLockBtn").inner_text().strip() == "🔒", "did not start locked"
    ok("home page shows the lock button, starts locked")

    page.click("#kidLockBtn")
    page.wait_for_selector("#pinOverlay")
    for digit in "9999":
        page.click(f'.pin-key[data-digit="{digit}"]')
    page.wait_for_timeout(300)
    assert page.locator("#pinOverlay").count() == 1, "keypad closed on a wrong PIN"
    assert not page.evaluate("KidLock.isUnlocked()"), "a wrong PIN unlocked the app"
    ok("wrong PIN is rejected and does not unlock")

    for digit in "1234":
        page.click(f'.pin-key[data-digit="{digit}"]')
    page.wait_for_timeout(400)
    assert page.locator("#pinOverlay").count() == 0, "keypad stayed open after the right PIN"
    assert page.evaluate("KidLock.isUnlocked()"), "correct PIN did not unlock"
    ok("correct PIN unlocks")

    for path, flag in [("/music/", "parentModeActive"), ("/podcasts/", "parentModeActive")]:
        go(path)
        assert page.evaluate("KidLock.isUnlocked()"), f"lock lost navigating to {path}"
        assert page.evaluate(flag), f"{path} did not pick up parent mode"
        assert page.locator("#kidLockBtn").count() == 1, f"no lock button on {path}"
    ok("unlock survives navigation to Sounds and Podcasts")

    go("/music/")
    ran = page.evaluate("() => { let r = false; pinProtectedAction(() => { r = true; }); return r; }")
    assert ran and page.locator("#pinOverlay").count() == 0, "re-prompted while already unlocked"
    ok("protected controls run with no further prompts while unlocked")

    page.click("#kidLockBtn")
    page.wait_for_timeout(300)
    go("/music/")
    assert not page.evaluate("parentModeActive"), "still in parent mode after locking"
    ok("locking on one page locks the whole app again")

    # ---- native media bridge ------------------------------------------------
    section("Android media bridge (background playback + lock-screen controls)")
    page.evaluate("localStorage.setItem('funforge_unlocked','true')")
    go("/music/")
    assert page.evaluate("FunForgeNative.isNative"), "native bridge not detected"
    assert page.evaluate("typeof window.__mediaControl === 'function'"), "__mediaControl missing"
    ok("bridge detected and window.__mediaControl installed")

    page.locator(".song-tile").first.click()
    page.wait_for_timeout(2500)
    calls = page.evaluate("window.__bridgeCalls")
    starts = [c for c in calls if c[0] == "start"]
    assert not page.evaluate("audioPlayer.paused"), "playback never started"
    assert starts, f"mediaStart never called; calls={calls[:6]}"
    assert starts[0][3].startswith("http"), "cover URL was not made absolute for the native side"
    assert any(c[0] == "state" for c in calls), "mediaState never called"
    assert ["screen", True] in calls, "display was not held awake while playing"
    ok("playing a song starts the media session with absolute cover art")

    # Tapping a tile in parent mode *plays* it, so line up the next song with the
    # tile's ➕ instead — otherwise there's nothing for "next" to advance to.
    page.locator(".song-tile").nth(1).locator(".song-add-queue").click()
    page.wait_for_timeout(600)
    before = page.evaluate("currentQueueIndex")
    page.evaluate("window.__bridgeCalls = []")
    page.evaluate("window.__mediaControl('next')")
    page.wait_for_timeout(1500)
    assert page.evaluate("currentQueueIndex") == before + 1, "lock-screen next did not advance"
    assert any(c[0] in ("meta", "start") for c in page.evaluate("window.__bridgeCalls")), \
        "no metadata pushed after skipping"
    page.evaluate("window.__mediaControl('prev')")
    page.wait_for_timeout(1200)
    assert page.evaluate("currentQueueIndex") == before, "lock-screen prev did not go back"
    ok("lock-screen next/prev move through the queue and refresh the notification")

    page.evaluate("window.__bridgeCalls = []")
    page.evaluate("window.__mediaControl('pause')")
    page.wait_for_timeout(600)
    assert page.evaluate("audioPlayer.paused"), "lock-screen pause did nothing"
    assert ["screen", False] in page.evaluate("window.__bridgeCalls"), \
        "display stayed pinned awake after pausing"
    page.evaluate("window.__mediaControl('play')")
    page.wait_for_timeout(1200)
    assert not page.evaluate("audioPlayer.paused"), "lock-screen play did nothing"
    ok("lock-screen play/pause works")

    page.evaluate("window.__bridgeCalls = []")
    page.evaluate("clearQueue()")
    page.wait_for_timeout(600)
    assert any(c[0] == "stop" for c in page.evaluate("window.__bridgeCalls")), \
        "clearing the queue left the media notification up"
    ok("clearing the queue tears the media session down")

    # ---- in-page browsing ---------------------------------------------------
    section("In-page album / show sheets (browsing never stops the music)")
    go("/music/")
    page.click("#viewToggleBtn")            # songs -> albums
    page.wait_for_timeout(300)
    url_before = page.url
    page.locator(".album-card").first.click()
    page.wait_for_timeout(500)
    assert page.url == url_before, f"opening an album navigated away to {page.url}"
    assert page.locator("#mediaSheet").is_visible(), "album sheet did not open"
    assert page.locator(".sheet-btn-play").count() == 1, "parent has no Play All"
    ok("album opens in a sheet instead of navigating")

    page.click(".sheet-btn-play")
    page.wait_for_timeout(2500)
    assert not page.evaluate("audioPlayer.paused"), "Play All did not start playback"
    page.click("#viewToggleBtn")            # albums -> artists
    page.wait_for_timeout(300)
    page.locator(".artist-card").first.click()
    page.wait_for_timeout(1000)
    assert page.locator("#mediaSheet").is_visible(), "artist sheet did not open"
    assert not page.evaluate("audioPlayer.paused"), "music stopped while browsing"
    ok("music keeps playing while browsing albums and artists")

    page.evaluate("closeMediaSheet(); clearQueue(); localStorage.removeItem('funforge_unlocked')")
    go("/podcasts/")
    page.wait_for_timeout(800)
    assert page.evaluate("allEpisodes.length") > 0, "episode list never loaded"
    url_before = page.url
    page.locator(".album-card").first.click()
    page.wait_for_timeout(500)
    assert page.url == url_before, "opening a show navigated away"
    assert page.locator(".sheet-actions").inner_text().strip() == "", "a kid was shown bulk actions"
    page.locator(".sheet-track").first.click()
    page.wait_for_timeout(2500)
    state = page.evaluate("({q: playQueue.length, paused: audioPlayer.paused, locked: isTurnLocked()})")
    assert state["q"] == 1 and not state["paused"], f"picking an episode did not play it: {state}"
    assert state["locked"], "turn was not locked after a pick"
    ok("kid picks a podcast episode from the sheet and it plays immediately")

    # ---- parent mode vs edit mode -------------------------------------------
    # Unlocking makes you a grown-up with a player, not a librarian: play and
    # queue on every card, and nothing that can delete anything until you ask.
    section("Parent mode is not edit mode")
    page.evaluate("localStorage.setItem('funforge_unlocked','true')")
    go("/music/")
    page.wait_for_timeout(400)
    assert page.evaluate("parentModeActive && !editModeActive"), "unlocking turned edit mode on"
    tile = page.locator(".song-tile").first
    assert tile.locator(".song-add-queue").count() == 1, "no ➕ on a parent-mode song tile"
    assert tile.locator(".song-checkbox").count() == 0, "checkboxes on a plain parent-mode tile"
    assert tile.locator(".song-edit-btn").count() == 0, "gear button on a plain parent-mode tile"
    assert page.locator("#songBulkActionBar").count() == 0, "bulk delete bar without asking for it"
    ok("parent mode gives each song tile play + ➕ and nothing else")

    page.click("#viewToggleBtn")            # songs -> albums
    page.wait_for_timeout(300)
    assert page.locator(".album-queue-corner").first.is_visible(), "album cards have no ➕"
    assert page.locator(".album-dp-play-btn").first.is_visible(), "album cards have no play button"
    assert not page.locator(".parent-controls").first.is_visible(), \
        "album checkbox/gear showing without edit mode"
    ok("album cards get play + ➕, not checkboxes")

    page.click("#editModeToggleBtn")
    page.wait_for_timeout(300)
    assert page.locator(".parent-controls").first.is_visible(), "edit mode did not reveal album controls"
    assert not page.locator(".album-queue-corner").first.is_visible(), "play/queue clutter left in edit mode"
    assert page.locator("#bulkActionBar").is_visible(), "edit mode did not show the album bulk bar"
    page.click("#viewToggleBtn"); page.click("#viewToggleBtn")   # back to songs
    page.wait_for_timeout(300)
    tile = page.locator(".song-tile").first
    assert tile.locator(".song-checkbox").count() == 1, "edit mode has no song checkbox"
    tile.click()
    page.wait_for_timeout(200)
    assert page.evaluate("document.querySelectorAll('.song-checkbox:checked').length") == 1, \
        "tapping a tile in edit mode did not select it"
    assert page.evaluate("audioPlayer.paused"), "tapping a tile in edit mode started playback"
    ok("edit mode is a second, deliberate tap — then checkboxes, gears and bulk actions appear")

    page.click("#editModeToggleBtn")
    page.wait_for_timeout(300)
    assert page.locator(".song-tile").first.locator(".song-checkbox").count() == 0, \
        "leaving edit mode left the checkboxes behind"
    assert page.evaluate("parentModeActive"), "leaving edit mode also dropped parent mode"
    ok("turning edit mode off keeps you in parent mode")

    go("/podcasts/")
    page.wait_for_timeout(800)
    assert page.evaluate("parentModeActive && !editModeActive"), "Stories opened straight into edit mode"
    assert page.locator(".album-queue-corner").first.is_visible(), "show cards have no ➕"
    page.locator(".album-card").first.click()
    page.wait_for_timeout(500)
    actions = page.locator(".sheet-actions").inner_text()
    assert "⚙️" not in actions, "show sheet offered the edit gear outside edit mode"
    assert "Play All" in actions, "parent lost Play All"
    page.evaluate("closeMediaSheet()")
    page.click("#editModeToggleBtn")
    page.wait_for_timeout(300)
    page.locator(".album-card").first.click()
    page.wait_for_timeout(500)
    assert "⚙️" in page.locator(".sheet-actions").inner_text(), "edit mode did not reveal the gear"
    page.evaluate("closeMediaSheet(); clearQueue()")
    ok("Stories follows the same rule: play + ➕ by default, gear only in edit mode")

    # ---- home page ----------------------------------------------------------
    section("Home page")
    go("/")
    tiles = [el.strip() for el in page.locator(".home-tile-text").all_inner_texts()]
    assert tiles == ["Songs", "Stories", "Videos", "Games"], f"home tiles are {tiles}"
    assert page.locator(".stats-grid").count() == 0, "the library-stats grid is still there"
    assert page.evaluate("document.body.scrollHeight - innerHeight") <= 0, \
        "home page scrolls — the four doors should fit on one screen"
    # The 2x2 grid must sit centred in what the header leaves. A desktop rule for
    # the queue sidebar used to push .main-content 320px right on every page,
    # including this one, which has no sidebar at all.
    off = page.evaluate("""() => {
        const g = document.querySelector('.home').getBoundingClientRect();
        return Math.abs((g.left + g.right) / 2 - innerWidth / 2);
    }""")
    assert off <= 2, f"home grid is off-centre by {off}px"
    ok("home is four tiles (Songs / Stories / Videos / Games), centred, no scrolling")

    go("/games/")
    assert page.locator(".game-card").count() >= 1, "the Games door opens onto nothing"
    ok("the Games tile opens a picker with at least one game")

    # ---- games ---------------------------------------------------------------
    section("Games (a game you start is a game you finish)")

    def pairs_on_board():
        ids = page.eval_on_selector_all(".cm-card", "els => els.map(e => e.dataset.id)")
        groups = {}
        for i, cid in enumerate(ids):
            groups.setdefault(cid, []).append(i)
        return groups

    page.evaluate("localStorage.removeItem('funforge_unlocked')")
    go("/games/")
    page.click(".game-card")
    page.wait_for_selector(".cm-card")
    page.wait_for_timeout(500)

    assert page.locator(".cm-card").count() == 4, "first board should be the easiest (2 pairs)"
    assert page.evaluate("getComputedStyle(document.querySelector('.header')).display") == "none", \
        "the shared header (and its ⬅️ Home button) is visible inside a game"
    ok("a game opens full-bleed with no one-tap way out")

    # Cells must stay square — album art is square, and 1fr tracks on a phone
    # cropped the middle out of every cover.
    box = page.evaluate("""() => {
        const r = document.querySelector('.cm-card').getBoundingClientRect();
        return Math.abs(r.width - r.height);
    }""")
    assert box <= 2, f"cards are {box}px off square, covers will be cropped"
    assert page.evaluate("document.body.scrollHeight - innerHeight") <= 0, "the board scrolls"
    ok("cards are square and the board never scrolls")

    # The Android hardware Back key runs webView.goBack() regardless of what this
    # page wants (MainActivity.onKeyDown), so the shell traps history instead.
    for _ in range(4):
        page.go_back()
        page.wait_for_timeout(250)
    assert "/games/cover-match/" in page.url, f"Back escaped the game — now at {page.url}"
    assert page.locator(".cm-card").count() == 4, "Back tore the board down"
    ok("Back can't leave a game, however many times it's pressed")

    groups = pairs_on_board()
    for idxs in groups.values():
        for i in idxs:
            page.locator(".cm-card").nth(i).click()
            page.wait_for_timeout(120)
        page.wait_for_timeout(320)
    assert page.locator(".cm-card-done").count() == 4, "matched pairs did not stay face up"
    ok("matching a pair locks it face up")

    page.wait_for_timeout(2400)
    assert page.locator(".cm-card").count() == 6, "clearing the board did not deal a bigger one"
    ok("clearing deals the next board up — endless, with no way to lose")

    page.click("#gameExitBtn")
    page.wait_for_timeout(300)
    assert page.locator("#pinOverlay").count() == 1, "the exit let go without a PIN"
    for digit in "9999":
        page.click(f'.pin-key[data-digit="{digit}"]')
    page.wait_for_timeout(500)
    assert "/games/cover-match/" in page.url, "a wrong PIN got out of the game"
    ok("leaving costs a PIN, and a wrong one doesn't")

    for digit in "1234":
        page.click(f'.pin-key[data-digit="{digit}"]')
    page.wait_for_timeout(900)
    assert page.url.rstrip("/").endswith("/games"), f"right PIN did not leave, at {page.url}"
    # KidLock unlocks globally on success; a game that started locked puts it back,
    # or one PIN entry would leave every later game freely exitable.
    assert not page.evaluate("KidLock.isUnlocked()"), \
        "exiting a game left the whole app unlocked"
    ok("the right PIN leaves, and re-locks the app behind it")

    # The family game only exists once photos have been synced from Immich and
    # approved, so this is conditional rather than a hard requirement.
    if page.locator(".game-card-family").count():
        page.click(".game-card-family")
        page.wait_for_selector(".cm-card")
        page.wait_for_timeout(500)
        srcs = page.eval_on_selector_all(".cm-front img", "els => els.map(e => e.getAttribute('src'))")
        assert srcs and all("/static/faces/" in s for s in srcs), \
            f"family board is not using the cached face photos: {srcs[:2]}"
        page.go_back()
        page.wait_for_timeout(300)
        assert "/games/family-match/" in page.url, "Back escaped the family game"
        ok("Match the Family deals approved photos and locks the same way")

        # Only approved photos may ever reach a board.
        import json as _json
        allowed = page.evaluate("""async () => {
            const r = await fetch('/games/api/pictures?source=family&count=24');
            return (await r.json()).pictures.map(p => p.cover);
        }""")
        page.goto(BASE + "/games/photos/", wait_until="networkidle")
        on = page.eval_on_selector_all(".fp-photo-on", "els => els.map(e => e.dataset.id)")
        assert all(any(i in c for i in on) for c in allowed), \
            "an unapproved photo was served to a game board"
        ok("unapproved photos never reach a board")
    else:
        ok("family game correctly hidden — no approved photos synced")

    # ---- tic-tac-toe ---------------------------------------------------------
    section("Tic-Tac-Toe (a kid alone can win or tie, never lose)")
    page.evaluate("localStorage.removeItem('funforge_unlocked')")
    go("/games/")
    assert page.locator(".game-card-ttt").count() == 1, "the picker has no Tic-Tac-Toe tile"
    assert "Tic-Tac-Toe" in page.locator(".game-card-ttt").inner_text(), "tile is mislabelled"
    ok("the picker shows the Tic-Tac-Toe tile")

    page.click(".game-card-ttt")
    page.wait_for_selector(".ttt-cell")
    page.wait_for_timeout(500)
    assert "/games/tic-tac-toe/" in page.url, f"tile went to {page.url}"
    assert page.evaluate("getComputedStyle(document.querySelector('.header')).display") == "none", \
        "the shared header is visible inside Tic-Tac-Toe"
    assert page.locator("#tttChoice").is_visible(), "no mode choice on load"
    for btn in ("#tttFriends", "#tttRobo"):
        r = page.locator(btn).bounding_box()
        assert r["width"] >= 80 and r["height"] >= 80, f"{btn} is too small to hit: {r}"
    ok("the page loads on a big two-button choice: Two friends / Robo")

    for _ in range(4):
        page.go_back()
        page.wait_for_timeout(250)
    assert "/games/tic-tac-toe/" in page.url, f"Back escaped Tic-Tac-Toe — now at {page.url}"
    ok("Back can't leave Tic-Tac-Toe either")

    # Two friends: pieces alternate dog, cat, and the banner follows.
    page.click("#tttFriends")
    page.wait_for_timeout(200)
    assert not page.locator("#tttChoice").is_visible(), "the choice stayed up after picking"
    def ttt_turn():
        return page.evaluate("""() => { const s = document.querySelector('.game-shell');
            return [s.dataset.turn, getComputedStyle(s).backgroundImage]; }""")
    assert "🐶" in page.locator("#tttBanner").inner_text(), "dog should start"
    dog_turn, dog_bg = ttt_turn()
    page.locator(".ttt-cell").nth(0).click()
    assert "🐱" in page.locator("#tttBanner").inner_text(), "banner did not pass the turn to the cat"
    cat_turn, cat_bg = ttt_turn()
    assert (dog_turn, cat_turn) == ("dog", "cat") and dog_bg != cat_bg, \
        f"the background didn't follow the turn: {dog_turn} -> {cat_turn}"
    ok("the screen is blue on the dog's turn and red on the cat's (#47)")
    page.locator(".ttt-cell").nth(0).click()       # filled: ignored
    page.locator(".ttt-cell").nth(1).click()
    pieces = page.eval_on_selector_all(".ttt-cell", "els => els.map(e => e.dataset.piece || '')")
    assert pieces[:3] == ["dog", "cat", ""], f"two-friends pieces are {pieces}"
    ok("two friends: turns alternate and a filled square ignores taps")

    # Robo, at real speed: board is square, big, and doesn't scroll.
    go("/games/tic-tac-toe/")
    page.click("#tttRobo")
    page.wait_for_timeout(200)
    dims = page.evaluate("""() => {
        const rs = [...document.querySelectorAll('.ttt-cell')].map(c => c.getBoundingClientRect());
        return {
            skew: Math.max(...rs.map(r => Math.abs(r.width - r.height))),
            small: Math.min(...rs.map(r => Math.min(r.width, r.height))),
            over: document.body.scrollHeight - innerHeight,
            font: parseFloat(getComputedStyle(document.querySelector('#tttBanner')).fontSize),
        };
    }""")
    assert dims["skew"] <= 2, f"squares are {dims['skew']}px off square"
    assert dims["small"] >= 80, f"squares are only {dims['small']}px — too small for small hands"
    assert dims["over"] <= 0, "the board scrolls"
    assert dims["font"] >= 24, f"banner font is {dims['font']}px"
    ok("the board is square, squares are 80px+, and nothing scrolls")

    page.locator(".ttt-cell").nth(4).click()
    page.locator(".ttt-cell").nth(0).click()       # Robo's turn: ignored
    pieces = page.eval_on_selector_all(".ttt-cell", "els => els.map(e => e.dataset.piece || '')")
    assert pieces.count("dog") == 1 and pieces.count("cat") == 0, f"tap during Robo's turn landed: {pieces}"
    page.wait_for_function("document.querySelectorAll('.ttt-cell[data-piece=cat]').length === 1",
                           timeout=3000)
    ok("Robo answers after a beat as the cat, and taps meanwhile are ignored")

    # 30 whole rounds, fast-forwarded, against a kid who taps at random. Robo must
    # never end one with three cats in a row, and every round must end in a
    # celebration and a fresh board.
    result = page.evaluate("""async () => {
        window.FF_TTT_FAST = true;
        const sleep = ms => new Promise(r => setTimeout(r, ms));
        const board = document.getElementById('tttBoard');
        const L = [[0,1,2],[3,4,5],[6,7,8],[0,3,6],[1,4,7],[2,5,8],[0,4,8],[2,4,6]];
        const tally = { dog: 0, cat: 0, tie: 0 };
        let catLines = 0;
        for (let n = 0; n < 30; n++) {
            const round = board.dataset.round;
            for (let guard = 0; board.dataset.state !== 'cheer'; guard++) {
                if (guard > 5000) throw new Error('round never ended');
                if (board.dataset.state === 'play') {
                    const free = [...board.children].filter(c => !c.dataset.piece);
                    free[Math.floor(Math.random() * free.length)].click();
                }
                await sleep(3);
            }
            const p = [...board.children].map(c => c.dataset.piece || '');
            if (L.some(l => l.every(i => p[i] === 'cat'))) catLines++;
            tally[board.dataset.winner]++;
            for (let guard = 0; board.dataset.round === round; guard++) {
                if (guard > 2000) throw new Error('no fresh board after the celebration');
                await sleep(3);
            }
            if ([...board.children].some(c => c.dataset.piece)) throw new Error('new board not empty');
        }
        return { tally, catLines };
    }""")
    assert result["catLines"] == 0 and result["tally"]["cat"] == 0, \
        f"Robo won a round: {result}"
    assert sum(result["tally"].values()) == 30, f"rounds went missing: {result}"
    ok(f"30 rounds vs Robo, never a Robo win ({result['tally']['dog']} dog, "
       f"{result['tally']['tie']} tie), each followed by a fresh board")

    assert not errors, "JS errors in Tic-Tac-Toe: " + "; ".join(errors)
    ok("no JS errors while playing")

    # ---- checkers ------------------------------------------------------------
    section("Checkers (tap a piece, tap a glow)")
    page.evaluate("localStorage.removeItem('funforge_unlocked')")
    go("/games/")
    assert page.locator(".game-card-chk").count() == 1, "the picker has no Checkers tile"
    assert "Checkers" in page.locator(".game-card-chk").inner_text(), "tile is mislabelled"
    ok("the picker shows the Checkers tile")

    errors.clear()
    page.click(".game-card-chk")
    page.wait_for_selector(".chk-square")
    page.wait_for_timeout(500)
    assert "/games/checkers/" in page.url, f"tile went to {page.url}"
    assert page.evaluate("getComputedStyle(document.querySelector('.header')).display") == "none", \
        "the shared header is visible inside Checkers"
    for _ in range(4):
        page.go_back()
        page.wait_for_timeout(250)
    assert "/games/checkers/" in page.url, f"Back escaped Checkers — now at {page.url}"
    ok("Back can't leave Checkers either")

    dims = page.evaluate("""() => {
        const rs = [...document.querySelectorAll('.chk-square')].map(c => c.getBoundingClientRect());
        return {
            n: rs.length,
            skew: Math.max(...rs.map(r => Math.abs(r.width - r.height))),
            small: Math.min(...rs.map(r => Math.min(r.width, r.height))),
            over: document.body.scrollHeight - innerHeight,
            dogs: document.querySelectorAll('.chk-square[data-piece=dog]').length,
            cats: document.querySelectorAll('.chk-square[data-piece=cat]').length,
        };
    }""")
    assert dims["n"] == 64, f"board has {dims['n']} squares"
    assert dims["skew"] <= 2, f"squares are {dims['skew']}px off square"
    assert dims["small"] >= 40, f"squares are only {dims['small']}px"
    assert dims["over"] <= 0, "the board scrolls"
    assert dims["dogs"] == 12 and dims["cats"] == 12, f"opening has {dims['dogs']} dogs, {dims['cats']} cats"
    ok(f"8x8 square board, {dims['small']:.0f}px squares, 12 dogs v 12 cats, no scrolling")

    sq = page.locator(".chk-square")
    def glowing():
        return page.eval_on_selector_all(
            ".chk-square", "els => els.flatMap((e, i) => e.classList.contains('chk-target') ? [i] : [])")
    assert "🐶" in page.locator("#chkBanner").inner_text(), "dog should start"

    # #42: the game turns blue for the dogs and red for the cats, and the dogs
    # (a two-year-old's side) glow wherever there is a legal move.
    def movable():
        return page.eval_on_selector_all(
            ".chk-square", "els => els.flatMap((e, i) => e.classList.contains('chk-movable') ? [i] : [])")
    def shell_turn():
        return page.evaluate("""() => { const s = document.querySelector('.game-shell');
            return [s.dataset.turn, getComputedStyle(s).backgroundImage]; }""")
    dog_turn, dog_bg = shell_turn()
    assert dog_turn == "dog", f"the shell says it is {dog_turn}'s turn"
    assert movable() == [40, 42, 44, 46], f"opening: the front-row dogs should glow, got {movable()}"
    sq.nth(40).click()
    assert movable() == [], "the hint glow stayed on after a dog was picked"
    sq.nth(40).click()
    assert movable() == [40, 42, 44, 46], "putting the dog back down did not bring the glow back"
    ok("dog's turn: the game is blue and every dog that can move glows")

    sq.nth(17).click()                                  # a cat, on the dog's turn: ignored
    assert glowing() == [], "picking the other side's piece lit up moves"
    sq.nth(40).click()
    assert glowing() == [33], f"dog at 40 should only glow 33, got {glowing()}"
    sq.nth(33).click()
    assert page.locator(".chk-square").nth(33).get_attribute("data-piece") == "dog", "dog did not move"
    assert "🐱" in page.locator("#chkBanner").inner_text(), "turn did not pass to the cat"
    ok("tap a piece, its moves glow, tap a glow to move, and the turn passes")
    cat_turn, cat_bg = shell_turn()
    assert cat_turn == "cat" and cat_bg != dog_bg, f"the background did not change for the cat ({cat_turn})"
    assert movable() == [], f"cats get no hint, but {movable()} glow"
    ok("cat's turn: the game turns red, and the cats get no hint")

    sq.nth(19).click()
    sq.nth(26).click()
    # #45: a dog that can take a cat is the loudest square on the board.
    def having(cls):
        return page.eval_on_selector_all(
            ".chk-square", f"els => els.flatMap((e, i) => e.classList.contains('{cls}') ? [i] : [])")
    assert having("chk-capture") == [33], f"only the dog at 33 can take a cat, got {having('chk-capture')}"
    assert 33 in movable(), "a capturing dog should also count as movable"
    assert page.locator(".chk-square").nth(33).locator(".chk-badge").count() == 1, "the capturing dog has no star"
    assert page.locator(".chk-badge").count() == 1, "a star on a dog that can't capture"
    faded = page.evaluate("""() => [...document.querySelectorAll('.chk-square')].map((e, i) =>
        e.dataset.piece === 'dog' && !e.classList.contains('chk-movable')
            ? +getComputedStyle(e.querySelector('.chk-piece')).opacity : null).filter(o => o !== null)""")
    assert faded and max(faded) < 0.6, f"the dogs that can't move should fade back, opacities {faded}"
    sq.nth(33).click()
    assert having("chk-jump") == [19] and having("chk-prey") == [26], \
        f"picked: the jump should star 19 and the cat at 26 wobble, got {having('chk-jump')} / {having('chk-prey')}"
    assert having("chk-capture") == [], "the capture hint stayed on after picking"
    ok("a dog that can take a cat flashes with a star; picked, its jump gets a star and the cat wobbles")
    assert sorted(glowing()) == [19, 24], f"dog at 33 should glow the jump 19 and the step 24, got {glowing()}"
    sq.nth(19).click()
    pieces = page.eval_on_selector_all(".chk-square", "els => els.map(e => e.dataset.piece || '')")
    assert pieces[26] == "" and pieces[19] == "dog" and pieces.count("cat") == 11, "the jump did not capture"
    ok("jumping a cat takes it off the board")

    # Double jump: a dog at 49 with cats at 42 and 28 lined up behind each other.
    # A spare cat at 1 keeps the round going.
    chain_board = """() => FF_CHK_DEAL({ 49: { who: 'dog', king: false }, 42: { who: 'cat', king: false },
                                      28: { who: 'cat', king: false }, 1: { who: 'cat', king: false } })"""
    def chaining():
        return page.locator("#chkBoard").get_attribute("data-chain") == "1"
    page.evaluate(chain_board)
    sq.nth(49).click()
    assert sorted(glowing()) == [35, 40], f"dog at 49 should glow the jump 35 and the step 40, got {glowing()}"
    sq.nth(35).click()
    assert chaining() and glowing() == [21], f"a second jump should be offered from 35, got {glowing()}"
    assert "🐶" in page.locator("#chkBanner").inner_text(), "the turn passed mid double-jump"
    sq.nth(40).click()                                  # not a jump: ignored
    assert chaining() and glowing() == [21], "a stray tap broke off the double jump"
    sq.nth(21).click()
    pieces = page.eval_on_selector_all(".chk-square", "els => els.map(e => e.dataset.piece || '')")
    assert pieces[21] == "dog" and pieces.count("cat") == 1, f"the double jump didn't take both cats: {pieces}"
    assert not chaining() and "🐱" in page.locator("#chkBanner").inner_text(), "turn didn't pass after the chain"
    ok("a jump that can jump again keeps going, and both cats come off")

    page.evaluate(chain_board)
    sq.nth(49).click()
    sq.nth(35).click()
    sq.nth(35).click()                                  # tap the jumper: stop here
    pieces = page.eval_on_selector_all(".chk-square", "els => els.map(e => e.dataset.piece || '')")
    assert pieces[28] == "cat" and not chaining(), "stopping a double jump didn't leave the second cat"
    assert "🐱" in page.locator("#chkBanner").inner_text(), "stopping a double jump didn't pass the turn"
    ok("tapping the jumper stops the chain, since capturing is never forced")

    # Kinging, and the end of a round: a lone dog one step from the top, and a
    # cat with nowhere to go. Crowning ends it; then a fresh board is dealt.
    page.evaluate("""() => { window.FF_CHK_FAST = true;
        FF_CHK_DEAL({ 10: { who: 'dog', king: false }, 56: { who: 'cat', king: false } }); }""")
    sq.nth(10).click()
    assert sorted(glowing()) == [1, 3], f"lone dog should glow 1 and 3, got {glowing()}"
    sq.nth(1).click()
    assert sq.nth(1).get_attribute("data-king") == "1", "reaching the top row didn't crown the dog"
    assert page.locator("#chkBoard").get_attribute("data-winner") == "dog", "a cat with no moves didn't end the round"
    page.wait_for_function("document.querySelectorAll('.chk-square[data-piece]').length === 24", timeout=3000)
    ok("the far row crowns a piece, no moves left ends the round, and a fresh board follows")

    assert not errors, "JS errors in Checkers: " + "; ".join(errors)
    ok("no JS errors while playing")

    # ---- web climb -----------------------------------------------------------
    section("Web Climb (spin, hop, zip up, slide down)")
    page.evaluate("localStorage.removeItem('funforge_unlocked')")
    go("/games/")
    assert page.locator(".game-card-web").count() == 1, "the picker has no Web Climb tile"
    assert "Web Climb" in page.locator(".game-card-web").inner_text(), "tile is mislabelled"
    ok("the picker shows the Web Climb tile")

    errors.clear()
    page.click(".game-card-web")
    page.wait_for_selector(".wc-square")
    page.wait_for_timeout(500)
    assert "/games/web-climb/" in page.url, f"tile went to {page.url}"
    assert page.evaluate("getComputedStyle(document.querySelector('.header')).display") == "none", \
        "the shared header is visible inside Web Climb"
    for _ in range(4):
        page.go_back()
        page.wait_for_timeout(250)
    assert "/games/web-climb/" in page.url, f"Back escaped Web Climb — now at {page.url}"
    ok("Back can't leave Web Climb either")

    dims = page.evaluate("""() => {
        const rs = [...document.querySelectorAll('.wc-square')].map(c => c.getBoundingClientRect());
        const dial = p => document.querySelector('.wc-dial[data-player=' + p + ']');
        const box = p => dial(p).getBoundingClientRect();
        const bb = box('blue'), rb = box('red');
        const bd = document.getElementById('wcBoard').getBoundingClientRect();
        return {
            n: rs.length,
            skew: Math.max(...rs.map(r => Math.abs(r.width - r.height))),
            over: document.body.scrollHeight - innerHeight,
            wide: document.documentElement.scrollWidth - innerWidth,
            dials: document.querySelectorAll('.wc-dial').length,
            blueW: bb.width, blueH: bb.height, redW: rb.width, redH: rb.height,
            round: ['blue', 'red'].every(p => getComputedStyle(dial(p)).borderRadius === '50%'),
            wedges: [...dial('blue').querySelectorAll('.wc-wedge-num')].map(e => e.textContent).join(''),
            numFont: parseFloat(getComputedStyle(dial('blue').querySelector('.wc-wedge-num')).fontSize),
            oneSpin: document.getElementById('wcSpin') === null,
            blueLeft: bb.left < rb.left, dialsBelow: bb.top >= bd.bottom - 1 && rb.top >= bd.bottom - 1,
            dialsOn: Math.max(bb.bottom, rb.bottom) - innerHeight,
            font: parseFloat(getComputedStyle(document.querySelector('.wc-num')).fontSize),
            nums: [...document.querySelectorAll('.wc-square')].map(c => +c.dataset.n).slice(0, 10),
            tokens: [...document.querySelectorAll('.wc-token')].map(t => t.dataset.player),
            jumps: Object.keys(window.WC_JUMPS).length,
        };
    }""")
    assert dims["n"] == 50, f"board has {dims['n']} squares"
    assert dims["skew"] <= 2, f"squares are {dims['skew']}px off square"
    assert dims["over"] <= 0 and dims["wide"] <= 0, "the page scrolls"
    assert dims["dials"] == 2 and dims["oneSpin"], f"{dims['dials']} dials, or the old spin button is still there"
    assert dims["dialsOn"] <= 0, "the dials are off the bottom of the screen"
    for who in ("blue", "red"):
        w, h = dims[who + "W"], dims[who + "H"]
        assert w >= 120 and h >= 120, f"{who} dial is {w}x{h}"
        assert abs(w - h) <= 1, f"{who} dial is {w}x{h}, not round"
    assert dims["round"], "a dial is not drawn as a circle"
    assert dims["wedges"] == "123456", f"the wedges read {dims['wedges']}"
    assert dims["numFont"] >= 24, f"wedge numerals are {dims['numFont']}px"
    assert dims["blueLeft"] and dims["dialsBelow"], "blue's dial should sit bottom-left, red's bottom-right, under the board"
    assert dims["font"] >= 24, f"square numbers are {dims['font']}px"
    assert dims["nums"] == [50, 49, 48, 47, 46, 41, 42, 43, 44, 45], f"top rows read {dims['nums']}"
    assert sorted(dims["tokens"]) == ["blue", "red"], f"tokens are {dims['tokens']}"
    assert dims["jumps"] == 8, f"{dims['jumps']} chutes and ladders"
    ok(f"5x10 square board, two {dims['blueW']:.0f}px dials, two spiders, nothing scrolls")

    # Wide: blue's dial left of the board, red's right, and still no scrolling.
    portrait = page.viewport_size
    page.set_viewport_size({"width": 1366, "height": 768})
    page.wait_for_timeout(300)
    wide = page.evaluate("""() => {
        const r = s => document.querySelector(s).getBoundingClientRect();
        const bd = r('#wcBoard'), bl = r('.wc-dial[data-player=blue]'), rd = r('.wc-dial[data-player=red]');
        const sq = [...document.querySelectorAll('.wc-square')].map(c => c.getBoundingClientRect());
        return {
            over: document.body.scrollHeight - innerHeight,
            wide: document.documentElement.scrollWidth - innerWidth,
            sides: bl.right <= bd.left && rd.left >= bd.right,
            centred: Math.abs((bd.left + bd.right) / 2 - innerWidth / 2) <= 4,
            dials: Math.min(bl.width, rd.width),
            inside: bd.bottom <= innerHeight && bl.bottom <= innerHeight && rd.bottom <= innerHeight && bd.top >= 0,
            skew: Math.max(...sq.map(c => Math.abs(c.width - c.height))),
        };
    }""")
    assert wide["over"] <= 0 and wide["wide"] <= 0, "Web Climb scrolls at 1366x768"
    assert wide["inside"], "Web Climb spills off the screen at 1366x768"
    assert wide["sides"] and wide["centred"], f"dials should flank a centred board at 1366x768: {wide}"
    assert wide["dials"] >= 120 and wide["skew"] <= 2, f"wide dials {wide['dials']}px, squares {wide['skew']}px off"
    ok(f"at 1366x768 the dials ({wide['dials']:.0f}px) flank the board and nothing scrolls")

    # #54: a landscape tablet under browser bars is just under 5:4. It must still
    # get the dials on the sides and a board that runs (nearly) the full height.
    for vp in ({"width": 980, "height": 800}, {"width": 1100, "height": 900}):
        page.set_viewport_size(vp)
        page.wait_for_timeout(300)
        tab = page.evaluate("""() => {
            const r = s => document.querySelector(s).getBoundingClientRect();
            const bd = r('#wcBoard'), bl = r('.wc-dial[data-player=blue]'), rd = r('.wc-dial[data-player=red]');
            return { sides: bl.right <= bd.left && rd.left >= bd.right, tall: bd.height / innerHeight,
                     over: document.body.scrollHeight - innerHeight };
        }""")
        assert tab["sides"], f"at {vp} the dials are not either side of the board: {tab}"
        assert tab["tall"] >= 0.85, f"at {vp} the board is only {tab['tall']:.0%} of the height"
        assert tab["over"] <= 0, f"Web Climb scrolls at {vp}"
    ok(f"landscape tablet sizes: dials on the sides, board {tab['tall']:.0%} of the height")
    vis = page.evaluate("getComputedStyle(document.getElementById('wcBanner')).visibility")
    assert vis == "hidden", f"the turn banner is showing during play ({vis})"
    ok("no turn banner during play: the lit dial says whose go it is")
    page.set_viewport_size(portrait)
    page.wait_for_timeout(300)

    def wc():
        return page.evaluate("WC_STATE()")

    def wc_settle():
        page.wait_for_function("!WC_STATE().moving", timeout=5000)
        return wc()

    def spin():
        """Tap the dial of whoever's go it is."""
        page.click(f".wc-dial[data-player={wc()['turn']}]")

    def shell_bg():
        return page.evaluate("""() => {
            const s = document.querySelector('.game-shell');
            return [s.dataset.turn, getComputedStyle(s).backgroundImage];
        }""")

    page.evaluate("window.FF_WC_FAST = true")
    assert wc()["turn"] == "blue", "blue should start"

    # Only the current dial is live; the other one dims and ignores taps.
    look = page.evaluate("""() => {
        const o = p => getComputedStyle(document.querySelector('.wc-dial[data-player=' + p + ']')).opacity;
        return { blue: +o('blue'), red: +o('red') };
    }""")
    assert look["blue"] == 1 and look["red"] < 0.5, f"dial opacities are {look}"
    page.evaluate("() => { const d = document.querySelector('.wc-dial[data-player=red]'); for (let i = 0; i < 5; i++) d.click(); }")
    page.wait_for_timeout(150)
    st = wc()
    assert st["turn"] == "blue" and not st["moving"] and st["pos"] == {"blue": 0, "red": 0}, \
        f"tapping the other kid's dial changed things: {st}"
    ok("only the current player's dial answers a tap")

    # The screen takes the colour of whoever's go it is.
    blue_turn, blue_bg = shell_bg()
    assert blue_turn == "blue", f"data-turn is {blue_turn} on blue's go"

    # Mash the live dial: one roll, one spider moves, and the turn passes to red.
    page.evaluate("WC_FORCE_ROLL(2)")
    page.evaluate("() => { const b = document.querySelector('.wc-dial[data-player=blue]'); for (let i = 0; i < 10; i++) b.click(); }")
    st = wc_settle()
    assert st["pos"] == {"blue": 2, "red": 0}, f"ten taps moved the spiders to {st['pos']}"
    assert st["turn"] == "red", f"turn is {st['turn']}, not red"
    ok("mashing the live dial moves one spider once and passes the turn")

    red_turn, red_bg = shell_bg()
    assert red_turn == "red", f"data-turn is {red_turn} on red's go"
    assert red_bg != blue_bg, "the background didn't change between blue's go and red's"
    ok("the whole screen changes colour with the turn (blue -> red)")

    # The wheel stops with the rolled number's wedge under the pointer.
    def under_pointer(who):
        return page.evaluate("""(who) => {
            const d = document.querySelector('.wc-dial[data-player=' + who + ']');
            const m = new DOMMatrix(getComputedStyle(d.querySelector('.wc-wheel')).transform);
            const turned = Math.atan2(m.b, m.a) * 180 / Math.PI;
            return [Math.floor((((360 - turned) % 360) + 360) % 360 / 60) + 1, +d.dataset.value];
        }""", who)

    # (Rolls chosen to stay clear of every jump, so the ladder and chute checks
    # below still start from open ground.)
    for n, who in ((5, "red"), (6, "blue"), (1, "red")):
        assert wc()["turn"] == who, f"expected {who}'s go, got {wc()['turn']}"
        page.evaluate(f"WC_FORCE_ROLL({n})")
        spin()
        wc_settle()
        wedge, shown = under_pointer(who)
        assert wedge == n and shown == n, f"rolled {n} but the pointer is on {wedge} (data-value {shown})"
    ok("a forced roll lands that number's wedge under the pointer")
    tilt = page.evaluate("""() => [...document.querySelectorAll('.wc-dial')].flatMap(d => {
        const w = new DOMMatrix(getComputedStyle(d.querySelector('.wc-wheel')).transform);
        return [...d.querySelectorAll('.wc-wedge-num')].map(n => {
            const m = w.multiply(new DOMMatrix(getComputedStyle(n).transform));
            return Math.abs(Math.atan2(m.b, m.a) * 180 / Math.PI);
        });
    })""")
    assert max(tilt) < 1, f"dial numerals are tilted up to {max(tilt):.1f} degrees after a spin"
    ok("the dial numerals stay upright however the wheel stops (a tilted 1 reads as a 7)")

    # The ladder and the chute come from the board itself, so the test can't
    # drift from it: the first ladder (lowest bottom) and the first chute.
    jumps = {int(k): v for k, v in page.evaluate("WC_JUMPS").items()}
    ladder_from, ladder_to = next((k, v) for k, v in sorted(jumps.items()) if v > k)
    chute_from, chute_to = next((k, v) for k, v in sorted(jumps.items()) if v < k)

    def wc_step(roll):
        page.evaluate(f"WC_FORCE_ROLL({roll})")
        spin()
        return wc_settle()

    def wc_walk(who, target):
        """Take turns until `who` rolls exactly onto `target` (a jump start).
        Everyone else's rolls, and `who`'s on the way, dodge every jump."""
        for _ in range(60):
            st = wc()
            here = st["pos"][st["turn"]]
            if st["turn"] == who:
                if target - here in range(1, 7):
                    return wc_step(target - here)
                roll = max(n for n in range(1, 7) if here + n < target and here + n not in jumps)
            else:
                roll = max(n for n in range(1, 7) if here + n not in jumps and here + n < 50)
            wc_step(roll)
        raise AssertionError(f"could not walk {who} to {target}: {wc()}")

    # A ladder: red walks onto the bottom of the first ladder and zips up it.
    st = wc_walk("red", ladder_from)
    assert st["pos"]["red"] == ladder_to, f"red ended at {st['pos']['red']}, not {ladder_to}"
    ok(f"landing on a ladder bottom zips up to the top of it ({ladder_from} -> {ladder_to})")

    # A chute: blue walks onto the first chute's top and slides down.
    st = wc_walk("blue", chute_from)
    assert st["pos"]["blue"] == chute_to, f"blue ended at {st['pos']['blue']}, not {chute_to}"
    ok(f"landing on a chute top slides down to the bottom of it ({chute_from} -> {chute_to})")

    # Both spiders to the top with forced rolls that dodge the chutes. Each one
    # must get a party; overshooting 50 is fine; and a fresh game follows.
    result = page.evaluate("""async () => {
        const sleep = ms => new Promise(r => setTimeout(r, ms));
        const board = document.getElementById('wcBoard');
        const banner = document.getElementById('wcBanner');
        const J = window.WC_JUMPS;
        const round = board.dataset.round;
        const seen = { top: new Set(), party: false };
        for (let guard = 0; board.dataset.round === round; guard++) {
            if (guard > 20000) throw new Error('the game never finished');
            const s = WC_STATE();
            const m = banner.textContent.match(/(Blue|Red) spider made it to the top/);
            if (m) seen.top.add(m[1]);
            if (/Both spiders made it/.test(banner.textContent)) seen.party = true;
            if (!s.moving && board.dataset.state === 'play' && s.finished.length < 2) {
                const p = s.pos[s.turn];
                let roll = 1;
                for (let n = 6; n >= 1; n--) {
                    const t = Math.min(50, p + n);
                    if (!(J[t] && J[t] < t)) { roll = n; break; }
                }
                // Past 50 on purpose once the spider is close: the overshoot rule.
                if (p >= 45) roll = 6;
                WC_FORCE_ROLL(roll);
                document.querySelector('.wc-dial[data-player=' + s.turn + ']').click();
            }
            await sleep(1);
        }
        return { top: [...seen.top].sort(), party: seen.party, parties: board.dataset.parties,
                 state: WC_STATE() };
    }""")
    assert result["top"] == ["Blue", "Red"], f"parties seen for {result['top']}"
    assert result["party"] and result["parties"] == "1", f"no big party: {result}"
    assert result["state"]["pos"] == {"blue": 0, "red": 0} and result["state"]["finished"] == [], \
        f"a fresh game wasn't dealt: {result['state']}"
    ok("each spider reaching 50 gets a party, both get a big one, then a fresh game starts")

    assert not errors, "JS errors in Web Climb: " + "; ".join(errors)
    ok("no JS errors while playing")

    # ---- spell it ------------------------------------------------------------
    section("Spell It (a picture, its letters, a garden that only grows)")
    page.evaluate("localStorage.removeItem('funforge_unlocked')")
    go("/games/")
    assert page.locator(".game-card-spell").count() == 1, "the picker has no Spell It tile"
    assert "Spell It" in page.locator(".game-card-spell").inner_text(), "tile is mislabelled"
    ok("the picker shows the Spell It tile")

    errors.clear()
    page.click(".game-card-spell")
    page.wait_for_selector(".spell-tile")
    page.wait_for_timeout(500)
    assert "/games/spell/" in page.url, f"tile went to {page.url}"
    assert page.evaluate("getComputedStyle(document.querySelector('.header')).display") == "none", \
        "the shared header is visible inside Spell It"
    board = page.locator("#spellBoard")
    word = board.get_attribute("data-word")
    assert len(word) == 3, f"the first word should be three letters, got {word!r}"
    assert page.locator(".spell-slot").count() == 3, "one slot per letter"
    ok(f"the page loads on a three-letter word ({word})")

    dims = page.evaluate("""() => {
        const t = [...document.querySelectorAll('.spell-tile')];
        const r = t.map(e => e.getBoundingClientRect());
        return {
            n: t.length,
            w: Math.min(...r.map(x => x.width)),
            h: Math.min(...r.map(x => x.height)),
            font: Math.min(...t.map(e => parseFloat(getComputedStyle(e).fontSize))),
            hear: document.getElementById('spellHear').getBoundingClientRect().width,
            over: document.documentElement.scrollWidth - innerWidth,
            tall: document.body.scrollHeight - innerHeight,
        };
    }""")
    assert 6 <= dims["n"] <= 8, f"{dims['n']} letter tiles — should be 6 to 8, not the alphabet"
    assert dims["w"] >= 80 and dims["h"] >= 80, f"tiles are only {dims['w']}x{dims['h']}"
    assert dims["font"] >= 32, f"tile font is {dims['font']}px"
    assert dims["hear"] >= 80, f"the 🔊 button is {dims['hear']}px wide"
    assert dims["over"] <= 0 and dims["tall"] <= 0, f"the page scrolls: {dims}"
    ok(f"{dims['n']} letter tiles, 80px+ with a {dims['font']:.0f}px font; nothing scrolls")

    for _ in range(4):
        page.go_back()
        page.wait_for_timeout(250)
    assert "/games/spell/" in page.url, f"Back escaped Spell It — now at {page.url}"
    ok("Back can't leave Spell It either")

    def state():
        return page.evaluate("""() => { const b = document.getElementById('spellBoard');
            return { word: b.dataset.word, filled: +b.dataset.filled, next: b.dataset.next,
                     state: b.dataset.state, round: +b.dataset.round,
                     garden: +document.getElementById('spellGarden').dataset.count }; }""")

    def tap_letter(ch):
        page.locator(f'.spell-tile[data-letter="{ch}"]').click()

    # A wrong letter: nothing fills, nothing is lost, the tile just wiggles.
    before = state()
    wrong = page.evaluate("""() => { const b = document.getElementById('spellBoard');
        const t = [...document.querySelectorAll('.spell-tile')].find(e => e.dataset.letter !== b.dataset.next);
        return t.dataset.letter; }""")
    tap_letter(wrong)
    page.wait_for_timeout(100)
    after = state()
    assert after == before, f"a wrong letter changed the board: {before} -> {after}"
    assert page.locator(".spell-tile-wiggle").count() == 1, "the wrong tile did not wiggle"
    assert page.locator(".spell-slot-filled").count() == 0, "a wrong letter filled a slot"
    ok("a wrong letter wiggles and changes nothing")

    # Right letters in order: each fills the next slot and grows a flower.
    word = before["word"]
    for i, ch in enumerate(word[:-1]):
        tap_letter(ch)
        st = state()
        assert st["filled"] == i + 1 and st["garden"] == i + 1, f"after {ch}: {st}"
    slot_text = page.eval_on_selector_all(".spell-slot", "els => els.map(e => e.textContent)")
    assert slot_text == list(word[:-1]) + [""], f"slots read {slot_text}"
    ok("right letters fill the slots in order, one flower each")

    tap_letter(word[-1])
    assert state()["state"] == "cheer", "the finished word did not celebrate"
    assert page.locator(".spell-bit").count() > 0, "no confetti"
    page.locator(".spell-tile").first.click()      # during the celebration: ignored
    assert state()["filled"] == len(word), "a tap during the celebration changed the board"
    ok("a finished word celebrates with confetti, and taps meanwhile are ignored")

    page.wait_for_function("document.getElementById('spellBoard').dataset.round === '2'", timeout=8000)
    st = state()
    assert st["state"] == "play" and st["filled"] == 0, f"the next word was not dealt fresh: {st}"
    assert st["garden"] == len(word), "the garden lost flowers between words"
    ok("about three seconds later the next word is dealt; the garden keeps its flowers")

    # Ten words, fast-forwarded, tapping the right letters: no errors, and the
    # ladder widens (3 letters, then 4 joins after 5 words, then 5 after 10).
    errors.clear()
    result = page.evaluate("""async () => {
        window.FF_SPELL_FAST = true;
        const sleep = ms => new Promise(r => setTimeout(r, ms));
        const b = document.getElementById('spellBoard');
        const lens = [];
        for (let n = 0; n < 15; n++) {
            const round = b.dataset.round;
            const word = b.dataset.word;
            lens.push(word.length);
            for (const ch of word) {
                const t = [...document.querySelectorAll('.spell-tile')].find(e => e.dataset.letter === ch);
                if (!t) throw new Error('no tile for ' + ch + ' in ' + word);
                t.click();
            }
            if (b.dataset.state !== 'cheer') throw new Error(word + ' did not complete');
            for (let g = 0; b.dataset.round === round; g++) {
                if (g > 2000) throw new Error('no new word after ' + word);
                await sleep(3);
            }
        }
        return lens;
    }""")
    # The page was already one word in, so word i is dealt after i + 1 completions.
    assert all(n == 3 for n in result[:4]), f"early words should be 3 letters: {result}"
    assert max(result[4:9]) <= 4, f"five-letter words came too early: {result}"
    assert max(result) <= 5, f"words longer than five: {result}"
    ok(f"15 words completed fast; lengths {''.join(map(str, result))}")

    # Five-letter words at phone size: nothing overflows sideways.
    for _ in range(40):
        if len(page.get_attribute("#spellBoard", "data-word")) == 5:
            break
        word = page.get_attribute("#spellBoard", "data-word")
        for ch in word:
            tap_letter(ch)
        page.wait_for_function("document.getElementById('spellBoard').dataset.state === 'play'", timeout=3000)
    word = page.get_attribute("#spellBoard", "data-word")
    assert len(word) == 5, "never dealt a five-letter word after ten completed"
    fit = page.evaluate("""() => {
        const rs = [...document.querySelectorAll('.spell-slot')].map(e => e.getBoundingClientRect());
        return { over: document.documentElement.scrollWidth - innerWidth,
                 left: Math.min(...rs.map(r => r.left)), right: Math.max(...rs.map(r => r.right)),
                 w: innerWidth, slot: rs[0].width,
                 tiles: [...document.querySelectorAll('.spell-tile')].every(e => {
                     const r = e.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; }) };
    }""")
    assert fit["over"] <= 0 and fit["left"] >= 0 and fit["right"] <= fit["w"] and fit["tiles"], \
        f"a five-letter word overflows the phone: {fit}"
    ok(f"a five-letter word ({word}) fits the phone: slots {fit['slot']:.0f}px wide, no sideways scroll")

    assert not errors, "JS errors in Spell It: " + "; ".join(errors)
    ok("no JS errors while playing")

    # ---- bubble pop ----------------------------------------------------------
    section("Bubble Pop (every tap pops something, nothing can go wrong)")
    go("/games/")
    assert page.locator(".game-card-bub").count() == 1, "the picker has no Bubbles tile"
    assert "Bubbles" in page.locator(".game-card-bub").inner_text(), "Bubbles tile is mislabelled"
    r = page.locator(".game-card-bub").bounding_box()
    assert r["width"] >= 80 and r["height"] >= 80, f"the Bubbles tile is too small to hit: {r}"
    ok("the picker shows the Bubbles tile")

    page.click(".game-card-bub")
    page.wait_for_selector("#bubStage")
    page.wait_for_timeout(700)
    assert "/games/bubbles/" in page.url, f"tile went to {page.url}"
    assert page.evaluate("getComputedStyle(document.querySelector('.header')).display") == "none", \
        "the shared header is visible inside Bubble Pop"
    n = page.locator(".bub-bubble").count()
    assert 6 <= n <= 10, f"{n} bubbles on screen at the start, want roughly 6-10"
    sizes = page.eval_on_selector_all(
        ".bub-bubble", "els => els.map(e => e.getBoundingClientRect().width)")
    assert sizes and all(45 <= s <= 210 for s in sizes), f"bubble sizes outside 45-210px: {sizes}"
    assert page.evaluate("document.body.scrollHeight - innerHeight") <= 0, "Bubble Pop scrolls"
    # Random events would fire mid-check; the tests below start the ones they want.
    page.evaluate("window.FF_BUB_AUTO(false)")
    ok(f"the page loads with {n} bubbles, 45-210px, and no scrolling")

    for _ in range(4):
        page.go_back()
        page.wait_for_timeout(250)
    assert "/games/bubbles/" in page.url, f"Back escaped Bubble Pop — now at {page.url}"
    ok("Back can't leave Bubble Pop either")

    def stage_num(attr):
        return int(page.evaluate(f"document.getElementById('bubStage').dataset.{attr}"))

    # Pick a bubble whose centre is on screen and outside every other bubble's
    # (fattened) hit area, so the tap can only mean that bubble.
    target = page.evaluate("""() => {
        const st = document.getElementById('bubStage').getBoundingClientRect();
        const all = [...document.querySelectorAll('.bub-bubble')].map(e => {
            const r = e.getBoundingClientRect();
            return { id: e.dataset.id, x: r.left + r.width / 2, y: r.top + r.height / 2, r: r.width / 2 };
        });
        return all.find(b =>
            b.x > st.left + 10 && b.x < st.right - 10 && b.y > st.top + 10 && b.y < st.bottom - 10 &&
            all.every(o => o.id === b.id || Math.hypot(o.x - b.x, o.y - b.y) > o.r + 14)) || null;
    }""")
    assert target, "no clear bubble to tap"
    pops_before, spawned_before = stage_num("pops"), stage_num("spawned")
    page.mouse.click(target["x"], target["y"])
    page.wait_for_timeout(100)
    assert page.locator(f".bub-bubble[data-id='{target['id']}']").count() == 0, "the tapped bubble is still there"
    assert stage_num("pops") == pops_before + 1, "the pop was not counted"
    assert page.locator(".bub-bit").count() > 0, "no burst of particles when it popped"
    ok("tapping a bubble pops it, with a burst")

    page.wait_for_function(
        f"+document.getElementById('bubStage').dataset.spawned > {spawned_before}", timeout=6000)
    page.wait_for_function("document.querySelectorAll('.bub-bubble').length >= 6", timeout=6000)
    ok("new bubbles keep rising after one pops")

    # Empty space grows a small bubble under the finger.
    spot = page.evaluate("""() => {
        const st = document.getElementById('bubStage').getBoundingClientRect();
        const bs = [...document.querySelectorAll('.bub-bubble')].map(e => e.getBoundingClientRect());
        for (let i = 0; i < 400; i++) {
            const x = st.left + 40 + Math.random() * (st.width - 80);
            const y = st.top + 40 + Math.random() * (st.height - 80);
            if (bs.every(r => Math.hypot(x - (r.left + r.width / 2), y - (r.top + r.height / 2)) > r.width / 2 + 70))
                return { x, y };
        }
        return null;
    }""")
    assert spot, "no empty space to tap"
    before = page.locator(".bub-bubble[data-kind=finger]").count()
    page.mouse.click(spot["x"], spot["y"])
    page.wait_for_timeout(100)
    assert page.locator(".bub-bubble[data-kind=finger]").count() == before + 1, \
        "tapping empty space did not make a bubble"
    ok("tapping empty space makes a small bubble under the finger")

    # A real fingertip lands low, and late on a rising bubble (#40): a touch just
    # under the rim, and one just beside it, still pop the bubble aimed at.
    for label, ox, oy in (("under", 0, 22), ("beside", 20, 0)):
        pops_before = stage_num("pops")
        # One bubble alone in the middle (#44): with the screen full, a neighbour
        # could sit closer to the touch than the target and rightly win it.
        hit = page.evaluate("""([ox, oy]) => {
            const st = document.getElementById('bubStage');
            FF_BUB_AUTO(false);
            FF_BUB_CLEAR();
            const el = st.querySelector(`.bub-bubble[data-id='${FF_BUB_SPAWN('normal', '')}']`);
            if (!el) return null;
            const r = el.getBoundingClientRect();
            const x = r.left + r.width / 2 + (ox ? r.width / 2 + ox : 0);
            const y = r.top + r.height / 2 + (oy ? r.height / 2 + oy : 0);
            st.dispatchEvent(new PointerEvent('pointerdown', { pointerId: 40, pointerType: 'touch',
                isPrimary: true, bubbles: true, cancelable: true, clientX: x, clientY: y, width: 20, height: 20 }));
            return el.dataset.id;
        }""", [ox, oy])
        assert hit, "no bubble clear of the edges to aim at"
        page.wait_for_timeout(100)
        assert page.locator(f".bub-bubble[data-id='{hit}']").count() == 0, \
            f"a touch just {label} the rim did not pop the bubble"
        assert stage_num("pops") == pops_before + 1, f"the {label}-the-rim pop was not counted"
    ok("a touch just under or beside the rim still pops the bubble aimed at")
    page.wait_for_function("document.querySelectorAll('.bub-bubble').length >= 6", timeout=6000)

    # Several fingers at once: three simultaneous pointers, each with its own id.
    pops_before = stage_num("pops")
    page.evaluate("""() => {
        const st = document.getElementById('bubStage');
        const bs = [...document.querySelectorAll('.bub-bubble')].slice(0, 3).map(e => e.getBoundingClientRect());
        bs.forEach((r, i) => st.dispatchEvent(new PointerEvent('pointerdown', {
            pointerId: 20 + i, pointerType: 'touch', isPrimary: i === 0, bubbles: true, cancelable: true,
            clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 })));
    }""")
    assert stage_num("pops") - pops_before >= 2, "simultaneous touches were not all handled"
    ok("several fingers at once each pop their own bubble")

    st_box = page.locator("#bubStage").bounding_box()
    for _ in range(50):
        import random as _random
        page.mouse.click(st_box["x"] + _random.uniform(2, st_box["width"] - 2),
                         st_box["y"] + _random.uniform(2, st_box["height"] - 2))
    page.wait_for_timeout(500)
    n = page.locator(".bub-bubble").count()
    assert 1 <= n <= 14, f"{n} bubbles after the mashing — should stay tidy"
    assert "/games/bubbles/" in page.url, "mashing left the game"
    assert not errors, "JS errors in Bubble Pop: " + "; ".join(errors)
    ok("50 rapid taps at random spots: no JS errors, still a tidy screenful")

    # -- surprises: critters, special bubbles, events --
    def settle():
        page.wait_for_function("+document.getElementById('bubStage').dataset.critters === 0 && "
                               "document.getElementById('bubStage').dataset.event === ''", timeout=15000)

    def spawn_and_pop(kind, critter=None):
        """Spawn a bubble at the centre through the test hook and tap it; returns its element's data-kind."""
        bid = page.evaluate("([k, c]) => window.FF_BUB_SPAWN(k, c)", [kind, critter])
        sel = f".bub-bubble[data-id='{bid}']"
        info = page.evaluate("(sel) => { const e = document.querySelector(sel); const r = e.getBoundingClientRect();"
                             " return { kind: e.dataset.kind, critter: e.dataset.critter, x: r.left + r.width / 2, y: r.top + r.height / 2 }; }", sel)
        page.mouse.click(info["x"], info["y"])
        page.wait_for_timeout(60)
        assert page.locator(sel).count() == 0, f"the {kind} bubble did not pop"
        return info

    settle()
    for kind in ("normal", "tiny", "giant", "rainbow", "golden", "splitter", "surprise"):
        bid = page.evaluate("(k) => window.FF_BUB_SPAWN(k)", kind)
        got = page.evaluate("(id) => document.querySelector(`.bub-bubble[data-id='${id}']`).dataset.kind", bid)
        assert got == kind, f"spawned {kind}, element says data-kind={got}"
    ok("every bubble kind spawns with its data-kind")

    CRITTERS = ["fish", "chick", "butterfly", "star", "frog", "ladybug", "bee", "balloon", "octopus", "unicorn"]
    for name in CRITTERS:
        settle()
        info = spawn_and_pop("normal", name)
        assert info["critter"] == name, f"data-critter is {info['critter']!r}, wanted {name}"
        assert stage_num("critters") >= 1, f"popping the {name} bubble freed nothing"
        page.wait_for_function("+document.getElementById('bubStage').dataset.critters === 0", timeout=4500)
    ok("each of the ten critters is freed, does its thing, and leaves within 4s")

    settle()
    before = page.locator(".bub-bubble").count()
    spawn_and_pop("splitter", "")
    assert page.locator(".bub-bubble").count() >= before + 2, "a splitter did not split into more bubbles"
    ok("a splitter pops into 3-4 small bubbles")

    for kind in ("rainbow", "golden"):
        settle()
        spawn_and_pop(kind)
        assert page.locator(".bub-part").count() > 12, f"the {kind} bubble popped without a shower of bits"
    ok("rainbow and golden bubbles burst into confetti and coins")

    settle()
    spawn_and_pop("surprise")
    page.wait_for_timeout(400)
    assert page.locator(".bub-part, .bub-critter").count() > 0, "the surprise bubble opened onto nothing"
    ok("a surprise bubble opens onto something")

    for name in ("shower", "parade", "giant", "rainbow"):
        settle()
        page.evaluate("(n) => window.FF_BUB_EVENT(n)", name)
        assert page.evaluate("document.getElementById('bubStage').dataset.event") == name, f"{name} event did not start"
        if name == "shower":
            assert stage_num("bubbles") >= 15, "the bubble shower brought too few bubbles"
        if name == "parade":
            page.wait_for_timeout(300)
            assert stage_num("critters") >= 4, "the parade has no critters"
            walker = page.evaluate("""() => { const st = document.getElementById('bubStage').getBoundingClientRect();
                const c = [...document.querySelectorAll('.bub-critter')].map(e => e.getBoundingClientRect())
                    .find(r => r.left > st.left + 20 && r.right < st.right - 20); return c ? { x: c.left + c.width / 2, y: c.top + c.height / 2 } : null; }""")
            if walker:
                page.mouse.click(walker["x"], walker["y"])
                page.wait_for_timeout(250)
        if name == "giant":
            giant = page.locator(".bub-bubble[data-kind=giant]").last
            assert giant.count() == 1, "no giant bubble came"
        if name == "rainbow":
            page.wait_for_timeout(200)
            kinds = page.eval_on_selector_all(".bub-bubble", "els => els.map(e => e.dataset.kind)")
            assert all(k == "rainbow" for k in kinds), f"the rainbow wave left {set(kinds)}"
            assert page.locator(".bub-sweep").count() == 1, "no rainbow sweep"
        page.wait_for_function("document.getElementById('bubStage').dataset.event === ''", timeout=24000)
    ok("each special event starts (data-event set), does its thing, and ends (data-event cleared)")

    # The giant bubble: pop it and the whole screen celebrates.
    settle()
    page.evaluate("window.FF_BUB_EVENT('giant')")
    page.wait_for_function("""() => { const e = document.querySelector('.bub-bubble[data-kind=giant]');
        return e && e.getBoundingClientRect().bottom < document.getElementById('bubStage').getBoundingClientRect().bottom - 40; }""",
        timeout=8000)
    gpos = page.evaluate("""() => { const e = [...document.querySelectorAll('.bub-bubble[data-kind=giant]')].pop(); const r = e.getBoundingClientRect();
        return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; }""")
    page.mouse.click(gpos["x"], gpos["y"])
    page.wait_for_timeout(300)
    assert page.locator(".bub-conf").count() >= 20, "popping the giant bubble did not rain confetti"
    ok("popping the giant bubble sets off a screen-wide celebration")

    # Mash with taps from several fingers while events run: no errors, no leaks.
    settle()
    import random as _r2
    for rnd in range(4):
        page.evaluate("(n) => window.FF_BUB_EVENT(n)", ["shower", "parade", "giant", "rainbow"][rnd])
        for _ in range(20):
            page.mouse.click(st_box["x"] + _r2.uniform(2, st_box["width"] - 2),
                             st_box["y"] + _r2.uniform(2, st_box["height"] - 2))
        page.evaluate("""() => { const st = document.getElementById('bubStage'), r = st.getBoundingClientRect();
            for (let i = 0; i < 12; i++) st.dispatchEvent(new PointerEvent('pointerdown', { pointerId: 40 + (i % 3),
                pointerType: 'touch', isPrimary: i % 3 === 0, bubbles: true, cancelable: true,
                clientX: r.left + Math.random() * r.width, clientY: r.top + Math.random() * r.height })); }""")
        page.wait_for_timeout(600)
    nodes = page.evaluate("document.getElementById('bubStage').querySelectorAll('*').length")
    assert nodes < 400, f"{nodes} nodes under the stage after the mash — something leaks"
    assert "/games/bubbles/" in page.url, "mashing left the game"
    assert not errors, "JS errors in Bubble Pop: " + "; ".join(errors)
    ok(f"92 more taps (single and multi-touch) through four events: no JS errors, {nodes} nodes on stage")

    # ---- animal sounds -------------------------------------------------------
    section("Animal Sounds (twelve real animals, one sound at a time)")
    original_size = page.viewport_size
    page.set_viewport_size({"width": 412, "height": 860})
    go("/games/")
    assert page.locator(".game-card-ani").count() == 1, "the picker has no Animals tile"
    assert "Animals" in page.locator(".game-card-ani").inner_text(), "Animals tile is mislabelled"
    # With six or so tiles the picker may scroll on a phone; that is fine, but
    # the tiles and their text must not shrink to fit.
    for sel in (".game-card-bub", ".game-card-ani"):
        r = page.locator(sel).bounding_box()
        assert r["width"] >= 80 and r["height"] >= 80, f"{sel} is too small to hit: {r}"
    fs = page.evaluate("parseFloat(getComputedStyle(document.querySelector('.game-card-ani .game-card-text')).fontSize)")
    assert fs >= 24, f"picker text is {fs}px"
    ok("the picker shows the Animals tile")

    page.click(".game-card-ani")
    page.wait_for_selector(".ani-tile")
    page.wait_for_timeout(500)
    assert "/games/animals/" in page.url, f"tile went to {page.url}"
    assert page.evaluate("getComputedStyle(document.querySelector('.header')).display") == "none", \
        "the shared header is visible inside Animal Sounds"
    assert page.locator(".ani-tile").count() == 12, "Animal Sounds should have twelve animals"
    sounds = page.evaluate("""async () => Promise.all([...document.querySelectorAll('.ani-tile')].map(async t => {
        const r = await fetch(t.dataset.sound);
        return [t.dataset.animal, r.status, r.headers.get('content-type'), (await r.arrayBuffer()).byteLength];
    }))""")
    bad = [x for x in sounds if x[1] != 200 or "audio" not in (x[2] or "") or x[3] < 2000]
    assert not bad, f"animal recordings missing or not audio: {bad}"
    ok("the page loads on twelve animals, each with a real recording")

    for _ in range(4):
        page.go_back()
        page.wait_for_timeout(250)
    assert "/games/animals/" in page.url, f"Back escaped Animal Sounds — now at {page.url}"
    ok("Back can't leave Animal Sounds either")

    def check_fit(label):
        dims = page.evaluate("""() => {
            const rs = [...document.querySelectorAll('.ani-tile')].map(t => t.getBoundingClientRect());
            return {
                small: Math.min(...rs.map(r => Math.min(r.width, r.height))),
                skew: Math.max(...rs.map(r => Math.abs(r.width - r.height))),
                inside: rs.every(r => r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight),
                over: document.documentElement.scrollHeight - innerHeight,
                overX: document.documentElement.scrollWidth - innerWidth,
            };
        }""")
        assert dims["small"] >= 120, f"{label}: tiles are only {dims['small']}px — too small for small hands"
        assert dims["skew"] <= 2, f"{label}: tiles are {dims['skew']}px off square"
        assert dims["inside"], f"{label}: a tile hangs off the screen"
        assert dims["over"] <= 0 and dims["overX"] <= 0, f"{label}: the page scrolls ({dims})"

    check_fit("412x860")
    for w, h in [(393, 727), (1280, 800), (860, 412)]:
        page.set_viewport_size({"width": w, "height": h})
        page.wait_for_timeout(300)
        check_fit(f"{w}x{h}")
    page.set_viewport_size({"width": 412, "height": 860})
    page.wait_for_timeout(300)
    ok("tiles are 120px+, square, and fit with no scrolling on phone and desktop sizes")

    # Spy on speech: the animals must not talk (a robotic TTS voice over the noises, #18).
    has_speech = page.evaluate("""() => {
        if (!('speechSynthesis' in window)) return false;
        window.__spoken = []; window.__cancels = 0;
        const speak = speechSynthesis.speak.bind(speechSynthesis);
        const cancel = speechSynthesis.cancel.bind(speechSynthesis);
        speechSynthesis.speak = u => { window.__spoken.push(u.text); };
        speechSynthesis.cancel = () => { window.__cancels++; cancel(); };
        return true;
    }""")

    board_data = lambda k: page.evaluate(f"document.getElementById('aniBoard').dataset.{k}")
    def tap(animal):
        box = page.locator(f".ani-tile[data-animal={animal}]").bounding_box()
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    def wait_quiet():
        page.wait_for_function("document.getElementById('aniBoard').dataset.playing === ''", timeout=6000)

    page.wait_for_timeout(1500)                          # let the recordings decode
    tap("cow")
    assert page.locator(".ani-tile[data-animal=cow]").get_attribute("data-anim") == "on", "the cow did not bounce"
    assert board_data("playing") == "cow", "the board does not know the cow is singing"
    tap("dog")
    assert board_data("taps") == "1", "a second animal started while the cow was still going"
    assert page.locator(".ani-tile[data-animal=dog]").get_attribute("data-anim") is None, "the dog bounced over the cow"
    wait_quiet()
    tap("dog")
    assert board_data("playing") == "dog" and board_data("taps") == "2", "the dog couldn't go once the cow finished"
    wait_quiet()
    ok("one sound at a time: other animals wait until the current one finishes")

    for animal in ("sheep", "chicken", "frog"):
        tap(animal)
        assert board_data("last") == animal, f"tapping the {animal} did nothing"
        wait_quiet()
    assert page.locator(".ani-tile[data-anim]").count() == 0, "an animal is still bouncing after its sound"
    ok("each animal plays to the end and settles again")

    if has_speech:
        assert page.evaluate("window.__spoken") == [], "an animal spoke with the TTS voice"
        ok("the animals make their noises without a TTS voice on top")

    # Mashing: all twelve at once through separate pointers, then 60 more in a burst.
    taps_before = int(board_data("taps"))
    page.evaluate("""() => {
        [...document.querySelectorAll('.ani-tile')].forEach((t, i) => {
            const r = t.getBoundingClientRect();
            t.dispatchEvent(new PointerEvent('pointerdown', { pointerId: 30 + i, pointerType: 'touch',
                bubbles: true, cancelable: true, clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 }));
        });
    }""")
    for i in range(60):
        page.locator(".ani-tile").nth(i % 12).dispatch_event("pointerdown")
    assert page.locator(".ani-tile[data-anim=on]").count() == 1, "mashing set several animals going at once"
    assert int(board_data("taps")) == taps_before + 1, "mashing started more than one sound"
    wait_quiet()
    assert "/games/animals/" in page.url, "mashing left the game"
    assert not errors, "JS errors in Animal Sounds: " + "; ".join(errors)
    ok("twelve fingers at once and a mashing burst: exactly one sound, no JS errors")

    page.set_viewport_size(original_size)

    # ---- Phase 10 score keeper ----------------------------------------------
    section("Phase 10 score keeper")
    go("/games/")
    page.click(".game-card-p10")
    page.wait_for_selector("#p10StartBtn")
    page.evaluate("localStorage.removeItem('funforge_phase10')")
    go("/games/phase-10/")
    page.click("#p10StartBtn")
    names = [f"Player {c}" for c in "ABCDEFGHIJ"] + ["<b>Zed</b>", "A very long name in here"]
    for n in names:
        page.keyboard.type(n)
        page.keyboard.press("Enter")
    page.locator("#p10Players [data-close]").last.click()
    rows = page.locator(".p10-row")
    assert rows.count() == 12, f"{rows.count()} rows for 12 players"
    assert page.locator(".p10-list b").count() == 0, "a player's name was rendered as HTML"
    ok("twelve players go in by typing and pressing Enter")

    def total(i):
        return int(rows.nth(i).locator(".p10-total").inner_text())

    # Quick touches in one go: base.html eats a second tap inside 300ms.
    rows.nth(0).tap()
    box = page.locator('[data-add="5"]').bounding_box()
    for _ in range(4):
        page.touchscreen.tap(box["x"] + 30, box["y"] + 30)
    page.locator('[data-add="25"]').tap()
    assert page.input_value("#p10Points") == "45", \
        f"four quick +5 taps and a +25 made {page.input_value('#p10Points')}"
    page.locator("#p10UndoBtn").tap()
    assert page.input_value("#p10Points") == "20", "Undo did not take back the last card"
    ok("quick taps all count, and Undo takes back one card")

    page.click("#p10NextBtn")
    assert page.inner_text("#p10SheetName") == names[1], "Next did not move to the next player"
    page.click("#p10OutBtn")
    assert page.inner_text("#p10SheetName") == names[2], "Went out did not move on"
    page.fill("#p10Points", "120")
    page.click("#p10DoneBtn")
    page.go_back()
    page.wait_for_timeout(200)
    assert "/games/phase-10/" in page.url and page.locator("#p10Sheet").is_hidden(), \
        "Back left the score keeper instead of closing the sheet"
    assert [total(0), total(1), total(2)] == [20, 0, 120], "totals are wrong after one hand"
    go("/games/phase-10/")
    assert total(2) == 120, "a reload lost a hand in progress"
    ok("Next walks the table, Back closes the sheet, and a reload keeps the scores")

    page.click("#p10SaveBtn")
    assert "Player D" in page.inner_text("#p10AskText"), "unscored players were not named"
    page.click("#p10AskYes")
    assert page.inner_text("#p10Title") == "Hand 2", "the hand did not finish"
    phases = [rows.nth(i).locator(".p10-phase").inner_text().split(":")[0] for i in range(3)]
    assert phases == ["Phase 1", "Phase 2", "Phase 2"], f"phases after hand 1: {phases}"
    page.click("#p10RulesBtn")
    lines = page.locator("#p10Phases li")
    assert lines.count() == 10, f"the rules card lists {lines.count()} phases"
    assert "Player A" in lines.nth(0).inner_text() and "Player B, Player C" in lines.nth(1).inner_text(), \
        "the rules card has players on the wrong phase"
    page.locator("#p10Rules [data-close]").first.click()
    ok("the rules card lists all ten phases and who is on each")
    page.click("#p10HistoryBtn")
    page.locator("#p10Table td button").nth(0).click()
    page.fill("#p10Points", "35")
    page.click("#p10NextBtn")
    page.locator("#p10History [data-close]").click()
    assert total(0) == 35, "correcting an old hand did not change the total"
    ok("finishing a hand moves phases on, and an old hand can be corrected")

    # Hands 2 to 10: B and C both finish Phase 10 on hand 10. B has fewer points.
    page.evaluate("""() => {
        const s = JSON.parse(localStorage.getItem('funforge_phase10'));
        const [, b, c] = s.players;
        for (let i = 0; i < 9; i++) s.hands.push({ [b.id]: { p: 5, d: true }, [c.id]: { p: 0, d: true } });
        localStorage.setItem('funforge_phase10', JSON.stringify(s));
    }""")
    go("/games/phase-10/")
    assert "Player B wins with 45 points" in page.inner_text("#p10Winner"), \
        "wrong winner: " + page.inner_text("#p10Winner")
    page.click("#p10NewBtn")
    page.click("#p10AskYes")
    assert rows.count() == 12 and total(1) == 0 and page.locator("#p10Winner").is_hidden(), \
        "New game did not keep the players and clear the scores"
    ok("Phase 10 finished: lowest score wins, and New game keeps the players")

    # Setting the phase directly, for a game where nobody was ticking them.
    page.evaluate("""() => {
        const s = JSON.parse(localStorage.getItem('funforge_phase10'));
        [80, 15, 60].forEach(p => s.hands.push({ [s.players[0].id]: { p, d: false } }));
        localStorage.setItem('funforge_phase10', JSON.stringify(s));
    }""")
    go("/games/phase-10/")
    page.click("#p10PlayersBtn")
    up, back = page.get_by_label("Move Player A up a phase"), page.get_by_label("Move Player A back a phase")
    for _ in range(3):
        up.tap()
    assert up.is_disabled(), "a player got past one phase per hand"
    back.tap()
    page.locator("#p10Players [data-close]").first.click()
    go("/games/phase-10/")
    assert "Phase 3:" in rows.nth(0).inner_text() and total(0) == 155, \
        "fixing a phase went wrong or changed the points: " + rows.nth(0).inner_text()
    rows.nth(0).click()
    past = page.locator("#p10Past button")
    seen = [" ".join(t.split()) for t in past.all_inner_texts()]
    assert seen == ["Hand 1 80 Phase 1", "Hand 2 15 Phase 1 ✓", "Hand 3 60 Phase 2 ✓", "Hand 4 – Phase 3"], \
        f"a player's hand-by-hand history is wrong: {seen}"
    past.nth(0).click()
    assert page.input_value("#p10Points") == "80", "tapping a past hand did not open it"
    page.fill("#p10Points", "75")
    page.locator("#p10Sheet [data-close]").click()
    assert total(0) == 150, "fixing a hand from the player's history did not stick"
    ok("tapping a player shows every hand they've played, and each one can be fixed")
    page.click("#p10NewBtn")
    page.click("#p10AskYes")
    ok("a player's phase can be set with - and +, and their points don't move")

    # Two players on zero in one hand, then a backup link, then a removed player.
    rows.nth(0).click()
    page.click("#p10ZeroBtn")
    page.click("#p10ZeroBtn")
    page.click('[data-add="25"]')
    page.locator("#p10Sheet [data-close]").click()
    page.click("#p10SaveBtn")
    assert "Nobody is marked" in page.inner_text("#p10AskText"), "a hand with no phases ticked went unquestioned"
    page.click("#p10AskYes")
    assert "Phase 1:" in rows.nth(0).inner_text(), "scoring zero moved the phase on"
    rows.nth(2).click()
    page.click('[data-add="10"]')
    page.locator("#p10Sheet [data-close]").click()
    page.click("#p10HistoryBtn")
    page.click("#p10CopyBtn")
    backup = page.input_value("#p10Link")
    page.locator("#p10History [data-close]").click()
    before = page.locator(".p10-list").inner_text()
    page.evaluate("localStorage.removeItem('funforge_phase10')")
    go("/games/phase-10/")
    assert rows.count() == 0, "the game was not cleared"
    page.evaluate("h => { location.hash = h; }", backup.split("#")[1])
    page.click("#p10AskYes")
    assert page.locator(".p10-list").inner_text() == before, "a backup link did not restore the same game"
    ok("several players can score zero, and a backup link restores the whole game")

    page.click("#p10PlayersBtn")
    page.locator('[aria-label="Remove Player B"]').click()
    page.click("#p10AskYes")
    page.locator("#p10Players [data-close]").first.click()
    go("/games/phase-10/")
    assert rows.count() == 11 and [total(0), total(1)] == [0, 35], \
        "removing a player changed someone else's score"
    ok("removing a player leaves everyone else's points alone")

    # A game from a link: asks first, then replaces what's here.
    game = tempfile.NamedTemporaryFile("w", suffix=".json")
    json.dump({"players": ["Zoë", "Max"], "hands": [[[35, False], [0, True]], [[10, True], None]]}, game)
    game.flush()
    link = subprocess.run([sys.executable, str(Path(__file__).with_name("phase10_link.py")), game.name, BASE],
                          capture_output=True, text=True, check=True).stdout.strip()
    page.goto(link)
    page.wait_for_selector("#p10Ask")
    page.click("#p10AskNo")
    assert rows.count() == 11, "cancelling a game link still replaced the game"
    page.evaluate("h => { location.hash = h; }", link.split("#")[1])
    page.wait_for_selector("#p10Ask")
    assert "Zoë 45, Max 0" in page.inner_text("#p10AskText"), "the link's scores were misread"
    page.click("#p10AskYes")
    go("/games/phase-10/")
    assert rows.count() == 2 and total(0) == 45 and page.inner_text("#p10Title") == "Hand 3", \
        "a game link did not load"
    page.goto(BASE + "/games/phase-10/#game=nonsense")
    page.wait_for_selector("#p10Ask")
    assert "broken" in page.inner_text("#p10AskText"), "a broken link was not reported"
    page.click("#p10AskYes")
    assert rows.count() == 2, "a broken link changed the game"
    ok("a game link asks, loads the scores, and a broken one changes nothing")

    original_p10 = page.viewport_size
    assert page.locator(".p10-title").inner_text() == "Hand 3", "the fit check needs a game with history"
    for w, h in ((360, 740), (980, 790), (1366, 768)):
        page.set_viewport_size({"width": w, "height": h})
        rows.nth(0).click()
        fit = page.evaluate("""() => {
            const o = document.getElementById('p10Sheet');
            return { side: document.documentElement.scrollWidth - innerWidth, tall: o.scrollHeight - o.clientHeight };
        }""")
        assert fit["side"] <= 0 and fit["tall"] <= 0, f"score sheet does not fit {w}x{h}: {fit}"
        page.locator("#p10Sheet [data-close]").click()
    page.set_viewport_size(original_p10)
    page.evaluate("localStorage.removeItem('funforge_phase10')")
    assert not errors, "JS errors in Phase 10: " + "; ".join(errors)
    ok("the score sheet fits phone and tablet screens without scrolling")

    # ---- player card --------------------------------------------------------
    section("Player card")
    page.evaluate("localStorage.setItem('funforge_unlocked','true')")
    go("/music/")
    card = page.locator("#nowPlaying")
    assert "player-card-idle" in (card.get_attribute("class") or ""), \
        "player card does not start idle"
    assert page.locator(".sidebar-controls").count() == 0, "the old black control strip is back"
    ok("idle player card, no separate control strip")

    # The track list arrives asynchronously. Slicing it before it lands builds an
    # empty queue, nothing plays, and every assertion below fails for a reason
    # that has nothing to do with the player — the actual cause of this test
    # failing roughly one run in three.
    page.wait_for_function("() => Array.isArray(allTracks) && allTracks.length >= 10",
                           timeout=15000)

    # Fill both kids' picks so the interleaved queue builds and starts.
    page.evaluate("""() => {
        picks[0] = allTracks.slice(0, 5);
        picks[1] = allTracks.slice(5, 10);
        buildAndStartPlayQueue();
        updateTurnIndicator(); renderQueue(); renderSongGrid();
    }""")
    # Wait on the condition, not the clock. A flat sleep here raced audio
    # start-up in headless Chromium and failed about one run in three.
    page.wait_for_function(
        """() => !audioPlayer.paused
                 && !document.getElementById('nowPlaying').classList.contains('player-card-idle')
                 && parseFloat(document.getElementById('pcBarFill').style.width || '0') > 0""",
        timeout=15000)
    assert not page.evaluate("audioPlayer.paused"), "queue did not start playing"
    assert "player-card-idle" not in (card.get_attribute("class") or ""), "card stayed idle"
    assert page.evaluate("document.getElementById('nowPlaying').style.getPropertyValue('--pc-accent')"), \
        "player card was not tinted with the current picker's colour"
    assert page.evaluate("parseFloat(document.getElementById('pcBarFill').style.width) > 0"), \
        "progress bar never moved"
    art_w = page.evaluate(
        "Math.round(document.querySelector('.pc-art').getBoundingClientRect().width)")
    assert art_w <= 100, f"player cover is {art_w}px wide — .pc-art rules are not in effect"
    assert page.evaluate("document.getElementById('pcTotal').textContent") != "0:00", \
        "track length never showed"
    ok("playing fills the card, tints it, and runs the progress bar")

    rows = page.evaluate("document.querySelectorAll('#queueList .queue-item').length")
    total = page.evaluate("playQueue.length")
    assert rows == total - 1, f"queue lists {rows} of {total} — the current track is duplicated"
    playing_title = page.evaluate("document.getElementById('nowPlayingTitle').textContent")
    listed = page.evaluate(
        "[...document.querySelectorAll('#queueList .queue-item-title')].map(e => e.textContent)")
    assert playing_title not in listed, "the playing track also appears in the queue list"
    ok("the queue lists only what's still to come, not the current track")

    for el in ["turnDot", "turnCounter"]:
        disp = page.evaluate(f"getComputedStyle(document.getElementById('{el}')).display")
        assert disp == "none", f"#{el} is still showing ({disp}) while the playlist plays"
    ok("the picking dot and counter bubble are gone once everyone has picked")

    page.evaluate("clearQueue()")
    page.wait_for_timeout(600)
    assert "player-card-idle" in (card.get_attribute("class") or ""), \
        "player card did not return to idle after Stop"
    ok("Stop returns the card to its idle state")

    # ---- asset freshness ----------------------------------------------------
    # A stale stylesheet paired with fresh HTML drew the home tiles as bare links
    # and the album cover at its natural 800px. Nothing on /static sent
    # Cache-Control, so the WebView kept its copy indefinitely.
    section("Asset freshness")
    go("/")
    links = page.evaluate("""() => ({
        css: [...document.querySelectorAll('link[rel=stylesheet]')].map(l => l.getAttribute('href')),
        js: [...document.querySelectorAll('script[src]')].map(s => s.getAttribute('src')),
    })""")
    for href in links["css"] + links["js"]:
        assert "?v=" in href, f"{href} is not cache-busted — a stale copy can outlive a deploy"
    ok("stylesheet and scripts are versioned by file mtime")

    headers = {}
    def grab(resp):
        headers[resp.url] = resp.headers.get("cache-control", "")
    page.on("response", grab)
    page.goto(BASE + "/", wait_until="networkidle")
    page.wait_for_timeout(300)
    page.remove_listener("response", grab)
    html_cc = next((v for k, v in headers.items() if k.rstrip("/") == BASE.rstrip("/")), None)
    css_cc = next((v for k, v in headers.items() if "style.css" in k), None)
    assert css_cc and "immutable" in css_cc, f"versioned CSS cache-control is {css_cc!r}"
    assert html_cc == "no-cache", f"HTML cache-control is {html_cc!r} — cached pages mean cached ?v= stamps"
    ok("versioned assets cache forever, pages always revalidate")

    # The real end-to-end guard: are the rules the markup depends on in effect?
    tile_bg = page.evaluate(
        "getComputedStyle(document.querySelector('.home-tile')).backgroundImage")
    assert "gradient" in tile_bg, f"home tiles are unstyled (background-image: {tile_bg})"
    ok("home tiles are actually styled by the served stylesheet")

    # ---- videos -------------------------------------------------------------
    section("Videos")
    go("/videos/")
    page.evaluate("['funforge_unlocked','funforge_video_turn','funforge_video_spots']"
                  ".forEach(k => localStorage.removeItem(k))")
    go("/videos/")
    assert page.locator(".vid-tile").count() > 0, "no videos on the shelf"
    assert "Weston" in page.locator("#vidTurn").inner_text(), "Weston does not go first"
    assert page.evaluate("document.querySelector('.vid-poster img').naturalWidth") > 0, "poster did not load"
    ok("videos show as picture tiles, with a kid's turn on top")

    vid = page.locator(".vid-tile").first.get_attribute("data-id")
    r = page.request.get(f"{BASE}/videos/stream/{vid}", headers={"Range": "bytes=100-199"})
    assert r.status == 206 and len(r.body()) == 100, f"no range support: {r.status}"
    ok("the stream answers range requests, so seeking works")

    playing = "() => { const v = document.getElementById('vidEl'); return !v.paused && v.currentTime > 0.3; }"

    def pin():
        page.wait_for_selector("#pinOverlay")
        for digit in "1234":
            page.click(f'.pin-key[data-digit="{digit}"]')
        page.wait_for_timeout(300)

    page.evaluate("window.__bridgeCalls = []")
    page.locator(".vid-tile").first.click()
    page.wait_for_function(playing, timeout=20000)
    calls = page.evaluate("window.__bridgeCalls")
    assert ["screen", True] in calls, "the screen was not kept awake"
    assert not any(c[0] == "start" for c in calls), "a video started the background media service"
    ok("one tap plays the video and keeps the screen awake")

    page.go_back()
    page.wait_for_timeout(400)
    assert page.url.endswith("/videos/") and page.evaluate(playing), "Back got out of the video"
    page.locator("#vidPlayer").click(position={"x": 100, "y": 200})
    page.click("#vidExit")
    page.wait_for_selector("#pinOverlay")
    page.click('.pin-key[data-action="cancel"]')
    assert page.locator("#vidPlayer").is_visible(), "a kid stopped the video without the PIN"
    ok("Back and the stop button don't let a kid out")

    page.locator("#vidPlayer").click(position={"x": 100, "y": 200})
    page.click("#vidToggle")
    pin()
    assert page.evaluate("document.getElementById('vidEl').paused"), "the PIN did not pause"
    page.evaluate("document.getElementById('vidEl').currentTime = 100")
    page.locator("#vidPlayer").click(position={"x": 100, "y": 200})
    page.wait_for_function(playing, timeout=20000)
    page.wait_for_timeout(4600)
    assert not page.evaluate("KidLock.isUnlocked()"), "pausing with the PIN left the app unlocked"
    ok("a grown-up can pause, anyone can press play, and it locks itself again")

    page.locator("#vidPlayer").click(position={"x": 100, "y": 200})
    page.click("#vidExit")
    pin()
    assert not page.locator("#vidPlayer").is_visible(), "the PIN did not stop the video"
    assert not page.evaluate("KidLock.isUnlocked()"), "stopping a video left the app unlocked"
    page.wait_for_timeout(2700)
    assert "Rowan" in page.locator("#vidTurn").inner_text(), "the turn did not move on"
    assert page.locator(".vid-seen").first.is_visible(), "no progress shown on the tile"
    go("/videos/")
    page.locator(".vid-tile").first.click()
    page.wait_for_function(playing, timeout=20000)
    assert page.evaluate("document.getElementById('vidEl').currentTime") >= 100, "did not resume"
    ok("stopping moves the turn on, and the video picks up where it stopped")

    page.evaluate("(() => { const v = document.getElementById('vidEl'); v.currentTime = v.duration - 1; })()")
    page.wait_for_selector("#vidPlayer", state="hidden", timeout=20000)
    page.wait_for_timeout(2700)
    assert "Weston" in page.locator("#vidTurn").inner_text(), "the turn did not come back round"
    assert not page.locator(".vid-seen").first.is_visible(), "a finished video still shows progress"
    ok("a finished video closes itself and it's the other kid's turn")

    # ---- layout -------------------------------------------------------------
    section("Layout")
    for path in ["/", "/music/", "/podcasts/", "/videos/", "/music/albums/1", "/podcasts/shows/1"]:
        page.goto(BASE + path, wait_until="networkidle")
        page.wait_for_timeout(300)
        over = page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert over <= 0, f"{path} overflows horizontally by {over}px at this width"
    ok("no page scrolls sideways")

    assert not errors, "JS errors: " + "; ".join(errors)
    ok("no uncaught JS errors on any page")

    # #48: no right-click / long-press menu on any page.
    for path in ("/", "/music/", "/games/", "/games/checkers/"):
        go(path)
        blocked = page.evaluate("""() => {
            const t = document.querySelector('img, .game-card, .home-tile, button') || document.body;
            const ev = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, button: 2 });
            t.dispatchEvent(ev);
            return ev.defaultPrevented;
        }""")
        assert blocked, f"right-click still opens a menu on {path}"
    ok("right-click and long-press menus are blocked on every page")


def main():
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        # Phone-sized, because that's what this actually runs on.
        ctx = browser.new_context(**pw.devices["Pixel 5"])
        ctx.add_init_script(FAKE_BRIDGE)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            run(page, errors)
        finally:
            browser.close()
    print(f"\n{passed} checks passed against {BASE}")


if __name__ == "__main__":
    main()
